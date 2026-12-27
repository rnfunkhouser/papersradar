# SPDX-License-Identifier: AGPL-3.0-or-later
"""Auth: magic-link token lifecycle, session signing, rate limiting,
secret-at-rest encryption."""
import datetime as dt

import pytest

from app import auth
from app import db as appdb


def test_email_validation():
    assert auth.valid_email("a@b.co")
    assert not auth.valid_email("not-an-email")
    assert not auth.valid_email("")
    assert not auth.valid_email("a b@c.d")


def test_token_roundtrip_single_use(test_db):
    token, url = auth.issue_token(test_db, "X@Example.com")
    assert token in url
    assert auth.redeem_token(test_db, token) == "x@example.com"
    assert auth.redeem_token(test_db, token) is None          # single-use


def test_token_unknown_and_expired(test_db):
    assert auth.redeem_token(test_db, "bogus") is None
    token, _ = auth.issue_token(test_db, "y@example.com")
    past = (dt.datetime.now() - dt.timedelta(minutes=1)).isoformat()
    test_db.execute("UPDATE auth_tokens SET expires_at=?", (past,))
    test_db.commit()
    assert auth.redeem_token(test_db, token) is None


def test_dev_link_stored_only_without_smtp(test_db, monkeypatch):
    auth.issue_token(test_db, "dev@example.com")
    row = test_db.execute("SELECT dev_link FROM auth_tokens WHERE email=?",
                          ("dev@example.com",)).fetchone()
    assert row["dev_link"]                                     # SMTP unset in tests
    monkeypatch.setenv("SMTP_HOST", "smtp.example.com")
    auth.issue_token(test_db, "prod@example.com")
    row = test_db.execute("SELECT dev_link FROM auth_tokens WHERE email=?",
                          ("prod@example.com",)).fetchone()
    assert row["dev_link"] is None


def test_session_sign_verify_tamper():
    cookie = auth.make_session(42)
    assert auth.read_session(cookie) == 42
    uid, exp, sig = cookie.split(".")
    assert auth.read_session(f"43.{exp}.{sig}") is None        # tampered uid
    assert auth.read_session("garbage") is None
    assert auth.read_session(None) is None


def test_session_expiry(monkeypatch):
    cookie = auth.make_session(7)
    uid, exp, _ = cookie.split(".")
    old_exp = str(int(dt.datetime.now().timestamp()) - 10)
    forged = f"{uid}.{old_exp}." + auth._sign(f"{uid}.{old_exp}")
    assert auth.read_session(forged) is None                   # expired but validly signed


def test_rate_limit_per_email(test_db):
    for _ in range(auth.RATE_PER_EMAIL):
        auth.check_rate_limit(test_db, "spam@example.com", "1.2.3.4")
    with pytest.raises(auth.RateLimited):
        auth.check_rate_limit(test_db, "spam@example.com", "5.6.7.8")
    # a different email from a different IP still passes
    auth.check_rate_limit(test_db, "ok@example.com", "9.9.9.9")


def test_rate_limit_per_ip(test_db):
    for i in range(auth.RATE_PER_IP):
        auth.check_rate_limit(test_db, f"u{i}@example.com", "8.8.8.8")
    with pytest.raises(auth.RateLimited):
        auth.check_rate_limit(test_db, "new@example.com", "8.8.8.8")


def test_secret_encryption_roundtrip():
    ct = auth.encrypt_secret("zotero-key-XYZ")
    assert ct and "zotero-key-XYZ" not in ct
    assert auth.decrypt_secret(ct) == "zotero-key-XYZ"
    assert auth.encrypt_secret("") == ""
    assert auth.decrypt_secret("") == ""
    assert auth.decrypt_secret("not-base64!!") == ""


