"""Error budget deploy gate.

Asks Prometheus how much of each SLO's 30-day error budget is left. If any budget
is used up, feature deploys stop until reliability recovers.

Below 25% budget left (--warn-below) the deploy still goes out, with a warning, so
the team hears about it before deploys stop.

Exit codes: 0 deploy, 1 blocked, 2 could not decide (Prometheus unreachable or no
SLO data). Code 2 also blocks: the gate fails closed.

A hotfix may still go out while the budget is spent, because a reliability fix is
exactly what a spent budget calls for. It needs --hotfix with a written reason, and
the override is recorded in the report and the job summary for later review, together
with who ran it and which commit went out.

    python -m gate.budget_gate --prometheus http://127.0.0.1:9090 --service checkout
"""

from __future__ import annotations

import argparse
import http.client
import json
import math
import os
import sys
import urllib.parse
import urllib.request
from dataclasses import dataclass

QUERY = 'slo:period_error_budget_remaining:ratio{{sloth_service="{service}"}}'
# Every SLO Sloth knows about, so a missing budget is noticed rather than skipped.
OBJECTIVES = 'slo:objective:ratio{{sloth_service="{service}"}}'


def label(value: str) -> str:
    """A value going inside the quotes of a PromQL selector.

    A quote in --service closed the string early and the rest ran as PromQL. Adding
    "or vector(1)" that way gave the gate a healthy-looking budget to approve, for a
    service that does not exist.
    """
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


ALLOW, BLOCK, UNKNOWN = 0, 1, 2
# What counts as running low on budget. Shared with the SLO report, which calls an
# SLO "low" in its state column: two numbers for one idea drift apart unnoticed.
LOW_BUDGET = 0.25


@dataclass(frozen=True)
class Budget:
    slo: str
    remaining: float  # 1.0 = untouched, 0 = used up, below 0 = SLO broken this period


@dataclass(frozen=True)
class Override:
    """Who deployed on a spent budget, why, and what went out."""

    who: str
    reason: str
    ref: str | None = None
    blocked_reason: str = ""

    def line(self) -> str:
        what = f" ({short(self.ref)})" if self.ref else ""
        return (
            f"HOTFIX OVERRIDE by {self.who}{what}: {self.reason}. "
            f"Gate said: {self.blocked_reason}"
        )


def cell(text: str) -> str:
    """A value going into a Markdown table cell.

    SLO names come from Prometheus labels, which this tool does not control. A pipe in
    one ended the cell early, so the row grew a column, and a Markdown renderer lines
    the rest of that row up under the wrong headings without complaining.
    """
    return str(text).replace("\\", "\\\\").replace("|", "\\|").replace("\n", " ")


def short(ref: str) -> str:
    """A 40-character commit hash is noise in a report; 7 characters identify it."""
    is_hash = len(ref) == 40 and all(c in "0123456789abcdef" for c in ref.lower())
    return ref[:7] if is_hash else ref


@dataclass(frozen=True)
class Decision:
    code: int
    budgets: tuple[Budget, ...]
    reason: str
    low: tuple[str, ...] = ()  # SLOs still allowed, but close to running out
    override: Override | None = None  # set when a hotfix went out on a spent budget


def _query(prometheus: str, promql: str, timeout: float) -> list[dict]:
    url = f"{prometheus.rstrip('/')}/api/v1/query?" + urllib.parse.urlencode(
        {"query": promql}
    )
    if not url.startswith(("http://", "https://")):
        raise ValueError("Prometheus URL must start with http:// or https://")
    # Everything that can go wrong here has to come out as something main() catches. A
    # traceback exits 1, and 1 means the budget is spent, so a proxy's login page or a
    # connection dropped half way was reported as an SLO problem.
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:  # noqa: S310 (scheme checked above)
            body = json.load(resp)
    except http.client.HTTPException as exc:
        raise RuntimeError(f"the reply was cut short ({exc!r})") from exc
    if not isinstance(body, dict):
        raise RuntimeError("the reply was not a Prometheus answer. Is the URL right?")
    if body.get("status") != "success":
        raise RuntimeError(f"Prometheus query failed: {body.get('error', body)}")
    data = body.get("data")
    if not isinstance(data, dict) or not isinstance(data.get("result"), list):
        raise RuntimeError("the reply had no query result in it. Is the URL right?")
    return data["result"]


def worse(a: float | None, b: float) -> float:
    """The lower of two readings of one SLO, or NaN if either has no data.

    Prometheus returns one series per label set, so a service running in two clusters or
    two namespaces has two for each SLO. They were keyed by name and the last one read
    won: a healthy copy could hide a spent one, and the gate said deploy.
    """
    if a is None:
        return b
    return math.nan if math.isnan(a) or math.isnan(b) else min(a, b)


