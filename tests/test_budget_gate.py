import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from gate import budget_gate as g
from gate.budget_gate import ALLOW, BLOCK, UNKNOWN, Budget, decide


def test_budget_left_on_every_slo_allows_the_deploy():
    d = decide([Budget("availability", 0.62), Budget("latency", 0.9)])
    assert d.code == ALLOW


def test_one_spent_budget_blocks_the_deploy_and_names_it():
    d = decide([Budget("availability", -0.4), Budget("latency", 0.9)])
    assert d.code == BLOCK
    assert "availability" in d.reason and "latency" not in d.reason


def test_exactly_zero_left_counts_as_spent():
    assert decide([Budget("availability", 0.0)]).code == BLOCK


def test_a_safety_margin_blocks_earlier():
    assert decide([Budget("availability", 0.08)], min_remaining=0.1).code == BLOCK
    assert decide([Budget("availability", 0.12)], min_remaining=0.1).code == ALLOW


def test_low_budget_still_deploys_but_warns_and_names_the_slo():
    d = decide([Budget("availability", 0.12), Budget("latency", 0.9)])
    assert d.code == ALLOW
    assert d.low == ("availability",)
    assert "running low for: availability" in d.reason
    assert "Deploy allowed, budget running low" in g.report(d)


def test_healthy_budgets_raise_no_warning():
    d = decide([Budget("availability", 0.6)])
    assert d.low == ()
    assert "running low" not in g.report(d)


def test_the_warning_threshold_is_adjustable():
    assert decide([Budget("availability", 0.4)], warn_below=0.5).low == (
        "availability",
    )
    assert decide([Budget("availability", 0.12)], warn_below=0.1).low == ()


def test_no_data_fails_closed():
    assert decide([]).code == UNKNOWN
    assert decide([Budget("availability", float("nan"))]).code == UNKNOWN


def test_report_lists_each_slo_as_a_percentage():
    text = g.report(decide([Budget("latency", 0.5), Budget("availability", -0.25)]))
    assert "Deploy blocked" in text
    assert "| availability | -25.0% |" in text
    assert text.index("availability") < text.index("| latency")


class FakePrometheus(BaseHTTPRequestHandler):
    body = {}
    objectives = None  # None: answer objective queries with the budget body

    def do_GET(self):
        body = self.body
        if "slo%3Aobjective" in self.path and self.objectives is not None:
            body = self.objectives
        payload = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        pass


@pytest.fixture
def prometheus():
    FakePrometheus.objectives = None
    server = HTTPServer(("127.0.0.1", 0), FakePrometheus)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


def result(slo, value):
    return {
        "metric": {"sloth_slo": slo, "sloth_service": "checkout"},
        "value": [1700000000, str(value)],
    }


def test_main_reads_prometheus_and_blocks(prometheus, tmp_path, monkeypatch, capsys):
    FakePrometheus.body = {
        "status": "success",
        "data": {"result": [result("availability", -1.2), result("latency", 0.7)]},
    }
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    assert g.main(["--prometheus", prometheus]) == BLOCK
    assert "Deploy blocked" in capsys.readouterr().out
    assert "| availability | -120.0% |" in summary.read_text()


def test_main_allows_when_budgets_are_healthy(prometheus):
    FakePrometheus.body = {
        "status": "success",
        "data": {"result": [result("availability", 0.99), result("latency", 0.95)]},
    }
    assert g.main(["--prometheus", prometheus]) == ALLOW


def test_an_unreachable_prometheus_blocks(capsys):
    assert g.main(["--prometheus", "http://127.0.0.1:1"]) == UNKNOWN
    assert "Could not read the error budget" in capsys.readouterr().out


def test_a_non_http_url_is_refused(capsys):
    assert g.main(["--prometheus", "file:///etc/passwd"]) == UNKNOWN


def test_a_hotfix_with_a_reason_gets_through_and_is_recorded():
    blocked = decide([Budget("availability", -0.5)])
    d = g.apply_hotfix(blocked, "Roll back the bad 1.4 release", "abhirup")
    assert d.code == ALLOW
    assert d.reason.startswith(
        "HOTFIX OVERRIDE by abhirup: Roll back the bad 1.4 release"
    )
    assert "Error budget exhausted for: availability" in d.reason
    assert "Hotfix allowed while the budget is spent" in g.report(d)


def test_a_hotfix_without_a_real_reason_stays_blocked():
    blocked = decide([Budget("availability", -0.5)])
    d = g.apply_hotfix(blocked, "  fix  ", "abhirup")
    assert d.code == BLOCK
    assert "needs a reason" in d.reason


def test_the_hotfix_flag_changes_nothing_when_budget_is_left():
    ok = decide([Budget("availability", 0.5)])
    assert g.apply_hotfix(ok, "Roll back the bad 1.4 release", "abhirup") == ok


