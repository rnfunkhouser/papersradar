# SPDX-License-Identifier: AGPL-3.0-or-later
"""Provider quota accounting: DB counters, daily caps enforced by the router
and the embedder, error counting."""
import datetime as dt

import pytest

from app import db as appdb
from pipeline import providers
from pipeline.embedder import NemotronEmbedder, QuotaExceeded


def test_counters_accumulate(test_db):
    assert appdb.provider_calls_today(test_db, "groq") == 0
    assert appdb.record_provider(test_db, "groq", True, "m1") == 1
    assert appdb.record_provider(test_db, "groq", True, "m2") == 2
    assert appdb.record_provider(test_db, "groq", False, "boom") == 2   # errors don't count ok
    row = test_db.execute("SELECT * FROM provider_usage WHERE provider='groq'").fetchone()
    assert row["ok_count"] == 2 and row["err_count"] == 1
    assert row["last_detail"] == "boom"


def test_counters_roll_over_by_date(test_db):
    appdb.record_provider(test_db, "gemini", True)
    yesterday = (dt.date.today() - dt.timedelta(days=1)).isoformat()
    test_db.execute("UPDATE provider_usage SET date=? WHERE provider='gemini'",
                    (yesterday,))
    test_db.commit()
    assert appdb.provider_calls_today(test_db, "gemini") == 0
    assert appdb.record_provider(test_db, "gemini", True) == 1


def test_router_respects_daily_cap(test_db, monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "k")
    monkeypatch.setenv("GEMINI_API_KEY", "")
    monkeypatch.setenv("CEREBRAS_API_KEY", "")
    monkeypatch.setenv("OPENROUTER_API_KEY", "")
    providers._CON = None
    cap = next(p["rpd"] for p in providers.PROVIDERS if p["name"] == "groq")
    test_db.execute(
        "INSERT INTO provider_usage(date, provider, ok_count) VALUES(?,?,?)",
        (appdb.today(), "groq", cap))
    test_db.commit()
    with pytest.raises(providers.ProvidersUnavailable) as e:
        providers.chat("s", "u")
    assert "daily cap" in str(e.value)


def test_router_requires_some_key(test_db, monkeypatch):
    for env in ("GROQ_API_KEY", "GEMINI_API_KEY", "CEREBRAS_API_KEY",
                "OPENROUTER_API_KEY"):
        monkeypatch.setenv(env, "")
    with pytest.raises(providers.ProvidersUnavailable):
        providers.require_any_key()


