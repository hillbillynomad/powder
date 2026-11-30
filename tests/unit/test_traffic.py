"""How requests wait, retry and give up, against a real local server.

The `responses` library stands in for urllib3's connection pool, so its retries never sleep and
never see Retry-After. These tests need that path, so they talk to a server on 127.0.0.1.
"""

import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import requests

from powder import traffic as traffic_module
from powder.cache import _build_retry_adapter
from powder.traffic import BREAKER_FAILURES, MAX_WAIT_S, Traffic, service_of

pytestmark = pytest.mark.unit


def pause(seconds):
    """time.sleep for the server's threads: the `slept` fixture replaces the real one everywhere."""
    threading.Event().wait(seconds)


class FakeServer:
    """Answers each request with the next of `answers` (the last one repeats).

    An answer is (status, headers) or a callable given the handler.
    """

    def __init__(self):
        self.answers = [(200, {})]
        self.hits = 0
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                answer = fake.answers[min(fake.hits, len(fake.answers) - 1)]
                fake.hits += 1
                if callable(answer):
                    answer(self)
                    return
                status, headers = answer
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_port}/v1/forecast?x=1"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


@pytest.fixture
def server():
    s = FakeServer()
    yield s
    s.server.shutdown()
    s.server.server_close()


@pytest.fixture
def slept(monkeypatch):
    """Every time.sleep the retry code asks for, without sleeping."""
    calls = []
    monkeypatch.setattr("urllib3.util.retry.time.sleep", calls.append)
    return calls


@pytest.fixture
def traffic():
    return Traffic()


@pytest.fixture
def session(traffic):
    s = requests.Session()
    s.mount("http://", _build_retry_adapter(traffic))
    return s


SERVICE = "127.0.0.1/v1/forecast"


class TestWaits:
    def test_short_wait_is_slept_and_printed(self, server, session, traffic, slept, capsys):
        """Open-Meteo's per-minute quota: wait what it says, then carry on."""
        server.answers = [(429, {"Retry-After": "39"}), (200, {})]
        assert session.get(server.url).status_code == 200
        assert slept == [39]
        assert f"{SERVICE}: HTTP 429, waiting 39 s to retry" in capsys.readouterr().out
        assert traffic.failures == []
        assert traffic.stats[SERVICE].waiting_s == 39

    def test_long_wait_is_refused(self, server, session, traffic, slept, capsys):
        """A used-up daily quota asked for 2.5 hours, which urllib3 slept without a word."""
        server.answers = [(429, {"Retry-After": "9180", "X-RateLimit-Window": "86400"})]
        with pytest.raises(requests.exceptions.RetryError):
            session.get(server.url)
        assert slept == []
        out = capsys.readouterr().out
        assert f"{SERVICE}: HTTP 429, told to wait 9180 s (limit per 86400 s); not waiting" in out
        assert traffic.failures == [SERVICE]

    def test_server_is_left_alone_for_the_time_it_asked(self, server, session, traffic, slept):
        server.answers = [(429, {"Retry-After": "9180"}), (200, {})]
        for _ in range(3):
            with pytest.raises(requests.exceptions.RetryError):
                session.get(server.url)
        assert server.hits == 1
        assert traffic.stats[SERVICE].refused == 2
        traffic.blocked[SERVICE] = time.monotonic() - 1  # the time has come
        assert session.get(server.url).status_code == 200

    def test_longest_wait_we_sit_through(self, server, session, slept):
        server.answers = [(503, {"Retry-After": str(MAX_WAIT_S)}), (200, {})]
        assert session.get(server.url).status_code == 200
        assert slept == [MAX_WAIT_S]

    def test_server_errors_back_off_and_are_printed(self, server, session, slept, capsys):
        server.answers = [(500, {}), (502, {}), (200, {})]
        assert session.get(server.url).status_code == 200
        out = capsys.readouterr().out
        assert "HTTP 500, waiting 0 s to retry" in out
        assert "HTTP 502, waiting 4 s to retry" in out
        assert slept == [4]

    def test_client_errors_are_not_retried(self, server, session, traffic, slept):
        """A 404 is an answer (NWS has no grid for the point), not a failure to try again for."""
        server.answers = [(404, {})]
        assert session.get(server.url).status_code == 404
        assert server.hits == 1
        assert traffic.failures == []


class TestTimeouts:
    def test_read_timeout_is_retried_and_printed(self, server, session, traffic, slept, capsys):
        server.answers = [lambda h: pause(0.5), (200, {})]
        assert session.get(server.url, timeout=0.1).status_code == 200
        assert f"{SERVICE}: ReadTimeoutError, waiting 0 s to retry" in capsys.readouterr().out
        assert traffic.failures == []

    def test_stall_in_the_body_counts_as_a_failure(self, server, session, traffic, slept):
        """Headers arrive, the body never does: urllib3 doesn't retry that, so the export must."""
        def half(handler):
            handler.send_response(200)
            handler.send_header("Content-Length", "100")
            handler.end_headers()
            handler.wfile.write(b"{")
            handler.wfile.flush()
            pause(0.5)

        server.answers = [half]
        with pytest.raises(requests.exceptions.RequestException):
            session.get(server.url, timeout=0.1)
        assert traffic.failures == [SERVICE]

    def test_slow_answer_is_printed(self, server, session, monkeypatch, capsys):
        monkeypatch.setattr(traffic_module, "SLOW_S", 0.05)
        server.answers = [lambda h: (pause(0.2), h.send_response(200),
                                     h.send_header("Content-Length", "0"), h.end_headers())]
        session.get(server.url)
        assert f"{SERVICE}: took" in capsys.readouterr().out


