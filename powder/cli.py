"""Command-line interface for Powder snowfall forecast tracker."""

import argparse
import json
import sys
from collections import defaultdict
from datetime import UTC, date, datetime
from pathlib import Path

from .cache import get_traffic, set_cache_enabled
from .conditions import conditions_json, rate_snow
from .forecast import DailyForecast, ForecastResult, calculate_avg_forecasts
from .providers import (
    BOMProvider,
    ECMWFProvider,
    EUROPEAN_COUNTRIES,
    GEMProvider,
    ICONProvider,
    JMAProvider,
    NWSProvider,
    OpenMeteoProvider,
)
from .resorts import SkiResort, filter_resorts, load_resorts
from .webcams import webcams_for

# A normal export takes about 2 minutes. Past this, requests fail at once (traffic.py), so a
# server that is down, slow or telling us to wait can't keep the deploy job busy until it's killed.
EXPORT_BUDGET_S = 30 * 60


def fetch_all_forecasts(
    resort: SkiResort, gfs: OpenMeteoProvider | None = None
) -> dict[date, list[DailyForecast]]:
    """Fetch forecasts from all providers and organize by date.

    Each provider is queried for its maximum supported forecast range.
    Returns all dates that have at least one forecast. `gfs` is the provider object to ask for
    GFS, for a caller that also wants its conditions: the two share one request.

    Uses regional providers for better accuracy:
    - Open-Meteo/GFS: Global baseline (16 days)
    - ECMWF: Global premium (10 days)
    - GEM: Canadian global model (10 days)
    - NWS: US only (7 days)
    - ICON: Europe - best for Alpine terrain (7 days)
    - JMA: Japan (7 days)
    - BOM: Australia/NZ (7 days)
    """
    # Global providers (always used)
    providers_with_max_days = [
        (gfs or OpenMeteoProvider(), 16),
        (ECMWFProvider(), 10),
        (GEMProvider(), 10),
    ]

    # Regional providers for better accuracy
    country = resort.country

    # NWS only covers the US
    if country == "US":
        providers_with_max_days.append((NWSProvider(), 7))

    # ICON for European countries (best Alpine resolution)
    if country in EUROPEAN_COUNTRIES:
        providers_with_max_days.append((ICONProvider(), 7))

    # JMA for Japan
    if country == "JP":
        providers_with_max_days.append((JMAProvider(), 7))

    # BOM for Australia/New Zealand
    if country in ("AU", "NZ"):
        providers_with_max_days.append((BOMProvider(), 7))

    all_forecasts: dict[date, list[DailyForecast]] = defaultdict(list)

    for provider, max_days in providers_with_max_days:
        print(f"Fetching forecast from {provider.name}...")
        forecasts = provider.get_snowfall_forecast(resort, max_days)
        for forecast in forecasts:
            all_forecasts[forecast.date].append(forecast)

    return all_forecasts


def display_forecasts(resort: SkiResort) -> None:
    """Display snowfall forecasts for a resort."""
    print(f"\n{'=' * 60}")
    location = f"{resort.name}, {resort.region}, {resort.country}"
    print(f"  Snowfall Forecast: {location}")
    if resort.elevation_peak_ft:
        print(f"  Elevation: {resort.elevation_base_ft:,} - {resort.elevation_peak_ft:,} ft ({resort.vertical_drop_ft:,}' vert)")
    else:
        print(f"  Elevation: {resort.elevation_base_ft:,} ft")
    print(f"{'=' * 60}\n")

    all_forecasts = fetch_all_forecasts(resort)

    if not all_forecasts:
        print("No forecast data available.")
        return

    results = calculate_avg_forecasts(all_forecasts)

    # Print header (models: GFS, NWS Blend, ECMWF IFS)
    print(f"{'Date':<12} {'Avg':>8} {'GFS':>8} {'NWS':>8} {'ECMWF':>8} {'GEM':>8}")
    print("-" * 55)

    for result in results:
        date_str = result.date.strftime("%a %m/%d")

        # Get individual source values
        source_values = {f.source: f.snowfall_inches for f in result.forecasts}
        gfs = source_values.get("Open-Meteo", "-")
        nws = source_values.get("NWS", "-")
        ecmwf = source_values.get("ECMWF", "-")
        gem = source_values.get("GEM", "-")

        # Format values
        def fmt(val):
            if val == "-":
                return "-"
            return f"{val:.1f}\""

        avg_str = f"{result.avg_snowfall_inches:.1f}\""

        print(
            f"{date_str:<12} {avg_str:>8} {fmt(gfs):>8} {fmt(nws):>8} {fmt(ecmwf):>8} {fmt(gem):>8}"
        )

    # Print summary: the table also lists the past 14 days, which the total leaves out
    today = date.today()
    total_avg = sum(r.avg_snowfall_inches for r in results if r.date >= today)
    print("-" * 55)
    print(f"{'Total':<12} {total_avg:.1f}\" forecast (today onward)")
    print()


