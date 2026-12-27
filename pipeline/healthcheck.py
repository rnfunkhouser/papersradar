#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Daily health check: looks at what the last pipeline run actually did and
emails the administrator when something is wrong. A stage can finish "ok"
while producing nothing (an embedding model retired upstream stops the embed
stage cleanly, every morning, for weeks), so this checks results, not just
exit codes.

    python3 -m pipeline.healthcheck            # check, email on problems
    python3 -m pipeline.healthcheck --no-email # check and print only
    python3 -m pipeline.healthcheck --test     # send a test alert email

Checks: the daily run happened and every stage finished; each paper source is
answering; the embed stage was not stopped by a provider failure; every user
had papers queued for judging and all of them were judged; briefings were built and emailed; full text was
fetched for some of the briefed papers; the ranking still finds hidden seed papers;
podcast engines; the public site answers; disk space; a long-pending reboot.

Provider errors by themselves are not reported. Free tiers refuse requests all
day and the router retries or moves on; what matters is whether papers were
left unjudged, and that is checked.

Alerts go to ALERT_EMAIL (comma-separated), or to every admin account when it
is empty. When HEALTHCHECK_PING_URL is set, it is fetched after a clean check,
so an outside dead-man's-switch service can notice when this VM, the timer or
outgoing mail is down (the one case this script cannot report itself).
Exit status: 0 healthy, 1 problems found. Installed by
deploy/papersradar-healthcheck.{service,timer}.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import shutil
import sys
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app.config import cfg, db_path
from app import db as appdb
from app import mailer

MAX_RUN_AGE_H = 26        # the daily timer fires every 24h
# stages that must finish after the day's gather; the check runs at 5:15am and
# the pipeline is normally done before 4:30
STAGES_AFTER_GATHER = ("embed", "shortlist-judge", "briefings", "summaries",
                       "emails")
OPENALEX_MAX_ERROR_SHARE = 0.10
FULLTEXT_MIN_PAPERS = 15
DISK_MAX_PCT = 90
REBOOT_NAG_DAYS = 14
REBOOT_FLAG = Path("/var/run/reboot-required")
# Hidden-seed test. Measured 2026-12-27: 0.6-0.9 of hidden seeds reach the top
# 1% when ranking works, about 0.1 when the embeddings were broken.
RANKING_POOL = 400
RANKING_SEEDS = 25        # per user
RANKING_MIN_SHARE = 0.40


def _age_hours(ts: str) -> float:
    t = dt.datetime.fromisoformat(ts)
    now = dt.datetime.now(t.tzinfo) if t.tzinfo else dt.datetime.fromisoformat(appdb.now())
    return (now - t).total_seconds() / 3600


def _latest(con, stage: str):
    return con.execute("SELECT * FROM pipeline_runs WHERE stage=? "
                       "ORDER BY id DESC LIMIT 1", (stage,)).fetchone()


def _detail(row) -> dict:
    try:
        d = json.loads(row["detail"] or "{}")
        return d if isinstance(d, dict) else {}
    except ValueError:
        return {}


