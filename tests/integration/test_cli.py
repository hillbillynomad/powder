"""Integration tests for the CLI module."""

import json
from dataclasses import replace

import pytest
import responses
from freezegun import freeze_time
from io import StringIO
from pathlib import Path
from unittest.mock import patch, MagicMock

from powder.cache import get_traffic
from powder.cli import (
    build_all_resorts,
    fetch_all_forecasts,
    display_forecasts,
    build_resort_forecast_data,
    export_json,
    list_resorts,
    main,
)
from powder.resorts import SkiResort


# Sample API response for mocking
SAMPLE_FORECAST_RESPONSE = {
    "daily": {
        "time": ["2024-01-15", "2024-01-16", "2024-01-17"],
        "snowfall_sum": [5.0, 0.0, 2.5],
    }
}

NWS_GRID_RESPONSE = {
    "properties": {
        "gridId": "SLC",
        "gridX": 97,
        "gridY": 175,
    }
}

NWS_FORECAST_RESPONSE = {
    "properties": {
        "snowfallAmount": {
            "values": [
                {"validTime": "2024-01-15T06:00:00+00:00/PT6H", "value": 10.0},
            ]
        }
    }
}


def mock_all_api_endpoints():
    """Add mock responses for all API endpoints."""
    # Open-Meteo forecast (includes past_days for historical data)
    responses.add(
        responses.GET,
        "https://api.open-meteo.com/v1/forecast",
        json=SAMPLE_FORECAST_RESPONSE,
        status=200,
    )
    # ECMWF
    responses.add(
        responses.GET,
        "https://api.open-meteo.com/v1/ecmwf",
        json=SAMPLE_FORECAST_RESPONSE,
        status=200,
    )
    # NWS grid point
    responses.add_callback(
        responses.GET,
        "https://api.weather.gov/points/40.6514,-111.508",
        callback=lambda req: (200, {}, json.dumps(NWS_GRID_RESPONSE)),
    )
    # NWS forecast
    responses.add(
        responses.GET,
        "https://api.weather.gov/gridpoints/SLC/97,175",
        json=NWS_FORECAST_RESPONSE,
        status=200,
    )
    # ICON
    responses.add(
        responses.GET,
        "https://api.open-meteo.com/v1/dwd-icon",
        json=SAMPLE_FORECAST_RESPONSE,
        status=200,
    )
    # JMA
    responses.add(
        responses.GET,
        "https://api.open-meteo.com/v1/jma",
        json=SAMPLE_FORECAST_RESPONSE,
        status=200,
    )
    # BOM
    responses.add(
        responses.GET,
        "https://api.open-meteo.com/v1/bom",
        json=SAMPLE_FORECAST_RESPONSE,
        status=200,
    )


@pytest.mark.integration
@pytest.mark.cli
class TestFetchAllForecasts:
    """Tests for fetch_all_forecasts function."""

    @responses.activate
    def test_fetches_global_providers_for_us_resort(self, sample_resort):
        """Test that US resorts use global + NWS providers."""
        mock_all_api_endpoints()

        forecasts = fetch_all_forecasts(sample_resort)

        assert len(forecasts) > 0
        # Should have called Open-Meteo, ECMWF, and NWS

    @responses.activate
    def test_fetches_icon_for_european_resort(self, european_resort):
        """Test that European resorts use ICON provider."""
        mock_all_api_endpoints()

        forecasts = fetch_all_forecasts(european_resort)

        assert len(forecasts) > 0
        # Verify ICON endpoint was called
        icon_calls = [c for c in responses.calls if "dwd-icon" in c.request.url]
        assert len(icon_calls) >= 1

    @responses.activate
    def test_fetches_jma_for_japanese_resort(self, japanese_resort):
        """Test that Japanese resorts use JMA provider."""
        mock_all_api_endpoints()

        forecasts = fetch_all_forecasts(japanese_resort)

        assert len(forecasts) > 0
        # Verify JMA endpoint was called
        jma_calls = [c for c in responses.calls if "/jma" in c.request.url]
        assert len(jma_calls) >= 1

    @responses.activate
    def test_fetches_bom_for_australian_resort(self, australian_resort):
        """Test that Australian resorts use BOM provider."""
        mock_all_api_endpoints()

        forecasts = fetch_all_forecasts(australian_resort)

        assert len(forecasts) > 0
        # Verify BOM endpoint was called
        bom_calls = [c for c in responses.calls if "/bom" in c.request.url]
        assert len(bom_calls) >= 1


