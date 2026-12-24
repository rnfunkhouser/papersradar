# SPDX-License-Identifier: AGPL-3.0-or-later
"""Health check: reads pipeline_runs results, not just statuses."""
from __future__ import annotations

import json

from app import db as appdb
from pipeline import healthcheck


def _run(con, stage, detail, status="ok", started=None):
    con.execute("INSERT INTO pipeline_runs(stage, started_at, finished_at, status, "
                "detail) VALUES(?,?,?,?,?)",
                (stage, started or appdb.now(), appdb.now(), status,
                 detail if isinstance(detail, str) else json.dumps(detail)))
    con.commit()


def _healthy(con):
    _run(con, "gather", {"new_openalex": 10})
    _run(con, "embed", {"embedder": "x", "embedded": 10})
    _run(con, "shortlist-judge", {"users": [{"user": "a@x.org", "queued": 40,
                                             "judged": 40}]})
    _run(con, "briefings", {"users_with_items": 1})


def test_healthy_run_has_no_problems(test_db):
    _healthy(test_db)
    assert healthcheck.check_pipeline(test_db) == []
    assert healthcheck.check_providers(test_db) == []


def test_missing_or_stale_run_is_reported(test_db):
    assert "has not run" in healthcheck.check_pipeline(test_db)[0]
    _run(test_db, "gather", {}, started="2020-01-01T00:00:00")
    assert "has not run" in healthcheck.check_pipeline(test_db)[0]


def test_silent_embedding_outage_is_reported(test_db):
    """The 2026-12 outage: every stage 'ok', nothing embedded or queued."""
    _run(test_db, "gather", {"new_openalex": 3000})
    _run(test_db, "embed", {"embedder": "x", "embedded": 0,
                            "stopped": "OpenRouter /embeddings HTTP 404: gone"})
    _run(test_db, "shortlist-judge", {"users": [{"user": "a@x.org", "queued": 0}]})
    _run(test_db, "briefings", {"users_with_items": 0})
    test_db.execute("INSERT INTO users(email, created_at, onboarded_at) "
                    "VALUES(?,?,?)", ("a@x.org", appdb.now(), appdb.now()))
    test_db.commit()
    text = " ".join(healthcheck.check_pipeline(test_db))
    assert "Embedding is failing" in text and "HTTP 404" in text
    assert "No papers were queued" in text
    assert "briefing for nobody" in text


def test_stage_error_podcast_and_provider_failures(test_db):
    _healthy(test_db)
    _run(test_db, "summaries", "RuntimeError: boom", status="error")
    _run(test_db, "podcast", {"users": [{"user": "a@x.org", "engines": {
        "anchor": "ok", "nlm": "error: RuntimeError: blocked"}}]})
    text = " ".join(healthcheck.check_pipeline(test_db))
    assert "'summaries' failed" in text and "boom" in text
    assert "'nlm' failed" in text and "'anchor'" not in text
    for _ in range(6):
        appdb.record_provider(test_db, "groq", False, "HTTP 500")
    assert "groq" in healthcheck.check_providers(test_db)[0]


def test_alert_goes_to_admins_or_alert_email(test_db, monkeypatch):
    for email, admin in (("boss@x.org", 1), ("user@x.org", 0)):
        test_db.execute("INSERT INTO users(email, created_at, is_admin) "
                        "VALUES(?,?,?)", (email, appdb.now(), admin))
    test_db.commit()
    assert healthcheck.recipients(test_db) == ["boss@x.org"]
    sent = []
    monkeypatch.setattr(healthcheck.mailer, "send",
                        lambda to, subj, html, text="": sent.append((to, subj, text)) or True)
    monkeypatch.setenv("ALERT_EMAIL", "ops@x.org, me@x.org")
    assert healthcheck.send_alert(test_db, ["thing <broke>"]) == 2
    assert [s[0] for s in sent] == ["ops@x.org", "me@x.org"]
    assert "1 problem" in sent[0][1] and "thing <broke>" in sent[0][2]
