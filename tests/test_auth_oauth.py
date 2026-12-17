#!/usr/bin/env python3
"""Test credential validation, OAuth state transitions, persistence and keepalive scheduling."""

import base64
import json
import sys
import tempfile
import time
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # Allow direct execution.

from app import auth_oauth, client_profiles, client_versions
from app.auth_oauth import (
    OAuthManager, build_auth_file, merge_existing_accounts, validate_cred_data,
    _norm_ts, _normalize_origin, _token_issuer_origin,
)
import converter


def _jwt(iss: str) -> str:
    payload = base64.urlsafe_b64encode(json.dumps({"iss": iss}).encode()).rstrip(b"=").decode()
    return f"header.{payload}.sig"


def _cred(uid="u1", domain="www.codebuddy.cn", token=None):
    return {
        "account": {"uid": uid, "nickname": "n"},
        "auth": {"accessToken": token or _jwt(f"https://{domain}/auth/realms/copilot"),
                 "refreshToken": "r", "domain": domain},
    }


def test_validate_cred_data():
    assert validate_cred_data(_cred()) == ("u1", None)
    assert validate_cred_data(_cred(domain="www.workbuddy.ai"))[1] is None       # International site
    assert validate_cred_data(_cred(domain="copilot.tencent.com"))[1] is None    # Keycloak issuer
    # Fall back to the JWT issuer when the domain is absent.
    c = _cred()
    c["auth"].pop("domain")
    assert validate_cred_data(c) == ("u1", None)
    # Fall back to accounts[0] when account is absent.
    c = _cred()
    c["accounts"] = [c.pop("account")]
    assert validate_cred_data(c) == ("u1", None)
    assert validate_cred_data(None)[1]
    assert validate_cred_data({"account": {"uid": "u"}})[1]                      # Missing token
    assert validate_cred_data({"auth": {"accessToken": "t", "domain": "www.codebuddy.cn"}})[1]  # Missing UID
    bad = _cred(domain="evil.example.com")
    bad["auth"]["accessToken"] = "not-a-jwt"
    uid, err = validate_cred_data(bad)
    assert uid is None and "允许列表" in err
    # Reject nonfinite, Boolean, zero and out-of-range timestamps.
    for field in ("expiresAt", "lastRefreshTime"):
        for bad_ts in (float("nan"), float("inf"), float("-inf"), True, 0, -1,
                       4102444800000, 99999999999999, 10**1000, -(10**1000)):
            c = _cred()
            c["auth"][field] = bad_ts
            assert validate_cred_data(c)[1], (field, bad_ts)
        for valid_ts in (1, 1893456000000, 4102444799999, 1893456000000.5):
            c = _cred()
            c["auth"][field] = valid_ts
            assert validate_cred_data(c) == ("u1", None)
    c = _cred()
    c["auth"]["expiresAt"] = 1893456000000  # 2030-01-01 in milliseconds
    assert validate_cred_data(c) == ("u1", None)
    # Reject nonstandard JSON constants.
    from app.auth_oauth import loads_strict
    for text in ('{"a": NaN}', '{"a": Infinity}', '{"a": -Infinity}'):
        try:
            loads_strict(text)
            raise AssertionError(text)
        except ValueError:
            pass
    assert loads_strict('{"a": 1.5}') == {"a": 1.5}
    print("✅ test_validate_cred_data")


