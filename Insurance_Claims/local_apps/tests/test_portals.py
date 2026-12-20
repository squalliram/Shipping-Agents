from concurrent.futures import ThreadPoolExecutor
from unittest.mock import AsyncMock

import pytest
from adjuster_portal.app import app as adjuster_app
from claims_core import decisions, policies
from claims_core.evidence import load_photo, save_customer_photo
from client_portal import runner_service
from client_portal.app import app as client_app
from fastapi.testclient import TestClient

JPEG = b"\xff\xd8\xff\xe0photo"


def pending_claim(store, claim_id="CLM-1"):
    store.collection("escalations").document(claim_id).set(
        {
            "claim_id": claim_id,
            "status": "pending_review",
            "policy_number": "POL-1",
            "policy": {"policyholder_name": "Alex", "coverage": {"limits": 5000}},
            "priority_result": {"priority": "medium"},
            "recommendation": {"recommended_action": "approve"},
            "queued_at": "2026-09-01T00:00:00+00:00",
        }
    )


def test_adjuster_queue_decision_and_history(local_store):
    pending_claim(local_store)
    client = TestClient(adjuster_app)
    assert client.get("/").status_code == 200
    assert (
        client.get("/api/queue", params={"q": "Alex", "priority": "medium"}).json()[0]["claim_id"]
        == "CLM-1"
    )
    assert client.get("/api/queue", params={"priority": "high"}).json() == []
    assert (
        client.post(
            "/api/claims/CLM-1/decision", json={"action": "approve", "amount": 6000}
        ).status_code
        == 400
    )
    assert local_store.collection("claims_log").list_all() == {}

    response = client.post(
        "/api/claims/CLM-1/decision", json={"action": "deny", "reason": "Excluded use"}
    )
    assert response.status_code == 200
    assert response.json()["override_reason"] == "Excluded use"
    assert client.get("/api/queue").json() == []
    assert client.get("/api/claims/CLM-1").json()["is_resolved"] is True
    assert len(client.get("/api/history", params={"override_only": True}).json()) == 1
    assert client.post("/api/claims/CLM-1/decision", json={"action": "deny"}).status_code == 409
    assert client.get("/api/claims/missing").status_code == 404
    assert response.headers["cache-control"] == "no-store"


def test_two_adjusters_cannot_resolve_the_same_claim(local_store):
    pending_claim(local_store)

    def decide(action):
        try:
            return decisions.submit_decision("CLM-1", action, 1000, "Reviewed")
        except decisions.ClaimAlreadyResolved:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(decide, ["approve", "deny"]))
    assert sum(outcome is not None for outcome in outcomes) == 1
    winner = next(outcome for outcome in outcomes if outcome is not None)
    assert local_store.collection("claims_log").document("CLM-1").get().to_dict() == winner
    claim = local_store.collection("escalations").document("CLM-1").get().to_dict()
    assert claim["resolved_at"] == winner["logged_at"]


@pytest.fixture
def policy_input():
    return dict(
        policyholder_name="  Alex  ",
        vin="1hgcm82633a004352",
        listed_drivers=[" Alex "],
        collision=True,
        comprehensive=True,
        deductible=500,
        limits=10000,
        effective_date="2026-01-01",
        expiration_date="2027-01-01",
        exclusions=["racing"],
    )


def test_policy_create_and_duplicate_protection(local_store, policy_input, monkeypatch):
    fixed_id = type("FixedID", (), {"hex": "abcdef01"})()
    monkeypatch.setattr(policies.uuid, "uuid4", lambda: fixed_id)
    client = TestClient(adjuster_app)
    response = client.post("/api/policies", json=policy_input)
    assert response.status_code == 200
    created = response.json()
    assert created["policyholder_name"] == "Alex"
    assert created["vin"] == "1HGCM82633A004352"
    assert client.post("/api/policies", json=policy_input).status_code == 409
    assert client.get("/api/policies").json() == [created]


