"""Daily snow log (tools/calibrate/daily_log.py) and its scorer (daily_score.py), offline."""

import json
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
import responses

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools" / "calibrate"))
import daily_log  # noqa: E402
import daily_score  # noqa: E402

PAYLOAD = "\n".join([
    '24:{"title":"Alta Ski Area","snow":"$27","updatedAt":"2026-11-22T14:39:14+00:00","status":"$2a",'
    '"recent":"$3d","recentStartingReportedDate":"2026-11-22T00:00:00+00:00"}',
    '27:{"base":null,"middle":111.76,"summit":null,"last24":2.54,"last48":15.24,"last72":38.1}',
    '2a:{"openFlag":2,"openingDate":"2026-11-25"}',
    '3d:["$3e","$3f"]',
    '3e:{"date":"2026-11-21","snow":12.7}',
    '3f:{"date":"2026-11-22","snow":2.54}',
    "",
])


def skireport_html(payload: str = PAYLOAD) -> str:
    """A page shaped like OnTheSnow's: the data split across Next.js flight chunks."""
    half = len(payload) // 2
    chunks = [payload[:half], payload[half:]]
    scripts = "".join(f"<script>self.__next_f.push([1,{json.dumps(c)}])</script>" for c in chunks)
    return f"<html><body><script>self.__next_f.push([0])</script>{scripts}</body></html>"


def export(generated_at: str, resorts: list[dict]) -> dict:
    return {"generated_at": generated_at, "resorts": resorts}


def resort(name="Alta", tz="America/Denver", first="2026-11-23", days=3, past=("2026-11-21", "2026-11-22")):
    cond = {"temp_min_f": 10, "temp_max_f": 20, "snow_temp_f": 15, "freezing_level_ft": [4000, 6000]}
    start = date.fromisoformat(first)
    return {
        "name": name, "country": "US", "region": "UT", "timezone": tz,
        "daily_forecasts": [{"date": (start + timedelta(days=i)).isoformat(), "avg_inches": 1.0 + i,
                             "sources": {"ECMWF": 1.0 + i, "GEM": 2.0}, "conditions": cond}
                            for i in range(days)],
        "historical_snowfall": [{"date": d, "snowfall_inches": 0.5, "conditions": cond} for d in past],
    }


@pytest.mark.unit
class TestParseReport:
    def test_reads_snow_in_inches(self):
        rep = daily_log.parse_report(skireport_html())
        assert rep["report_date"] == "2026-11-22"
        assert rep["updated_at"] == "2026-11-22T14:39:14+00:00"
        assert rep["new_24h_in"] == 1.0
        assert rep["new_48h_in"] == 6.0
        assert rep["new_72h_in"] == 15.0
        assert rep["depth_mid_in"] == 44.0
        assert rep["open_flag"] == 2
        assert rep["recent"] == {"2026-11-21": 5.0, "2026-11-22": 1.0}

    def test_missing_report_raises(self):
        with pytest.raises(ValueError):
            daily_log.parse_report(skireport_html('1:{"title":"no report here"}\n'))


@pytest.mark.unit
class TestResortRecord:
    def test_leads_from_resort_local_date(self):
        # 04:00 UTC on the 23rd is still the 22nd in Utah
        issued = datetime(2026, 11, 23, 4, tzinfo=UTC)
        rec = daily_log.resort_record(resort(), issued)
        assert rec["today"] == "2026-11-22"
        assert [d["lead"] for d in rec["forecast"]] == [1, 2, 3]
        assert [d["lead"] for d in rec["past"]] == [-1, 0]
        day = rec["forecast"][0]
        assert day["avg_in"] == 1.0 and day["sources"] == {"ECMWF": 1.0, "GEM": 2.0}
        assert day["snow_temp_f"] == 15 and day["freezing_level_ft"] == [4000, 6000]
        assert day["temp_f"] == [10, 20]

    def test_keeps_last_three_past_days(self):
        past = tuple(f"2026-11-{d}" for d in range(10, 23))
        rec = daily_log.resort_record(resort(past=past), datetime(2026, 11, 23, 18, tzinfo=UTC))
        assert [d["date"] for d in rec["past"]] == ["2026-11-20", "2026-11-21", "2026-11-22"]