@pytest.mark.integration
@pytest.mark.cli
class TestDisplayForecasts:
    """Tests for display_forecasts function."""

    @responses.activate
    def test_displays_forecast_output(self, sample_resort, capsys):
        """Test that display_forecasts prints formatted output."""
        mock_all_api_endpoints()

        display_forecasts(sample_resort)

        captured = capsys.readouterr()
        assert sample_resort.name in captured.out
        assert "Snowfall Forecast" in captured.out
        assert "Total" in captured.out

    @responses.activate
    def test_handles_no_forecast_data(self, sample_resort, capsys):
        """Test handling when no forecast data available."""
        # Return empty responses
        responses.add(
            responses.GET,
            "https://api.open-meteo.com/v1/forecast",
            json={"daily": {"time": [], "snowfall_sum": []}},
            status=200,
        )
        responses.add(
            responses.GET,
            "https://api.open-meteo.com/v1/ecmwf",
            json={"daily": {"time": [], "snowfall_sum": []}},
            status=200,
        )
        # NWS endpoints
        responses.add_callback(
            responses.GET,
            "https://api.weather.gov/points/40.6514,-111.508",
            callback=lambda req: (200, {}, json.dumps(NWS_GRID_RESPONSE)),
        )
        responses.add(
            responses.GET,
            "https://api.weather.gov/gridpoints/SLC/97,175",
            json={"properties": {"snowfallAmount": {"values": []}}},
            status=200,
        )

        display_forecasts(sample_resort)

        captured = capsys.readouterr()
        assert "No forecast data available" in captured.out


@pytest.mark.integration
@pytest.mark.cli
class TestBuildResortForecastData:
    """Tests for build_resort_forecast_data function."""

    @responses.activate
    def test_builds_complete_forecast_data(self, sample_resort):
        """Test that complete forecast data structure is built."""
        mock_all_api_endpoints()

        data = build_resort_forecast_data(sample_resort)

        assert data["name"] == sample_resort.name
        assert data["country"] == sample_resort.country
        assert data["region"] == sample_resort.region
        assert data["latitude"] == sample_resort.latitude
        assert data["longitude"] == sample_resort.longitude
        assert "total_snowfall_inches" in data
        assert "daily_forecasts" in data
        assert "historical_snowfall" in data
        assert "total_historical_inches" in data

    @responses.activate
    def test_includes_elevation_data(self, sample_resort):
        """Test that elevation data is included."""
        mock_all_api_endpoints()

        data = build_resort_forecast_data(sample_resort)

        assert data["elevation_base_ft"] == sample_resort.elevation_base_ft
        assert data["elevation_peak_ft"] == sample_resort.elevation_peak_ft
        assert data["vertical_drop_ft"] == sample_resort.vertical_drop_ft

    @responses.activate
    def test_omits_webcams_when_resort_has_none(self, sample_resort):
        mock_all_api_endpoints()

        data = build_resort_forecast_data(sample_resort)

        assert "webcams" not in data

    @responses.activate
    def test_includes_webcams(self, sample_resort):
        mock_all_api_endpoints()
        northstar = replace(sample_resort, name="Northstar")

        data = build_resort_forecast_data(northstar)

        assert data["webcams"] == [{
            "label": "Mountain cams",
            "url": "https://www.northstarcalifornia.com/the-mountain/mountain-conditions/mountain-cams.aspx",
        }]