def check_pipeline(con) -> list[str]:
    problems = []
    gather = _latest(con, "gather")
    if not gather or _age_hours(gather["started_at"]) > MAX_RUN_AGE_H:
        last = gather["started_at"] if gather else "never"
        problems.append(f"The daily pipeline has not run in the last "
                        f"{MAX_RUN_AGE_H} hours (last gather: {last}).")
        return problems

    since = (dt.datetime.fromisoformat(appdb.now())
             - dt.timedelta(hours=MAX_RUN_AGE_H)).isoformat()
    for r in con.execute("SELECT * FROM pipeline_runs WHERE started_at >= ? "
                         "ORDER BY id", (since,)).fetchall():
        if r["status"] == "error":
            problems.append(f"Stage '{r['stage']}' failed at {r['started_at']}: "
                            f"{(r['detail'] or '')[:300]}")
        elif r["status"] == "running":
            problems.append(f"Stage '{r['stage']}' started at {r['started_at']} "
                            f"and has not finished.")
    if gather["status"] == "ok":
        for stage in STAGES_AFTER_GATHER:
            row = _latest(con, stage)
            if not row or row["id"] < gather["id"]:
                problems.append(f"Stage '{stage}' did not run after the last "
                                f"gather ({gather['started_at']}); the pipeline "
                                f"was probably stopped partway.")
    problems += check_sources(con) + check_emails(con)

    embed = _latest(con, "embed")
    if embed and embed["status"] == "ok":
        stopped = _detail(embed).get("stopped", "")
        if stopped and "daily cap" not in stopped:
            problems.append(f"Embedding is failing, so no new papers can be "
                            f"shortlisted: {stopped[:300]}")
        elif stopped:
            problems.append(f"Embedding hit the daily request cap; a backlog is "
                            f"building if this repeats: {stopped[:200]}")

    judge = _latest(con, "shortlist-judge")
    if judge and judge["status"] == "ok":
        users = _detail(judge).get("users", [])
        if users and not any(u.get("queued") for u in users):
            problems.append("No papers were queued for judging for any user "
                            "(usually means nothing new was embedded).")
        elif users:
            for u in users:
                if not u.get("queued"):
                    problems.append(f"No papers were queued for {u.get('user')} "
                                    f"({u.get('note') or 'seeds not embedded?'}).")
        for u in users:
            if u.get("queued") and u.get("judged", 0) < u["queued"]:
                problems.append(f"Judge finished only {u.get('judged', 0)} of "
                                f"{u['queued']} papers for {u.get('user')}.")

    brief = _latest(con, "briefings")
    if brief and brief["status"] == "ok":
        n_users = con.execute("SELECT COUNT(*) c FROM users WHERE onboarded_at "
                              "IS NOT NULL").fetchone()["c"]
        if n_users and not _detail(brief).get("users_with_items"):
            problems.append("The last briefings stage built a briefing for "
                            "nobody.")

    ft = _latest(con, "fulltext")
    if ft and ft["status"] == "ok":
        d = _detail(ft)
        # about 1 in 3 briefed papers have free full text
        if d.get("papers", 0) >= FULLTEXT_MIN_PAPERS and not d.get("fetched"):
            problems.append(f"No full text could be fetched for any of "
                            f"{d['papers']} briefed papers, so every summary was "
                            f"written from the abstract alone.")

    pod = _latest(con, "podcast")
    if pod and pod["status"] == "ok":
        for u in _detail(pod).get("users", []):
            for eng, status in (u.get("engines") or {}).items():
                if str(status).startswith("error"):
                    problems.append(f"Podcast engine '{eng}' failed for "
                                    f"{u.get('user')}: {str(status)[:200]}")
    return problems


def check_emails(con) -> list[str]:
    """Briefing emails still undelivered after the 4:30am retry."""
    rows = con.execute(
        "SELECT error FROM briefing_outbox f JOIN users u ON u.id = f.user_id "
        "WHERE f.date=? AND u.frequency != 'none'", (appdb.today(),)).fetchall()
    if not rows:
        return []
    return [f"{len(rows)} briefing email(s) for today have not been sent, "
            f"even after a retry. Those users can still see their picks on the dashboard. "
            f"Last error: {rows[-1]['error'] or 'none; the emails stage did not run'}"]


def check_sources(con) -> list[str]:
    """A source that refuses requests or returns nothing leaves gather "ok".
    One bad day is normal for the preprint servers, so those need two."""
    runs = con.execute("SELECT * FROM pipeline_runs WHERE stage='gather' AND "
                       "status='ok' ORDER BY id DESC LIMIT 2").fetchall()
    logs = [_detail(r).get("sources") or {} for r in runs]
    if not logs:
        return []
    problems = []
    oa = logs[0].get("openalex") or {}
    if oa.get("errors", 0) > OPENALEX_MAX_ERROR_SHARE * oa.get("requests", 0):
        problems.append(f"OpenAlex, the main paper source, failed "
                        f"{oa['errors']} of {oa['requests']} requests, so papers "
                        f"are being missed. Last: {oa.get('last_error', '')}")
    for name, log in logs[0].items():
        if len(logs) == 2 and not log.get("fetched") and name in logs[1] \
                and not logs[1][name].get("fetched"):
            problems.append(f"Paper source '{name}' returned nothing two runs in "
                            f"a row. {log.get('last_error', '')}".strip())
    return problems


