"""How we wait for, retry and give up on the weather servers.

urllib3 sleeps for whatever a server's `Retry-After` header says, up to six hours and without a
word. Open-Meteo's per-minute quota asks for at most 60 s, but its hourly and daily quotas ask for
up to an hour / a day: one such answer in the middle of an export is a silent stall until the
deploy job is killed. So:

* every wait, retry and slow answer is printed with the server it was for;
* a request to wait longer than MAX_WAIT_S is refused: that request fails at once and the server
  is left alone until the time it gave;
* a server that fails BREAKER_FAILURES requests in a row is left alone for BREAKER_REST_S, so a
  dead one costs minutes, not two minutes for every resort;
* an export has a time budget (`start_budget`); past it, requests fail at once, so the export ends
  with a list of what is missing instead of being killed with nothing to show.

`failures` lists the service of every request that got no usable answer, which is how the export
knows which resorts to try again at the end (cli.build_all_resorts).

A "service" is a host and endpoint, `api.open-meteo.com/v1/dwd-icon` or `api.weather.gov/points`:
one can be down while the host's others answer, and it mustn't take them or the time budget along.
"""

import time
from collections import defaultdict
from dataclasses import dataclass
from urllib.parse import urlsplit

from requests.adapters import HTTPAdapter
from requests.exceptions import RetryError
from urllib3.exceptions import MaxRetryError, ResponseError
from urllib3.util.retry import Retry

MAX_WAIT_S = 120  # longest Retry-After we sit through (the per-minute quota asks for up to 60)
BREAKER_FAILURES = 3
BREAKER_REST_S = 300
SLOW_S = 5  # normal answers take 0.05 s
RETRY_MARGIN_S = 300  # budget that must be left after waiting for a server to be askable again


def service_of(host: str | None, path: str | None) -> str:
    segments = (path or "").split("?")[0].strip("/").split("/")
    return "/".join([host or "?", *segments[:2 if segments[0] == "v1" else 1]])


@dataclass
class ServiceStats:
    sent: int = 0
    failed: int = 0  # sent, no usable answer
    refused: int = 0  # not sent: service resting or budget used up
    answering_s: float = 0.0
    waiting_s: float = 0.0


class Traffic:
    """What has been asked of each service, and whether it may be asked again."""

    def __init__(self) -> None:
        self.deadline: float | None = None
        self.blocked: dict[str, float] = {}  # service -> time it may be asked again
        self.streak: dict[str, int] = defaultdict(int)  # failures in a row
        self.stats: dict[str, ServiceStats] = defaultdict(ServiceStats)
        self.failures: list[str] = []  # service of each request that failed or was refused

    def start_budget(self, seconds: float) -> None:
        self.deadline = time.monotonic() + seconds

    def end_budget(self) -> None:
        self.deadline = None

    def fits_budget(self, seconds: float) -> bool:
        return self.deadline is None or time.monotonic() + seconds < self.deadline

    def rest(self, service: str, seconds: float) -> None:
        self.blocked[service] = max(self.blocked.get(service, 0.0), time.monotonic() + seconds)

    def refusal(self, service: str) -> str | None:
        """Why the service may not be asked now, if so."""
        if not self.fits_budget(0):
            return f"{service} not asked: the export's time budget is used up"
        left = self.blocked.get(service, 0.0) - time.monotonic()
        return f"{service} not asked: leaving it alone for another {left:.0f} s" if left > 0 else None

    def succeeded(self, service: str) -> None:
        self.streak[service] = 0

    def record_failure(self, service: str) -> None:
        self.stats[service].failed += 1
        self.failures.append(service)
        self.streak[service] += 1
        if self.streak[service] >= BREAKER_FAILURES:
            print(f"[traffic] {service}: {self.streak[service]} requests failed in a row, "
                  f"leaving it alone for {BREAKER_REST_S} s")
            self.streak[service] = 0
            self.rest(service, BREAKER_REST_S)

    def wait_for_blocked(self) -> None:
        """Sleep until resting services may be asked again, as far as the time budget allows."""
        now = time.monotonic()
        waits = {s: t - now for s, t in self.blocked.items() if t > now}
        ok = {s: w for s, w in waits.items() if self.fits_budget(w + RETRY_MARGIN_S)}
        for s in sorted(waits.keys() - ok.keys()):
            print(f"[traffic] {s}: {waits[s]:.0f} s until it may be asked again, too long to wait for")
        if ok:
            wait = max(ok.values())
            print(f"[traffic] waiting {wait:.0f} s until {', '.join(sorted(ok))} may be asked again")
            time.sleep(wait)

    def summary(self) -> str:
        return "\n".join(
            f"[traffic] {name}: {s.sent} requests ({s.failed} failed, {s.refused} not sent), "
            f"{s.answering_s:.0f} s answering, {s.waiting_s:.0f} s waiting"
            for name, s in sorted(self.stats.items()))


