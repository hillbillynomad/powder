"""Score the daily snow log: forecast vs resort-reported new snow, by lead time and storm temperature.

    poetry run python tools/calibrate/daily_score.py                      # tools/calibrate/.cache/snow-log
    git fetch origin snow-log && poetry run python tools/calibrate/daily_score.py --git origin/snow-log
    poetry run python tools/calibrate/daily_score.py DIR [--leads 1,2,3,5,7] [--align blend|prev|same]
        [--min 1.0] [--sources] [--as-posted]

A resort's report dated D gives the new snow of the 24 h up to that morning, taken as 6 am local,
so by default it is compared with 0.75 x the forecast for D-1 + 0.25 x the forecast for D
(`--align prev` / `same` use one day). Lead N means the forecast was issued N to N+1 days before
that 6 am, from each log line's `issued` time: lead 1 was made in the day before the 24 h began,
never during it, and a run that starts late or is skipped lands at the lead it really had. Both
days must be forecast days of that log (`forecast`, never `past`: an export made after midnight
UTC files the current North American day as history).

A report is the latest value any page showed for its date: the `recent` list carries a resort's
later corrections and the days no run caught. `--as-posted` uses only the 24 h value as first
posted. Only events where the report or the forecast reaches `--min` inches count (dry days would
make every error zero). The storm temperature is the snowfall-weighted `snow_temp_f` over the same
two days, from the latest log that has them (the model's analysis once they are past), falling
back to the middle of the day's temperature range: cold < 18 F, mid 18-27 F, warm > 27 F.
`--sources` repeats the table per model.
"""

import argparse
import bisect
import json
import statistics
import subprocess
import sys
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
LOG = HERE / ".cache" / "snow-log"
ALIGN = {"blend": (0.75, 0.25), "prev": (1.0, 0.0), "same": (0.0, 1.0)}
MEASURED_HOUR = 6  # local time a morning report is taken to be measured


def band_of(temp_f):
    if temp_f is None:
        return "unknown"
    if temp_f < 18:
        return "cold"
    return "mid" if temp_f <= 27 else "warm"


def read_logs(directory: Path | None = None, git_ref: str | None = None) -> list[dict]:
    """Every line of every <date>.jsonl, from a directory or a git ref (e.g. origin/snow-log)."""
    texts = []
    if git_ref:
        names = subprocess.run(["git", "ls-tree", "-r", "--name-only", git_ref], check=True,
                               capture_output=True, text=True).stdout.split()
        for name in sorted(n for n in names if n.endswith(".jsonl")):
            texts.append(subprocess.run(["git", "show", f"{git_ref}:{name}"], check=True,
                                        capture_output=True, text=True, encoding="utf-8").stdout)
    else:
        for p in sorted(set(directory.glob("*.jsonl")) | set(directory.glob("log/*.jsonl"))):
            texts.append(p.read_text(encoding="utf-8"))
    return [json.loads(line) for text in texts for line in text.splitlines() if line.strip()]


def parse_time(stamp: str) -> datetime:
    t = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    return t if t.tzinfo else t.replace(tzinfo=UTC)


def report_time(report_date: str, tz_name: str | None) -> datetime:
    """When a report dated `report_date` is taken to be measured: 6 am resort time."""
    try:
        zone = ZoneInfo(tz_name or "UTC")
    except Exception:
        zone = UTC
    d = date.fromisoformat(report_date)
    return datetime(d.year, d.month, d.day, MEASURED_HOUR, tzinfo=zone)


class Logs:
    """One resort's log lines, oldest first: forecast-only days for scoring, all days for temperature."""

    def __init__(self):
        self.issued: list[datetime] = []
        self.forecast: list[dict] = []
        self.days: list[dict] = []
        self.tz = None

    def add(self, rec: dict):
        fc = {d["date"]: {**d, "snow": d["avg_in"]} for d in rec.get("forecast", [])}
        days = {d["date"]: {**d, "snow": d["snow_in"]} for d in rec.get("past", [])}
        days.update(fc)
        self.issued.append(parse_time(rec["issued"]))
        self.forecast.append(fc)
        self.days.append(days)
        self.tz = rec.get("timezone") or self.tz

    def at_lead(self, when: datetime, lead: int):
        """Forecast days of the latest log issued `lead` to `lead`+1 days before `when`, or None."""
        i = bisect.bisect_right(self.issued, when - timedelta(days=lead)) - 1
        if i >= 0 and self.issued[i] > when - timedelta(days=lead + 1):
            return self.forecast[i]
        return None

    def latest_days(self, until: datetime):
        """All days (past and forecast) of each log issued up to `until`, newest first."""
        for i in range(bisect.bisect_right(self.issued, until) - 1, -1, -1):
            yield self.days[i]


def index(lines: list[dict], as_posted: bool = False):
    """logs[resort] = Logs; reports[(resort, report date)] = inches."""
    logs, posted, latest = defaultdict(Logs), {}, {}
    for rec in sorted(lines, key=lambda r: parse_time(r["issued"])):
        name = rec["resort"]
        logs[name].add(rec)
        rep = rec.get("report") or {}
        day, recent = rep.get("report_date"), rep.get("recent") or {}
        if not day:
            continue
        for d, inches in recent.items():
            if inches is not None and d <= day:
                latest[(name, d)] = inches
        # Some pages leave last24 empty while the same report's day is in `recent`
        new = rep.get("new_24h_in")
        new = recent.get(day) if new is None else new
        if new is not None:
            posted.setdefault((name, day), new)
            latest[(name, day)] = new
    return logs, posted if as_posted else latest