@pytest.mark.unit
class TestLoggerMain:
    @responses.activate
    def test_writes_day_file_with_reports(self, tmp_path, monkeypatch):
        monkeypatch.setattr(daily_log, "SLUGS", {"Alta": "utah/alta-ski-area", "Nowhere": "x/nowhere"})
        monkeypatch.setattr(daily_log.time, "sleep", lambda s: None)
        responses.get(f"{daily_log.SITE}/robots.txt", body="User-agent: *\nAllow: /\n")
        responses.get(f"{daily_log.SITE}/utah/alta-ski-area/skireport", body=skireport_html())
        now = datetime.now(UTC)
        src = tmp_path / "forecasts.json"
        src.write_text(json.dumps(export(now.isoformat().replace("+00:00", "Z"),
                                         [resort(first=now.date().isoformat()), resort("Elsewhere")])))
        out = tmp_path / "log"

        assert daily_log.main(["--forecasts", str(src), "--out", str(out)]) == 0
        lines = [json.loads(x) for x in (out / f"{daily_log.file_day(now)}.jsonl").read_text().splitlines()]
        assert [x["resort"] for x in lines] == ["Alta", "Elsewhere"]
        assert lines[0]["report"]["new_24h_in"] == 1.0
        assert lines[0]["report"]["slug"] == "utah/alta-ski-area"
        assert "report" not in lines[1]

    @responses.activate
    def test_scrape_failure_still_records_error(self, monkeypatch):
        monkeypatch.setattr(daily_log.time, "sleep", lambda s: None)
        responses.get(f"{daily_log.SITE}/robots.txt", body="User-agent: *\nAllow: /\n")
        responses.get(f"{daily_log.SITE}/a/b/skireport", body="<html>maintenance</html>")
        responses.get(f"{daily_log.SITE}/c/d/skireport", status=404)
        out = daily_log.scrape_reports({"A": "a/b", "C": "c/d"}, delay=0)
        assert "no snow report" in out["A"]["error"]
        assert "404" in out["C"]["error"]

    @responses.activate
    def test_unreadable_robots_means_no_scraping(self, monkeypatch):
        monkeypatch.setattr(daily_log.time, "sleep", lambda s: None)
        responses.get(f"{daily_log.SITE}/robots.txt", status=503)
        out = daily_log.scrape_reports({"A": "a/b"}, delay=0)
        assert out["A"]["error"].startswith("robots.txt unreadable")
        assert all("robots.txt" in c.request.url for c in responses.calls)

    @responses.activate
    def test_respects_robots(self, monkeypatch):
        responses.get(f"{daily_log.SITE}/robots.txt", body="User-agent: *\nDisallow: /\n")
        out = daily_log.scrape_reports({"A": "a/b"}, delay=0)
        assert out["A"]["error"] == "disallowed by robots.txt"
        assert len(responses.calls) == 1

    def test_does_not_overwrite_or_log_stale(self, tmp_path):
        now = datetime.now(UTC)
        src = tmp_path / "forecasts.json"
        src.write_text(json.dumps(export(now.isoformat(), [resort()])))
        day = tmp_path / f"{daily_log.file_day(now)}.jsonl"
        day.write_text("keep\n")
        assert daily_log.main(["--forecasts", str(src), "--out", str(tmp_path), "--no-reports"]) == 0
        assert day.read_text() == "keep\n"

        old = (now - timedelta(days=3)).isoformat()
        src.write_text(json.dumps(export(old, [resort()])))
        assert daily_log.main(["--forecasts", str(src), "--out", str(tmp_path), "--no-reports"]) == 1

    def test_names_by_mountain_date_and_renames_utc_names(self, tmp_path):
        def write(name, issued):
            (tmp_path / name).write_text(json.dumps({"resort": "Alta", "issued": issued}) + "\n")

        write("2026-11-25.jsonl", "2026-11-25T01:35:00Z")  # 6:35 pm on the 24th in Denver
        write("2026-11-26.jsonl", "2026-11-26T01:10:00Z")
        write("2026-11-29.jsonl", "2026-11-29T23:21:00Z")  # 4:21 pm on the 29th: already right
        src = tmp_path / "forecasts.json"
        src.write_text(json.dumps(export("2026-12-01T15:00:00Z", [resort()])))
        assert daily_log.main(["--forecasts", str(src), "--out", str(tmp_path), "--no-reports", "--force"]) == 0
        assert sorted(p.name for p in tmp_path.glob("*.jsonl")) == [
            "2026-11-24.jsonl", "2026-11-25.jsonl", "2026-11-29.jsonl", "2026-12-01.jsonl"]
        assert "2026-11-25T01:35" in (tmp_path / "2026-11-24.jsonl").read_text()

    def test_warns_when_the_current_day_went_into_history(self, tmp_path, capsys):
        # 6:35 pm on the 24th in Utah, but already the 25th in UTC: the export starts at the 25th
        src = tmp_path / "forecasts.json"
        src.write_text(json.dumps(export("2026-11-25T01:35:00Z", [resort(first="2026-11-25")])))
        assert daily_log.main(["--forecasts", str(src), "--out", str(tmp_path), "--no-reports", "--force"]) == 0
        assert "1 resorts have no forecast for their current day" in capsys.readouterr().out


