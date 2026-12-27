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
    _run(con, "summaries", {"written": 1, "pending": 0})
    _run(con, "emails", {"queued": 1, "emails_sent": 1})


def test_healthy_run_has_no_problems(test_db):
    _healthy(test_db)
    assert healthcheck.check_pipeline(test_db) == []
    assert healthcheck.check_ranking(test_db) == []       # no vectors, no verdict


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


def _fill_vectors(con):
    """Seeds on two topics, plus unrelated papers."""
    import numpy as np
    from pipeline.embedder import pack
    from app.config import cfg
    rng = np.random.default_rng(0)
    topics = rng.normal(size=(2, 64))
    uid = appdb.ensure_user(con, "r@x.org")["id"]
    con.execute("UPDATE users SET onboarded_at=? WHERE id=?", (appdb.now(), uid))
    for i in range(12):
        sid = con.execute("INSERT INTO seeds(user_id, title, added_at) VALUES(?,?,?)",
                          (uid, f"s{i}", appdb.now())).lastrowid
        con.execute("INSERT INTO seed_embeddings VALUES(?,?,?,?,?)",
                    (sid, cfg("EMBEDDER"), 64,
                     pack(topics[i % 2] + 0.5 * rng.normal(size=64)), appdb.now()))
    for i in range(150):
        pid = con.execute("INSERT INTO papers(key, title, abstract, first_seen) "
                          "VALUES(?,?,?,?)", (f"p{i}", "t", "a", appdb.today())).lastrowid
        con.execute("INSERT INTO paper_embeddings VALUES(?,?,?,?,?)",
                    (pid, cfg("EMBEDDER"), 64, pack(rng.normal(size=64)), appdb.now()))
    con.commit()


def test_ranking_check_passes_when_seeds_are_found(test_db):
    _fill_vectors(test_db)
    share, tested = healthcheck.ranking_share(test_db)
    assert tested == 12 and share > 0.9
    assert healthcheck.check_ranking(test_db) == []


def test_ranking_check_reports_vectors_that_carry_no_signal(test_db):
    """The 2026-12-23 bug: every stage 'ok', shortlists close to random."""
    import numpy as np
    from pipeline.embedder import pack
    _fill_vectors(test_db)
    rng = np.random.default_rng(1)
    for r in test_db.execute("SELECT seed_id FROM seed_embeddings").fetchall():
        test_db.execute("UPDATE seed_embeddings SET vector=? WHERE seed_id=?",
                        (pack(rng.normal(size=64)), r["seed_id"]))
    test_db.commit()
    assert "ranking looks broken" in healthcheck.check_ranking(test_db)[0]


def test_stage_error_podcast_and_unjudged_papers(test_db):
    _healthy(test_db)
    _run(test_db, "summaries", "RuntimeError: boom", status="error")
    _run(test_db, "podcast", {"users": [{"user": "a@x.org", "engines": {
        "anchor": "ok", "nlm": "error: RuntimeError: blocked"}}]})
    text = " ".join(healthcheck.check_pipeline(test_db))
    assert "'summaries' failed" in text and "boom" in text
    assert "'nlm' failed" in text and "'anchor'" not in text
    _run(test_db, "shortlist-judge", {"users": [{"user": "a@x.org", "queued": 40,
                                                 "judged": 32}]})
    assert "32 of 40" in " ".join(healthcheck.check_pipeline(test_db))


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


def test_pipeline_stopped_partway_is_reported(test_db):
    """Yesterday's rows must not stand in for stages that never ran today."""
    _healthy(test_db)
    _run(test_db, "gather", {"new_openalex": 10})
    _run(test_db, "embed", {"embedder": "x", "embedded": 10})
    text = " ".join(healthcheck.check_pipeline(test_db))
    assert "'shortlist-judge' did not run" in text and "'briefings' did not run" in text
    assert "'embed'" not in text


def test_unfinished_stage_is_reported(test_db):
    _healthy(test_db)
    _run(test_db, "summaries", {}, status="running")
    assert "'summaries'" in " ".join(healthcheck.check_pipeline(test_db))


def test_one_user_without_queue_is_reported(test_db):
    _healthy(test_db)
    _run(test_db, "shortlist-judge", {"users": [
        {"user": "a@x.org", "queued": 40, "judged": 40},
        {"user": "b@x.org", "queued": 0, "note": "no profile"}]})
    problems = healthcheck.check_pipeline(test_db)
    assert len(problems) == 1 and "b@x.org (no profile)" in problems[0]


def test_failing_or_empty_sources_are_reported(test_db):
    ok = {"requests": 100, "fetched": 900}
    _run(test_db, "gather", {"sources": {"openalex": ok, "arxiv": {"fetched": 0}}})
    assert healthcheck.check_sources(test_db) == []              # one bad day
    _run(test_db, "gather", {"sources": {
        "openalex": {"requests": 100, "errors": 50, "fetched": 900,
                     "last_error": "HTTP 401 key required"},
        "arxiv": {"fetched": 0}}})
    text = " ".join(healthcheck.check_sources(test_db))
    assert "50 of 100" in text and "401" in text
    assert "'arxiv' returned nothing two runs" in text


