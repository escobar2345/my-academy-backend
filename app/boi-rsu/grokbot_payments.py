# -*- coding: utf-8 -*-
"""
Grok Bot tiered pricing + Paystack verification for Lip Academy.

The AI Income Mastery: Build Automated Cashflow course itself is free. Students pay a discounted Grok Bot
price (regular ₦50,000):

  - first 5 verified rows in grokbot_payments -> ₦10,000 (early_bird)
  - every later verified payment              -> ₦15,000 (standard)

Price is counted from grokbot_payments, never from students.payment_status.
A Paystack reference can be recorded only once (UNIQUE), which blocks replay.
"""

from __future__ import annotations

import json
import os
import threading
from datetime import datetime

import requests
from flask import Blueprint, jsonify, request

REGULAR_PRICE_NGN = 50000
EARLY_BIRD_PRICE_NGN = 10000
STANDARD_PRICE_NGN = 15000
EARLY_BIRD_LIMIT = 5
CURRENCY = "NGN"
COURSE_NAME = "AI Income Mastery: Build Automated Cashflow"

# Fields a registration payload may carry. Anything else is ignored so a
# client cannot smuggle payment_status=paid through this endpoint.
_STUDENT_FIELD_ALIASES = {
    "full_name": "name",
    "fullname": "name",
    "name": "name",
    "phone": "phone",
    "email": "email",
    "education": "qualification",
    "qualification": "qualification",
    "field_study": "field_study",
    "fieldStudy": "field_study",
    "institution": "institution",
    "location": "location",
    "country": "country",
    "gender": "gender",
    "dob": "dob",
    "occupation": "occupation",
    "research": "research",
    "career_path": "career_path",
    "experience_level": "experience_level",
    "track": "track",
    "preferred_time": "preferred_time",
    "sponsor_id": "sponsor_id",
    "goals": "goals",
    "duration_months": "duration_months",
    "class_minutes": "class_minutes",
}

_file_lock = threading.Lock()
_ensured = False
_ensure_lock = threading.Lock()

grokbot_bp = Blueprint("grokbot", __name__)


def _paystack_secret():
    return (os.environ.get("PAYSTACK_SECRET_KEY") or "").strip()


def _use_postgres():
    """Use PostgreSQL only when a real database URL is configured.

    pgdb.py invents a localhost default for laptop use. Grok Bot payments
    must not silently write to that default during tests or on a machine
    with no database — they fall back to the local JSON ledger instead.
    """
    explicit = (
        os.environ.get("DATABASE_URL") or os.environ.get("POSTGRES_URL") or ""
    ).strip()
    if not explicit:
        return False
    try:
        import pgdb
        return bool(getattr(pgdb, "DATABASE_URL", "") or "")
    except Exception:
        return False


def _payments_file_path():
    try:
        import boirsu
        return os.path.join(str(boirsu.STUDENTS_DIR), "grokbot_payments.json")
    except Exception:
        here = os.path.dirname(os.path.abspath(__file__))
        return os.path.join(here, "students", "grokbot_payments.json")


def _file_load():
    path = _payments_file_path()
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _file_save(rows):
    path = _payments_file_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(rows, fh, indent=2, default=str)
    os.replace(tmp, path)


GROKBOT_PAYMENTS_DDL = """
CREATE TABLE IF NOT EXISTS grokbot_payments (
  id BIGSERIAL PRIMARY KEY,
  email TEXT NOT NULL,
  paystack_reference TEXT NOT NULL UNIQUE,
  amount_ngn INTEGER NOT NULL,
  tier TEXT NOT NULL,
  verified_at TIMESTAMP NOT NULL DEFAULT NOW()
)
"""


def ensure_table():
    """Create grokbot_payments if the startup schema apply has not run yet."""
    global _ensured
    if _ensured:
        return
    with _ensure_lock:
        if _ensured:
            return
        if _use_postgres():
            import pgdb
            pgdb.initialise()
            pgdb._run(GROKBOT_PAYMENTS_DDL, fetch=None)
            pgdb._run(
                "CREATE INDEX IF NOT EXISTS idx_grokbot_payments_email "
                "ON grokbot_payments(email)",
                fetch=None,
            )
        _ensured = True


def verified_count():
    """Number of server-verified Grok Bot payments."""
    ensure_table()
    if _use_postgres():
        import pgdb
        row = pgdb._run("SELECT COUNT(*)::int AS n FROM grokbot_payments", fetch="one")
        return int((row or {}).get("n") or 0)
    with _file_lock:
        return len(_file_load())


