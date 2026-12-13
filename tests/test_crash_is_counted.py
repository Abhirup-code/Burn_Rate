"""A handler that raises is still a failed request, and the SLI is built on
these counters."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import create_app


def count(client: TestClient, code: str, route: str) -> float:
    key = f'http_requests_total{{code="{code}",method="GET",route="{route}"}}'
    return series(client).get(key, 0.0)


def series(client: TestClient) -> dict[str, float]:
    found = {}
    for line in client.get("/metrics").text.splitlines():
        if line.startswith("http_requests_total{"):
            labels, _, value = line.partition(" ")
            found[labels] = float(value)
    return found


@pytest.fixture
def app_with_a_bug():
    app = create_app(chaos_token="t", seed=1)

    @app.get("/boom")
    async def boom():
        raise RuntimeError("a real bug, not an HTTPException")

    return app


def test_a_crashed_request_is_counted_as_a_server_error(app_with_a_bug):
    client = TestClient(app_with_a_bug, raise_server_exceptions=False)
    assert client.get("/boom").status_code == 500
    assert count(client, "500", "/boom") == 1.0


def test_a_crash_in_checkout_reaches_the_availability_sli(monkeypatch, app_with_a_bug):
    """The outage this repo exists to catch: checkout failing for a reason
    nobody injected."""
    import random

    client = TestClient(app_with_a_bug, raise_server_exceptions=False)
    client.put(
        "/chaos", headers={"Authorization": "Bearer t"}, json={"error_rate": 0.5}
    )
    monkeypatch.setattr(
        random.Random, "random", lambda self: (_ for _ in ()).throw(RuntimeError("bug"))
    )
    for _ in range(3):
        assert client.get("/checkout").status_code == 500
    monkeypatch.undo()
    assert count(client, "500", "/checkout") == 3.0
    assert count(client, "200", "/checkout") == 0.0


def test_a_crashed_request_is_timed_too(app_with_a_bug):
    """Otherwise the latency SLI quietly counts a total that excludes the failures."""
    client = TestClient(app_with_a_bug, raise_server_exceptions=False)
    client.get("/boom")
    body = client.get("/metrics").text
    assert 'http_request_duration_seconds_count{method="GET",route="/boom"} 1.0' in body


def test_the_exception_still_reaches_the_client_as_a_500(app_with_a_bug):
    """Counting it must not swallow it: the caller still has to be told."""
    client = TestClient(app_with_a_bug, raise_server_exceptions=True)
    with pytest.raises(RuntimeError, match="a real bug"):
        client.get("/boom")


def test_metrics_and_healthz_stay_out_of_the_numbers(app_with_a_bug):
    client = TestClient(app_with_a_bug, raise_server_exceptions=False)
    client.get("/healthz")
    client.get("/metrics")
    assert not any("/healthz" in k or "/metrics" in k for k in series(client))


def test_an_ordinary_request_is_counted_exactly_once(app_with_a_bug):
    client = TestClient(app_with_a_bug, raise_server_exceptions=False)
    client.get("/checkout")
    assert count(client, "200", "/checkout") == 1.0