def test_plaintext_token_guard():
    from app.auth_oauth import AuthTokenTypeError, ensure_plaintext_tokens
    ensure_plaintext_tokens({})
    ensure_plaintext_tokens({"accessToken": "t", "refreshToken": "r"})
    for field in ("accessToken", "refreshToken"):
        for bad in ({"$wbEncrypted": 1, "envelope": "x"}, 5, ["x"], True):
            try:
                ensure_plaintext_tokens({field: bad})
                raise AssertionError((field, bad))
            except AuthTokenTypeError as e:
                assert field in str(e)
    # Import validation keeps rejecting envelope files before persistence,
    # including a plaintext accessToken paired with an envelope refreshToken or alias.
    envelope = _cred(domain="www.workbuddy.ai")
    envelope["auth"]["accessToken"] = {"$wbEncrypted": 1, "envelope": "x"}
    uid, err = validate_cred_data(envelope)
    assert uid is None and "accessToken" in err
    for field in ("refreshToken", "refresh_token", "access_token", "token"):
        c = _cred(domain="www.workbuddy.ai")
        c["auth"][field] = {"$wbEncrypted": 1, "envelope": "x"}
        uid, err = validate_cred_data(c)
        assert uid is None and field in err, field
    alias = _cred(domain="www.workbuddy.ai")
    alias["auth"].pop("accessToken")
    alias["auth"]["access_token"] = "plain-token"
    assert validate_cred_data(alias) == ("u1", None)
    print("✅ test_plaintext_token_guard")


def test_helpers():
    assert _normalize_origin("www.codebuddy.cn") == "https://www.codebuddy.cn"
    assert _normalize_origin("https://WWW.workbuddy.ai/x") == "https://www.workbuddy.ai"
    assert _normalize_origin("") == ""
    assert _token_issuer_origin(_jwt("https://www.workbuddy.cn/auth/realms/c")) == "https://www.workbuddy.cn"
    assert _token_issuer_origin("bad") == ""
    assert _norm_ts(1_700_000_000) == 1_700_000_000_000        # Seconds to milliseconds
    assert _norm_ts(1_700_000_000_000) == 1_700_000_000_000    # Milliseconds unchanged
    assert _norm_ts("1700000000") == 1_700_000_000_000
    assert _norm_ts(True) is None and _norm_ts(-1) is None and _norm_ts("x") is None
    print("✅ test_helpers")


def test_build_auth_file():
    now = time.time() * 1000
    tok = {"accessToken": "at", "refreshToken": "rt", "domain": "www.codebuddy.cn",
           "expiresIn": 7200, "refreshExpiresIn": 864000, "idToken": "keep-me"}
    acc = {"uid": "u9", "nickname": "九", "extra": 1}
    c = build_auth_file(tok, acc)
    a, au = c["account"], c["auth"]
    assert a["uid"] == "u9" and a["lastLogin"] is True and a["pluginEnabled"] is True
    assert a["type"] == "personal" and a["extra"] == 1                       # Preserve extra fields.
    assert au["accessToken"] == "at" and au["refreshToken"] == "rt"
    assert au["tokenType"] == "Bearer" and au["idToken"] == "keep-me"        # Preserve upstream metadata.
    assert abs(au["expiresAt"] - (now + 7200_000)) < 2000
    assert au["expiresIn"] <= 7200 and au["lastRefreshTime"] >= now - 2000
    assert au["refreshExpiresAt"] > au["expiresAt"]
    assert c["accounts"] == c["allAccounts"] and c["accounts"][0]["uid"] == "u9"
    # Accept snake_case aliases and second-based expiry.
    c2 = build_auth_file({"access_token": "x", "refresh_token": "y", "expires_at": 1_800_000_000},
                         {"uid": "u"})
    assert c2["auth"]["accessToken"] == "x" and c2["auth"]["expiresAt"] == 1_800_000_000_000
    # Missing expiry metadata
    c3 = build_auth_file({"accessToken": "x"}, {"uid": "u"})
    assert c3["auth"]["expiresIn"] == 0 and "expiresAt" not in c3["auth"]
    print("✅ test_build_auth_file")


