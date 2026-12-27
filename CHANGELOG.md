# Changelog

All notable changes to Burn Rate are listed here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/).

## [Unreleased]

### Fixed
- When an SLO comes back as several series, one per cluster or namespace, the gate and the report
  use the worst one. The last one read won, so a healthy copy could hide a spent budget.
- A spent budget blocks as spent even when another SLO has no data. It came out as "cannot
  judge", which a hotfix cannot override, during the kind of outage hotfixes are for.
- A reply that is not from Prometheus, or is cut short, exits 2. It crashed, which exits 1 and
  reads as a spent budget.
- `--json` works when an objective is 100%. The budget left is -Inf there, which is not JSON.
- A hotfix reason is kept on one line, and annotations escape what they print, so a reason cannot
  add workflow commands to the job log.
- `--service` is escaped in PromQL, so a quote in it cannot change the query.
- `--hotfix` no longer overrides exit code 2. A hotfix overrides a spent error budget; code 2
  is the gate saying it could not reach Prometheus or found no SLO data, where there is no
  judgement to override. The documented fail-closed behaviour had become fail-open for anyone
  passing a ten-character reason, in the situation where the gate knows least, and the report
  then claimed a hotfix "while the budget is spent" about a budget it had never read.
- A job summary that cannot be written no longer blocks an allowed deploy. `write_summary` runs
  after the decision and raised out of `main`, so an allowed deploy ended on a traceback and
  exited non-zero, which a pipeline reads as a block. It is best effort now.
- `--min-remaining`, `--warn-below` and `--fail-below` are range checked. Any float was accepted,
  so `--min-remaining 1.5` blocked every deploy with "Error budget exhausted" and `--warn-below 2`
  marked every SLO as running low, each reading as a reliability problem rather than a typo in
  the pipeline. `--warn-below` must also sit above `--min-remaining`, since at or below it the
  warning can never be reached.
- A burn rate with no error budget to divide by is reported as no data rather than dropped. The
  table printed the same dash it prints for a window with no traffic, so an SLO whose budget rule
  had not loaded looked like a healthy one.
- "Budget gone in" says "under a minute" instead of flooring to "0m", which read as a budget
  already gone rather than one about to go, in the column someone checks during an incident.
- The liveness and readiness probes have an explicit three second timeout, and liveness now needs
  six consecutive failures rather than three. A liveness restart is expensive here beyond the
  usual: the chaos switch lives in memory, which is why the deployment is pinned to one replica,
  so a restart silently cancels a game day in progress and the budget simply stops burning.

### Added
- A blocked deploy is annotated on the workflow run. The only annotation was the yellow warning
  for a budget running low, so the least serious outcome was the one surfaced at the top of the
  run. A block and a no-data block are `::error`, a hotfix override is `::notice`.
- The SLO report writes its table to the GitHub Actions job summary. The end-to-end workflow was
  piping it in by hand, so a weekly cron or a `--fail-below` check had the table only in its log.

### Changed
- `LOW_BUDGET` is the single definition of a budget running low, shared by the report's "low"
  state and the gate's `--warn-below` default. One idea in two literals in two files was free to
  drift until the weekly table and the deploy gate disagreed about the same SLO.
- The two remaining `x != x` NaN checks are spelled `math.isnan`, finishing what 8a5db51 started.
- The gate and the report reach 100% line coverage. The only lines neither ran were Prometheus
  answering 200 with status "error" and the non-http URL check, which are the paths the
  fail-closed promise rests on.

## [0.1.0] - 2026-11-09

### Added
- A checkout service exposing request counts and a latency histogram whose buckets include the
  300 ms target, with a token-protected chaos switch that expires by itself.
- Availability and latency SLOs written once as code, turned into Prometheus recording rules and
  multi-window multi-burn-rate alerts by Sloth, with the generated rules checked for drift in CI.
- An error-budget deploy gate that blocks feature deploys on a spent budget, warns before it is
  spent, fails closed on missing data, and records a hotfix override with who, why and which commit.
- An SLO status report: budget left, burn rate per alert window, and when the budget runs out at
  that pace, as a table or as JSON.
- A game day drill on kind: real outage, real page, gate blocks, hotfix through, recovery, with a
  postmortem and runbooks.