def test_gather_records_failed_requests(test_db, monkeypatch):
    from app import openalex
    from pipeline import gather

    def refuse(*a, **k):
        raise OSError("refused")
    monkeypatch.setattr(openalex.urllib.request, "urlopen", refuse)
    monkeypatch.setattr(openalex.time, "sleep", lambda s: None)
    monkeypatch.setattr(gather, "union_concepts", lambda con: ["C1", "C2"])
    src = gather.run(test_db)["sources"]
    assert src["openalex"]["requests"] == src["openalex"]["errors"] == 2
    assert "refused" in src["openalex"]["last_error"]
    assert src["arxiv"]["errors"] == 1 and src["arxiv"]["fetched"] == 0
    assert src["psyarxiv"]["fetched"] == 0


def test_openalex_key_is_sent_to_openalex_only(monkeypatch):
    from app import openalex
    monkeypatch.setenv("OPENALEX_BASE", "https://api.openalex.org")
    monkeypatch.setenv("OPENALEX_API_KEY", "sekret")
    assert openalex._headers("https://api.openalex.org/works?x")[
        "Authorization"] == "Bearer sekret"
    for url in ("https://api.osf.io/v2/preprints/", "https://api.openalex.org.evil.io/x"):
        assert "Authorization" not in openalex._headers(url)
    monkeypatch.setenv("OPENALEX_API_KEY", "")
    assert "Authorization" not in openalex._headers("https://api.openalex.org/works")


def test_no_full_text_at_all_is_reported(test_db):
    _healthy(test_db)
    _run(test_db, "fulltext", {"papers": 4, "fetched": 0})       # too few to judge
    assert healthcheck.check_pipeline(test_db) == []
    _run(test_db, "fulltext", {"papers": 20, "fetched": 0})
    assert "No full text" in " ".join(healthcheck.check_pipeline(test_db))


def _rec(doi, abstract):
    return {"doi": doi, "title": "A study of online political talk", "type": "article",
            "language": "en", "date": appdb.today(), "abstract": abstract}


def test_abstract_that_arrives_later_makes_the_paper_new(test_db):
    from pipeline import gather
    assert gather.insert_new(test_db, [_rec("10.1/a", ""), _rec("10.1/b", "Old text.")]) == 2
    test_db.execute("UPDATE papers SET first_seen='2026-01-01'")
    stats = {}
    assert gather.insert_new(test_db, [_rec("10.1/a", "We study talk."),
                                       _rec("10.1/b", "New text.")], stats) == 0
    assert stats["filled"] == 1
    rows = {r["key"]: r for r in test_db.execute("SELECT * FROM papers")}
    assert rows["10.1/a"]["abstract"] == "We study talk."
    assert rows["10.1/a"]["first_seen"] == appdb.today()
    assert rows["10.1/b"]["abstract"] == "Old text."             # never overwritten
    assert rows["10.1/b"]["first_seen"] == "2026-01-01"


def test_recheck_looks_up_papers_at_30_and_60_days_only(test_db, monkeypatch):
    import datetime as dt
    import urllib.parse
    from pipeline import gather
    for n in (29, 30, 60):
        gather.insert_new(test_db, [_rec(f"10.1/d{n}", "")])
        test_db.execute("UPDATE papers SET first_seen=? WHERE key=?", (
            (dt.date.today() - dt.timedelta(days=n)).isoformat(), f"10.1/d{n}"))
    test_db.commit()
    asked = []

    def fake(url, log=None):
        asked.append(urllib.parse.unquote(url))
        return {"results": [
            {"doi": "https://doi.org/10.1/D30", "title": "A study of online political talk",
             "type": "article", "language": "en", "publication_date": appdb.today(),
             "abstract_inverted_index": {"We": [0], "study": [1], "talk.": [2]}},
            {"doi": "https://doi.org/10.1/d60", "title": "A study of online political talk",
             "type": "article", "language": "en", "publication_date": appdb.today()}]}
    monkeypatch.setattr(gather.openalex, "get_json", fake)
    monkeypatch.setattr(gather.time, "sleep", lambda s: None)
    assert gather.recheck_abstracts(test_db) == 1
    assert len(asked) == 1 and "10.1/d30" in asked[0] and "10.1/d29" not in asked[0]
    assert test_db.execute("SELECT abstract FROM papers WHERE key='10.1/d30'"
                           ).fetchone()["abstract"] == "We study talk."


def test_psyarxiv_comes_from_crossref(test_db, monkeypatch):
    from pipeline import gather
    item = {"title": ["Talking across political lines online"], "author": [
        {"given": "Ada", "family": "Author"}], "posted": {"date-parts": [[2026, 12, 5]]},
        "abstract": "<jats:title>Abstract</jats:title><jats:p>We study talk &amp; trust "
                    "in the online setting.</jats:p>"}
    monkeypatch.setattr(gather.openalex, "get_json", lambda url, log=None: {
        "message": {"items": [{**item, "DOI": "10.31234/ABC_v1"},
                              {**item, "DOI": "10.31234/abc"}]}})
    log = {}
    recs = gather.harvest_psyarxiv("2026-12-01", log)
    assert log["fetched"] == 2
    assert recs[0]["abstract"] == "We study talk & trust in the online setting."
    assert recs[0]["date"] == "2026-12-05" and recs[0]["authors"] == ["Ada Author"]
    assert gather.insert_new(test_db, recs) == 1                  # one paper, two DOIs
