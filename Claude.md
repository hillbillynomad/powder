# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project

Powder is a Python CLI + static web UI that tracks forecasted snowfall at ~215 ski resorts worldwide. It fetches forecasts from multiple weather providers, averages them per day, and also surfaces 14 days of historical snowfall.

## Common Commands

```bash
poetry install                              # Install deps (Python 3.12+, no API keys)

# CLI
poetry run powder --list                    # List all resorts
poetry run powder --country FR              # Forecasts for French resorts
poetry run powder --country US --state UT   # Filter by country + region
poetry run powder --pass EPIC               # Filter by pass type
poetry run powder --resort "Chamonix"       # Single resort
poetry run powder --no-cache --resort "Niseko"  # Bypass HTTP cache
poetry run powder --export-json             # Generate powder/web/data/forecasts.json
poetry run powder --export-overlays         # Generate powder/web/data/overlays/ (GFS weather frames, ~20s)

# Web UI (after --export-json)
cd powder/web && python -m http.server 8000

# Tests (Python — coverage gate is 75%, enforced in pyproject.toml)
poetry run pytest                           # All Python tests
poetry run pytest -n auto                   # Parallel (pytest-xdist)
poetry run pytest -m "not slow"             # Skip live-API tests
poetry run pytest -m unit                   # Markers: unit | integration | e2e | providers | forecast | resorts | elevation | cli | cache | slow
poetry run pytest tests/unit/test_forecast.py::TestForecastResult::test_from_forecasts_calculates_average  # Single test
poetry run pytest --cov=powder --cov-report=html  # HTML coverage report

# Tests (Web — Vitest unit + Playwright E2E)
cd tests/web && npm install
npm test                                    # Vitest unit tests
npm run test:e2e                            # Playwright (requires forecasts.json — run --export-json first)
```

## Architecture

```
powder/
├── cli.py            # Arg parsing, --export-json, fetch_all_forecasts (provider routing)
├── forecast.py       # DailyForecast, ForecastResult, calculate_avg_forecasts
├── conditions.py     # Mid-mountain conditions per day + snow-quality rating (pure)
├── resorts.py        # SkiResort dataclass, load_resorts, filter_resorts
├── cache.py          # Module-level requests_cache.CachedSession (12h TTL, sqlite)
├── traffic.py        # Waits, retries, time budget and logging for every weather request
├── overlays.py       # Hourly GFS temp / snow depth / new snow grids for the web weather overlay
├── providers/        # ForecastProvider implementations — see providers/MODELS.md
│   ├── base.py       # Abstract ForecastProvider (.name, .get_snowfall_forecast)
│   ├── open_meteo.py # GFS (16d forecast + 14d historical via past_days) — global
│   ├── open_meteo_common.py # Shared mid-mountain request, snow ratio, calibration
│   ├── ecmwf.py      # ECMWF IFS 9 km (10d) — global
│   ├── gem.py        # Canadian GEM (10d) — global
│   ├── nws.py        # NWS Blend (7d) — US only, two-step API (grid + forecast)
│   ├── icon.py       # DWD ICON (7d) — Europe
│   ├── jma.py        # JMA (7d) — Japan
│   └── bom.py        # BOM (7d) — Australia/NZ
├── data/resorts.json # 216 resorts; schema in data/README.md
└── web/              # Static MapLibre globe UI + sw.js tile cache; web/data/ is gitignored (generated)
```

### Key design points

