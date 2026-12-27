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
    assert briefings.run(test_db)["emails_queued"] == 3
    assert sent == []                              # nothing goes out before the summaries
    out = briefings.send_pending(test_db)
    assert [to for to, _ in sent] == ["u2@x.org", "u3@x.org"]
    assert out["emails_sent"] == 2 and out["emails_failed"] == 1


def test_failed_email_is_retried_once_with_the_same_picks(test_db, monkeypatch):
    for i in (1, 2):
        _user_with_pick(test_db, i)
    _mail(monkeypatch, refuse=("u1@x.org",))
    briefings.run(test_db)
    briefings.send_pending(test_db)
    assert "1 briefing email" in " ".join(healthcheck.check_emails(test_db))
    sent = _mail(monkeypatch)
    assert briefings.send_pending(test_db, retry=True)["emails_sent"] == 1
    assert sent[0][0] == "u1@x.org" and "Abstract number 1." in sent[0][1]
    assert healthcheck.check_emails(test_db) == []
    assert briefings.send_pending(test_db, retry=True)["queued"] == 0    # never twice
    assert briefings.send_pending(test_db)["queued"] == 0
    assert len(sent) == 1


def test_retry_leaves_a_running_daily_run_alone_but_rescues_a_dead_one(
        test_db, monkeypatch):
    _user_with_pick(test_db, 1)
    sent = _mail(monkeypatch)
    briefings.run(test_db)
    assert briefings.send_pending(test_db, retry=True)["queued"] == 0    # just queued
    test_db.execute("UPDATE briefing_outbox SET queued_at='2026-01-01T03:00:00'")
    assert briefings.send_pending(test_db, retry=True)["emails_sent"] == 1
    assert len(sent) == 1


def test_someone_who_unsubscribes_before_sending_gets_nothing(test_db, monkeypatch):
    _user_with_pick(test_db, 1)
    sent = _mail(monkeypatch)
    briefings.run(test_db)
    test_db.execute("UPDATE users SET frequency='none'")
    briefings.send_pending(test_db)
    assert sent == [] and healthcheck.check_emails(test_db) == []


def test_whole_order_from_picks_to_email(test_db, monkeypatch):
    """briefings -> fulltext -> summaries -> emails, in the order run_daily
    uses, with one paper whose full text is found and one without."""
    from pipeline import fetch_fulltext, run_daily, summaries
    order = run_daily.STAGES
    assert (order.index("briefings") < order.index("fulltext")
            < order.index("summaries") < order.index("emails"))
    for i in (1, 2):
        _user_with_pick(test_db, i)
    monkeypatch.setattr(fetch_fulltext, "fetch_one",
                        lambda con, p, date: "ok" if p["title"] == "Paper 1" else "none")
    monkeypatch.setattr(summaries, "extract_text", lambda con, pid, **k:
                        "The full paper. " if con.execute(
                            "SELECT title FROM papers WHERE id=?", (pid,)
                        ).fetchone()["title"] == "Paper 1" else "")
    monkeypatch.setattr(summaries.providers, "chat", lambda *a, **k: (
        "The authors sampled 4,210 posts and found a clear effect. " * 5, "stub"))
    sent = _mail(monkeypatch)
    run = {"briefings": run_daily.stage_briefings, "fulltext": run_daily.stage_fulltext,
           "summaries": run_daily.stage_summaries, "emails": run_daily.stage_emails}
    for stage in order:
        if stage in run:
            assert run_daily._staged(test_db, stage, lambda: run[stage](test_db))
    mail = dict(sent)
    assert "AI summary of the full paper: The authors sampled" in mail["u1@x.org"]
    assert "Abstract: Abstract number 2." in mail["u2@x.org"]
    assert "AI summary" not in mail["u2@x.org"]


def test_emails_still_go_out_when_summaries_fail(test_db, monkeypatch):
    from pipeline import run_daily, summaries
    _user_with_pick(test_db, 1)
    sent = _mail(monkeypatch)
    run_daily._staged(test_db, "briefings", lambda: run_daily.stage_briefings(test_db))

    def broken(con, date=None):
        raise RuntimeError("no provider")
    monkeypatch.setattr(summaries, "run", broken)
    assert not run_daily._staged(test_db, "summaries",
                                 lambda: run_daily.stage_summaries(test_db))
    run_daily._staged(test_db, "emails", lambda: run_daily.stage_emails(test_db))
    assert len(sent) == 1 and "Abstract: Abstract number 1." in sent[0][1]


def test_deleting_an_account_clears_its_queued_email(test_db, monkeypatch):
    _user_with_pick(test_db, 1)
    _mail(monkeypatch)
    briefings.run(test_db)
    uid = appdb.get_user_by_email(test_db, "u1@x.org")["id"]
    appdb.delete_user_cascade(test_db, uid)
    assert appdb.get_user(test_db, uid) is None
    assert test_db.execute("SELECT COUNT(*) c FROM briefing_outbox").fetchone()["c"] == 0