def fetch_budgets(prometheus: str, service: str, timeout: float = 10.0) -> list[Budget]:
    """Reads the remaining budget for every SLO of a service from Prometheus.

    An SLO that has an objective but no budget yet comes back as NaN, so the gate
    fails closed on it instead of quietly judging the deploy on the other SLOs.
    """
    budgets: dict[str, float] = {}
    for r in _query(prometheus, QUERY.format(service=label(service)), timeout):
        name = r["metric"].get("sloth_slo", "?")
        budgets[name] = worse(budgets.get(name), float(r["value"][1]))
    for r in _query(prometheus, OBJECTIVES.format(service=label(service)), timeout):
        budgets.setdefault(r["metric"].get("sloth_slo", "?"), math.nan)
    return [Budget(slo, left) for slo, left in budgets.items()]


def decide(
    budgets: list[Budget], min_remaining: float = 0.0, warn_below: float = LOW_BUDGET
) -> Decision:
    """Blocks when any SLO has no more than min_remaining of its budget left, and
    flags SLOs under warn_below, so the team hears about it before deploys stop."""
    budgets = sorted(budgets, key=lambda b: b.slo)
    if not budgets:
        return Decision(
            UNKNOWN,
            (),
            "No SLO data in Prometheus, so the gate cannot tell if a deploy is safe.",
        )
    # Before the check for missing data. One spent budget settles it whatever the others
    # say, and answering "cannot judge" instead refused the hotfix override that a spent
    # budget is meant to allow, in the middle of the outage that spent it.
    spent = [b for b in budgets if b.remaining <= min_remaining]
    if spent:
        names = ", ".join(b.slo for b in spent)
        return Decision(
            BLOCK,
            tuple(budgets),
            f"Error budget exhausted for: {names}. Only reliability fixes may deploy.",
        )
    # NaN means the SLO exists but has no traffic in the window yet.
    if any(math.isnan(b.remaining) for b in budgets):
        return Decision(
            UNKNOWN,
            tuple(budgets),
            "An SLO has no budget data yet, so the gate cannot judge the deploy.",
        )
    low = tuple(b.slo for b in budgets if b.remaining < warn_below)
    if low:
        return Decision(
            ALLOW,
            tuple(budgets),
            f"Every SLO has error budget left, but it is running low for: "
            f"{', '.join(low)}. Ship carefully and favor reliability work.",
            low,
        )
    return Decision(ALLOW, tuple(budgets), "Every SLO has error budget left.")


def apply_hotfix(
    decision: Decision, reason: str | None, who: str, ref: str | None = None
) -> Decision:
    """Let a blocked hotfix through, only with a reason, recording who and what.

    A hotfix overrides a spent budget and nothing else. When the gate could not reach
    Prometheus it has not judged anything, so there is no judgement to override: letting
    a hotfix through there turns the documented fail-closed behaviour into fail-open,
    reachable by anyone who passes --hotfix, and the report said "allowed while the
    budget is spent" about a budget that was never read.
    """
    if reason is None:
        return decision
    if decision.code != BLOCK:
        if decision.code == UNKNOWN:
            # Saying nothing left the person who passed --hotfix during an incident to
            # work out for themselves why their override had no effect. It had none for
            # a good reason, and the reason belongs in the output.
            return Decision(
                decision.code,
                decision.budgets,
                decision.reason
                + " A hotfix override cannot apply here: it overrides a spent budget,"
                " and no budget was read. Fix the Prometheus connection, or deploy"
                " without the gate and say so.",
            )
        return decision
    # One line. The reason is typed into a form or passed by a script, and it goes into
    # a log GitHub reads for commands: a second line starting "::error::" was obeyed.
    reason = " ".join(reason.split())
    if len(reason) < 10:
        return Decision(
            decision.code,
            decision.budgets,
            decision.reason + " A hotfix override needs a reason of 10+ characters.",
        )
    override = Override(who, reason, ref or None, decision.reason)
    return Decision(ALLOW, decision.budgets, override.line(), override=override)


def report(decision: Decision) -> str:
    """A short Markdown report, for the terminal and the GitHub Actions job summary."""
    verdict = {
        ALLOW: "✅ Deploy allowed",
        BLOCK: "⛔ Deploy blocked",
        UNKNOWN: "⚠️ Deploy blocked (no data)",
    }[decision.code]
    if decision.override:
        verdict = "🚑 Hotfix allowed while the budget is spent"
    elif decision.low:
        verdict = "🟡 Deploy allowed, budget running low"
    lines = [f"### {verdict}", "", decision.reason, ""]
    if decision.budgets:
        lines += ["| SLO | Error budget left |", "|---|---|"]
        lines += [f"| {cell(b.slo)} | {share(b.remaining)} |" for b in decision.budgets]
    return "\n".join(lines) + "\n"


def share(left: float) -> str:
    """A budget as a person would read it. -Inf is what Prometheus returns when the
    objective is 100%: the budget is zero, so any failure overspends it entirely."""
    if math.isnan(left):
        return "no data"
    return f"{left:.1%}" if math.isfinite(left) else "none (objective is 100%)"