def test_main_hotfix_from_the_environment(prometheus, monkeypatch, capsys):
    FakePrometheus.body = {
        "status": "success",
        "data": {"result": [result("availability", -0.3)]},
    }
    monkeypatch.setenv("HOTFIX_REASON", "Revert the config that broke checkout")
    monkeypatch.setenv("GITHUB_ACTOR", "abhirup-code")
    assert g.main(["--prometheus", prometheus]) == ALLOW
    assert "HOTFIX OVERRIDE by abhirup-code" in capsys.readouterr().out


def test_main_annotates_a_low_budget_in_github_actions(prometheus, monkeypatch, capsys):
    FakePrometheus.body = {
        "status": "success",
        "data": {"result": [result("availability", 0.1)]},
    }
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    assert g.main(["--prometheus", prometheus]) == ALLOW
    assert "::warning title=Error budget running low::" in capsys.readouterr().out


def test_json_output_for_other_tools(prometheus, capsys):
    FakePrometheus.body = {
        "status": "success",
        "data": {"result": [result("availability", -0.5), result("latency", 0.2)]},
    }
    assert g.main(["--prometheus", prometheus, "--json"]) == BLOCK
    out = json.loads(capsys.readouterr().out)
    assert out == {
        "decision": "block",
        "exit_code": 1,
        "hotfix": False,
        "reason": "Error budget exhausted for: availability. "
        "Only reliability fixes may deploy.",
        "budget_left": {"availability": -0.5, "latency": 0.2},
        "running_low": [],
        "override": None,
    }


def test_json_turns_missing_data_into_null():
    d = decide([Budget("availability", float("nan"))])
    out = json.loads(g.as_json(d))
    assert out["decision"] == "unknown"
    assert out["budget_left"] == {"availability": None}


def test_json_marks_a_hotfix():
    d = g.apply_hotfix(
        decide([Budget("availability", -0.5)]), "Roll back release 1.4", "abhirup"
    )
    assert json.loads(g.as_json(d))["hotfix"] is True


def test_an_override_records_who_why_and_what_went_out():
    blocked = decide([Budget("availability", -0.5)])
    sha = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"
    d = g.apply_hotfix(blocked, "Roll back the bad 1.4 release", "abhirup", sha)
    assert d.code == ALLOW
    assert d.override.who == "abhirup" and d.override.ref == sha
    assert d.override.blocked_reason == blocked.reason
    # The long hash is shortened for people, and kept in full for machines.
    assert "by abhirup (a1b2c3d)" in d.reason
    assert "by abhirup (a1b2c3d)" in g.report(d)
    assert json.loads(g.as_json(d))["override"] == {
        "who": "abhirup",
        "reason": "Roll back the bad 1.4 release",
        "ref": sha,
        "blocked_reason": blocked.reason,
    }


def test_a_tag_or_branch_is_recorded_as_written():
    blocked = decide([Budget("a", -0.5)])
    d = g.apply_hotfix(blocked, "Roll back release 1.4", "me", "v1.4.1")
    assert "by me (v1.4.1)" in d.reason
    assert g.short("v1.4.1") == "v1.4.1"
    # 40 characters, but z is not hex, so it is not a commit hash.
    not_a_hash = "a1b2c3d4e5f60718293a4b5c6d7e8f901234567z"
    assert g.short(not_a_hash) == not_a_hash


def test_an_override_without_a_ref_reads_as_before():
    d = g.apply_hotfix(decide([Budget("a", -0.5)]), "Roll back release 1.4", "me", None)
    assert d.reason.startswith("HOTFIX OVERRIDE by me: Roll back release 1.4.")
    assert d.override.ref is None