def price_payload(count=None):
    if count is None:
        count = verified_count()
    count = max(0, int(count))
    if count < EARLY_BIRD_LIMIT:
        price = EARLY_BIRD_PRICE_NGN
        tier = "early_bird"
        remaining = EARLY_BIRD_LIMIT - count
    else:
        price = STANDARD_PRICE_NGN
        tier = "standard"
        remaining = 0
    return {
        "price": price,
        "regular_price": REGULAR_PRICE_NGN,
        "currency": CURRENCY,
        "verified_count": count,
        "early_bird_limit": EARLY_BIRD_LIMIT,
        "early_bird_remaining": remaining,
        "tier": tier,
    }


def reference_used(reference):
    reference = str(reference or "").strip()
    if not reference:
        return False
    ensure_table()
    if _use_postgres():
        import pgdb
        row = pgdb._run(
            "SELECT 1 AS ok FROM grokbot_payments WHERE paystack_reference = %s LIMIT 1",
            (reference,),
            fetch="one",
        )
        return bool(row)
    with _file_lock:
        return any(str(r.get("paystack_reference") or "") == reference for r in _file_load())


def _required_price(count):
    """Public tier for `count` already-verified payments."""
    if int(count) < EARLY_BIRD_LIMIT:
        return EARLY_BIRD_PRICE_NGN, "early_bird"
    return STANDARD_PRICE_NGN, "standard"


def _accept_amount(count, amount_kobo):
    """
    Decide whether `amount_kobo` covers the current tier.

    Strict rule: after 5 verified payments the charge must be at least
    ₦15,000. Before that, ₦10,000 is enough. A ₦10,000 checkout that
    started while slot 5 was open is accepted only if fewer than 5
    payments are recorded when the lock is taken.
    """
    price, tier = _required_price(count)
    if int(amount_kobo) >= price * 100:
        # Paying the standard price during the early-bird window still
        # counts as an early-bird registration (the slot is consumed).
        return True, price, ("early_bird" if int(count) < EARLY_BIRD_LIMIT else "standard")
    return False, price, tier


def _verify_paystack(reference):
    secret = _paystack_secret()
    if not secret:
        return None, "PAYSTACK_SECRET_KEY not configured"
    try:
        response = requests.get(
            f"https://api.paystack.co/transaction/verify/{reference}",
            headers={"Authorization": f"Bearer {secret}"},
            timeout=20,
        )
        data = response.json() if response.content else {}
    except Exception as exc:
        return None, f"Paystack unreachable: {str(exc)[:120]}"
    if response.status_code != 200:
        return None, "Paystack could not verify this reference"
    payload = data.get("data") if isinstance(data, dict) else None
    if not isinstance(payload, dict):
        return None, "Paystack returned an unexpected response"
    return payload, None


def _underpay_error(amount_kobo, required_ngn):
    return (
        f"Amount paid (₦{int(amount_kobo) / 100:.0f}) is short of the "
        f"current Grok Bot price (₦{required_ngn})"
    )