- **Provider routing is country-driven** (`cli.py:fetch_all_forecasts`). Every resort gets the three global providers (Open-Meteo/GFS, ECMWF, GEM). Regional providers are added based on `resort.country`: NWS for `US`, ICON for countries in `EUROPEAN_COUNTRIES`, JMA for `JP`, BOM for `AU`/`NZ`. When adding a regional provider, wire it in here and add a corresponding country check.
- **Forecast aggregation is a simple per-day mean** across whatever providers returned data for that date (`forecast.py:ForecastResult.from_forecasts`). Missing providers for a date don't break aggregation — any provider with data contributes.
- **Snowfall is one calibrated model for every resort** (`providers/open_meteo_common.py`, shared by the six Open-Meteo-backed providers: GFS, ECMWF, GEM, ICON, JMA, BOM). Requests pass `elevation` = mid-mountain (resort coordinates are base lodges, where storms often rain) and pin one underlying model per provider for every day: `gfs_global`, `ecmwf_ifs`, `gem_global`. Not `best_match` (switches model by region) and not `gfs_seamless` / `gem_seamless`: those serve HRRR / HRDPS / GEM regional for the first days, and the archive behind `past_days` and the calibration holds HRRR's first forecast hours, 1.4-4x drier than what it forecasts, so factors fitted on it inflated US and Canadian forecasts by about a third. Snow water is hourly `precipitation` x a wet-bulb snow fraction at mid-mountain (`wet_bulb_c`, `snow_fraction`: temperature, humidity, pressure of that height; 50% snow at +0.8 °C), not Open-Meteo's `snowfall` (each model splits phase its own way, and the GFS archive has no `snowfall`; it is only a fallback, then the daily `snowfall_sum`). It is multiplied by `snow_ratio(T, rate)`: Kuchera-style from the mid-mountain temperature, damped by the 6 h storm rate, clamped 5-25:1. Each provider's daily total is then scaled by its factor for the resort's `country-state` (else `country`, else the provider default) in `powder/data/snow_calibration.json`, and by the resort's own factor (`resorts`) where it has one: only with two or more complete reported seasons, shrunk toward 1 by n/(n+1) and capped 0.6-1.6, because part of a site factor absorbs the ratio's temperature error and a big one amplifies it in a cold or warm spell. ICON/JMA/BOM/NWS are uncalibrated. US/Canadian states and provinces were fitted on reported snowfall; other regions tie GFS and GEM to ECMWF (`tools/calibrate/anchor.py`). NWS gets the grid cell of a nearby mid-mountain point (`NWSProvider.query_point`) in local days, uncalibrated. All fits run the exact provider code on the raw archive of the pinned models (`tools/calibrate/appmodel.py`, data from `raw.py`; README there) against resort-reported season totals (OnTheSnow) for CA/CO/UT/WY/MT/Canada, 2022-26. Held out: a resort with no history 15% median error per resort; with its own factor 11% leave-one-season-out, and 14% out of time (fitted on 2022-24, scored on 2024-26), which is what to expect next season. Refit once a year in spring and ship only if the out-of-time score (`tools/calibrate/resort_factors.py`) holds; rerun it before changing the ratio, the phase rule, the models or the elevation, and don't tune on a few weeks of weather. See `providers/MODELS.md`. To measure error by lead time and storm temperature going forward, the 17:30 UTC deploy run's `snow-log` job logs the exported forecast plus OnTheSnow's resort-reported new snow for the `reported.SLUGS` resorts (`tools/calibrate/daily_log.py`) as one JSONL per day on the `snow-log` branch; `daily_score.py` scores it. It only reads the export.
- **Historical + forecast share one Open-Meteo call** via `past_days=14` (no separate archive API). Don't reintroduce a split.
- **Conditions ride on that same Open-Meteo call**: it also asks for hourly temperature, freezing level, snowfall, rain and gusts. `OpenMeteoProvider.get_conditions` builds identical params and reuses the answer the same provider object got for the snowfall (so pass that object on, as `build_resort_forecast_data` does; the deploy export runs without the HTTP cache) and `conditions.summarize_hourly` groups the hours into local days, moving temperatures from the model point (the response's `elevation`) to mid-mountain at 6.5 °C/km. `conditions.rate_snow` rates each day `champagne` (≤ 15 °F while it snows) / `powder` (≤ 27 °F) / `heavy`, `mixed` (rain below, freezing level under the peak: snow up top) or `rain` (freezing level above the peak). Valley model points often report rain while the summit gets snow, which is why the freezing level, not the model's snowfall, decides rain vs mixed. Every `daily_forecasts[]` and `historical_snowfall[]` entry in forecasts.json gets an optional `conditions` object (`conditions_json`).
- **HTTP cache is global module state** in `cache.py`. `set_cache_enabled(False)` (called by `--no-cache`) resets the lazily-built session. Tests auto-disable caching via the `disable_cache_for_tests` autouse fixture in `tests/conftest.py`.
- **Waits and failures go through `traffic.py`** (mounted on that session): every wait, retry and slow answer is printed with the server's name, a `Retry-After` over 2 min is refused instead of slept (urllib3 would silently sleep up to 6 h: that is how two deploys died), a server failing 3 requests in a row is left alone for 5 min, and an export stops asking after 30 min. `cli.build_all_resorts` retries resorts with failed requests once at the end. Don't fetch weather with a bare `requests.get`: it would bypass all of it. The faults are replayed in `tests/unit/test_traffic.py` against a local server, because `responses` mocks skip urllib3's waits.
- **Open-Meteo's free quota is per IP and weighted** (600/min, 5,000/h, 10,000/day; GitHub runners share addresses). An export costs about 940 units: keep it there. NWS mid-mountain candidates' elevations are saved in `data/nws_elevations.json` for that reason (they were 1,550 units per export); run `scripts/fetch_nws_elevations.py` after adding or moving a US resort.
- **The Pages publish step is tried three times** in `pages.yml`: GitHub's artifact list can lag the upload, and `deploy-pages` looks once. Retry that step, never the job (a second upload fails with "Multiple artifacts").
- **Weather overlays are separate from resort forecasts** (`overlays.py`, `--export-overlays`). They byte-range-read single GRIB2 fields (via each file's `.idx`) from NOAA's free GFS mirror on AWS, decode with `eccodes` (`eccodeslib` supplies the C library off Windows), and write one 8-bit grayscale PNG per field per hour on a 0.5 degree grid (24h back to ~72h ahead) plus `manifest.json` describing the value encodings. Each run gets its own directory so frames are immutable. GFS snow depth has a missing-value sentinel over ocean (masked to 0); density = WEASD/SNOD; new snow = 24h depth gain. The deploy step is `continue-on-error`.
- **`SkiResort` keeps backward-compat aliases** (`elevation_ft`, `state`, plus dual field-name support in `load_resorts`). Don't remove them without checking `data/resorts.json` and downstream JSON consumers.

### Web UI data flow

`--export-json` writes `powder/web/data/forecasts.json`; `web/js/app.js` reads it directly. There is no backend — the UI is fully static.

The map is a MapLibre GL JS globe (`projection: globe`) built in `app.js:buildMapStyle`. All tile sources live in the `MAP_SOURCES` constant and are free / key-less: Esri imagery (Satellite), OpenFreeMap vectors (Map mode + label overlay), OpenTopoMap (Topo), AWS Terrarium DEM (hillshade, 3D relief, and `maplibre-contour` feet contours). Layer ids are grouped by prefix (`base-*`, `osm-*`, `lbl-*`, `terrain-*`, `trails-*`) and `isLayerVisible` is the single source of truth for what each toggle shows. Resorts are a GeoJSON `symbol` layer (no DOM markers): snowflake and dot images drawn on canvas in `app.js` (`drawFlake`), sized by `flakeSize` / `flakeOpacity` in snow.js, with names and inches in `trails-resort-names` from globe zoom (snowiest wins a collision). Hover and click query the invisible `resorts-hit` circle layer, not the symbols: symbol hit-testing trails the camera after a jump; e2e tests use the `window.__powder` / `window.__map` hooks. `powder/web/sw.js` is a service worker that caches tiles; it is skipped under automated browsers and on localhost unless `?sw=1`. The app's own files (page, scripts, styles, JSON) are network-first, with scripts and styles revalidated past the HTTP cache, so a deploy shows on the next visit; the cache is only an offline fallback. Don't go back to stale-while-revalidate for the shell: it served the previous deploy's app.js / snow.js for a whole visit. Bump `SHELL_CACHE` when changing that policy. Three view modes (`Powder on the Way`, `Recent Powder`, `Total Recent + Forecast`) are computed client-side from forecast + historical days in the same JSON. Ranking, list values and flake size count only the next 7 forecast days from the resort's own today (`nearForecast` in app.js; the export's `total_snowfall_inches` is the full range and may include yesterday): archived ECMWF runs against SNOTEL showed days 8-14 no better than the long-term average. Later days stay in the detail table (dimmed) and in the outlook line, but don't rank.

Model agreement and snow quality are drawn from pure helpers in `web/js/snow.js` (`window.PowderSnow`, unit-tested in `tests/web/unit/snow.test.js`): `modelSpread` rates each day's per-model values agree / mixed / split (a coloured dot plus the range in the detail table, tooltip lists each model), `agreementSummary` gives the range of 7-day totals over the models that cover all 7 days, and `qualityLabel` names the ratings (the top one is "Champagne powder", never "blower"). Keep new pure web helpers in a module like this rather than in app.js: `tests/web/unit/app.test.js` tests copies of app.js functions, not the file.

Webcam links live in `powder/data/webcams.json` (`{resort name: [{label, url}]}`; an empty list means we looked and found none) and are exported as `webcams` by `cli.py:build_resort_forecast_data` via `powder/webcams.py`. `app.js:webcamsHtml` lists them as "Mountain Cams" under the forecast table, each opening in a new tab (https only). Link to the resort's own webcam page(s), not embeds or aggregators. `tools/webcams/check.py [names] --browser <playwright path>` checks every link; a 200 isn't enough: Vail sites serve plain HTTP clients a ~2 KB placeholder, so those are rechecked in Playwright (`check_browser.cjs`, which needs a cam iframe/video/image on the page).

The weather overlay lives in `web/js/weather.js` (pure helpers are unit-tested) and is wired in from `app.js`. It is a Weather section in the ☰ menu, off by default; when on, a time bar (play / hourly slider / legend) appears and starts at the current hour, following "now" while the page is open. Frames are decoded from the grayscale PNGs, coloured through a LUT and reprojected to Web Mercator in `web/js/weather-worker.js` (OffscreenCanvas → PNG blob), then shown via a MapLibre `image` source (`wx-*` ids, skipped by `applyLayerPrefs`). Don't switch to a `canvas` source: it renders black on the globe. Clicking the map (not a resort) while an overlay is on shows depth / density / new snow / temperature at that point.

Resort flyover tours live in `web/js/flyby.js` (pure helpers are unit-tested) with one JSON per resort in `web/tours/<slug>.json`, listed in `web/tours/index.json`. Selecting a resort that has a tour flies into a looping low-altitude flight: waypoints are camera positions in real metres above sea level (scaled by the terrain exaggeration at runtime), smoothed with a closed Catmull-Rom spline. Tours fly "like a bird": the camera faces its direction of travel (heading from a look-ahead chord so turns start early), tilted down by each point's `pitch`, banking slightly into turns, applied per frame via `calculateCameraOptionsFromCameraLngLatAltRotation`; points with a `target` use look-at mode (`calculateCameraOptionsFromTo`) instead. A spec that mixes points with and without `target` becomes a *mixed* tour: bird flight, with the target-carrying points flagged `orbit: 1` (and every point given a `target`), where the aim point blends from the bird's line of sight to the target as the camera moves onto an orbit (see `orbitWeight` in `flyby.js`; Park City ends by circling a dropped pin for 10 s via explicit per-point `seconds`; `min_leg_s` in a spec lowers the 3 s minimum leg). Resort bubbles are hidden during a tour. A tour also paints the last 72 h of new snow white on the terrain above the lowest snow line it reached (`freshSnowCover` in snow.js; a MapLibre `color-relief` layer `fresh-snow` on its own `fresh-snow-dem` source, skipped by `applyLayerPrefs`, removed by `endTour` / tour switches, toggled by the ❄ button in `#flyby-bar` and remembered in localStorage), and `#flyby-hud` shows altitude, height above ground, today's temperature range lapse-adjusted to the camera, 72 h new snow, snow line and today's rating. While flying, `centerClampedToGround` is off and the camera aims at authored, splined `ground` heights (not live terrain): MapLibre otherwise re-clamps the centre to the terrain as DEM tiles load, which shook the camera on a tour's first pass. Keep the aim point on the surface (a floating centre stops imagery tiles loading). The tour forces satellite, 3D relief and lift names without saving them over the user's layer prefs, and restores them when the resort is closed; any map gesture pauses it. The ✕ (`exitFlyover`) closes the resort, clears any search and returns to the In view list without moving the camera. While a tour is up, a timeline bar at the bottom of the map (`#flyby-bar`: restart, play/pause, scrubber, `m:ss / m:ss`, jump to end, ❄ fresh-snow toggle, ✕ exit) follows the camera; the scrubber and buttons call `seek()` on the controller, which jumps straight to that point of the loop with no fly-in (and drops an approach still in progress). MapLibre is pinned in `index.html`: 5.6.0 threw `_updateRetainedTiles`/`clearFadeHold` render errors after big camera jumps (scrubbing), so it is on 5.24.0. Tours are generated by `tools/flyby/`: `harvest.cjs` caches each resort's lifts/lodges/peaks from the app's own vector tiles (`node tools/flyby/harvest.cjs <playwright path>`, needs `powder/web` served on :8000), `lifts.py` stitches them into lifts, and `auto_tour.py` writes `web/tours/*.json` + `index.json` for every resort (`poetry run python tools/flyby/auto_tour.py [slug ...]`). Precedence per resort: a hand-crafted spec `tools/flyby/specs/<slug>.json` (waypoints + pitch, built by `author_tour.py`) > curated lift picks in `tools/flyby/picks.json` (`{slug: {up, down, run_limit, side}}` naming the famous lifts) > an automatic racetrack along the best lift near the resort marker > an orbit of the highest point (skipped on flat ground). Review any tour with `node tools/flyby/review.cjs ...` + `tools/flyby/contact_sheet.py`. Specs can carry an `overview` block (`center`, `bearing`, `agl`, `pitch`, `seconds`, `pull_back`): `author_tour.py` prepends a high overview waypoint plus an easing-in waypoint, and with `pull_back` the final route point must be an orbit point aimed at the centre so the loop closes by backing out facing the resort (otherwise a lead-in waypoint is appended). `descent_look` (degrees) tips the camera further down on descending legs. `tools/flyby/features.py <slug>` ranks summit lift terminals and steep clusters (cliffs/couloirs/ridges) that a route should pass, and `tools/flyby/qa.py` fails any tour that strays more than 900 m from the resort's lifts (or 10 s beyond 600 m); `review.cjs ... [frames] [span s]` renders stills along a tour (mixed tours included). `tools/flyby/blink.cjs <playwright path> <url> <from|globe> <to>` is a glitch detector: it wraps every camera-moving map call and reports any single call that jumps the view (bearing, pitch, position, camera height, 3D relief toggling), with the code that made it; env options cover a banked camera, pause, back button, marker click and `STRAY=pan|zoom|rotate|far|still` (wander off, then resume). Transitions keep the flyover layers on between tours (switching 3D relief off re-heights the camera), and the approach glide starts from wherever flyTo actually left the camera.

## Testing notes

- Provider unit tests use the `responses` library to mock HTTP; date-sensitive tests use `freezegun`. NWS requires two-step mocking (grid point → forecast).
- Live-API tests are marked `slow` and `e2e`; they hit real providers and are skipped by default with `-m "not slow"`.
- See `docs/TESTING.md` for the full testing guide and `tests/conftest.py` for shared fixtures (`sample_resort`, `european_resort`, `japanese_resort`, `open_meteo_response`, etc.).

## Constraints

- Python 3.12+
- Free / open-source dependencies only; no API keys