def test_link_get_does_not_consume_token(client, test_db):
    """Email link-scanners GET the URL before the person clicks; the GET must
    only show the confirm page. Only the POST redeems (single-use)."""
    r = client.post("/login", data={"email": "scan@example.com"})
    assert r.status_code == 200
    row = test_db.execute("SELECT dev_link FROM auth_tokens WHERE email=?",
                          ("scan@example.com",)).fetchone()
    token = row["dev_link"].split("/auth/")[1]
    for _ in range(3):                                   # scanner prefetches
        r = client.get(f"/auth/{token}")
        assert r.status_code == 200 and "Confirm sign-in" in r.text
    r = client.post(f"/auth/{token}")                    # the person clicks
    assert r.status_code == 303
    r = client.post(f"/auth/{token}")                    # second use refused
    assert r.status_code == 400
    r = client.get(f"/auth/{token}")                     # and GET now refused too
    assert r.status_code == 400
    assert client.get("/auth/bogus").status_code == 400


def test_trap_field_blocks_without_sending(client, monkeypatch):
    from app import routes_public
    monkeypatch.setattr(routes_public.mailer, "send_magic_link",
                        lambda *a: pytest.fail("a link was sent"))
    r = client.post("/login", data={"email": "bot@x.org", "leave_blank": "hello"})
    assert r.status_code == 400 and "admin@papersradar.com" in r.text
    form = client.get("/login").text
    assert 'name="leave_blank" tabindex="-1" autocomplete="off"' in form


def test_new_address_cap_never_blocks_existing_users(test_db, monkeypatch):
    from app import auth, db
    monkeypatch.setattr(auth, "NEW_ADDRESSES_PER_DAY", 2)
    db.ensure_user(test_db, "member@x.org")
    auth.check_rate_limit(test_db, "n1@x.org", "1.1.1.1")
    auth.check_rate_limit(test_db, "n2@x.org", "1.1.1.2")
    with pytest.raises(auth.RateLimited):
        auth.check_rate_limit(test_db, "n3@x.org", "1.1.1.3")
    auth.check_rate_limit(test_db, "n1@x.org", "1.1.1.1")        # asking again is fine
    auth.check_rate_limit(test_db, "member@x.org", "1.1.1.4")


def _aged_cookie(uid: int, days_since_login: int) -> str:
    exp = int((dt.datetime.now() + dt.timedelta(
        days=auth.SESSION_TTL_DAYS - days_since_login)).timestamp())
    payload = f"{uid}.{exp}"
    return payload + "." + auth._sign(payload)


def _days_left(cookie: str) -> float:
    return (int(cookie.split(".")[1]) - dt.datetime.now().timestamp()) / 86400


def test_a_visit_restarts_the_90_days(client, test_db):
    uid = appdb.ensure_user(test_db, "back@x.org")["id"]
    client.cookies.set("pr_session", _aged_cookie(uid, 80))
    r = client.get("/about")
    assert _days_left(r.cookies["pr_session"]) > 89
    assert auth.read_session(r.cookies["pr_session"]) == uid
    set_cookie = r.headers["set-cookie"].lower()
    assert "httponly" in set_cookie and "samesite=lax" in set_cookie


def test_renewal_happens_at_most_once_a_day_and_never_undoes_sign_out(client, test_db):
    uid = appdb.ensure_user(test_db, "same@x.org")["id"]
    client.cookies.set("pr_session", _aged_cookie(uid, 0))
    assert "set-cookie" not in client.get("/about").headers      # already fresh
    client.cookies.clear()
    assert "set-cookie" not in client.get("/about").headers      # not signed in
    client.cookies.set("pr_session", _aged_cookie(uid, 91))
    assert "set-cookie" not in client.get("/about").headers      # expired stays so
    client.cookies.clear()
    client.cookies.set("pr_session", _aged_cookie(999999, 80))
    assert "set-cookie" not in client.get("/about").headers      # deleted account
    client.cookies.clear()
    client.cookies.set("pr_session", _aged_cookie(uid, 80))
    out = client.get("/logout").headers.get_list("set-cookie")
    assert len(out) == 1 and "max-age=0" in out[0].lower()