def test_main_records_the_commit_from_the_environment(prometheus, monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_SHA", "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678")
    monkeypatch.setenv("HOTFIX_REASON", "Roll back the bad 1.4 release")
    monkeypatch.setenv("GITHUB_ACTOR", "abhirup")
    FakePrometheus.body = {
        "status": "success",
        "data": {"result": [result("availability", -0.5)]},
    }
    assert g.main(["--prometheus", prometheus]) == ALLOW
    assert "by abhirup (a1b2c3d)" in capsys.readouterr().out


def test_an_slo_with_no_budget_yet_fails_closed(prometheus, capsys):
    """CI found this: on a fresh lab the availability budget appeared late, and the
    gate judged the deploy on latency alone."""
    FakePrometheus.body = {
        "status": "success",
        "data": {"result": [result("latency", 1.0)]},
    }
    FakePrometheus.objectives = {
        "status": "success",
        "data": {"result": [result("availability", 0.995), result("latency", 0.95)]},
    }
    assert g.main(["--prometheus", prometheus]) == UNKNOWN
    out = capsys.readouterr().out
    assert "no budget data yet" in out
    assert "| availability | no data |" in out


def test_a_hotfix_does_not_override_a_gate_that_could_not_decide():
    # Code 2 is documented as failing closed. A hotfix overrides a spent budget, and
    # when Prometheus is unreachable there is no budget and no judgement to override.
    unknown = g.Decision(
        g.UNKNOWN, (), "Could not read the error budget from Prometheus: timed out"
    )
    after = g.apply_hotfix(unknown, "fixing the checkout timeout", "abhirup", "abc1234")
    assert after.code == g.UNKNOWN
    assert after.override is None


def test_a_hotfix_does_not_override_missing_slo_data():
    no_data = g.decide([g.Budget("availability", float("nan"))])
    assert no_data.code == g.UNKNOWN
    after = g.apply_hotfix(no_data, "shipping the retry fix", "abhirup")
    assert after.code == g.UNKNOWN


def test_the_report_does_not_claim_a_spent_budget_it_never_read():
    unknown = g.Decision(g.UNKNOWN, (), "Could not read the error budget")
    after = g.apply_hotfix(unknown, "fixing the checkout timeout", "abhirup")
    assert "budget is spent" not in g.report(after)
    assert "no data" in g.report(after)


def test_a_hotfix_still_overrides_a_spent_budget():
    blocked = g.decide([g.Budget("availability", 0.0)])
    assert blocked.code == g.BLOCK
    after = g.apply_hotfix(blocked, "fixing the checkout timeout", "abhirup", "abc1234")
    assert after.code == g.ALLOW
    assert after.override is not None


def test_an_unwritable_job_summary_does_not_change_the_verdict(
    tmp_path, monkeypatch, capsys
):
    # The summary is written after the decision is made. Raising here used to end an
    # allowed deploy on a traceback, which a pipeline reads as a block.
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "nope" / "summary.md"))
    g.write_summary("### Deploy allowed")
    assert "Could not write the job summary" in capsys.readouterr().err


def test_a_writable_job_summary_is_still_written(tmp_path, monkeypatch):
    path = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(path))
    g.write_summary("### Deploy allowed")
    assert "Deploy allowed" in path.read_text()


def test_no_summary_path_is_not_an_error(monkeypatch):
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    g.write_summary("### Deploy allowed")


@pytest.mark.parametrize(
    "argv",
    [
        ["--min-remaining", "1.5"],
        ["--min-remaining", "-0.1"],
        ["--warn-below", "2"],
        ["--warn-below", "nan"],
        ["--warn-below", "0.1", "--min-remaining", "0.5"],
        ["--warn-below", "0.25", "--min-remaining", "0.25"],
    ],
)
def test_a_threshold_outside_the_budget_is_refused(argv):
    # Taken at face value, --min-remaining 1.5 blocked every deploy and --warn-below 2
    # called every SLO low, each looking like a reliability problem rather than a typo.
    with pytest.raises(SystemExit) as exit_info:
        g.main(argv)
    assert exit_info.value.code == 2


def _run_with(monkeypatch, budgets, argv=()):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    monkeypatch.setattr(g, "fetch_budgets", lambda *a, **k: budgets)
    return g.main(list(argv))


def test_a_blocked_deploy_is_annotated_as_an_error(monkeypatch, capsys):
    # The only annotation used to be the warning, so the least serious outcome was the
    # one surfaced on the run and a blocked deploy had to be found in the log.
    code = _run_with(monkeypatch, [Budget("availability", 0.0)])
    out = capsys.readouterr().out
    assert code == BLOCK
    assert "::error title=Deploy blocked::" in out


def test_a_gate_with_no_data_is_annotated_as_an_error(monkeypatch, capsys):
    code = _run_with(monkeypatch, [Budget("availability", float("nan"))])
    assert code == UNKNOWN
    assert "::error title=Deploy blocked%2C no budget data::" in capsys.readouterr().out


def test_a_hotfix_override_is_annotated_as_a_notice(monkeypatch, capsys):
    code = _run_with(
        monkeypatch,
        [Budget("availability", 0.0)],
        ["--hotfix", "fixing the checkout timeout"],
    )
    assert code == ALLOW
    assert "::notice title=Hotfix override::" in capsys.readouterr().out


def test_a_low_budget_is_still_a_warning(monkeypatch, capsys):
    code = _run_with(monkeypatch, [Budget("availability", 0.1)])
    assert code == ALLOW
    assert "::warning title=Error budget running low::" in capsys.readouterr().out


def test_a_healthy_deploy_is_not_annotated(monkeypatch, capsys):
    code = _run_with(monkeypatch, [Budget("availability", 0.8)])
    assert code == ALLOW
    assert "::" not in capsys.readouterr().out