@pytest.mark.integration
@pytest.mark.cli
class TestExportConditions:
    """Each day carries mid-mountain conditions and a snow-quality rating."""

    @responses.activate
    @freeze_time("2024-01-16")
    def test_conditions_on_forecast_and_historical_days(self, sample_resort):
        mock_all_api_endpoints()
        responses.replace(
            responses.GET,
            "https://api.open-meteo.com/v1/forecast",
            json={
                **SAMPLE_FORECAST_RESPONSE,
                "elevation": 2400.0,
                "hourly": {
                    "time": ["2024-01-15T06:00", "2024-01-16T06:00", "2024-01-17T06:00"],
                    "temperature_2m": [-14.0, -4.0, 3.0],
                    "freezing_level_height": [900.0, 1500.0, 4500.0],
                    "snowfall": [5.0, 0.0, 2.5],
                    "rain": [0.0, 0.0, 6.0],
                    "wind_gusts_10m": [20.0, 30.0, 40.0],
                },
            },
            status=200,
        )

        data = build_resort_forecast_data(sample_resort)

        hist = data["historical_snowfall"][0]
        assert hist["date"] == "2024-01-15"
        assert hist["conditions"]["quality"] == "champagne"
        assert hist["conditions"]["snow_line_ft"] is not None
        days = {d["date"]: d for d in data["daily_forecasts"]}
        assert days["2024-01-16"]["conditions"]["quality"] is None  # nothing fell
        assert days["2024-01-17"]["conditions"]["quality"] == "rain"  # freezing level above the peak
        assert "sources" in days["2024-01-17"]  # existing keys unchanged

    @responses.activate
    def test_days_without_hourly_data_have_no_conditions(self, sample_resort):
        mock_all_api_endpoints()
        data = build_resort_forecast_data(sample_resort)
        assert all("conditions" not in d for d in data["daily_forecasts"] + data["historical_snowfall"])


@pytest.mark.integration
@pytest.mark.cli
class TestExportJson:
    """Tests for export_json function."""

    @responses.activate
    def test_creates_json_file(self, sample_resort, tmp_path):
        """Test that JSON file is created."""
        mock_all_api_endpoints()
        output_path = tmp_path / "forecasts.json"

        export_json([sample_resort], output_path)

        assert output_path.exists()
        with open(output_path) as f:
            data = json.load(f)
        assert "generated_at" in data
        assert "resorts" in data
        assert len(data["resorts"]) == 1

    @responses.activate
    def test_exports_multiple_resorts(self, sample_resorts, tmp_path):
        """Test exporting multiple resorts."""
        mock_all_api_endpoints()
        output_path = tmp_path / "forecasts.json"

        export_json(sample_resorts[:2], output_path)

        with open(output_path) as f:
            data = json.load(f)
        assert len(data["resorts"]) == 2

    @responses.activate
    def test_asks_for_gfs_once(self, european_resort, tmp_path):
        """Snowfall and conditions share one request, with the HTTP cache off (as deployed)."""
        mock_all_api_endpoints()
        export_json([european_resort], tmp_path / "forecasts.json")
        gfs = [c for c in responses.calls if "models=gfs_global" in c.request.url]
        assert len(gfs) == 1


@pytest.mark.integration
@pytest.mark.cli
class TestExportRetries:
    """Resorts a request failed for are tried again at the end of the export."""

    @staticmethod
    def outcomes(monkeypatch, script):
        """Build resorts from a script of (data, failed requests) per name, in call order."""
        calls = []

        def build(resort):
            data, failed = script[resort.name].pop(0)
            calls.append(resort.name)
            get_traffic().failures.extend(["x/"] * failed)
            return {"name": resort.name, "data": data}

        monkeypatch.setattr("powder.cli.build_resort_forecast_data", build)
        return calls

    @pytest.fixture
    def three(self, sample_resort):
        return [replace(sample_resort, name=n) for n in "ABC"]

    def test_only_failed_resorts_are_tried_again(self, three, monkeypatch, capsys):
        calls = self.outcomes(monkeypatch, {
            "A": [("part", 2), ("full", 0)], "B": [("full", 0)], "C": [("full", 0)]})
        built = build_all_resorts(three)
        assert calls == ["A", "B", "C", "A"]
        assert [(b["name"], b["data"]) for b in built] == [("A", "full"), ("B", "full"), ("C", "full")]
        assert "warning" not in capsys.readouterr().out

    def test_second_try_is_kept_only_if_better(self, three, monkeypatch, capsys):
        self.outcomes(monkeypatch, {
            "A": [("first", 1), ("second", 3)], "B": [("first", 3), ("second", 1)], "C": [("full", 0)]})
        built = build_all_resorts(three)
        assert [b["data"] for b in built] == ["first", "second", "full"]
        out = capsys.readouterr().out
        assert "warning: A is missing data (x/ failed)" in out
        assert "warning: B is missing data (x/ failed)" in out

    def test_not_tried_again_while_the_server_may_not_be_asked(self, three, monkeypatch, capsys):
        """A used-up daily quota: asking the healthy servers again would fix nothing."""
        calls = self.outcomes(monkeypatch, {n: [("part", 1)] for n in "ABC"})
        get_traffic().start_budget(1800)
        get_traffic().rest("x/", 9180)
        build_all_resorts(three)
        assert calls == ["A", "B", "C"]
        assert "warning: C is missing data" in capsys.readouterr().out

    def test_no_second_pass_when_nothing_failed(self, three, monkeypatch, capsys):
        calls = self.outcomes(monkeypatch, {n: [("full", 0)] for n in "ABC"})
        build_all_resorts(three)
        assert calls == ["A", "B", "C"]
        assert "again" not in capsys.readouterr().out

    def test_budget_ends_with_the_export(self, three, monkeypatch, tmp_path):
        seen = []

        def build(resort):
            seen.append(get_traffic().deadline)
            return {"name": resort.name}

        monkeypatch.setattr("powder.cli.build_resort_forecast_data", build)
        export_json(three, tmp_path / "forecasts.json")
        assert all(d is not None for d in seen)
        assert get_traffic().deadline is None