@pytest.mark.parametrize(
    "changes",
    [
        {"limits": float("inf")},
        {"deductible": float("nan")},
        {"effective_date": "not-a-date"},
        {"expiration_date": "2025-01-01"},
        {"exclusions": ["unknown"]},
    ],
)
def test_invalid_policy_never_writes(local_store, policy_input, changes):
    with pytest.raises(policies.PolicyValidationError):
        policies.create_policy(**(policy_input | changes))
    assert local_store.collection("policies").list_all() == {}


def test_customer_chat_upload_and_local_session_expiry(local_store, monkeypatch):
    start = AsyncMock(return_value="session-1")
    turn = AsyncMock(
        side_effect=[
            runner_service._empty_result() | {"reply_text": "How can I help?"},
            runner_service._empty_result() | {"reply_text": "Received.", "claim_id": "CLM-1"},
        ]
    )
    monkeypatch.setattr(runner_service, "start_session", start)
    monkeypatch.setattr(runner_service, "send_turn", turn)
    client = TestClient(client_app)
    assert client.get("/").status_code == 200
    response = client.post("/api/session", json={"policy_number": "POL-1"})
    assert response.json()["session_id"] == "session-1"
    response = client.post(
        "/api/session/session-1/message",
        data={"text": "Damage"},
        files={"images": ("damage.jpg", JPEG, "image/jpeg")},
    )
    assert response.status_code == 200
    assert response.json()["claim_id"] == "CLM-1"
    photo_ref = turn.await_args.args[3][0][0]
    assert load_photo(photo_ref) == JPEG
    history = client.get("/api/session/session-1/history").json()
    assert [entry["role"] for entry in history["transcript"]] == [
        "assistant",
        "customer",
        "assistant",
    ]
    assert "user_id" not in history and "local_instance" not in history
    monkeypatch.setattr(runner_service, "LOCAL_SESSION_INSTANCE", "restarted")
    assert client.get("/api/session/session-1/history").status_code == 404


def test_vertex_history_survives_local_restart(local_store, monkeypatch):
    monkeypatch.setenv("AGENT_BACKEND", "vertex")
    local_store.collection("client_sessions").document("session-1").set(
        {
            "backend": "vertex",
            "user_id": "u",
            "local_instance": "previous-process",
            "transcript": [],
        }
    )
    assert TestClient(client_app).get("/api/session/session-1/history").status_code == 200
    monkeypatch.setenv("AGENT_BACKEND", "local")
    assert TestClient(client_app).get("/api/session/session-1/history").status_code == 404


def test_missing_or_invalid_historical_photos_return_404(local_store, tmp_path):
    pending_claim(local_store)
    local_store.collection("escalations").document("CLM-1").set(
        {
            "evidence": {
                "photo_refs": [str(tmp_path / "photos/missing.jpg"), "/outside/data/photo.jpg"]
            }
        },
        merge=True,
    )
    client = TestClient(adjuster_app)
    assert client.get("/api/claims/CLM-1/photos/0").status_code == 404
    assert client.get("/api/claims/CLM-1/photos/1").status_code == 404
    assert client.get("/api/claims/CLM-1/photos/2").status_code == 404


def test_photo_endpoint_serves_images_with_defensive_headers(local_store, tmp_path):
    ref = save_customer_photo("session-1", 0, JPEG, "image/jpeg")
    pending_claim(local_store)
    local_store.collection("escalations").document("CLM-1").set(
        {"evidence": {"photo_refs": [ref]}}, merge=True
    )
    client = TestClient(adjuster_app)
    response = client.get("/api/claims/CLM-1/photos/0")
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/jpeg"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert "sandbox" in response.headers["content-security-policy"]

    # A legacy or tampered record pointing at an SVG is never served as active content.
    svg = local_store.collection("escalations").document("CLM-1")
    svg_path = tmp_path / "photos" / "session-1" / "evil.svg"
    svg_path.write_bytes(b"<svg><script>alert(1)</script></svg>")
    svg.set({"evidence": {"photo_refs": [str(svg_path)]}}, merge=True)
    response = client.get("/api/claims/CLM-1/photos/0")
    assert response.headers["content-type"] == "application/octet-stream"


