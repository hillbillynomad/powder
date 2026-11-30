"""The saved terrain heights cover every US resort, so the export never looks them up."""

import pytest

from powder.providers import nws
from powder.resorts import load_resorts

US = [r for r in load_resorts() if r.country == "US" and nws.needs_lookup(r)]


@pytest.mark.unit
@pytest.mark.providers
class TestSavedElevations:
    def test_saved_for_the_current_search_grid(self):
        assert nws.saved_elevations(), "run scripts/fetch_nws_elevations.py --all"

    @pytest.mark.parametrize("resort", US, ids=lambda r: r.name)
    def test_every_us_resort_is_saved(self, resort):
        saved = nws.saved_elevations().get(nws.elevation_key(resort.latitude, resort.longitude))
        assert saved is not None, "new or moved resort: run scripts/fetch_nws_elevations.py"
        assert len(saved) == len(nws.candidate_points(resort.latitude, resort.longitude))
        assert all(-100 <= e <= 4500 for e in saved)

    @pytest.mark.parametrize("resort", US[:3], ids=lambda r: r.name)
    def test_query_point_asks_nobody(self, resort, monkeypatch):
        def fail(*args, **kwargs):
            raise AssertionError("looked up live")

        monkeypatch.setattr(nws, "fetch_elevations", fail)
        point = nws.NWSProvider().query_point(resort)
        assert point in [p[:2] for p in nws.candidate_points(resort.latitude, resort.longitude)]

    def test_other_grid_is_not_used(self, tmp_path, monkeypatch):
        path = tmp_path / "e.json"
        path.write_text('{"grid": {"radii_m": [1], "bearings": 8}, "elevations_m": {"1,2": [3]}}')
        monkeypatch.setattr(nws, "ELEVATIONS_FILE", path)
        nws.saved_elevations.cache_clear()
        try:
            assert nws.saved_elevations() == {}
        finally:
            nws.saved_elevations.cache_clear()