def as_json(decision: Decision) -> str:
    """The decision for other tools: a pipeline step, a chat bot, a dashboard."""
    return json.dumps(
        {
            "decision": {ALLOW: "allow", BLOCK: "block", UNKNOWN: "unknown"}[
                decision.code
            ],
            "exit_code": decision.code,
            "hotfix": decision.override is not None,
            "reason": decision.reason,
            "override": decision.override
            and {
                "who": decision.override.who,
                "reason": decision.override.reason,
                "ref": decision.override.ref,
                "blocked_reason": decision.override.blocked_reason,
            },
            # NaN (no data yet) and -Inf are not valid JSON, so they become null. The
            # decision beside them says which it was.
            "budget_left": {
                b.slo: b.remaining if math.isfinite(b.remaining) else None
                for b in decision.budgets
            },
            "running_low": list(decision.low),
        },
        allow_nan=False,
    )


def write_summary(text: str) -> None:
    """Best effort. A job summary that cannot be written must not change the verdict.

    The exit code is the whole point of this tool, and it is set after this runs. An
    unwritable GITHUB_STEP_SUMMARY raised here, so a deploy the gate had already allowed
    ended on a traceback and exited non-zero, which the pipeline reads as a block.
    """
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write(text + "\n")
    except OSError as exc:
        print(f"Could not write the job summary: {exc}", file=sys.stderr)


def annotate(level: str, title: str, message: str) -> None:
    """A GitHub Actions annotation. % and line breaks are escaped, or the message would
    stop at the first one and the rest be read as log output, or as another command."""
    for raw, escaped in (("%", "%25"), ("\r", "%0D"), ("\n", "%0A")):
        message = message.replace(raw, escaped)
    print(f"::{level} title={title}::{message}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Block feature deploys when an SLO's error budget is used up."
    )
    parser.add_argument(
        "--prometheus",
        default=os.environ.get("PROMETHEUS_URL", "http://127.0.0.1:9090"),
    )
    parser.add_argument("--service", default="checkout")
    parser.add_argument(
        "--min-remaining",
        type=float,
        default=0.0,
        help="Block at or below this share of budget left (default 0)",
    )
    parser.add_argument(
        "--warn-below",
        type=float,
        default=LOW_BUDGET,
        help="Warn, but still allow, below this share of budget left "
        f"(default {LOW_BUDGET})",
    )
    parser.add_argument(
        "--hotfix",
        metavar="REASON",
        default=os.environ.get("HOTFIX_REASON") or None,
        help="Deploy anyway because this is a reliability fix; the reason is recorded",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print the decision as JSON instead of Markdown (the job summary stays)",
    )
    parser.add_argument(
        "--ref",
        default=os.environ.get("GITHUB_SHA") or os.environ.get("GIT_COMMIT") or None,
        help="What is being deployed, recorded with an override (default: $GITHUB_SHA)",
    )
    args = parser.parse_args(argv)
    # Both options are shares of a budget. Out-of-range values were taken at face
    # value, so --min-remaining 1.5 blocked every deploy and --warn-below 2 called
    # every SLO low, each looking like a reliability problem rather than a typo.
    for name, value in (
        ("--min-remaining", args.min_remaining),
        ("--warn-below", args.warn_below),
    ):
        if math.isnan(value) or not 0.0 <= value <= 1.0:
            parser.error(f"{name} is a share of the budget from 0 to 1, not {value}")
    if args.warn_below <= args.min_remaining:
        parser.error(
            "--warn-below must be above --min-remaining, or nothing can ever warn"
        )
    who = os.environ.get("GITHUB_ACTOR") or os.environ.get("USER") or "unknown"

    try:
        decision = decide(
            fetch_budgets(args.prometheus, args.service),
            args.min_remaining,
            args.warn_below,
        )
    except (OSError, RuntimeError, ValueError, KeyError) as exc:
        decision = Decision(
            UNKNOWN, (), f"Could not read the error budget from Prometheus: {exc}"
        )
    decision = apply_hotfix(decision, args.hotfix, who, args.ref)

    text = report(decision)
    print(as_json(decision) if args.json else text)
    write_summary(text)
    # Not under --json. An annotation is a line of plain text, and printing one after
    # the document leaves stdout something json.loads cannot read. --json exists to be
    # piped into another tool, and GITHUB_ACTIONS is always true inside a workflow, so
    # this broke every JSON caller in CI while working perfectly on a laptop.
    if os.environ.get("GITHUB_ACTIONS") == "true" and not args.json:
        # Annotations sit at the top of the run, where someone scanning a red pipeline
        # looks first. Only the warning existed, so the least serious outcome was the
        # one that got surfaced and a blocked deploy had to be found in the log.
        if decision.code == BLOCK:
            annotate("error", "Deploy blocked", decision.reason)
        elif decision.code == UNKNOWN:
            annotate("error", "Deploy blocked%2C no budget data", decision.reason)
        elif decision.override:
            annotate("notice", "Hotfix override", decision.reason)
        elif decision.low:
            annotate("warning", "Error budget running low", decision.reason)
    return decision.code


if __name__ == "__main__":
    sys.exit(main())