def test_merge_existing_accounts():
    cred = build_auth_file({"accessToken": "x"}, {"uid": "new"})
    existing = {"allAccounts": [{"uid": "old1"}, {"uid": "new", "stale": True}, {"uid": "old2"}]}
    merged = merge_existing_accounts(cred, existing)
    uids = [a["uid"] for a in merged["allAccounts"]]
    assert uids == ["old1", "old2", "new"]                # Deduplicate and append the new account.
    assert merged["accounts"][-1]["uid"] == "new"
    same = merge_existing_accounts(build_auth_file({"accessToken": "x"}, {"uid": "new"}), None)
    assert [a["uid"] for a in same["allAccounts"]] == ["new"]
    print("✅ test_merge_existing_accounts")


class _Resp:
    def __init__(self, payload):
        self._p = payload

    def json(self):
        return self._p


class _FakeClient:
    """Route synthetic HTTP requests by URL and record method/path calls."""
    routes = {}
    calls = []
    header_log = []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def post(self, url, headers=None, json=None):
        type(self).calls.append(("POST", url))
        type(self).header_log.append(("POST", url, dict(headers or {})))
        for k, v in type(self).routes.items():
            if k in url:
                return _Resp(v() if callable(v) else v)
        raise AssertionError(f"未 mock 的 POST: {url}")

    def get(self, url, headers=None):
        type(self).calls.append(("GET", url))
        type(self).last_headers = headers
        type(self).header_log.append(("GET", url, dict(headers or {})))
        for k, v in type(self).routes.items():
            if k in url:
                return _Resp(v() if callable(v) else v)
        raise AssertionError(f"未 mock 的 GET: {url}")


def _manager(routes, **kw):
    _FakeClient.routes = routes
    _FakeClient.calls = []
    _FakeClient.header_log = []
    return OAuthManager(http_factory=_FakeClient, **kw)


def test_oauth_full_flow():
    granted = {"v": False}
    routes = {
        "/auth/state": {"code": 0, "data": {"state": "st-1"}},
        "/auth/token": lambda: ({"code": 0, "data": {"accessToken": "at", "refreshToken": "rt",
                                                     "domain": "www.codebuddy.cn", "expiresIn": 7200}}
                                if granted["v"] else {"code": 10001, "msg": "pending"}),
        "/login/account": {"code": 0, "data": {"uid": "u1", "nickname": "甲"}},
    }
    m = _manager(routes)
    r = m.start("cn")
    assert r["login_id"].startswith("oa_") and r["expires_in"] == 600
    assert r["verification_uri"] == "https://www.codebuddy.cn/login?state=st-1"  # Default authorization URL
    assert m.poll(r["login_id"]) == {"done": False}                              # Authorization pending
    granted["v"] = True
    r2 = m.poll(r["login_id"])
    assert r2["done"] and r2["uid"] == "u1" and r2["nickname"] == "甲"
    assert r2["cred"]["auth"]["accessToken"] == "at"
    assert _FakeClient.last_headers["Authorization"] == "Bearer at"
    assert _FakeClient.last_headers["X-Domain"] == "www.codebuddy.cn"
    r3 = m.poll(r["login_id"])                                                   # Reuse the cached result.
    assert r3["done"] and r3["uid"] == "u1"
    assert validate_cred_data(r3["cred"])[1] is None                             # Validate before persistence.
    print("✅ test_oauth_full_flow")