def build_resort_forecast_data(resort: SkiResort) -> dict:
    """Build forecast data for a single resort in JSON-serializable format.
    
    The forecast API with past_days=14 returns both historical and future data.
    We split the results into historical (before today) and forecast (today+future).
    """
    gfs = OpenMeteoProvider()
    all_forecasts = fetch_all_forecasts(resort, gfs)
    results = calculate_avg_forecasts(all_forecasts)
    
    today = date.today()

    # Mid-mountain conditions + snow-quality rating per day (same Open-Meteo answer)
    conditions = gfs.get_conditions(resort, 16)

    def add_conditions(entry: dict, day: date, snowfall_in: float) -> None:
        cond = conditions.get(day)
        if cond is None:
            return
        cond.quality = rate_snow(cond, snowfall_in, resort.elevation_base_ft, resort.elevation_peak_ft)
        entry["conditions"] = conditions_json(cond)

    # Split into historical (past) and forecast (today+future)
    historical_data = []
    daily_forecasts = []
    
    for result in results:
        if result.date < today:
            # Historical day - simpler format without per-source breakdown
            entry = {
                "date": result.date.isoformat(),
                "snowfall_inches": round(result.avg_snowfall_inches, 1),
            }
            add_conditions(entry, result.date, result.avg_snowfall_inches)
            historical_data.append(entry)
        else:
            # Forecast day (today and future) - include source breakdown
            source_values = {f.source: f.snowfall_inches for f in result.forecasts}
            sources = {}
            for source_name in ["Open-Meteo", "ECMWF", "GEM", "NWS", "ICON", "JMA", "BOM"]:
                if source_name in source_values:
                    sources[source_name] = round(source_values[source_name], 1)
            entry = {
                "date": result.date.isoformat(),
                "avg_inches": round(result.avg_snowfall_inches, 1),
                "sources": sources,
            }
            add_conditions(entry, result.date, result.avg_snowfall_inches)
            daily_forecasts.append(entry)

    total_forecast = sum(d["avg_inches"] for d in daily_forecasts)
    total_historical = sum(h["snowfall_inches"] for h in historical_data)

    data = {
        "name": resort.name,
        "country": resort.country,
        "region": resort.region,
        "latitude": resort.latitude,
        "longitude": resort.longitude,
        "elevation_base_ft": resort.elevation_base_ft,
        "elevation_peak_ft": resort.elevation_peak_ft,
        "vertical_drop_ft": resort.vertical_drop_ft,
        "elevation_ft": resort.elevation_base_ft,  # backward compatibility
        "lift_count": getattr(resort, 'lift_count', 0),
        "pass_type": resort.pass_type,
        "timezone": getattr(resort, 'timezone', 'UTC'),
        "total_snowfall_inches": round(total_forecast, 1),
        "daily_forecasts": daily_forecasts,
        "total_historical_inches": round(total_historical, 1),
        "historical_snowfall": historical_data,
    }
    webcams = webcams_for(resort.name)
    if webcams:
        data["webcams"] = webcams
    return data


def build_all_resorts(resorts: list[SkiResort]) -> list[dict]:
    """Forecast data for each resort, with a second try at the end for those a request failed for."""
    traffic = get_traffic()

    def build(resort: SkiResort) -> tuple[dict, list[str]]:
        """The resort's data and the service of each request that failed for it."""
        before = len(traffic.failures)
        data = build_resort_forecast_data(resort)
        return data, traffic.failures[before:]

    built = []
    for i, resort in enumerate(resorts, 1):
        print(f"[{i}/{len(resorts)}] {resort.name}...")
        built.append(build(resort))

    again = [i for i, (_, failed) in enumerate(built) if failed]
    if again:
        # Give servers that asked to be left alone the time they asked for, then retry only the
        # resorts for which one of the servers that failed may be asked by now
        print(f"\n{len(again)} resorts had failed requests, trying them again...")
        traffic.wait_for_blocked()
        for i in again:
            if all(traffic.refusal(service) for service in built[i][1]):
                continue
            print(f"[again] {resorts[i].name}...")
            data, failed = build(resorts[i])
            if len(failed) < len(built[i][1]):
                built[i] = (data, failed)

    for resort, (_, failed) in zip(resorts, built):
        if failed:
            print(f"warning: {resort.name} is missing data ({', '.join(sorted(set(failed)))} failed)")
    return [data for data, _ in built]


