#!/usr/bin/env bash
# Turns the SLOs in slos/checkout.yaml into Prometheus rules with Sloth.
# Run it after editing the SLOs, then commit both files.
set -euo pipefail
cd "$(dirname "$0")/.."
command -v sloth >/dev/null || { echo "Missing sloth: brew install sloth, or see the README." >&2; exit 1; }
# Sloth's errors go to stderr, and sending them to /dev/null meant a bad SLO file
# failed with no output at all: set -e stopped the script before the echo below, so you
# got an exit code and a blank terminal. CI runs this to check the rules are in step
# with slos/checkout.yaml, and that job reported the same nothing.
sloth generate --input slos/checkout.yaml --out deploy/k8s/slo-rules.yaml
echo "Wrote deploy/k8s/slo-rules.yaml"