def test_claim_detail_hides_storage_locations(local_store):
    pending_claim(local_store)
    local_store.collection("escalations").document("CLM-1").set(
        {
            "evidence": {
                "photo_refs": ["/Users/me/.local/data/photos/s/0.jpg", "gs://private/p/1.png"]
            }
        },
        merge=True,
    )
    body = TestClient(adjuster_app).get("/api/claims/CLM-1").json()
    assert body["evidence"]["photo_refs"] == ["photo-0", "photo-1"]


def test_policy_validation_limits(local_store, policy_input):
    client = TestClient(adjuster_app)
    for field, value in [
        ("vin", "short"),
        ("vin", "1HGCM82633A00435O"),  # contains the letter O
        ("limits", 10_000_001),
        ("deductible", 20_000),  # exceeds the 10,000 limit
    ]:
        assert client.post("/api/policies", json={**policy_input, field: value}).status_code == 400
    for field, value in [
        ("policyholder_name", "A" * 101),
        ("listed_drivers", ["Alex"] * 11),
        ("exclusions", ["racing"] * 11),
    ]:
        assert client.post("/api/policies", json={**policy_input, field: value}).status_code == 422
    too_long = client.post(
        "/api/claims/CLM-1/decision", json={"action": "deny", "reason": "x" * 2001}
    )
    assert too_long.status_code == 422


def test_customer_chat_rejects_oversized_input(local_store, monkeypatch):
    monkeypatch.setattr(runner_service, "start_session", AsyncMock(return_value="session-1"))
    monkeypatch.setattr(
        runner_service, "send_turn", AsyncMock(return_value=runner_service._empty_result())
    )
    client = TestClient(client_app)
    client.post("/api/session", json={"policy_number": "POL-1"})
    url = "/api/session/session-1/message"
    assert client.post(url, data={"text": "x" * 4001}).status_code == 413
    six = [("images", (f"{i}.jpg", JPEG, "image/jpeg")) for i in range(6)]
    assert client.post(url, data={"text": "hi"}, files=six).status_code == 413
    assert client.post("/api/session", json={"policy_number": "P" * 65}).status_code == 422
    svg = {"images": ("x.svg", b"<svg><script/></svg>", "image/svg+xml")}
    assert client.post(url, data={"text": "hi"}, files=svg).status_code == 400
    fake = {"images": ("x.jpg", b"<html>not a jpeg</html>", "image/jpeg")}
    assert client.post(url, data={"text": "hi"}, files=fake).status_code == 400

    state = local_store.collection("client_sessions").document("session-1").get().to_dict()
    state["photo_count"] = 20
    local_store.collection("client_sessions").document("session-1").set(state)
    one = {"images": ("1.jpg", JPEG, "image/jpeg")}
    assert client.post(url, data={"text": "hi"}, files=one).status_code == 413


def test_customer_chat_rate_limits_session_creation(local_store, monkeypatch):
    monkeypatch.setenv("CLIENT_SESSIONS_PER_MINUTE", "2")
    monkeypatch.setattr(runner_service, "start_session", AsyncMock(return_value="session-1"))
    monkeypatch.setattr(
        runner_service, "send_turn", AsyncMock(return_value=runner_service._empty_result())
    )
    client = TestClient(client_app)
    assert client.post("/api/session", json={}).status_code == 200
    assert client.post("/api/session", json={}).status_code == 200
    limited = client.post("/api/session", json={})
    assert limited.status_code == 429
    assert limited.headers["retry-after"] == "60"