def _shift(d: str, days: int) -> str:
    return (date.fromisoformat(d) + timedelta(days=days)).isoformat()


def window(days: dict, report_date: str, weights, key=None):
    """Forecast for the 24 h a report covers: weighted D-1 and D, or None if a needed day is missing."""
    total = 0.0
    for d, w in ((_shift(report_date, -1), weights[0]), (report_date, weights[1])):
        if w == 0:
            continue
        entry = days.get(d)
        value = None if entry is None else (entry["snow"] if key is None else entry.get("sources", {}).get(key))
        if value is None:
            return None
        total += w * value
    return total


def storm_temp(logs: Logs, report_date: str, weights):
    """Snowfall-weighted snow temperature over the report's two days, from the latest log that has them."""
    prev, cur = _shift(report_date, -1), report_date
    until = report_time(report_date, logs.tz) + timedelta(days=1)
    for days in logs.latest_days(until):
        parts = [(days[d], w) for d, w in ((prev, weights[0]), (cur, weights[1])) if w and d in days]
        if not parts:
            continue
        snowy = [(e["snow_temp_f"], w * max(e["snow"], 0.01)) for e, w in parts if e.get("snow_temp_f") is not None]
        if snowy:
            return sum(t * w for t, w in snowy) / sum(w for _, w in snowy)
        mids = [(sum(e["temp_f"]) / 2, w) for e, w in parts if None not in (e.get("temp_f") or [None])]
        if mids:
            return sum(t * w for t, w in mids) / sum(w for _, w in mids)
    return None


def pairs(logs: dict, reports: dict, leads, weights, min_in: float, key=None):
    """[(lead, band, forecast, reported)] for every report with a forecast issued `lead` days before it."""
    out = []
    for (resort, report_date), reported in reports.items():
        resort_logs = logs.get(resort)
        if resort_logs is None:
            continue
        when = report_time(report_date, resort_logs.tz)
        band = None
        for lead in leads:
            days = resort_logs.at_lead(when, lead)
            fc = None if days is None else window(days, report_date, weights, key)
            if fc is None or max(fc, reported) < min_in:
                continue
            if band is None:
                band = band_of(storm_temp(resort_logs, report_date, weights))
            out.append((lead, band, fc, reported))
    return out


def stats(rows):
    err = [f - r for _, _, f, r in rows]
    obs = sum(r for *_, r in rows)
    return {
        "n": len(rows),
        "mae": statistics.median(abs(e) for e in err),
        "bias": statistics.median(err),
        "mean": statistics.fmean(err),
        "ratio": sum(f for _, _, f, _ in rows) / obs if obs else None,
    }


def table(rows, leads, title):
    print(f"\n{title}")
    print(f"  {'lead':>4} {'band':<8} {'n':>5} {'med |err|':>9} {'med bias':>9} {'mean bias':>9} {'fcst/rep':>8}")
    groups = defaultdict(list)
    for row in rows:
        groups[(row[0], "all")].append(row)
        groups[(row[0], row[1])].append(row)
    for lead in leads:
        for band in ("all", "cold", "mid", "warm", "unknown"):
            g = groups.get((lead, band))
            if not g:
                continue
            s = stats(g)
            ratio = f"{s['ratio']:8.2f}" if s["ratio"] is not None else f"{'-':>8}"
            print(f"  {lead:>4} {band:<8} {s['n']:>5} {s['mae']:8.1f}\" {s['bias']:+8.1f}\" {s['mean']:+8.1f}\" {ratio}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("dir", nargs="?", type=Path, default=LOG)
    ap.add_argument("--git", metavar="REF", help="read the logs from a git ref instead, e.g. origin/snow-log")
    ap.add_argument("--leads", default="1,2,3,5,7")
    ap.add_argument("--align", choices=ALIGN, default="blend")
    ap.add_argument("--min", type=float, default=1.0, help="inches the report or forecast must reach")
    ap.add_argument("--sources", action="store_true", help="also score each model on its own")
    ap.add_argument("--as-posted", action="store_true",
                    help="only each report's 24 h value as first posted (no later corrections or catch-up)")
    args = ap.parse_args(argv)

    leads = [int(x) for x in args.leads.split(",")]
    weights = ALIGN[args.align]
    lines = read_logs(None if args.git else args.dir, args.git)
    logs, reports = index(lines, args.as_posted)
    runs = sorted({rec["issued"][:16] for rec in lines})
    report_days = sorted({d for _, d in reports})

    def span(days):
        return f"{days[0]}..{days[-1]}" if days else "-"

    print(f"{len(lines)} log lines from {len(runs)} exports ({span(runs)} UTC); "
          f"{len(reports)} resort reports dated {span(report_days)}")
    print(f"Window: {weights[0]:.2f} x D-1 + {weights[1]:.2f} x D; lead N = issued N to N+1 days before the "
          f"report's {MEASURED_HOUR} am; events with report or forecast >= {args.min}\"; error = forecast - reported")

    rows = pairs(logs, reports, leads, weights, args.min)
    if not rows:
        print(f"\nNo report has a forecast {args.leads} days before it yet: the log needs more days.")
        return 0
    table(rows, leads, "Forecast average (avg_in)")
    if args.sources:
        names = sorted({k for resort_logs in logs.values() for days in resort_logs.forecast
                        for d in days.values() for k in d.get("sources", {})})
        for name in names:
            src = pairs(logs, reports, leads, weights, args.min, key=name)
            if src:
                table(src, leads, name)
    return 0


if __name__ == "__main__":
    sys.exit(main())
