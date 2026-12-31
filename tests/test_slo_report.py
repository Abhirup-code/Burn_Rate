import json
import re
import threading
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from gate import budget_gate as g
from gate import slo_report as r
from tests.test_dashboard import RECORDED

# What the fake Prometheus answers, by metric name: {slo: value}.
DATA = {}


class FakePrometheus(BaseHTTPRequestHandler):
    def do_GET(self):
        promql = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)["query"][
            0
        ]
        name = promql.split("{")[0]
        rows = [
            {"metric": {"sloth_slo": slo, **extra}, "value": [0, str(v)]}
            for slo, v, extra in DATA.get(name, [])
        ]
        payload = json.dumps({"status": "success", "data": {"result": rows}}).encode()
        self.send_response(200)
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        pass


@pytest.fixture
def prometheus():
    server = HTTPServer(("127.0.0.1", 0), FakePrometheus)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


def outage():
    """Availability is mid-outage, latency is healthy."""
    DATA.clear()
    DATA["slo:objective:ratio"] = [("availability", 0.995, {}), ("latency", 0.95, {})]
    DATA["slo:error_budget:ratio"] = [
        ("availability", 0.005, {}),
        ("latency", 0.05, {}),
    ]
    DATA["slo:period_error_budget_remaining:ratio"] = [
        ("availability", 0.2, {}),
        ("latency", 0.97, {}),
    ]
    for w in r.WINDOWS:
        DATA[f"slo:sli_error:ratio_rate{w}"] = [
            ("availability", 0.5 if w == "5m" else 0.05, {}),
            ("latency", 0.0, {}),
        ]
    DATA["ALERTS"] = [("availability", 1, {"sloth_severity": "page"})]


def test_the_report_shows_state_burn_and_time_left(prometheus, capsys):
    outage()
    assert r.main(["--prometheus", prometheus]) == 0
    out = capsys.readouterr().out
    avail = next(line for line in out.splitlines() if line.startswith("| availability"))
    cells = [c.strip() for c in avail.strip("|").split("|")]
    # SLO, objective, state, budget, 5 burn windows, gone in, alerts
    assert cells[:4] == ["availability", "99.5%", "low", "20.0%"]
    assert cells[4:9] == ["100.0x", "10.0x", "10.0x", "10.0x", "10.0x"]
    # 20% of a 30 day budget at 100x lasts 0.2 * 30d / 100 = 86.4 minutes.
    assert cells[9] == "1h 26m"
    assert cells[10] == "page"
    assert "| latency | 95.0% | ok | 97.0% | 0.0x" in out
    assert "not at this pace | none |" in out


def test_the_json_report_carries_the_same_numbers(prometheus, capsys):
    outage()
    assert r.main(["--prometheus", prometheus, "--service", "checkout", "--json"]) == 0
    body = json.loads(capsys.readouterr().out)
    assert body["service"] == "checkout" and body["period_days"] == 30
    assert body["windows"] == list(r.WINDOWS)
    availability, latency = body["slos"]
    assert availability["slo"] == "availability"
    assert availability["state"] == "low" and availability["budget_left"] == 0.2
    assert availability["objective"] == 0.995
    assert availability["burn"]["5m"] == 100.0  # 0.5 of a 0.005 budget
    assert availability["alerts"] == ["page"]
    gone_in = availability["budget_gone_in_seconds"]
    assert round(gone_in) == round(0.2 * 30 * 86400 / 100)
    assert latency["state"] == "ok" and latency["budget_gone_in_seconds"] is None


def test_json_turns_missing_data_into_null(prometheus, capsys):
    DATA.clear()
    DATA["slo:objective:ratio"] = [("availability", 0.995, {})]
    assert r.main(["--prometheus", prometheus, "--json"]) == 0
    slo = json.loads(capsys.readouterr().out)["slos"][0]
    assert slo["state"] == "no data"
    assert slo["budget_left"] is None and slo["budget_gone_in_seconds"] is None
    assert slo["burn"] == dict.fromkeys(r.WINDOWS)
    assert slo["alerts"] == []


def test_fail_below_turns_the_report_into_a_check(prometheus, capsys):
    outage()  # availability has 20% left, latency 97%
    args = ["--prometheus", prometheus]
    assert r.main([*args, "--fail-below", "0.1"]) == 0
    assert r.main([*args, "--fail-below", "0.25"]) == 1
    err = capsys.readouterr().err
    assert "Budget below 25% for: availability" in err and "latency" not in err
    # Exactly at the threshold is not below it.
    assert r.main([*args, "--fail-below", "0.2"]) == 0
    # Without the flag the report never fails on the numbers.
    assert r.main(args) == 0


def test_an_slo_with_no_data_fails_the_check(prometheus, capsys):
    DATA.clear()
    DATA["slo:objective:ratio"] = [("availability", 0.995, {})]
    assert r.main(["--prometheus", prometheus, "--fail-below", "0.25"]) == 1
    assert "Budget below 25% for: availability" in capsys.readouterr().err