def test_oauth_international_states_keep_their_own_host():
    hosts = {"intl": "www.workbuddy.ai", "intl-codebuddy": "www.codebuddy.ai"}
    routes = {}
    for site, host in hosts.items():
        prefix = f"https://{host}/v2/plugin"
        routes[f"{prefix}/auth/state"] = {"code": 0, "data": {"state": site}}
        routes[f"{prefix}/auth/token?state={site}"] = {"code": 0, "data": {
            "accessToken": _jwt(f"https://{host}/auth/realms/copilot"), "domain": host}}
        routes[f"{prefix}/login/account?state={site}"] = {"code": 0, "data": {"uid": "same-user"}}
    manager = _manager(routes)
    work = manager.start("intl")
    cli = manager.start(" INTL-CODEBUDDY ")
    assert work["verification_uri"] == "https://www.workbuddy.ai/login?state=intl"
    assert cli["verification_uri"] == "https://www.codebuddy.ai/login?state=intl-codebuddy"
    assert _FakeClient.calls == [
        ("POST", "https://www.workbuddy.ai/v2/plugin/auth/state?platform=workbuddy"),
        ("POST", "https://www.codebuddy.ai/v2/plugin/auth/state?platform=CLI"),
    ]
    for site, started, profile in (("intl-codebuddy", cli, "intl-cli"), ("intl", work, "intl-work")):
        result = manager.poll(started["login_id"])
        assert result["done"] and validate_cred_data(result["cred"]) == ("same-user", None)
        assert auth_oauth.profile_for_auth(result["cred"]["auth"]) == profile
        prefix = f"https://{hosts[site]}/v2/plugin"
        assert _FakeClient.calls[-2:] == [("GET", f"{prefix}/auth/token?state={site}"),
                                       ("GET", f"{prefix}/login/account?state={site}")]
        assert _FakeClient.last_headers["X-Domain"] == hosts[site]
        count = len(_FakeClient.calls)
        assert manager.poll(started["login_id"]) == result
        assert len(_FakeClient.calls) == count
    print("test_oauth_international_states_keep_their_own_host passed")


def test_oauth_user_agent_uses_site_profile_and_tracks_versions():
    routes = {
        "/auth/state": {"code": 0, "data": {"state": "s"}},
        "/auth/token": {"code": 0, "data": {
            "accessToken": "at", "refreshToken": "rt", "domain": "www.codebuddy.cn", "expiresIn": 7200}},
        "/login/account": {"code": 0, "data": {"uid": "u1"}},
    }
    default = _manager(routes)
    default.start("intl")
    assert _FakeClient.header_log[-1][2]["User-Agent"] == auth_oauth.DEFAULT_UA
    string_ua = _manager(routes, user_agent="custom-ua")
    string_ua.start("intl-codebuddy")
    assert _FakeClient.header_log[-1][2]["User-Agent"] == "custom-ua"
    no_arg = _manager(routes, user_agent=lambda: "no-arg-ua")
    no_arg.start("cn")
    assert _FakeClient.header_log[-1][2]["User-Agent"] == "no-arg-ua"
    custom = _manager(routes, user_agent=lambda profile: f"custom-{profile}")
    custom.start("intl")
    assert _FakeClient.header_log[-1][2]["User-Agent"] == "custom-intl-cli"
    assert converter._OAUTH._ua is client_profiles.cli_user_agent

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        defaults = client_versions.load_defaults()
        defaults_path = root / "client_versions.json"
        defaults_path.write_text(json.dumps(defaults), encoding="utf-8")
        store = client_versions.configure(defaults_path=defaults_path,
                                          override_path=root / client_versions.OVERRIDE_FILENAME)
        try:
            cn_version = defaults["clients"]["cn-cli"]["cli_version"]
            intl_version = defaults["clients"]["intl-cli"]["cli_version"]
            manager = _manager(routes, user_agent=client_profiles.cli_user_agent)
            cn = manager.start("cn")
            assert _FakeClient.header_log[-1][2]["User-Agent"] == f"CLI/{cn_version} CodeBuddy/{cn_version}"
            store.update_client("cn-cli", {"cli_version": "9.8.7"})
            assert manager.poll(cn["login_id"])["done"]
            assert len(_FakeClient.header_log) == 3
            assert all(item[2]["User-Agent"] == "CLI/9.8.7 CodeBuddy/9.8.7"
                       for item in _FakeClient.header_log[-2:])
            intl = manager.start("intl")
            assert _FakeClient.header_log[-1][2]["User-Agent"] == f"CLI/{intl_version} CodeBuddy/{intl_version}"
            codebuddy = manager.start("intl-codebuddy")
            assert _FakeClient.header_log[-1][2]["User-Agent"] == f"CLI/{intl_version} CodeBuddy/{intl_version}"
            store.update_client("intl-cli", {"cli_version": "8.7.6"})
            for started in (intl, codebuddy):
                before = len(_FakeClient.header_log)
                assert manager.poll(started["login_id"])["done"]
                recent = _FakeClient.header_log[before:]
                assert len(recent) == 2
                assert all(headers["User-Agent"] == "CLI/8.7.6 CodeBuddy/8.7.6"
                           for _, _, headers in recent)
        finally:
            client_versions.configure()
    print("✅ test_oauth_user_agent_uses_site_profile_and_tracks_versions")


