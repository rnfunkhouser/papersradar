#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Gathering stage: build the SHARED daily corpus from OpenAlex (union of all
users' retrieval concepts), arXiv, and OSF preprint servers. Ported and
trimmed from the single-user harvest.py. Dedupe against papers.key; only new
rows are inserted, so re-runs are idempotent and free.
"""
from __future__ import annotations

import json
import re
import sys
import time
import datetime as dt
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app.config import cfg, cfg_int
from app import db as appdb
from app import openalex
from app.langcheck import looks_english

OPENALEX_PER_PAGE = 200
# only what openalex.parse_work reads; full records are several times larger
OPENALEX_FIELDS = ("id,doi,title,display_name,primary_location,authorships,"
                   "publication_date,created_date,type,language,"
                   "abstract_inverted_index,concepts,cited_by_count,open_access")
# Journals list papers under future issue dates, but the paper is normally
# online already, so the date says little. What matters is having an abstract
# (nothing is ranked without one); a year out only catches metadata errors.
MAX_FUTURE_DAYS = 365
# Papers saved without an abstract are looked up again at these ages (days).
# Before that, the daily gather sees them again anyway (GATHER_WINDOW_DAYS).
# Measured 2026-12-27: 29% have one after 45 days, 36% after 90.
ABSTRACT_RECHECK_DAYS = (30, 60)
ARXIV_CATS = ["cs.CY", "cs.SI", "cs.CL"]
ARXIV_MAX = 400           # three categories submit up to ~200 a day
OSF_PROVIDERS = ("socarxiv",)
PSYARXIV_PREFIX = "10.31234"
OSF_MAX_PER_PROVIDER = 800

NOISE_TITLE = re.compile(
    r"\b(retraction|erratum|corrigendum|correction to|editorial board|"
    r"issue information|table of contents|front matter|back matter)\b", re.I)
GOOD_TYPES = {"article", "preprint", "posted-content"}
BOOK_REVIEW_RE = re.compile(r"^\s*(book review|review of\b|review essay)", re.I)


def key_of(rec: dict) -> str:
    """Paper identity: doi-lower, else normalized title (same as harvest.py)."""
    return (rec.get("doi", "") or "").lower() or \
        re.sub(r"\W+", "", (rec.get("title", "") or "").lower())[:60]


def keep(rec: dict) -> bool:
    """Noise/type/language filters — ported from harvest.keep()."""
    t = rec.get("title") or ""
    if not t or NOISE_TITLE.search(t) or BOOK_REVIEW_RE.match(t):
        return False
    if rec.get("language") and rec["language"] != "en":
        return False
    # content-based check for records with NO language metadata (OSF/arXiv):
    # a French SocArXiv preprint reached a briefing this way (2026-09-04)
    if not looks_english(t + " " + (rec.get("abstract") or "")):
        return False
    if rec.get("type") and rec["type"] not in GOOD_TYPES:
        return False
    if len(t.split()) < 4:
        return False
    try:
        if (dt.date.fromisoformat(rec["date"]) - dt.date.today()).days > MAX_FUTURE_DAYS:
            return False
    except Exception:
        pass
    return True


# --- sources -----------------------------------------------------------------

def union_concepts(con) -> list[str]:
    """Union of retrieval concepts across all onboarded users' profiles,
    ordered by how many users share each (shared interests paged first)."""
    counts: dict[str, int] = {}
    for row in con.execute("SELECT profile_json FROM profiles"):
        prof = json.loads(row["profile_json"])
        for cid in prof.get("retrieval_concepts", []):
            counts[cid] = counts.get(cid, 0) + 1
    return [c for c, _ in sorted(counts.items(), key=lambda kv: -kv[1])]


def _page_works(filter_extra: str, since: str, cap: int,
                log: dict | None = None) -> list[dict]:
    """Cursor-page one /works filter query, newest first, up to `cap`."""
    base = cfg("OPENALEX_BASE").rstrip("/")
    mailto = urllib.parse.quote(cfg("OPENALEX_MAILTO"))
    # newest first, so without an upper bound far-future issue dates fill the
    # first pages and are then thrown away by keep()
    until = (dt.date.today() + dt.timedelta(days=MAX_FUTURE_DAYS)).isoformat()
    out = []
    cursor, pulled = "*", 0
    while cursor and pulled < cap:
        url = (f"{base}/works?filter=from_publication_date:{since},"
               f"to_publication_date:{until},"
               f"{filter_extra},type:article,language:en"
               f"&per-page={OPENALEX_PER_PAGE}&sort=publication_date:desc"
               f"&select={OPENALEX_FIELDS}"
               f"&cursor={urllib.parse.quote(cursor)}&mailto={mailto}")
        data = openalex.get_json(url, log=log)
        if not data:
            break
        results = data.get("results", [])
        out.extend(openalex.parse_work(w) for w in results)
        pulled += len(results)
        cursor = (data.get("meta") or {}).get("next_cursor")
        if not results:
            break
        time.sleep(0.2)
    return out


def harvest_openalex(concepts: list[str], since: str,
                     max_per_concept: int | None = None,
                     log: dict | None = None):
    """Yields one list of records per concept, so the caller can store each
    before the next is fetched: all of them together (180,000+ records) do not
    fit in the server's memory."""
    cap = max_per_concept or cfg_int("OPENALEX_MAX_PER_CONCEPT")
    for cid in concepts:
        short = cid.rsplit("/", 1)[-1]
        yield _page_works(f"concepts.id:{short}", since, cap, log)