class TestBreaker:
    def test_dead_server_is_left_alone(self, server, session, traffic, slept, capsys):
        server.answers = [(500, {})]
        for _ in range(BREAKER_FAILURES + 5):
            with pytest.raises(requests.exceptions.RetryError):
                session.get(server.url)
        stats = traffic.stats[SERVICE]
        assert (stats.sent, stats.refused) == (BREAKER_FAILURES, 5)
        assert traffic.failures == [SERVICE] * (BREAKER_FAILURES + 5)
        assert "requests failed in a row" in capsys.readouterr().out

    def test_one_success_resets_the_count(self, server, session, traffic, slept):
        server.answers = [(500, {})] * 6 + [(200, {})] + [(500, {})] * 6 + [(200, {})]
        for expected_ok in (False, True, False, True):
            if expected_ok:
                assert session.get(server.url).status_code == 200
            else:
                with pytest.raises(requests.exceptions.RetryError):
                    session.get(server.url)
        assert traffic.blocked == {}

    def test_other_services_are_not_affected(self, server, session, traffic, slept):
        traffic.rest(SERVICE, 100)
        for other in ("/points/1,2", "/v1/dwd-icon"):  # ICON or NWS answers while GFS is down
            assert session.get(server.url.replace("/v1/forecast", other)).status_code == 200

    @pytest.mark.parametrize("host, path, expected", [
        ("api.open-meteo.com", "/v1/forecast?latitude=1", "api.open-meteo.com/v1/forecast"),
        ("api.open-meteo.com", "/v1/dwd-icon", "api.open-meteo.com/v1/dwd-icon"),
        ("api.weather.gov", "/points/40.6,-111.5", "api.weather.gov/points"),
        ("api.weather.gov", "/gridpoints/SLC/97,175", "api.weather.gov/gridpoints"),
        ("example.com", "/?a=1", "example.com/"),
        (None, None, "?/"),
    ])
    def test_service_of(self, host, path, expected):
        assert service_of(host, path) == expected


class TestBudget:
    def test_nothing_is_sent_once_it_is_used_up(self, server, session, traffic):
        traffic.start_budget(-1)
        with pytest.raises(requests.exceptions.RetryError, match="time budget"):
            session.get(server.url)
        assert server.hits == 0
        assert traffic.failures == [SERVICE]

    def test_no_wait_past_the_end(self, server, session, traffic, slept):
        server.answers = [(429, {"Retry-After": "60"})]
        traffic.start_budget(30)
        with pytest.raises(requests.exceptions.RetryError):
            session.get(server.url)
        assert slept == []

    def test_no_more_timeouts_past_the_end(self, server, session, traffic, slept):
        """Retrying stops once the budget is used up, keeping the error that caused it."""
        server.answers = [lambda h: pause(0.5)]
        traffic.start_budget(0.15)
        with pytest.raises(requests.exceptions.ConnectionError, match="[Rr]ead timed out"):
            session.get(server.url, timeout=0.1)
        assert server.hits <= 2

    def test_ended_budget_allows_requests_again(self, server, session, traffic):
        traffic.start_budget(-1)
        traffic.end_budget()
        assert session.get(server.url).status_code == 200


class TestWaitForBlocked:
    @pytest.fixture
    def waits(self, monkeypatch):
        calls = []
        monkeypatch.setattr(traffic_module.time, "sleep", calls.append)
        return calls

    def test_waits_for_the_last_service(self, traffic, waits):
        traffic.start_budget(1800)
        traffic.rest("a/", 100)
        traffic.rest("b/", 300)
        traffic.wait_for_blocked()
        assert waits == [pytest.approx(300, abs=1)]

    def test_does_not_wait_past_the_budget(self, traffic, waits, capsys):
        """A daily quota: give up on it, but still wait for the one that comes back in time."""
        traffic.start_budget(1800)
        traffic.rest("a/", 9180)
        traffic.rest("b/", 300)
        traffic.wait_for_blocked()
        assert waits == [pytest.approx(300, abs=1)]
        assert "a/: 9180 s until it may be asked again, too long" in capsys.readouterr().out

    def test_leaves_time_to_use_it(self, traffic, waits):
        traffic.start_budget(1800)
        traffic.rest("a/", 1700)
        traffic.wait_for_blocked()
        assert waits == []

    def test_nothing_blocked(self, traffic, waits):
        traffic.wait_for_blocked()
        assert waits == []

    def test_summary_names_each_service(self, server, session, traffic):
        session.get(server.url)
        assert f"{SERVICE}: 1 requests (0 failed, 0 not sent)" in traffic.summary()