def test_oauth_edge_cases():
    m = _manager({"/auth/state": {"code": 0, "data": {"state": "s", "authUrl": "https://x/qr"}},
                  "/auth/token": {"code": 0, "data": {"accessToken": "at"}},
                  "/login/account": {"code": 0, "data": {}}})
    assert m.start("intl")["verification_uri"] == "https://x/qr"                 # Prefer upstream authUrl.
    try:
        m.start("xx")
        raise AssertionError("应拒绝未知站点")
    except ValueError:
        pass
    m2 = _manager({"/auth/state": {"code": -1, "msg": "限流"}})
    try:
        m2.start()
        raise AssertionError("缺少 state 应抛错")
    except RuntimeError as e:
        assert "限流" in str(e)
    assert m2.poll("oa_ghost")["error"] == "登录请求不存在或已过期"
    # Missing account UID
    m_acc = _manager({"/auth/state": {"code": 0, "data": {"state": "s"}},
                      "/auth/token": {"code": 0, "data": {"accessToken": "at"}},
                      "/login/account": {"code": 0, "data": {}}})
    r = m_acc.start("cn")
    rr = m_acc.poll(r["login_id"])
    assert rr["done"] and "uid" in rr["error"]
    # Expired authorization
    m3 = _manager({"/auth/state": {"code": 0, "data": {"state": "s"}}}, timeout_s=1)
    r = m3.start()
    m3._states[r["login_id"]]["expires_at"] = time.time() - 1
    assert m3.poll(r["login_id"])["error"] == "登录超时，请重新发起"
    # Transient upstream failures leave authorization pending.
    class _Boom(_FakeClient):
        def get(self, url, headers=None):
            raise ConnectionError("boom")
    _Boom.routes = {}
    m4 = OAuthManager(http_factory=_Boom)
    m4._states["oa_x"] = {"state": "s", "host": "https://www.codebuddy.cn",
                          "expires_at": time.time() + 60, "done": False, "result": None, "error": None}
    assert m4.poll("oa_x") == {"done": False}
    print("✅ test_oauth_edge_cases")


class _StubCM:
    """Provide controllable credential summaries and record refresh scheduling."""
    def __init__(self, summary, fail=False):
        self._s = summary
        self._lock = threading.RLock()
        self._generation = 0
        self._fail = fail
        self.refreshed = 0

    def summary(self):
        return dict(self._s)

    def refresh_if_due(self, margin_s, keepalive_s):
        self.refreshed += 1
        if self._fail:
            raise RuntimeError("refresh token 已失效")
        self._s.update(last_refresh_time=time.time() * 1000,
                       token_expires_at=(time.time() + 3600) * 1000, token_expired=False)
        return True


def _pool_with(entries):
    pool = converter.CredentialPool([], scan=False)
    pool._entries = entries
    return pool