def priority_journal_ids(con) -> list[str]:
    """Union of ALL users' priority journals (shared gather cost)."""
    return [r["source_id"] for r in con.execute(
        "SELECT DISTINCT source_id FROM priority_journals ORDER BY source_id")]


def harvest_priority_journals(con, since: str,
                              log: dict | None = None) -> list[dict]:
    """Recent works from every user's priority journals. These may sit outside
    the concept-derived queries entirely, so they are fetched explicitly and
    deduped into the shared corpus like any other source."""
    cap = cfg_int("OPENALEX_MAX_PER_JOURNAL")
    out = []
    for sid in priority_journal_ids(con):
        out.extend(_page_works(f"primary_location.source.id:{sid}", since, cap, log))
    return out


def enrich_sources(con) -> int:
    """Fill the sources table (incl. country_code, used by the Western-context
    venue filter) for venue ids seen on papers but not fetched yet — works
    responses carry only dehydrated sources without a country."""
    missing = [r["source_id"] for r in con.execute(
        "SELECT DISTINCT source_id FROM papers WHERE source_id != '' "
        "AND source_id NOT IN (SELECT id FROM sources)")]
    if not missing:
        return 0
    n = 0
    for src in openalex.fetch_sources_by_id(missing):
        if src.get("id"):
            appdb.upsert_source(con, src)
            n += 1
    con.commit()
    return n


def harvest_arxiv(since: str, log: dict | None = None) -> list[dict]:
    import urllib.request
    cat_q = "+OR+".join(f"cat:{c}" for c in ARXIV_CATS)
    base = cfg("ARXIV_BASE", "https://export.arxiv.org").rstrip("/")
    url = (f"{base}/api/query?search_query=({cat_q})"
           f"&start=0&max_results={ARXIV_MAX}&sortBy=submittedDate&sortOrder=descending")
    log = {} if log is None else log
    log["requests"] = log.get("requests", 0) + 1
    try:
        with urllib.request.urlopen(url, timeout=30) as r:
            xml = r.read().decode("utf-8", "replace")
    except Exception as e:
        print(f"[gather] arxiv failed ({e}) — non-fatal", file=sys.stderr)
        log["errors"] = log.get("errors", 0) + 1
        log["last_error"] = f"{type(e).__name__}: {e}"[:250]
        return []
    out = []
    for entry in re.findall(r"<entry>(.*?)</entry>", xml, re.S):
        def tag(t):
            m = re.search(fr"<{t}>(.*?)</{t}>", entry, re.S)
            return re.sub(r"\s+", " ", m.group(1)).strip() if m else ""
        date = tag("published")[:10]
        if date < since:
            continue
        out.append({
            "source": "arxiv", "doi": "", "title": openalex.clean_text(tag("title")),
            "venue": "arXiv (preprint)",
            "authors": [openalex.clean_text(n)
                        for n in re.findall(r"<name>(.*?)</name>", entry)],
            "date": date, "created": date, "type": "preprint",
            "abstract": openalex.cap_abstract(tag("summary")),
            "concept_ids": [], "countries": [],
            "oa_url": (re.search(r"<id>(.*?)</id>", entry) or [None, ""])[1],
        })
    return out


