"""Grok Bot tiered pricing and Paystack verification."""

import json
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
BOI = ROOT / "app" / "boi-rsu"
sys.path.insert(0, str(BOI))
sys.path.insert(0, str(ROOT))

# Keep tests off a real database and Paystack account.
os.environ.pop("DATABASE_URL", None)
os.environ.pop("POSTGRES_URL", None)
os.environ["PAYSTACK_SECRET_KEY"] = "sk_test_grokbot"


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    """Isolate the JSON payment ledger and student store."""
    import boirsu
    import grokbot_payments as gp

    students_dir = tmp_path / "students"
    students_dir.mkdir()
    monkeypatch.setattr(boirsu, "STUDENTS_DIR", students_dir)
    monkeypatch.setattr(boirsu, "db", None)
    monkeypatch.setattr(gp, "_use_postgres", lambda: False)
    monkeypatch.setattr(gp, "_payments_file_path", lambda: str(students_dir / "grokbot_payments.json"))
    gp._ensured = True
    return students_dir


@pytest.fixture
def client(ledger):
    from api_server import app
    app.config["TESTING"] = True
    return app.test_client()


def _seed_payments(ledger, n, amount=10000, tier="early_bird"):
    rows = []
    for i in range(n):
        rows.append({
            "id": i + 1,
            "email": f"seed{i}@example.com",
            "paystack_reference": f"SEED-{i}",
            "amount_ngn": amount,
            "tier": tier,
            "verified_at": "2026-12-20T00:00:00",
        })
    (ledger / "grokbot_payments.json").write_text(json.dumps(rows), encoding="utf-8")


def _paystack_ok(monkeypatch, *, amount=1_000_000, currency="NGN", status="success"):
    class _Resp:
        status_code = 200
        content = b"{}"

        def json(self):
            return {
                "status": True,
                "data": {
                    "status": status,
                    "amount": amount,
                    "currency": currency,
                    "reference": "REF-OK",
                    "customer": {"email": "ada@example.com"},
                },
            }

    monkeypatch.setattr(
        "grokbot_payments.requests.get",
        lambda *args, **kwargs: _Resp(),
    )


def test_price_before_any_payment(client):
    response = client.get("/api/grokbot/price")
    assert response.status_code == 200
    body = response.get_json()
    assert body == {
        "price": 10000,
        "regular_price": 50000,
        "currency": "NGN",
        "verified_count": 0,
        "early_bird_limit": 5,
        "early_bird_remaining": 5,
        "tier": "early_bird",
    }


def test_price_at_four_payments(client, ledger):
    _seed_payments(ledger, 4)
    body = client.get("/api/grokbot/price").get_json()
    assert body["price"] == 10000
    assert body["tier"] == "early_bird"
    assert body["verified_count"] == 4
    assert body["early_bird_remaining"] == 1


def test_price_at_five_or_more_payments(client, ledger):
    _seed_payments(ledger, 5)
    body = client.get("/api/grokbot/price").get_json()
    assert body["price"] == 15000
    assert body["tier"] == "standard"
    assert body["verified_count"] == 5
    assert body["early_bird_remaining"] == 0

    _seed_payments(ledger, 7, amount=15000, tier="standard")
    body = client.get("/api/grokbot/price").get_json()
    assert body["price"] == 15000
    assert body["verified_count"] == 7
    assert body["early_bird_remaining"] == 0


def test_verify_rejects_missing_reference(client):
    response = client.post("/api/grokbot/verify", json={"email": "ada@example.com"})
    assert response.status_code == 400
    body = response.get_json()
    assert body["verified"] is False
    assert "reference" in body["error"]


def test_verify_rejects_missing_email(client):
    response = client.post("/api/grokbot/verify", json={"reference": "REF-1"})
    assert response.status_code == 400
    assert response.get_json()["verified"] is False


def test_verify_rejects_failed_paystack_status(client, monkeypatch, ledger):
    _paystack_ok(monkeypatch, status="failed")
    response = client.post(
        "/api/grokbot/verify",
        json={"reference": "REF-FAIL", "email": "ada@example.com", "full_name": "Ada"},
    )
    assert response.status_code == 402
    body = response.get_json()
    assert body["verified"] is False
    assert "failed" in body["error"]
    assert not (ledger / "grokbot_payments.json").exists()
    students = ledger / "students.json"
    if students.exists():
        stored = json.loads(students.read_text(encoding="utf-8"))
        assert not any(s.get("payment_status") == "paid" for s in stored.values())


def test_verify_rejects_wrong_currency(client, monkeypatch, ledger):
    _paystack_ok(monkeypatch, currency="USD")
    response = client.post(
        "/api/grokbot/verify",
        json={"reference": "REF-USD", "email": "ada@example.com"},
    )
    assert response.status_code == 402
    assert response.get_json()["verified"] is False
    assert "NGN" in response.get_json()["error"]
    assert not (ledger / "grokbot_payments.json").exists()