def test_no_slos_is_an_error(prometheus, capsys):
    DATA.clear()
    assert r.main(["--prometheus", prometheus]) == 2
    assert "No SLOs found" in capsys.readouterr().err


def test_an_unreachable_prometheus_is_an_error(capsys):
    assert r.main(["--prometheus", "http://127.0.0.1:1"]) == 2
    assert "Could not read" in capsys.readouterr().err


@pytest.mark.parametrize(
    "left, state", [(0.6, "ok"), (0.1, "low"), (0.0, "spent"), (-1.0, "spent")]
)
def test_state_follows_the_budget_left(left, state):
    assert r.SloStatus("a", budget_left=left).state == state


def test_missing_budget_is_no_data():
    assert r.SloStatus("a").state == "no data"


@pytest.mark.parametrize(
    "seconds, text",
    [(None, "not at this pace"), (600, "10m"), (5400, "1h 30m"), (200000, "2d 7h")],
)
def test_durations_read_like_a_person_wrote_them(seconds, text):
    assert r.duration(seconds) == text


def test_every_query_uses_a_rule_sloth_records():
    names = {"slo:objective:ratio", "slo:period_error_budget_remaining:ratio"}
    names |= {"slo:error_budget:ratio"}
    names |= {f"slo:sli_error:ratio_rate{w}" for w in r.WINDOWS}
    assert names <= RECORDED
    source = open(r.__file__).read()
    for name in re.findall(r'f"(slo:[a-z_:]+)', source):
        assert name in RECORDED or name == "slo:sli_error:ratio_rate"


@pytest.mark.parametrize("value", ["1.5", "-0.1", "nan"])
def test_a_fail_below_outside_the_budget_is_refused(value):
    with pytest.raises(SystemExit) as exit_info:
        r.main(["--fail-below", value])
    assert exit_info.value.code == 2


def test_the_table_goes_to_the_job_summary(tmp_path, monkeypatch, capsys):
    # The e2e workflow was appending this by hand; a weekly --fail-below check had the
    # table only in its log.
    path = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(path))
    monkeypatch.setattr(
        r, "collect", lambda *a, **k: [r.SloStatus("availability", 0.995, 0.6)]
    )
    assert r.main([]) == 0
    assert "SLO report: checkout" in path.read_text()
    assert "availability" in path.read_text()


def test_json_output_does_not_go_to_the_job_summary(tmp_path, monkeypatch, capsys):
    path = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(path))
    monkeypatch.setattr(
        r, "collect", lambda *a, **k: [r.SloStatus("availability", 0.995, 0.6)]
    )
    assert r.main(["--json"]) == 0
    assert not path.exists()


def test_a_burn_rate_with_no_budget_to_divide_by_says_so():
    # Dropping the sample printed the same dash as a window with no traffic, so an SLO
    # whose error budget was missing looked like one that was not burning at all.
    s = r.SloStatus("availability", 0.995, 0.6, burn={"5m": float("nan")})
    assert r.rate(s.burn["5m"]) == "no data"
    assert r.rate(None) == "–"
    assert r.rate(2.5) == "2.5x"


def test_an_unknown_burn_rate_does_not_predict_when_the_budget_runs_out():
    s = r.SloStatus("availability", 0.995, 0.6, burn={"5m": float("nan")})
    assert s.gone_in() is None


def test_an_unknown_burn_rate_is_null_in_json():
    s = r.SloStatus("availability", 0.995, 0.6, burn={"5m": float("nan")})
    assert json.loads(r.as_json("checkout", [s]))["slos"][0]["burn"]["5m"] is None


def test_the_two_tools_agree_on_what_running_low_means():
    # The report's "low" state and the gate's --warn-below default are one idea.
    assert r.SloStatus("x", 0.995, g.LOW_BUDGET).state == "ok"
    assert r.SloStatus("x", 0.995, g.LOW_BUDGET - 0.001).state == "low"


def test_a_budget_about_to_go_does_not_read_as_already_gone():
    # Floored to "0m", which is the column someone checks during an incident.
    assert r.duration(30) == "under a minute"
    assert r.duration(59) == "under a minute"
    assert r.duration(60) == "1m"
    assert r.duration(None) == "not at this pace"


def test_a_prometheus_error_reply_raises(monkeypatch):
    class Reply:
        def read(self):
            return b'{"status": "error", "error": "parse error"}'

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: Reply())
    with pytest.raises(RuntimeError, match="parse error"):
        r.query("http://127.0.0.1:9090", "up")


def test_a_url_that_is_not_http_is_refused():
    with pytest.raises(ValueError, match="must start with"):
        r.query("file:///etc/passwd", "up")


def test_a_prometheus_error_reply_exits_two(monkeypatch, capsys):
    def boom(*a, **k):
        raise RuntimeError("Prometheus query failed: parse error")

    monkeypatch.setattr(r, "collect", boom)
    assert r.main([]) == 2
    assert "Could not read the SLOs" in capsys.readouterr().err