def harvest_osf(since: str, logs: dict | None = None) -> list[dict]:
    out = []
    logs = {} if logs is None else logs
    for prov in OSF_PROVIDERS:
        log = logs.setdefault(prov, {})
        venue = {"socarxiv": "SocArXiv (preprint)"}[prov]
        osf_base = cfg("OSF_BASE", "https://api.osf.io").rstrip("/")
        url = (osf_base + "/v2/preprints/?filter[provider]=" + prov
               + "&filter[date_published][gte]=" + since
               + "&page[size]=100&sort=-date_published")
        pulled = 0
        while url and pulled < OSF_MAX_PER_PROVIDER:
            d = openalex.get_json(url, log=log)
            if not d:
                break
            for r in d.get("data", []):
                a = r.get("attributes") or {}
                doi = ((r.get("links") or {}).get("preprint_doi") or "")
                doi = re.sub(r"_v\d+$", "", doi.replace("https://doi.org/", ""))
                out.append({
                    "source": prov, "doi": doi,
                    "title": openalex.clean_text((a.get("title") or "").strip()),
                    "venue": venue, "authors": [],
                    "date": (a.get("date_published") or "")[:10],
                    "created": (a.get("date_published") or "")[:10],
                    "type": "preprint",
                    "abstract": openalex.cap_abstract(a.get("description") or ""),
                    "concept_ids": [], "countries": [],
                    "oa_url": ((r.get("links") or {}).get("html") or ""),
                })
            pulled += len(d.get("data", []))
            url = (d.get("links") or {}).get("next")
        log["fetched"] = pulled
        print(f"[gather] {prov}: {pulled} preprints", file=sys.stderr)
    return out


def harvest_psyarxiv(since: str, log: dict | None = None) -> list[dict]:
    """PsyArXiv left OSF on 2026-12-03. Every preprint still gets a DOI, and
    Crossref returns those with abstracts, whatever platform hosts them."""
    log = {} if log is None else log
    data = openalex.get_json(
        f"{cfg('CROSSREF_BASE').rstrip('/')}/works?filter=prefix:{PSYARXIV_PREFIX},"
        f"from-posted-date:{since}&rows=1000&sort=created&order=desc"
        f"&select=DOI,title,abstract,author,posted,resource"
        f"&mailto={urllib.parse.quote(cfg('OPENALEX_MAILTO'))}", log=log)
    items = ((data or {}).get("message") or {}).get("items") or []
    out = []
    for w in items:
        # each version has its own DOI (..._v2) next to the preprint's
        doi = re.sub(r"_v\d+$", "", (w.get("DOI") or "").lower())
        parts = ((w.get("posted") or {}).get("date-parts") or [[]])[0]
        date = "-".join(f"{n:02d}" for n in parts) if len(parts) == 3 else since
        abstract = re.sub(r"<jats:title>.*?</jats:title>|<[^>]+>", " ",
                          w.get("abstract") or "", flags=re.S)
        out.append({
            "source": "psyarxiv", "doi": doi,
            "title": openalex.clean_text(" ".join(w.get("title") or []).strip()),
            "venue": "PsyArXiv (preprint)",
            "authors": [openalex.clean_text(
                f"{a.get('given', '')} {a.get('family', '')}".strip())
                for a in w.get("author") or []],
            "date": date, "created": date, "type": "preprint",
            "abstract": openalex.cap_abstract(re.sub(r"\s+", " ", abstract)),
            "concept_ids": [], "countries": [],
            "oa_url": f"https://doi.org/{doi}",
        })
    log["fetched"] = len(items)
    print(f"[gather] psyarxiv: {len(items)} records", file=sys.stderr)
    return out


# --- persistence -------------------------------------------------------------

def _fill_abstract(con, key: str, abstract: str) -> int:
    """Give a paper saved without an abstract the one that has since arrived.
    It counts as first seen today, so it gets the full shortlist window."""
    return con.execute(
        "UPDATE papers SET abstract=?, first_seen=? WHERE key=? AND abstract=''",
        (abstract, appdb.today(), key)).rowcount