def _start_chat_session(monkeypatch, send_turn):
    monkeypatch.setattr(runner_service, "start_session", AsyncMock(return_value="session-1"))
    monkeypatch.setattr(runner_service, "send_turn", send_turn)
    client = TestClient(client_app)
    assert client.post("/api/session", json={"policy_number": "POL-1"}).status_code == 200
    return client


def test_slow_request_cannot_restore_a_stale_photo_count(local_store, monkeypatch):
    sessions = local_store.collection("client_sessions")

    async def slow_turn(*args):
        # While this turn is in flight, another request reserves photo slots.
        sessions.document("session-1").set({"photo_count": 20}, merge=True)
        return runner_service._empty_result() | {"reply_text": "ok"}

    client = _start_chat_session(monkeypatch, slow_turn)
    assert client.post("/api/session/session-1/message", data={"text": "hello"}).status_code == 200
    assert sessions.document("session-1").get().to_dict()["photo_count"] == 20
    one = {"images": ("1.jpg", JPEG, "image/jpeg")}
    assert client.post("/api/session/session-1/message", files=one).status_code == 413


def test_concurrent_uploads_cannot_exceed_the_photo_quota(local_store, monkeypatch):
    from client_portal import routers

    monkeypatch.setattr(routers, "MAX_PHOTOS_PER_SESSION", 3)
    turn = AsyncMock(return_value=runner_service._empty_result() | {"reply_text": "ok"})
    client = _start_chat_session(monkeypatch, turn)

    def upload(_):
        files = {"images": ("1.jpg", JPEG, "image/jpeg")}
        return client.post("/api/session/session-1/message", files=files).status_code

    with ThreadPoolExecutor(max_workers=8) as pool:
        statuses = list(pool.map(upload, range(8)))
    assert sorted(statuses) == [200] * 3 + [413] * 5
    state = local_store.collection("client_sessions").document("session-1").get().to_dict()
    assert state["photo_count"] == 3
    # Every accepted photo got its own index, so none overwrote another.
    refs = {call.args[3][0][0] for call in turn.await_args_list if call.args[3]}
    assert len(refs) == 3


def test_rate_limiter_admits_exactly_the_limit_under_concurrency(monkeypatch):
    from types import SimpleNamespace

    from client_portal.rate_limit import RateLimiter
    from fastapi import HTTPException

    monkeypatch.setenv("TEST_LIMIT_PER_MINUTE", "5")
    limiter = RateLimiter("TEST_LIMIT_PER_MINUTE", 5)
    request = SimpleNamespace(client=SimpleNamespace(host="203.0.113.7"))

    def attempt(_):
        try:
            limiter(request)
            return True
        except HTTPException:
            return False

    with ThreadPoolExecutor(max_workers=32) as pool:
        results = list(pool.map(attempt, range(200)))
    assert results.count(True) == 5


def test_rejected_uploads_do_not_consume_photo_quota(local_store, monkeypatch):
    turn = AsyncMock(return_value=runner_service._empty_result() | {"reply_text": "ok"})
    client = _start_chat_session(monkeypatch, turn)
    sessions = local_store.collection("client_sessions")
    sessions.document("session-1").set({"photo_count": 19}, merge=True)
    url = "/api/session/session-1/message"

    bad = {"images": ("x.jpg", b"<html>not a jpeg</html>", "image/jpeg")}
    assert client.post(url, files=bad).status_code == 400
    # One good photo followed by a bad one: nothing in the batch is accepted or charged.
    mixed = [
        ("images", ("1.jpg", JPEG, "image/jpeg")),
        ("images", ("2.svg", b"<svg/>", "image/svg+xml")),
    ]
    assert client.post(url, files=mixed).status_code == 400
    assert sessions.document("session-1").get().to_dict()["photo_count"] == 19

    good = {"images": ("1.jpg", JPEG, "image/jpeg")}
    assert client.post(url, files=good).status_code == 200
    assert sessions.document("session-1").get().to_dict()["photo_count"] == 20
