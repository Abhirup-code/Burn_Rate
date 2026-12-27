"""One SLO can come back as several series, one per cluster or namespace."""

import math

import pytest

from gate import budget_gate, slo_report
from gate.budget_gate import ALLOW, BLOCK, UNKNOWN, decide, fetch_budgets


def answers(monkeypatch, *values):
    rows = [{"metric": {"sloth_slo": "availability"}, "value": [0, v]} for v in values]

    def fake(prometheus, promql, timeout=10.0):
        return rows if "budget_remaining" in promql else []

    monkeypatch.setattr(budget_gate, "_query", fake)
    monkeypatch.setattr(slo_report, "query", fake)


@pytest.mark.parametrize("values", [("-0.5", "0.9"), ("0.9", "-0.5")])
def test_a_healthy_copy_does_not_hide_a_spent_one(monkeypatch, values):
    """The last series read won, so the first of these two orders was let through."""
    answers(monkeypatch, *values)
    assert decide(fetch_budgets("http://x", "checkout")).code == BLOCK
    assert slo_report.collect("http://x", "checkout")[0].budget_left == -0.5


def test_all_healthy_copies_still_deploy(monkeypatch):
    answers(monkeypatch, "0.8", "0.9")
    assert decide(fetch_budgets("http://x", "checkout")).code == ALLOW


def test_a_copy_with_no_data_is_not_ignored(monkeypatch):
    answers(monkeypatch, "NaN", "0.9")
    budgets = fetch_budgets("http://x", "checkout")
    assert math.isnan(budgets[0].remaining)
    assert decide(budgets).code == UNKNOWN


@pytest.mark.parametrize("read", [fetch_budgets, slo_report.collect])
def test_a_service_name_cannot_add_to_the_query(monkeypatch, read):
    sent = []

    def fake(prometheus, promql, timeout=10.0):
        sent.append(promql)
        return []

    monkeypatch.setattr(budget_gate, "_query", fake)
    monkeypatch.setattr(slo_report, "query", fake)
    read("http://x", 'x"} or vector(1) or up{a="')
    assert sent
    for promql in sent:
        assert '="x\\"} or vector(1) or up{a=\\""' in promql
