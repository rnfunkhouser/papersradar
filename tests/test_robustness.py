# SPDX-License-Identifier: AGPL-3.0-or-later
"""Failures that must stay contained: background jobs on several threads, and
one undeliverable briefing email."""
from __future__ import annotations

import threading

from app import db as appdb
from pipeline import briefings, healthcheck, providers


def test_each_background_job_can_use_the_provider_counters(test_db):
    """Every new sign-up builds its profile on a new thread. SQLite refuses a
    connection opened by another thread, so a shared one failed from the
    second sign-up on."""
    errors = []

    def job():
        try:
            providers._record("groq", True)
            providers.calls_today("groq")
        except Exception as e:
            errors.append(f"{type(e).__name__}: {e}")
    for _ in range(3):
        t = threading.Thread(target=job)
        t.start()
        t.join()
    assert errors == []
    assert providers.calls_today("groq") == 3


def _user_with_pick(con, i):
    user = appdb.ensure_user(con, f"u{i}@x.org")
    con.execute("UPDATE users SET onboarded_at=?, frequency='daily' WHERE id=?",
                (appdb.now(), user["id"]))
    appdb.save_profile(con, user["id"], {"core_statement": "x"}, "v1")
    pid = con.execute(
        "INSERT INTO papers(key, title, abstract, first_seen) VALUES(?,?,?,?)",
        (f"k{i}", f"Paper {i}", f"Abstract number {i}.", appdb.today())).lastrowid
    con.execute("INSERT INTO judgments(user_id, paper_id, profile_version, fit, "
                "relevance, judged_at) VALUES(?,?,'v1',8,0.5,?)",
                (user["id"], pid, appdb.now()))
    con.commit()


def _mail(monkeypatch, refuse=()):
    sent = []

    def send(to, subject, html, text=""):
        if to in refuse:
            raise OSError("mailbox unavailable")
        sent.append((to, text))
        return True
    monkeypatch.setattr(briefings.mailer, "send", send)
    return sent


def test_one_failed_email_does_not_stop_the_rest(test_db, monkeypatch):
    for i in (1, 2, 3):
        _user_with_pick(test_db, i)
    sent = _mail(monkeypatch, refuse=("u1@x.org",))
    out = briefings.run(test_db)
    assert [to for to, _ in sent] == ["u2@x.org", "u3@x.org"]
    assert out["emails_sent"] == 2 and out["emails_failed"] == 1


def test_failed_email_is_retried_once_with_the_same_picks(test_db, monkeypatch):
    for i in (1, 2):
        _user_with_pick(test_db, i)
    _mail(monkeypatch, refuse=("u1@x.org",))
    briefings.run(test_db)
    assert "1 briefing email" in " ".join(healthcheck.check_emails(test_db))
    # a summary written in the meantime must not replace the abstract
    test_db.execute("INSERT INTO paper_summaries(paper_id, summary, grounded, "
                    "provider, created_at) SELECT id, 'AI text.', 1, 'x', 'now' "
                    "FROM papers")
    sent = _mail(monkeypatch)
    assert briefings.retry_failed(test_db) == {
        "date": appdb.today(), "retried": 1, "emails_sent": 1}
    assert sent[0][0] == "u1@x.org" and "Abstract number 1." in sent[0][1]
    assert "AI text." not in sent[0][1]
    assert healthcheck.check_emails(test_db) == []
    assert briefings.retry_failed(test_db)["retried"] == 0       # never twice
    assert len(sent) == 1


def test_deleting_an_account_clears_its_email_failures(test_db, monkeypatch):
    _user_with_pick(test_db, 1)
    _mail(monkeypatch, refuse=("u1@x.org",))
    briefings.run(test_db)
    uid = appdb.get_user_by_email(test_db, "u1@x.org")["id"]
    appdb.delete_user_cascade(test_db, uid)
    assert appdb.get_user(test_db, uid) is None
    assert test_db.execute("SELECT COUNT(*) c FROM briefing_email_failures"
                           ).fetchone()["c"] == 0
