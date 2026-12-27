"""An objective of 100% leaves no budget, and 1 - x/0 in Prometheus is -Inf."""

import json
import math

from gate.budget_gate import BLOCK, Budget, as_json, decide, report
from gate.slo_report import SloStatus, render
from gate.slo_report import as_json as slo_json


def test_the_gate_can_still_print_its_decision():
    """json.dumps refused the value, so a correct "block" ended in a traceback."""
    d = decide([Budget("availability", -math.inf)])
    assert d.code == BLOCK
    assert json.loads(as_json(d))["budget_left"] == {"availability": None}
    assert "inf" not in report(d)


def test_the_report_can_too():
    status = SloStatus("availability", 1.0, -math.inf)
    row = json.loads(slo_json("checkout", [status]))["slos"][0]
    assert (row["state"], row["budget_left"]) == ("spent", None)
    assert "none (objective is 100%)" in render("checkout", [status])