def _record_payment_atomic(email, reference, amount_kobo):
    """
    Count verified payments and insert under one lock so two concurrent
    checkouts cannot both claim the last early-bird slot.

    The unique paystack_reference constraint rejects replay even if two
    requests pass the pre-check at the same time.
    """
    ensure_table()
    email = str(email or "").strip().lower()
    reference = str(reference or "").strip()
    amount_kobo = int(amount_kobo or 0)

    if _use_postgres():
        import pgdb
        pool = pgdb._get_pool()
        conn = pool.getconn()
        try:
            with conn.cursor() as cur:
                cur.execute("LOCK TABLE grokbot_payments IN EXCLUSIVE MODE")
                cur.execute(
                    "SELECT 1 FROM grokbot_payments WHERE paystack_reference = %s LIMIT 1",
                    (reference,),
                )
                if cur.fetchone():
                    conn.rollback()
                    return {"ok": False, "status": 400,
                            "error": "This payment reference has already been used"}
                cur.execute("SELECT COUNT(*) FROM grokbot_payments")
                count = int(cur.fetchone()[0] or 0)
                ok, required_ngn, tier = _accept_amount(count, amount_kobo)
                if not ok:
                    conn.rollback()
                    return {"ok": False, "status": 402,
                            "error": _underpay_error(amount_kobo, required_ngn)}
                amount_ngn = int(amount_kobo // 100)
                try:
                    cur.execute(
                        "INSERT INTO grokbot_payments "
                        "(email, paystack_reference, amount_ngn, tier, verified_at) "
                        "VALUES (%s, %s, %s, %s, NOW())",
                        (email, reference, amount_ngn, tier),
                    )
                except Exception as exc:
                    conn.rollback()
                    code = getattr(exc, "pgcode", "") or ""
                    if code == "23505" or "duplicate" in str(exc).lower():
                        return {"ok": False, "status": 400,
                                "error": "This payment reference has already been used"}
                    raise
            conn.commit()
            new_count = count + 1
            return {
                "ok": True,
                "amount_ngn": amount_ngn,
                "tier": tier,
                "verified_count": new_count,
                "early_bird_remaining": max(0, EARLY_BIRD_LIMIT - new_count),
            }
        except Exception:
            conn.rollback()
            raise
        finally:
            pool.putconn(conn)

    with _file_lock:
        rows = _file_load()
        if any(str(r.get("paystack_reference") or "") == reference for r in rows):
            return {"ok": False, "status": 400,
                    "error": "This payment reference has already been used"}
        count = len(rows)
        ok, required_ngn, tier = _accept_amount(count, amount_kobo)
        if not ok:
            return {"ok": False, "status": 402,
                    "error": _underpay_error(amount_kobo, required_ngn)}
        amount_ngn = int(amount_kobo // 100)
        rows.append({
            "id": len(rows) + 1,
            "email": email,
            "paystack_reference": reference,
            "amount_ngn": amount_ngn,
            "tier": tier,
            "verified_at": datetime.now().isoformat(timespec="seconds"),
        })
        _file_save(rows)
        new_count = count + 1
        return {
            "ok": True,
            "amount_ngn": amount_ngn,
            "tier": tier,
            "verified_count": new_count,
            "early_bird_remaining": max(0, EARLY_BIRD_LIMIT - new_count),
        }


def _student_fields_from_body(body):
    fields = {}
    for src, dest in _STUDENT_FIELD_ALIASES.items():
        if src not in body:
            continue
        value = body.get(src)
        if value in (None, "", []):
            continue
        if dest == "email":
            fields[dest] = str(value).strip().lower()
        elif dest == "sponsor_id":
            fields[dest] = str(value).strip().upper()
        elif dest == "goals" and isinstance(value, list):
            fields[dest] = value
        else:
            fields[dest] = value.strip() if isinstance(value, str) else value
    daily = body.get("preferred_daily_times") or body.get("daily_times")
    if isinstance(daily, dict):
        fields["preferred_daily_times"] = daily
    return fields


def _public_student(student):
    if not isinstance(student, dict):
        return None
    keys = (
        "student_id", "name", "email", "phone", "career_path", "course_name",
        "experience_level", "payment_status", "qualification",
    )
    return {k: student.get(k) for k in keys}


def save_paid_student(body, email):
    """Create or update the student as paid for AI Income Mastery: Build Automated Cashflow."""
    import boirsu

    email = str(email or "").strip().lower()
    fields = _student_fields_from_body(body or {})
    fields["email"] = email
    name = str(fields.get("name") or body.get("full_name") or body.get("name") or "").strip()
    if not name:
        name = email.split("@")[0] or "Student"

    students = boirsu.load_students()
    existing = next(
        (s for s in students.values()
         if str(s.get("email", "")).strip().lower() == email),
        None,
    )

    if existing:
        student = existing
        for key, value in fields.items():
            if key == "email":
                continue
            student[key] = value
        student["name"] = name or student.get("name")
        student["course_name"] = COURSE_NAME
        student["payment_status"] = "paid"
        if not student.get("career_path"):
            student["career_path"] = fields.get("career_path") or "ai-automation"
        students[student.get("student_id")] = student
        boirsu.save_students(students)
    else:
        extra = {k: v for k, v in fields.items()
                 if k not in ("name", "phone", "email", "career_path",
                              "experience_level", "course_name", "track",
                              "goals", "duration_months", "class_minutes",
                              "preferred_time", "preferred_daily_times")}
        extra["course_name"] = COURSE_NAME
        student = boirsu.enroll_student(
            name,
            str(fields.get("phone") or body.get("phone") or "").strip(),
            email,
            str(fields.get("career_path") or "ai-automation").strip() or "ai-automation",
            str(fields.get("experience_level") or "beginner").strip() or "beginner",
            course_name=COURSE_NAME,
            track=str(fields.get("track") or "").strip(),
            goals=fields.get("goals") or body.get("goals") or [],
            duration_months=fields.get("duration_months") or body.get("duration_months"),
            class_minutes=int(fields.get("class_minutes") or body.get("class_minutes") or 60),
            extra_fields=extra,
            preferred_time=str(fields.get("preferred_time") or body.get("preferred_time") or "").strip(),
            preferred_daily_times=fields.get("preferred_daily_times"),
            payment_status="paid",
            verified_payment=True,
        )
        if not student:
            raise RuntimeError("Could not save the student record after payment verification")
        # enroll_student may persist before course_name/payment_status settle
        # on older code paths; force the paid course record.
        students = boirsu.load_students()
        stored = students.get(student.get("student_id")) or student
        stored["course_name"] = COURSE_NAME
        stored["payment_status"] = "paid"
        stored["email"] = email
        students[stored.get("student_id")] = stored
        boirsu.save_students(students)
        student = stored

    password = str((body or {}).get("password") or "")
    if password:
        boirsu.set_student_password(student.get("student_id"), password)
        refreshed = boirsu.load_students().get(student.get("student_id"))
        if refreshed:
            student = refreshed
            student["course_name"] = COURSE_NAME
            student["payment_status"] = "paid"

    return student


def verify_and_register(body):
    """
    Verify a Paystack Grok Bot payment and enroll the student.

    Returns (payload_dict, http_status).
    """
    body = body or {}
    reference = str(body.get("reference") or "").strip()
    email = str(body.get("email") or "").strip().lower()
    if not reference or not email:
        missing = []
        if not reference:
            missing.append("reference")
        if not email:
            missing.append("email")
        return {
            "verified": False,
            "error": f"{' and '.join(missing)} required",
        }, 400

    if reference_used(reference):
        return {
            "verified": False,
            "error": "This payment reference has already been used",
        }, 400

    payload, err = _verify_paystack(reference)
    if err:
        return {"verified": False, "error": err}, 402

    status = str(payload.get("status") or "").lower()
    if status != "success":
        return {
            "verified": False,
            "error": f"Paystack says this reference is '{status or 'unknown'}'",
        }, 402

    currency = str(payload.get("currency") or "").upper()
    if currency != CURRENCY:
        return {
            "verified": False,
            "error": f"Payment currency must be NGN (got {currency or 'unknown'})",
        }, 402

    try:
        amount_kobo = int(payload.get("amount") or 0)
    except (TypeError, ValueError):
        amount_kobo = 0

    recorded = _record_payment_atomic(email, reference, amount_kobo)
    if not recorded.get("ok"):
        return {
            "verified": False,
            "error": recorded.get("error") or "Payment could not be recorded",
        }, int(recorded.get("status") or 402)

    try:
        student = save_paid_student(body, email)
    except Exception as exc:
        # Payment is already recorded (reference consumed). Surface the save
        # error without rolling the unique payment back — a retry with the
        # same reference must not enroll a second time. The student can be
        # repaired from the verified payment row.
        return {
            "verified": False,
            "error": f"Payment verified but student record could not be saved: {str(exc)[:160]}",
        }, 500

    price = price_payload()
    result = {
        "verified": True,
        "payment_status": "paid",
        "amount": recorded.get("amount_ngn"),
        "tier": recorded.get("tier"),
        "early_bird_remaining": price.get("early_bird_remaining"),
        "reference": reference,
        "student": _public_student(student),
    }
    if student and student.get("student_id"):
        result["student_id"] = student.get("student_id")
        result["course_name"] = student.get("course_name") or COURSE_NAME
    return result, 200


@grokbot_bp.get("/api/grokbot/price")
def grokbot_price():
    try:
        return jsonify(price_payload())
    except Exception as exc:
        return jsonify({"error": str(exc)[:200]}), 503


@grokbot_bp.post("/api/grokbot/verify")
def grokbot_verify():
    body = request.get_json(silent=True) or {}
    try:
        payload, status = verify_and_register(body)
    except Exception as exc:
        return jsonify({"verified": False, "error": str(exc)[:200]}), 500
    return jsonify(payload), status