def export_json(resorts: list[SkiResort], output_path: Path) -> None:
    """Export forecast data for all resorts to JSON file."""
    print(f"Exporting forecasts for {len(resorts)} resorts...")

    traffic = get_traffic()
    traffic.start_budget(EXPORT_BUDGET_S)
    try:
        resort_data = build_all_resorts(resorts)
    finally:
        traffic.end_budget()
        print(traffic.summary())

    output = {
        "generated_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "resorts": resort_data,
    }

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with open(output_path, "w") as f:
        json.dump(output, f, indent=2)

    print(f"\nExported to {output_path}")


def list_resorts(resorts: list[SkiResort]) -> None:
    """Display a list of available resorts."""
    print(f"\n{'Available Ski Resorts':^75}")
    print("=" * 75)
    print(f"{'Resort Name':<30} {'Country':>4} {'Region':>12} {'Lifts':>6} {'Pass':>8}")
    print("-" * 75)

    # Sort by country, then by region, then by name
    sorted_resorts = sorted(resorts, key=lambda r: (r.country, r.region, r.name))

    for resort in sorted_resorts:
        pass_str = resort.pass_type if resort.pass_type else "-"
        lift_count = getattr(resort, 'lift_count', 0)
        region = resort.region[:12] if len(resort.region) > 12 else resort.region
        print(f"{resort.name:<30} {resort.country:>4} {region:>12} {lift_count:>6} {pass_str:>8}")

    print("-" * 75)
    print(f"Total: {len(resorts)} resorts")
    print()


def main() -> None:
    """Main entry point for the CLI."""
    # Resort names contain non-ASCII characters; avoid crashing on legacy Windows codepages
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")

    parser = argparse.ArgumentParser(
        description="Powder - Ski Resort Snowfall Forecast Tracker",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  powder                        Show forecast for all resorts
  powder --resort "Chamonix"    Show forecast for Chamonix
  powder --country FR           Show forecasts for French resorts
  powder --country US --state CO Show forecasts for Colorado resorts
  powder --pass EPIC            Show forecasts for EPIC pass resorts
  powder --list                 List all available resorts
  powder --list --country JP    List Japanese resorts only
  powder --export-overlays      Build GFS weather overlay frames for the web UI
        """,
    )
    parser.add_argument(
        "--resort", "-r",
        type=str,
        help="Filter by resort name (partial match, case-insensitive)",
    )
    parser.add_argument(
        "--country", "-c",
        type=str,
        help="Filter by country code (e.g., US, FR, JP, CH)",
    )
    parser.add_argument(
        "--state", "-s",
        type=str,
        help="Filter by state/region (e.g., UT, CO, Savoie, Hokkaido)",
    )
    parser.add_argument(
        "--pass", "-p",
        dest="pass_type",
        type=str,
        choices=["EPIC", "IKON", "epic", "ikon"],
        help="Filter by pass type (EPIC or IKON)",
    )
    parser.add_argument(
        "--list", "-l",
        action="store_true",
        help="List available resorts without fetching forecasts",
    )
    parser.add_argument(
        "--no-cache",
        action="store_true",
        help="Bypass cache and fetch fresh data from APIs",
    )
    parser.add_argument(
        "--export-json",
        action="store_true",
        help="Export forecast data to JSON for web UI",
    )
    parser.add_argument(
        "--export-overlays",
        action="store_true",
        help="Export hourly GFS temperature/snow overlay frames for the web UI",
    )

    args = parser.parse_args()

    # Configure caching based on --no-cache flag
    if args.no_cache:
        set_cache_enabled(False)

    # Weather overlays are global grids, independent of the resort list and filters
    if args.export_overlays:
        from .overlays import main_export

        main_export(Path(__file__).parent / "web" / "data" / "overlays")
        if not args.export_json:
            return

    # Load resorts from config
    try:
        resorts = load_resorts()
    except FileNotFoundError:
        print("Error: Resort configuration file not found.", file=sys.stderr)
        sys.exit(1)
    except Exception as e:
        print(f"Error loading resort configuration: {e}", file=sys.stderr)
        sys.exit(1)

    # Apply filters
    filtered_resorts = filter_resorts(
        resorts,
        name_filter=args.resort,
        country_filter=args.country,
        state_filter=args.state,
        pass_filter=args.pass_type,
    )

    if not filtered_resorts:
        print("No resorts match the specified filters.")
        sys.exit(0)

    # List mode - just show resorts without fetching forecasts
    if args.list:
        list_resorts(filtered_resorts)
        return

    # Export JSON mode - generate data for web UI
    if args.export_json:
        output_path = Path(__file__).parent / "web" / "data" / "forecasts.json"
        export_json(filtered_resorts, output_path)
        return

    # Fetch and display forecasts for each resort
    for resort in filtered_resorts:
        display_forecasts(resort)


if __name__ == "__main__":
    main()