@pytest.mark.integration
@pytest.mark.cli
class TestListResorts:
    """Tests for list_resorts function."""

    def test_displays_resort_list(self, sample_resorts, capsys):
        """Test that resort list is displayed."""
        list_resorts(sample_resorts)

        captured = capsys.readouterr()
        assert "Available Ski Resorts" in captured.out
        for resort in sample_resorts:
            assert resort.name in captured.out
        assert f"Total: {len(sample_resorts)} resorts" in captured.out

    def test_displays_pass_type(self, sample_resorts, capsys):
        """Test that pass type is shown."""
        list_resorts(sample_resorts)

        captured = capsys.readouterr()
        assert "EPIC" in captured.out
        assert "IKON" in captured.out


@pytest.mark.integration
@pytest.mark.cli
class TestMain:
    """Tests for main CLI entry point."""

    @responses.activate
    def test_list_command(self, capsys):
        """Test --list command."""
        with patch("sys.argv", ["powder", "--list", "--country", "US"]):
            main()

        captured = capsys.readouterr()
        assert "Available Ski Resorts" in captured.out

    @responses.activate
    def test_no_cache_flag(self):
        """Test --no-cache flag disables caching."""
        mock_all_api_endpoints()
        with patch("sys.argv", ["powder", "--list"]):
            with patch("powder.cli.set_cache_enabled") as mock_set_cache:
                main()
                # set_cache_enabled should not be called when --no-cache is not used

        # Now test with --no-cache
        with patch("sys.argv", ["powder", "--list", "--no-cache"]):
            with patch("powder.cli.set_cache_enabled") as mock_set_cache:
                main()
                mock_set_cache.assert_called_once_with(False)

    def test_filter_by_country(self, capsys):
        """Test --country filter."""
        with patch("sys.argv", ["powder", "--list", "--country", "JP"]):
            main()

        captured = capsys.readouterr()
        # Should only show Japanese resorts
        assert "JP" in captured.out

    def test_filter_no_matches(self, capsys):
        """Test filter with no matches."""
        with patch("sys.argv", ["powder", "--list", "--country", "XX"]):
            with pytest.raises(SystemExit) as exc_info:
                main()
            assert exc_info.value.code == 0

    @responses.activate
    def test_export_json_command(self, tmp_path):
        """Test --export-json command."""
        mock_all_api_endpoints()
        output_path = tmp_path / "test_forecasts.json"

        # Patch the output path
        with patch("sys.argv", ["powder", "--export-json", "--country", "JP"]):
            with patch("powder.cli.Path") as mock_path:
                mock_path.return_value.parent.mkdir = MagicMock()
                # This is complex - skip for now
                pass


@pytest.mark.cli
@pytest.mark.overlays
class TestExportOverlaysCommand:
    """--export-overlays builds weather frames without touching resort forecasts."""

    def test_exports_overlays_into_web_data(self):
        with patch("sys.argv", ["powder", "--export-overlays"]), \
                patch("powder.overlays.main_export") as export, \
                patch("powder.cli.export_json") as export_forecasts:
            main()
        output_dir = export.call_args.args[0]
        assert output_dir.parts[-3:] == ("web", "data", "overlays")
        export_forecasts.assert_not_called()

    def test_combines_with_export_json(self):
        with patch("sys.argv", ["powder", "--export-overlays", "--export-json", "--country", "JP"]), \
                patch("powder.overlays.main_export") as export, \
                patch("powder.cli.export_json") as export_forecasts:
            main()
        export.assert_called_once()
        export_forecasts.assert_called_once()
