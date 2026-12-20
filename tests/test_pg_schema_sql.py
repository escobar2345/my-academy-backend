"""Schema init must be one statement per execute() — psycopg2 rejects a script."""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app" / "boi-rsu"))

import pgdb  # noqa: E402


def test_schema_file_splits_into_individual_statements():
    sql = (ROOT / "POSTGRES_SCHEMA.sql").read_text(encoding="utf-8")
    statements = pgdb._split_sql(sql)

    assert len(statements) > 20
    assert any(stmt.lstrip().upper().startswith("CREATE TABLE") and "students" in stmt
               for stmt in statements)
    assert any("realtime_events" in stmt for stmt in statements)
    assert any("classroom_rooms" in stmt for stmt in statements)
    assert any("grokbot_payments" in stmt for stmt in statements)
    # A full-line comment that contains a semicolon must not become its own command.
    assert all(not stmt.lstrip().startswith("--") for stmt in statements)
    joined = "\n".join(statements)
    assert "registration; the code is stored" not in joined