def test_keepalive_refresh():
    now = time.time()
    far_future = (now + 30 * 86400) * 1000
    fresh = _StubCM({"token_expired": False, "token_expires_at": far_future,
                     "last_refresh_time": now * 1000})
    stale = _StubCM({"token_expired": False, "token_expires_at": far_future,
                     "last_refresh_time": (now - 25 * 3600) * 1000})
    never = _StubCM({"token_expired": False, "token_expires_at": far_future,
                     "last_refresh_time": 0})
    expiring = _StubCM({"token_expired": False, "token_expires_at": (now + 60) * 1000,
                        "last_refresh_time": now * 1000})
    failing = _StubCM({"token_expired": False, "token_expires_at": far_future,
                       "last_refresh_time": 0}, fail=True)
    es = [{"id": f"/tmp/{i}.info", "cm": cm, "fail_until": 0.0, "uid": str(i)}
          for i, cm in enumerate([fresh, stale, never, expiring, failing])]
    pool = _pool_with(es)
    pool.cooldown = lambda cm, reason="", **kw: None  # Isolate refresh scheduling from cooldowns.
    pool.refresh_due()
    assert fresh.refreshed == 0                    # Recently refreshed
    assert stale.refreshed == 1                    # Idle longer than 24 hours
    assert never.refreshed == 1                    # No prior refresh
    assert expiring.refreshed == 1                 # Near expiry
    assert failing.refreshed == 1                  # Failed refresh attempted
    assert es[4]["keepalive_after"] > now          # Back off after failure.
    failing.refreshed = 0
    pool.refresh_due()
    assert failing.refreshed == 0                  # Respect retry backoff.
    # Disable keepalive.
    stale2 = _StubCM({"token_expired": False, "token_expires_at": far_future, "last_refresh_time": 0})
    pool2 = _pool_with([{"id": "/tmp/x.info", "cm": stale2, "fail_until": 0.0, "uid": "x"}])
    pool2.refresh_due(keepalive_s=0)
    assert stale2.refreshed == 0
    print("✅ test_keepalive_refresh")


def test_oauth_endpoint_import(tmp_path=None):
    """Persist completed OAuth results and reload matching account files without starting a server."""
    with tempfile.TemporaryDirectory() as td:
        d = Path(td)
        old = _cred(uid="u-old")
        (d / "old.info").write_text(json.dumps(old), encoding="utf-8")
        same = _cred(uid="u1", token=_jwt("https://www.codebuddy.cn/x"))
        (d / "named.info").write_text(json.dumps(same), encoding="utf-8")

        cred = build_auth_file({"accessToken": "new-at", "refreshToken": "new-rt",
                                "domain": "www.codebuddy.cn", "expiresIn": 7200},
                               {"uid": "u1", "nickname": "新"})
        # Replace the existing named credential for the same UID.
        target = next((f for f in sorted(d.glob("*.info")) if converter._cred_uid(f) == "u1"), None)
        assert target and target.name == "named.info"
        existing = json.loads(target.read_text(encoding="utf-8"))
        merged = merge_existing_accounts(cred, existing)
        target.write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")
        final = json.loads(target.read_text(encoding="utf-8"))
        assert final["auth"]["accessToken"] == "new-at"
        assert final["account"]["lastLogin"] is True
        assert validate_cred_data(final)[1] is None
        # New accounts use a UID-based filename.
        assert not (d / "u2.info").exists()
        cred2 = build_auth_file({"accessToken": "z", "domain": "www.codebuddy.cn"}, {"uid": "u2"})
        (d / "u2.info").write_text(json.dumps(cred2), encoding="utf-8")
        assert validate_cred_data(json.loads((d / "u2.info").read_text()))[0] == "u2"
    print("✅ test_oauth_endpoint_import")


if __name__ == "__main__":
    test_validate_cred_data()
    test_plaintext_token_guard()
    test_helpers()
    test_build_auth_file()
    test_merge_existing_accounts()
    test_oauth_full_flow()
    test_oauth_international_states_keep_their_own_host()
    test_oauth_edge_cases()
    test_oauth_user_agent_uses_site_profile_and_tracks_versions()
    test_keepalive_refresh()
    test_oauth_endpoint_import()
    print("\n全部通过 ✅")
