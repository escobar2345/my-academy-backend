"""The production router must answer on Vercel, not only under `python deploy_server.py`."""

import os

# Keep the in-memory classroom. A DATABASE_URL in the environment would try
# to open Postgres during the first live event.
os.environ.pop("DATABASE_URL", None)
os.environ.pop("POSTGRES_URL", None)

from wsgi import app


def test_opening_the_host_does_not_500_without_a_frontend_build():
    response = app.test_client().get("/")
    assert response.status_code == 200
    body = response.get_json()
    assert body["ok"] is True
    assert "api_server" in body["mounted"]


def test_health_endpoints():
    client = app.test_client()
    healthz = client.get("/healthz")
    assert healthz.status_code == 200
    assert healthz.get_json()["service"] == "boi-rsu-production"

    health = client.get("/health")
    assert health.status_code == 200
    assert health.get_json()["status"] == "ok"


def test_jobs_route_is_served_by_the_api_server():
    os.environ.pop("NVIDIA_API_KEY", None)
    os.environ.pop("APIFY_TOKEN", None)
    response = app.test_client().get("/api/jobs")
    # The main app has no /api/jobs route. Falling through used to 404 in
    # production even though api_server.py defined the handler.
    assert response.status_code != 404
    body = response.get_json()
    assert "jobs" in body


def test_realtime_stream_probe_returns_a_connected_event():
    response = app.test_client().get("/api/stream?once=1")
    assert response.status_code == 200
    assert response.mimetype == "text/event-stream"
    assert b"connected" in response.data
    assert b"retry:" in response.data


def test_classroom_join_chat_and_snapshot():
    client = app.test_client()
    joined = client.post(
        "/api/classroom/join",
        json={"name": "Ada", "course": "frontend-developer"},
    )
    assert joined.status_code == 200
    pid = joined.get_json()["you"]["id"]

    said = client.post(
        "/api/classroom/say",
        json={"course": "frontend-developer", "pid": pid, "text": "hello class"},
    )
    assert said.status_code == 200

    state = client.get("/api/classroom/state?course=frontend-developer")
    assert state.status_code == 200
    payload = state.get_json()
    assert payload["count"] == 1
    assert any(message.get("text") == "hello class" for message in payload["messages"])


def test_auth_routes_are_not_swallowed_by_the_main_app():
    response = app.test_client().post("/api/auth/parent", json={})
    assert response.status_code == 400
    assert "tracking" in response.get_json()["error"].lower()


def test_boirsu_courses_still_mount_on_the_main_app():
    response = app.test_client().get("/api/boirsu/courses")
    assert response.status_code == 200
    assert response.get_json()["success"] is True


def test_grokbot_price_is_served_by_the_production_router():
    response = app.test_client().get("/api/grokbot/price")
    assert response.status_code == 200
    body = response.get_json()
    assert body["currency"] == "NGN"
    assert body["regular_price"] == 50000
    assert body["early_bird_limit"] == 5
    assert "price" in body
    assert "tier" in body