class TrafficRetry(Retry):
    """urllib3's retry policy with the waits printed, and the long ones refused."""

    traffic: Traffic
    service = ""
    why = ""

    def new(self, **kw):
        retry = super().new(**kw)
        retry.traffic, retry.service, retry.why = self.traffic, self.service, self.why
        return retry

    def increment(self, method=None, url=None, response=None, error=None, _pool=None,
                  _stacktrace=None):
        retry = super().increment(method, url, response, error, _pool, _stacktrace)
        parts = urlsplit(url or "")
        retry.service = service_of(getattr(_pool, "host", None) or parts.hostname, parts.path)
        retry.why = f"HTTP {response.status}" if response is not None else type(error).__name__
        asked = self.get_retry_after(response) if response is not None else None
        if asked and asked > MAX_WAIT_S:
            window = response.headers.get("X-RateLimit-Window")
            print(f"[traffic] {retry.service}: {retry.why}, told to wait {asked:.0f} s"
                  f"{f' (limit per {window} s)' if window else ''}; not waiting")
            self.traffic.rest(retry.service, asked)
            raise MaxRetryError(_pool, url, ResponseError(f"told to wait {asked:.0f} s"))
        if not self.traffic.fits_budget(asked or retry.get_backoff_time()):
            raise MaxRetryError(
                _pool, url, error or ResponseError(f"{retry.why}, and no time left to retry"))
        return retry

    def sleep(self, response=None):
        wait = (self.get_retry_after(response) if response is not None else None) \
            or self.get_backoff_time()
        print(f"[traffic] {self.service}: {self.why}, waiting {wait:.0f} s to retry")
        self.traffic.stats[self.service].waiting_s += wait
        super().sleep(response)


class TrafficAdapter(HTTPAdapter):
    """Sends requests under a `Traffic`'s rules and tells it how they went."""

    def __init__(self, traffic: Traffic, retry: TrafficRetry) -> None:
        self.traffic = traffic
        retry.traffic = traffic
        super().__init__(max_retries=retry)

    def send(self, request, stream=False, **kwargs):
        traffic = self.traffic
        parts = urlsplit(request.url)
        service = service_of(parts.hostname, parts.path)
        stats = traffic.stats[service]
        refusal = traffic.refusal(service)
        if refusal:
            stats.refused += 1
            traffic.failures.append(service)
            raise RetryError(refusal, request=request)

        stats.sent += 1
        start, waited = time.monotonic(), stats.waiting_s
        try:
            response = super().send(request, stream=stream, **kwargs)
            if not stream:
                response.content  # read the body here, so a stall in it counts as a failure too
        except Exception:
            traffic.record_failure(service)
            raise
        finally:
            took = time.monotonic() - start - (stats.waiting_s - waited)
            stats.answering_s += took
            if took > SLOW_S:
                print(f"[traffic] {service}: took {took:.0f} s")
        if response.status_code == 429 or response.status_code >= 500:
            traffic.record_failure(service)
        else:
            traffic.succeeded(service)
        return response
