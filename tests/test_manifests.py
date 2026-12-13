"""Promises the manifests make about the lab, checked rather than trusted."""

from __future__ import annotations

from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")

K8S = Path(__file__).resolve().parents[1] / "deploy" / "k8s"


def documents() -> list[dict]:
    """Every manifest in deploy/k8s, found by reading them rather than by guessing
    which file a resource lives in."""
    found = []
    for path in sorted(K8S.rglob("*.yaml")):
        with open(path, encoding="utf-8") as f:
            found += [d for d in yaml.safe_load_all(f) if d]
    return found


def deployment(name: str) -> dict:
    for doc in documents():
        if doc.get("kind") == "Deployment" and doc["metadata"]["name"] == name:
            return doc
    raise AssertionError(f"no Deployment named {name} anywhere in deploy/k8s")


def test_checkout_never_runs_two_pods_at_once():
    """The chaos switch is in memory, so the comment above replicas says every request
    has to reach the same pod. A rolling update at one replica works out to
    maxUnavailable 0 and maxSurge 1, which runs two of them for the whole rollout."""
    spec = deployment("checkout")["spec"]
    assert spec["replicas"] == 1
    assert spec.get("strategy", {}).get("type") == "Recreate"


def test_checkout_is_still_a_single_replica():
    assert deployment("checkout")["spec"]["replicas"] == 1


def test_the_chaos_token_comes_from_a_secret_and_is_not_written_down():
    container = deployment("checkout")["spec"]["template"]["spec"]["containers"][0]
    env = {e["name"]: e for e in container["env"]}
    assert "value" not in env["CHAOS_TOKEN"]
    assert env["CHAOS_TOKEN"]["valueFrom"]["secretKeyRef"]["name"] == "checkout-chaos"


def test_both_probes_set_their_own_timeout():
    """The default is one second, and a slow answer under load is not a dead process."""
    container = deployment("checkout")["spec"]["template"]["spec"]["containers"][0]
    for probe in ("readinessProbe", "livenessProbe"):
        assert container[probe]["timeoutSeconds"] >= 3, probe
