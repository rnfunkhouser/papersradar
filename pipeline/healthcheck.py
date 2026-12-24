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

Checks: the daily run happened; no stage errored or hung; the embed stage was
not stopped by a provider failure; papers were queued for judging; briefings
were built; podcast engines; provider error counters; the public site answers;
disk space; a long-pending reboot.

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
HUNG_AFTER_H = 5          # daily unit times out at 4h
DISK_MAX_PCT = 90
REBOOT_NAG_DAYS = 14
REBOOT_FLAG = Path("/var/run/reboot-required")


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
        elif r["status"] == "running" and _age_hours(r["started_at"]) > HUNG_AFTER_H:
            problems.append(f"Stage '{r['stage']}' started at {r['started_at']} "
                            f"and never finished.")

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

    pod = _latest(con, "podcast")
    if pod and pod["status"] == "ok":
        for u in _detail(pod).get("users", []):
            for eng, status in (u.get("engines") or {}).items():
                if str(status).startswith("error"):
                    problems.append(f"Podcast engine '{eng}' failed for "
                                    f"{u.get('user')}: {str(status)[:200]}")
    return problems


def check_providers(con) -> list[str]:
    problems = []
    for r in con.execute("SELECT * FROM provider_usage WHERE date=?",
                         (appdb.today(),)).fetchall():
        if r["err_count"] >= 5 and r["err_count"] > r["ok_count"]:
            problems.append(f"Provider '{r['provider']}' is mostly failing today "
                            f"({r['err_count']} errors, {r['ok_count']} ok). "
                            f"Last: {(r['last_detail'] or '')[:200]}")
    return problems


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
    problems = check_pipeline(con) + check_providers(con) + check_host()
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