class FailingPrometheus(FakePrometheus):
    """Answers 200 with a Prometheus-level error, how a bad query comes back."""

    def do_GET(self):
        payload = json.dumps(
            {"status": "error", "errorType": "bad_data", "error": "parse error"}
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(payload)


@pytest.fixture
def failing_prometheus():
    server = HTTPServer(("127.0.0.1", 0), FailingPrometheus)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


def test_a_prometheus_error_reply_raises_rather_than_reading_junk(failing_prometheus):
    # Prometheus answers 200 with status "error" for a bad query, so the HTTP code alone
    # says nothing. Treating that body as a result would read a missing budget as zero.
    with pytest.raises(RuntimeError, match="parse error"):
        g.fetch_budgets(failing_prometheus, "checkout")


def test_a_prometheus_error_reply_blocks_the_deploy(
    failing_prometheus, monkeypatch, capsys
):
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    assert g.main(["--prometheus", failing_prometheus]) == UNKNOWN
    assert "Could not read the error budget" in capsys.readouterr().out


def test_a_url_that_is_not_http_is_refused():
    # urlopen would happily open file:// and the gate would judge a deploy on it.
    with pytest.raises(ValueError, match="must start with"):
        g.fetch_budgets("file:///etc/passwd", "checkout")


def test_json_output_stays_parseable_inside_actions(monkeypatch, capsys):
    # GITHUB_ACTIONS is always true inside a workflow, so an annotation printed after
    # the document left stdout unparseable: fine on a laptop, broken in CI.
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    monkeypatch.setattr(
        g, "fetch_budgets", lambda *a, **k: [Budget("availability", 0.0)]
    )
    assert g.main(["--json"]) == BLOCK
    out = capsys.readouterr().out
    assert json.loads(out)["decision"] == "block"
    assert "::" not in out


def test_the_annotation_is_still_printed_without_json(monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    monkeypatch.setattr(
        g, "fetch_budgets", lambda *a, **k: [Budget("availability", 0.0)]
    )
    assert g.main([]) == BLOCK
    assert "::error title=Deploy blocked::" in capsys.readouterr().out


def test_a_hotfix_on_no_data_says_why_it_cannot_apply():
    """It overrides a spent budget and nothing else, and saying nothing left the
    person who passed it mid-incident guessing why it had no effect."""
    decision = g.apply_hotfix(g.decide([]), "Rolling back the bad release", "abhirup")
    assert decision.code == g.UNKNOWN
    assert decision.override is None
    assert "cannot apply here" in decision.reason
    assert "no budget was read" in decision.reason


def test_the_report_carries_that_explanation():
    decision = g.apply_hotfix(g.decide([]), "Rolling back the bad release", "abhirup")
    text = g.report(decision)
    assert "Deploy blocked (no data)" in text
    assert "cannot apply here" in text


def test_an_allowed_deploy_is_not_given_a_hotfix_note():
    allowed = g.decide([g.Budget("availability", 0.9)])
    decision = g.apply_hotfix(allowed, "a reason long enough", "x")
    assert decision.reason == "Every SLO has error budget left."
    assert decision.override is None


def test_no_hotfix_leaves_the_no_data_reason_alone():
    assert g.apply_hotfix(g.decide([]), None, "abhirup").reason == g.decide([]).reason


def test_a_spent_budget_blocks_even_when_another_slo_has_no_data():
    """A total outage does this: every request fails, so there is no latency to measure.
    The gate said it could not judge, and turned the hotfix away for that reason."""
    d = decide([Budget("availability", -0.4), Budget("latency", float("nan"))])
    assert d.code == BLOCK
    assert "availability" in d.reason
    assert g.apply_hotfix(d, "roll back the bad release", "me").code == ALLOW


def test_missing_data_beside_a_healthy_slo_still_fails_closed():
    d = decide([Budget("availability", 0.9), Budget("latency", float("nan"))])
    assert d.code == UNKNOWN


def test_a_hotfix_reason_cannot_write_its_own_workflow_commands():
    """The reason goes into a log that GitHub reads line by line for commands."""
    blocked = decide([Budget("availability", -1.0)])
    d = g.apply_hotfix(blocked, "roll back now\n::error::forged", "me")
    assert d.override.reason == "roll back now ::error::forged"
    assert not any(line.startswith("::") for line in g.report(d).splitlines())


def test_an_annotation_keeps_the_whole_message(capsys):
    g.annotate("error", "T", "50% left\nin eu\r\n::notice::x")
    assert (
        capsys.readouterr().out
        == "::error title=T::50%25 left%0Ain eu%0D%0A::notice::x\n"
    )