def recheck_abstracts(con, log: dict | None = None) -> int:
    """Look up papers that still had no abstract 30 and 60 days after they
    were first seen. Returns how many have one now."""
    base = cfg("OPENALEX_BASE").rstrip("/")
    days = [(dt.date.today() - dt.timedelta(days=n)).isoformat()
            for n in ABSTRACT_RECHECK_DAYS]
    # "," and "|" separate values in an OpenAlex filter
    keys = {r["doi"].lower(): r["key"] for r in con.execute(
        "SELECT key, doi FROM papers WHERE abstract='' AND doi != '' AND "
        f"first_seen IN ({','.join('?' * len(days))})", days).fetchall()
        if not re.search(r"[,|]", r["doi"])}
    dois, filled = list(keys), 0
    for i in range(0, len(dois), 50):
        chunk = urllib.parse.quote("|".join(dois[i:i + 50]))
        data = openalex.get_json(
            f"{base}/works?filter=doi:{chunk}&per-page=50"
            f"&select={OPENALEX_FIELDS}", log=log)
        for w in (data or {}).get("results") or []:
            rec = openalex.parse_work(w)
            key = keys.get(rec["doi"].lower())
            if key and rec["abstract"] and keep(rec):
                filled += _fill_abstract(con, key, rec["abstract"])
        con.commit()
        time.sleep(0.2)
    return filled


def insert_new(con, records: list[dict], stats: dict | None = None) -> int:
    """Dedupe within batch + against papers.key; insert only new rows. A known
    paper that had no abstract gets it filled in (counted in stats)."""
    seen_batch: set[str] = set()
    n = 0
    for rec in records:
        if not keep(rec):
            continue
        k = key_of(rec)
        if not k or k in seen_batch:
            continue
        seen_batch.add(k)
        cur = con.execute(
            "INSERT OR IGNORE INTO papers(key, doi, title, venue, authors_json, "
            "pub_date, created_date, type, abstract, oa_url, source, source_id, "
            "concept_ids_json, countries_json, first_seen) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (k, rec.get("doi", ""), rec.get("title", ""), rec.get("venue", ""),
             json.dumps(rec.get("authors", [])[:20]), rec.get("date", ""),
             rec.get("created", ""), rec.get("type", ""),
             rec.get("abstract", ""), rec.get("oa_url", ""),
             rec.get("source", ""), rec.get("source_id", ""),
             json.dumps(rec.get("concept_ids", [])),
             json.dumps(rec.get("countries", [])), appdb.today()))
        n += cur.rowcount
        if not cur.rowcount and rec.get("abstract"):
            filled = _fill_abstract(con, k, rec["abstract"])
            if stats is not None:
                stats["filled"] = stats.get("filled", 0) + filled
    con.commit()
    return n


def run(con, since: str | None = None) -> dict:
    """The gather stage. Returns a summary dict for pipeline_runs.detail."""
    if since is None:
        has_any = con.execute("SELECT COUNT(*) c FROM papers").fetchone()["c"]
        days = 14 if not has_any else cfg_int("GATHER_WINDOW_DAYS")
        since = (dt.date.today() - dt.timedelta(days=days)).isoformat()
    concepts = union_concepts(con)
    # what each source returned before filtering, and what failed: the health
    # check reads this, since a source that stops answering is not an error here
    logs: dict[str, dict] = {"openalex": {}, "arxiv": {}}
    stats: dict = {}
    n_oa = fetched = 0
    for recs in harvest_openalex(concepts, since, log=logs["openalex"]):
        fetched += len(recs)
        n_oa += insert_new(con, recs, stats)
    ax = harvest_arxiv(since, log=logs["arxiv"])
    n_ax = insert_new(con, ax, stats)
    n_osf = insert_new(con, harvest_osf(since, logs), stats)
    n_osf += insert_new(con, harvest_psyarxiv(
        since, logs.setdefault("psyarxiv", {})), stats)
    pj = harvest_priority_journals(con, since, log=logs["openalex"])
    n_pj = insert_new(con, pj, stats)
    n_late = recheck_abstracts(con, log=logs["openalex"])
    logs["openalex"]["fetched"] = fetched + len(pj)
    logs["arxiv"]["fetched"] = len(ax)
    n_src = enrich_sources(con)
    summary = {"since": since, "concepts": len(concepts),
               "new_openalex": n_oa, "new_arxiv": n_ax, "new_osf": n_osf,
               "new_priority_journal": n_pj, "sources_enriched": n_src,
               "abstracts_filled": stats.get("filled", 0) + n_late,
               "sources": logs}
    print(f"[gather] {summary}", file=sys.stderr)
    return summary