def test_embedder_respects_openrouter_cap(test_db, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    providers._CON = None
    emb = NemotronEmbedder()
    test_db.execute(
        "INSERT INTO provider_usage(date, provider, ok_count) VALUES(?,?,?)",
        (appdb.today(), "openrouter", emb.rpd))
    test_db.commit()
    with pytest.raises(QuotaExceeded):
        emb.embed(["some text"])


def test_batch_judging_call_budget():
    """The 8-per-call batching is the quota saver: verify call math."""
    from pipeline.judging import BATCH_SIZE
    shortlist = 40
    calls_per_user = -(-shortlist // BATCH_SIZE)
    assert calls_per_user == 5
    groq_rpd = next(p["rpd"] for p in providers.PROVIDERS if p["name"] == "groq")
    assert groq_rpd // calls_per_user == 200         # base DESIGN.md user ceiling

    # WITH priority journals maxed out (worst case): +PRIORITY_JOURNAL_MAX_PER_USER
    # guaranteed slots -> 50 papers -> 7 calls/user/day -> ~142 users on Groq
    # alone (fallbacks push it back up; steady state is far cheaper because
    # judgments are cached). See DESIGN.md par.5.
    from app.config import cfg_int
    worst = shortlist + cfg_int("PRIORITY_JOURNAL_MAX_PER_USER")
    calls_worst = -(-worst // BATCH_SIZE)
    assert calls_worst == 7
    assert groq_rpd // calls_worst == 142


def test_coach_budget_is_bounded_per_user():
    """Coach endpoints add at most COACH_DAILY_LIMIT chat calls/user/day on
    top of judging — bounded, shared across all coach modes, and visible in
    the same provider_usage counters the admin page reads."""
    from app.config import cfg_int
    assert cfg_int("COACH_DAILY_LIMIT") == 10


def test_openrouter_rpd_is_configurable(test_db, monkeypatch):
    """OPENROUTER_RPD raises the account-dependent OpenRouter cap (50 plain
    free -> 1,000 after a one-time $10 credit purchase) for BOTH enforcement
    points: the embedder's cap check and the chat router's skip logic."""
    from pipeline.embedder import NemotronEmbedder
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    for env in ("GROQ_API_KEY", "GEMINI_API_KEY", "CEREBRAS_API_KEY"):
        monkeypatch.setenv(env, "")
    providers._CON = None
    # default ships at the safe plain-free value
    monkeypatch.delenv("OPENROUTER_RPD", raising=False)
    assert NemotronEmbedder().rpd == 50
    p_or = next(p for p in providers.PROVIDERS if p["name"] == "openrouter")
    assert providers.provider_rpd(p_or) == 50
    # upgraded account: env raises both
    monkeypatch.setenv("OPENROUTER_RPD", "1000")
    assert NemotronEmbedder().rpd == 1000
    assert providers.provider_rpd(p_or) == 1000
    # enforcement uses the knob: 50 used calls no longer trips either cap
    test_db.execute(
        "INSERT INTO provider_usage(date, provider, ok_count) VALUES(?,?,?)",
        (appdb.today(), "openrouter", 50))
    test_db.commit()
    captured = {}

    def fake_post(url, payload, key, timeout, provider=None):
        captured["url"] = url
        return {"choices": [{"message": {"content": "ok"}}]}
    monkeypatch.setattr(providers, "_post_json", fake_post)
    out, served = providers.chat("s", "u")
    assert served == "openrouter" and out == "ok"
    # and at the knob value the router refuses again
    monkeypatch.setenv("OPENROUTER_RPD", "50")
    with pytest.raises(providers.ProvidersUnavailable) as e:
        providers.chat("s", "u")
    assert "daily cap (50)" in str(e.value)


class _FakeResp:
    def __init__(self, payload):
        self._p = payload

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self, *a):
        import json
        return json.dumps(self._p).encode()


def _fake_openrouter(monkeypatch, calls):
    """Free endpoint answers HTTP 400 (retired/degraded); paid one works."""
    import io
    import json
    import urllib.error
    from pipeline import embedder

    def fake_urlopen(req, timeout=0, context=None):
        body = json.loads(req.data)
        calls.append(body["model"])
        if body["model"].endswith(":free"):
            raise urllib.error.HTTPError(req.full_url, 400, "degraded", {},
                                         io.BytesIO(b'{"error":"DEGRADED"}'))
        return _FakeResp({"data": [{"index": i, "embedding": [3.0, 4.0]}
                                   for i in range(len(body["input"]))]})
    monkeypatch.setattr(embedder.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(NemotronEmbedder, "rpm", 10 ** 9)   # no pacing sleeps


def test_embedder_free_failure_stops_without_paid_fallback(test_db, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    monkeypatch.setenv("EMBED_PAID_FALLBACK", "0")
    providers._CON = None
    calls = []
    _fake_openrouter(monkeypatch, calls)
    with pytest.raises(QuotaExceeded):
        NemotronEmbedder().embed(["a"])
    assert calls == [NemotronEmbedder.model_id]


def test_embedder_falls_back_to_paid_endpoint(test_db, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    monkeypatch.setenv("EMBED_PAID_FALLBACK", "1")
    providers._CON = None
    calls = []
    _fake_openrouter(monkeypatch, calls)
    emb = NemotronEmbedder()
    vecs = emb.embed(["a"] * 70)                 # two requests of <= 64 texts
    assert len(vecs) == 70 and vecs[0] == pytest.approx([0.6, 0.8])
    # one failed free attempt, then paid for the rest of the run (sticky)
    assert calls == [emb.model_id, emb.paid_model_id, emb.paid_model_id]


def test_embed_stage_only_embeds_shortlist_window(test_db, monkeypatch):
    from pipeline import run_daily
    from pipeline.shortlist import WINDOW_DAYS

    class Fake:
        name = "fake"

        def embed(self, texts):
            return [[1.0, 0.0] for _ in texts]
    monkeypatch.setattr(run_daily, "get_embedder", lambda: Fake())
    old = (dt.date.today() - dt.timedelta(days=WINDOW_DAYS + 5)).isoformat()
    for key, seen in (("new", appdb.now()), ("old", old + "T00:00:00")):
        test_db.execute(
            "INSERT INTO papers(key, title, abstract, first_seen) VALUES(?,?,?,?)",
            (key, key, "abs", seen))
    test_db.commit()
    assert run_daily.stage_embed(test_db)["embedded"] == 1
    keys = [r["key"] for r in test_db.execute(
        "SELECT p.key FROM paper_embeddings pe JOIN papers p ON p.id=pe.paper_id")]
    assert keys == ["new"]