def test_verify_rejects_underpayment(client, monkeypatch, ledger):
    # Old ₦5,000 admission fee must not unlock Grok Bot registration.
    _paystack_ok(monkeypatch, amount=500_000)
    response = client.post(
        "/api/grokbot/verify",
        json={"reference": "REF-SHORT", "email": "ada@example.com", "name": "Ada"},
    )
    assert response.status_code == 402
    body = response.get_json()
    assert body["verified"] is False
    assert "short" in body["error"]
    assert not (ledger / "grokbot_payments.json").exists()


def test_verify_success_records_course_and_paid_student(client, monkeypatch, ledger):
    _paystack_ok(monkeypatch, amount=1_000_000)
    response = client.post(
        "/api/grokbot/verify",
        json={
            "reference": "REF-OK",
            "email": "ada@example.com",
            "full_name": "Ada Lovelace",
            "phone": "08000000000",
            "education": "BSc",
            "password": "secret1",
        },
    )
    assert response.status_code == 200
    body = response.get_json()
    assert body["verified"] is True
    assert body["payment_status"] == "paid"
    assert body["amount"] == 10000
    assert body["tier"] == "early_bird"
    assert body["early_bird_remaining"] == 4
    assert body["reference"] == "REF-OK"
    assert body["course_name"] == "AI Income Mastery: Build Automated Cashflow"
    assert body["student"]["email"] == "ada@example.com"
    assert body["student"]["payment_status"] == "paid"
    assert body["student"]["course_name"] == "AI Income Mastery: Build Automated Cashflow"

    payments = json.loads((ledger / "grokbot_payments.json").read_text(encoding="utf-8"))
    assert len(payments) == 1
    assert payments[0]["paystack_reference"] == "REF-OK"
    assert payments[0]["amount_ngn"] == 10000

    students = json.loads((ledger / "students.json").read_text(encoding="utf-8"))
    student = next(iter(students.values()))
    assert student["course_name"] == "AI Income Mastery: Build Automated Cashflow"
    assert student["payment_status"] == "paid"
    assert student["qualification"] == "BSc"
    assert student.get("password_hash")
    assert "password" not in student or student.get("password") in (None, "")


def test_verify_rejects_duplicate_reference_replay(client, monkeypatch, ledger):
    _paystack_ok(monkeypatch, amount=1_000_000)
    first = client.post(
        "/api/grokbot/verify",
        json={"reference": "REF-OK", "email": "ada@example.com", "name": "Ada"},
    )
    assert first.status_code == 200

    replay = client.post(
        "/api/grokbot/verify",
        json={"reference": "REF-OK", "email": "other@example.com", "name": "Other"},
    )
    assert replay.status_code == 400
    body = replay.get_json()
    assert body["verified"] is False
    assert "already been used" in body["error"]

    payments = json.loads((ledger / "grokbot_payments.json").read_text(encoding="utf-8"))
    assert len(payments) == 1
    students = json.loads((ledger / "students.json").read_text(encoding="utf-8"))
    emails = {s.get("email") for s in students.values()}
    assert "other@example.com" not in emails


def test_standard_tier_requires_15000(client, monkeypatch, ledger):
    _seed_payments(ledger, 5)
    _paystack_ok(monkeypatch, amount=1_000_000)  # ₦10,000 after early bird closed
    response = client.post(
        "/api/grokbot/verify",
        json={"reference": "REF-LATE", "email": "late@example.com", "name": "Late"},
    )
    assert response.status_code == 402
    assert response.get_json()["verified"] is False

    _paystack_ok(monkeypatch, amount=1_500_000)
    ok = client.post(
        "/api/grokbot/verify",
        json={"reference": "REF-STD", "email": "late@example.com", "name": "Late"},
    )
    assert ok.status_code == 200
    body = ok.get_json()
    assert body["tier"] == "standard"
    assert body["amount"] == 15000
    assert body["early_bird_remaining"] == 0


def test_enroll_student_defaults_to_pending(ledger):
    import boirsu
    student = boirsu.enroll_student(
        "Chidi", "0801", "chidi@example.com", "ai-automation",
        extra_fields={"payment_status": "paid"},
    )
    assert student["payment_status"] == "pending"


def test_portal_sanitize_blocks_client_paid_flag():
    from api_server import _sanitize_student_portal_row

    inserted = _sanitize_student_portal_row(
        "students",
        {"email": "a@example.com", "payment_status": "paid", "name": "A"},
        writing_new=True,
    )
    assert inserted["payment_status"] == "pending"

    updated = _sanitize_student_portal_row(
        "students",
        {"payment_status": "paid", "name": "A"},
        writing_new=False,
    )
    assert "payment_status" not in updated

    other = _sanitize_student_portal_row(
        "teachers", {"payment_status": "paid"}, writing_new=True
    )
    assert other["payment_status"] == "paid"