def _spread(rows: list, n: int) -> list:
    """Up to n rows, evenly spaced, so every run samples the whole range."""
    if len(rows) <= n:
        return rows
    return [rows[i * len(rows) // n] for i in range(n)]


def ranking_share(con) -> tuple[float, int] | None:
    """Hide each seed paper among recent papers and rank them all against the
    same user's other seeds, with the production formula. Returns (share of
    hidden seeds that land in the top 1%, seeds tested), or None when there is
    too little data to say anything."""
    import numpy as np
    from pipeline.shortlist import WINDOW_DAYS, _load_matrix, relevance_scores
    emb = cfg("EMBEDDER")
    cutoff = (dt.date.today() - dt.timedelta(days=WINDOW_DAYS)).isoformat()
    ids = [r["id"] for r in con.execute(
        "SELECT p.id FROM papers p JOIN paper_embeddings pe ON pe.paper_id=p.id "
        "AND pe.embedder=? WHERE p.first_seen >= ? ORDER BY p.id",
        (emb, cutoff)).fetchall()]
    if len(ids) < 100:
        return None
    ids = _spread(ids, RANKING_POOL)
    _, pool = _load_matrix(con.execute(
        "SELECT paper_id, vector FROM paper_embeddings WHERE embedder=? AND "
        f"paper_id IN ({','.join('?' * len(ids))})", (emb, *ids)).fetchall())
    hits = tested = 0
    for user in con.execute("SELECT id FROM users WHERE onboarded_at "
                            "IS NOT NULL").fetchall():
        rows = _spread(con.execute(
            "SELECT se.seed_id, se.vector FROM seed_embeddings se JOIN seeds s "
            "ON s.id=se.seed_id WHERE s.user_id=? AND se.embedder=? ORDER BY s.id",
            (user["id"], emb)).fetchall(), RANKING_SEEDS)
        if len(rows) < 5:
            continue
        _, seeds = _load_matrix(rows)
        for i in range(len(seeds)):
            rel = relevance_scores(np.vstack([pool, seeds[i:i + 1]]),
                                   np.delete(seeds, i, axis=0))
            hits += float((rel[:-1] >= rel[-1]).mean()) <= 0.01
            tested += 1
    return (hits / tested, tested) if tested else None


def check_ranking(con) -> list[str]:
    result = ranking_share(con)
    if result is None:
        return []
    share, tested = result
    print(f"ranking test: {share:.0%} of {tested} hidden seed papers in the top 1%")
    if share >= RANKING_MIN_SHARE:
        return []
    return [f"Paper ranking looks broken: only {share:.0%} of {tested} hidden "
            f"seed papers ranked in the top 1% (60-90% is normal). Briefings "
            f"will be short or off-topic. Check the embedding model and the "
            f"text sent to it (pipeline/embedder.py)."]


def check_host() -> list[str]:
    problems = []
    url = cfg("BASE_URL").rstrip("/") + "/login"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "papersradar-healthcheck"})
        with urllib.request.urlopen(req, timeout=30) as r:
            if r.status != 200:
                problems.append(f"The site returned HTTP {r.status} for {url}.")
    except Exception as e:
        problems.append(f"The site did not answer at {url}: "
                        f"{type(e).__name__}: {e}")
    du = shutil.disk_usage(db_path().parent)
    pct = 100 * du.used / du.total
    if pct > DISK_MAX_PCT:
        problems.append(f"Disk is {pct:.0f}% full.")
    try:
        if REBOOT_FLAG.exists():
            days = (dt.datetime.now().timestamp() - REBOOT_FLAG.stat().st_mtime) / 86400
            if days > REBOOT_NAG_DAYS:
                problems.append(f"The server has needed a reboot to finish "
                                f"security updates for {days:.0f} days.")
    except OSError:
        pass
    return problems


def recipients(con) -> list[str]:
    explicit = [a.strip() for a in cfg("ALERT_EMAIL").split(",") if a.strip()]
    if explicit:
        return explicit
    return [r["email"] for r in con.execute(
        "SELECT email FROM users WHERE is_admin=1").fetchall()]


def send_alert(con, problems: list[str]) -> int:
    import html
    items = "".join(f"<li style='margin-bottom:8px'>{html.escape(p)}</li>"
                    for p in problems)
    body = (f"<div style='font-family:system-ui,sans-serif;max-width:640px'>"
            f"<h3>Research Radar health check: {len(problems)} problem(s)</h3>"
            f"<ul>{items}</ul><p style='color:#64748b;font-size:13px'>"
            f"Sent by pipeline/healthcheck.py on {appdb.now()}. Details: "
            f"{cfg('BASE_URL').rstrip('/')}/admin and "
            f"<code>journalctl -u papersradar-daily</code>. This email repeats "
            f"daily until the problems clear.</p></div>")
    text = ("Research Radar health check\n\n"
            + "\n\n".join(f"- {p}" for p in problems) + "\n")
    subj = f"[Research Radar] health check: {len(problems)} problem(s)"
    return sum(1 for to in recipients(con) if mailer.send(to, subj, body, text))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--no-email", action="store_true", help="print only")
    ap.add_argument("--test", action="store_true", help="send a test alert")
    a = ap.parse_args()
    con = appdb.connect()
    if a.test:
        n = send_alert(con, ["This is a test alert; nothing is wrong."])
        print(f"test alert sent to {n} recipient(s)")
        return 0
    problems = check_pipeline(con) + check_ranking(con) + check_host()
    if not problems:
        print("healthy")
        ping = cfg("HEALTHCHECK_PING_URL").strip()
        if ping:
            try:
                urllib.request.urlopen(ping, timeout=20).close()
            except Exception as e:
                print(f"ping failed: {e}", file=sys.stderr)
        return 0
    for p in problems:
        print(f"PROBLEM: {p}")
    if not a.no_email:
        print(f"alert sent to {send_alert(con, problems)} recipient(s)")
    return 1


if __name__ == "__main__":
    sys.exit(main())
