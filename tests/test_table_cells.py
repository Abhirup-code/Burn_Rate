"""SLO names come from Prometheus labels, which neither report controls."""

from __future__ import annotations

import re

import gate.budget_gate as g
from gate.slo_report import SloStatus, render

# A renderer splits on pipes that are not escaped, which is the whole point of escaping.
UNESCAPED = re.compile(r"(?<!\\)\|")


def columns(row: str) -> int:
    return len(UNESCAPED.split(row.strip().strip("|")))


def test_a_pipe_in_an_slo_name_does_not_add_a_column_to_the_gate_table():
    text = g.report(g.decide([g.Budget("a|b", 0.5)]))
    header, row = text.splitlines()[4], text.splitlines()[6]
    assert columns(row) == columns(header)
    assert r"a\|b" in row


def test_a_pipe_in_an_slo_name_does_not_add_a_column_to_the_report_table():
    text = render("checkout", [SloStatus("a|b", 0.99, 0.5)])
    header, row = text.splitlines()[2], text.splitlines()[4]
    assert columns(row) == columns(header)
    assert r"a\|b" in row


def test_a_newline_cannot_break_the_row_in_two():
    assert "\n" not in g.cell("a\nb")


def test_a_backslash_is_escaped_before_the_pipe_so_it_cannot_undo_it():
    assert g.cell(r"a\|b") == r"a\\\|b"


def test_an_ordinary_name_is_left_exactly_as_it_is():
    assert g.cell("checkout-availability") == "checkout-availability"