MORNING = "T12:00:00Z"  # 5 am in Utah, an hour before that day's report


def log_line(issued: str, forecast: dict, report=None, past=None, temp=15):
    """A Utah log line issued at `issued` (UTC) with {date: inches} forecast and past days."""
    cond = {"snow_temp_f": temp, "freezing_level_ft": [0, 0], "temp_f": [temp - 5, temp + 5]}
    line = {
        "resort": "Alta", "timezone": "America/Denver", "issued": issued,
        "forecast": [{"date": d, "avg_in": v, "sources": {"ECMWF": v * 2}, **cond} for d, v in forecast.items()],
        "past": [{"date": d, "snow_in": v, **cond} for d, v in (past or {}).items()],
    }
    if report:
        line["report"] = report
    return line


BLEND = daily_score.ALIGN["blend"]
REPORT_22 = {"report_date": "2026-11-22", "new_24h_in": 10.0}


@pytest.mark.unit
class TestScore:
    def test_lead_from_issue_time(self):
        lines = [
            log_line("2026-11-20" + MORNING, {"2026-11-20": 0, "2026-11-21": 8, "2026-11-22": 4}),
            log_line("2026-11-21" + MORNING, {"2026-11-21": 6, "2026-11-22": 2}),
            log_line("2026-11-22" + MORNING, {"2026-11-22": 0}, report=REPORT_22, past={"2026-11-21": 7}),
        ]
        logs, reports = daily_score.index(lines)
        assert reports == {("Alta", "2026-11-22"): 10.0}
        # Report at 6 am on the 22nd: issued 25 h before -> lead 1 (0.75 x 6 + 0.25 x 2), 49 h -> lead 2
        # (0.75 x 8 + 0.25 x 4). The log issued 1 h before has the 21st only as past: no lead 0.
        rows = daily_score.pairs(logs, reports, [0, 1, 2, 3], BLEND, 1.0)
        assert sorted(rows) == [(1, "cold", 5.0, 10.0), (2, "cold", 7.0, 10.0)]
        prev = daily_score.pairs(logs, reports, [1], daily_score.ALIGN["prev"], 1.0)
        assert prev == [(1, "cold", 6.0, 10.0)]
        src = daily_score.pairs(logs, reports, [1], BLEND, 1.0, key="ECMWF")
        assert src == [(1, "cold", 10.0, 10.0)]

    def test_late_export_counts_at_its_true_lead(self):
        # 6:35 pm on the 20th in Utah, after midnight UTC: the export filed the 20th as past
        late = log_line("2026-11-21T01:35:00Z", {"2026-11-21": 6, "2026-11-22": 2}, past={"2026-11-20": 9})
        rep = log_line("2026-11-22" + MORNING, {}, report={"report_date": "2026-11-22", "new_24h_in": 10.0,
                                                          "recent": {"2026-11-21": 4.0, "2026-11-22": 10.0}})
        logs, reports = daily_score.index([late, rep])
        # The 21st's report (11 h after the export) would need the 20th as a forecast: never from `past`
        assert daily_score.pairs(logs, reports, [0, 1, 2], BLEND, 1.0) == [(1, "cold", 5.0, 10.0)]

    def test_latest_log_in_the_lead_window(self):
        lines = [
            log_line("2026-11-20T14:00:00Z", {"2026-11-21": 1, "2026-11-22": 1}),  # 47 h before
            log_line("2026-11-21" + MORNING, {"2026-11-21": 6, "2026-11-22": 2}),  # 25 h before
            log_line("2026-11-22" + MORNING, {}, report=REPORT_22),
        ]
        logs, reports = daily_score.index(lines)
        assert daily_score.pairs(logs, reports, [1, 2], BLEND, 1.0) == [(1, "cold", 5.0, 10.0)]

    def test_dry_days_drop_out(self):
        lines = [log_line("2026-11-21" + MORNING, {"2026-11-21": 0.2, "2026-11-22": 0}),
                 log_line("2026-11-22" + MORNING, {}, report={"report_date": "2026-11-22", "new_24h_in": 0.0})]
        logs, reports = daily_score.index(lines)
        assert daily_score.pairs(logs, reports, [1], BLEND, 1.0) == []

    @pytest.mark.parametrize("temp,band", [(5, "cold"), (17.9, "cold"), (18, "mid"), (27, "mid"),
                                           (28, "warm"), (None, "unknown")])
    def test_bands(self, temp, band):
        assert daily_score.band_of(temp) == band

    def test_storm_temp_prefers_latest_log_and_weights_by_snow(self):
        logs, _ = daily_score.index([
            log_line("2026-11-20" + MORNING, {"2026-11-21": 5, "2026-11-22": 5}, temp=30),
            log_line("2026-11-22" + MORNING, {"2026-11-22": 1}, past={"2026-11-21": 9}, temp=10),
            log_line("2026-11-24" + MORNING, {}, past={"2026-11-21": 1, "2026-11-22": 1}, temp=50),  # too late
        ])
        assert daily_score.storm_temp(logs["Alta"], "2026-11-22", BLEND) == 10

    def test_reports_take_later_corrections_unless_as_posted(self):
        lines = [
            log_line("2026-11-23" + MORNING, {}, report={"report_date": "2026-11-23", "new_24h_in": 1.0,
                                                         "recent": {"2026-11-22": 0.4, "2026-11-23": 1.0}}),
            log_line("2026-11-22" + MORNING, {}, report={"report_date": "2026-11-22", "new_24h_in": 3.0,
                                                         "recent": {"2026-11-21": 1.0, "2026-11-22": 3.0}}),
        ]
        assert daily_score.index(lines)[1] == {("Alta", "2026-11-21"): 1.0, ("Alta", "2026-11-22"): 0.4,
                                               ("Alta", "2026-11-23"): 1.0}
        assert daily_score.index(lines, as_posted=True)[1] == {("Alta", "2026-11-22"): 3.0,
                                                               ("Alta", "2026-11-23"): 1.0}

    def test_empty_last24_falls_back_to_same_report_in_recent(self):
        lines = [log_line("2026-11-22" + MORNING, {},
                          report={"report_date": "2026-11-21", "new_24h_in": None,
                                  "recent": {"2026-11-20": 1.0, "2026-11-21": 8.0}})]
        assert daily_score.index(lines, as_posted=True)[1] == {("Alta", "2026-11-21"): 8.0}

    def test_main_runs_on_one_day(self, tmp_path, capsys):
        line = log_line("2026-11-22" + MORNING, {"2026-11-22": 3})
        (tmp_path / "2026-11-22.jsonl").write_text(json.dumps(line) + "\n")
        assert daily_score.main([str(tmp_path)]) == 0
        assert "needs more days" in capsys.readouterr().out

    def test_main_prints_tables(self, tmp_path, capsys):
        days = {
            "2026-11-21": log_line("2026-11-21" + MORNING, {"2026-11-21": 6, "2026-11-22": 2}),
            "2026-11-22": log_line("2026-11-22" + MORNING, {}, report=REPORT_22),
        }
        for d, line in days.items():
            (tmp_path / f"{d}.jsonl").write_text(json.dumps(line) + "\n")
        assert daily_score.main([str(tmp_path), "--sources"]) == 0
        out = capsys.readouterr().out
        assert "Forecast average" in out and "ECMWF" in out
        assert "-5.0\"" in out  # 5" forecast vs 10" reported
