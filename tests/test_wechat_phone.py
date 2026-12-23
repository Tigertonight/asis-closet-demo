import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app import auth, closet, storage, wechat_phone as wx
from app.main import app


@pytest.fixture
def upstream(monkeypatch, tmp_path):
    monkeypatch.setenv("SELFIT_ENV", "production")
    monkeypatch.setenv("SELFIT_WECHAT_APP_ID", "wx-test")
    monkeypatch.setenv("SELFIT_WECHAT_APP_SECRET", "fake-test-secret")
    monkeypatch.setenv("SELFIT_AUTH_SECRET", "isolated-auth-fixture")
    monkeypatch.setenv("SELFIT_DISABLE_RATE_LIMIT", "1")
    monkeypatch.setattr(storage, "ROOT_DIR", tmp_path)
    monkeypatch.setattr(auth, "AUTH_STORE_PATH", tmp_path / "auth.json")
    monkeypatch.setattr(auth, "hydrate_user_from_demo_data", lambda *_: None)
    monkeypatch.setattr(wx, "_cached", None)
    calls, used = [], set()

    def post(path, body):
        calls.append((path, body))
        if path == "/cgi-bin/stable_token":
            return {"access_token": "new" if body["force_refresh"] else "first", "expires_in": 7200}
        code = body["code"]
        if code == "expired-token" and path.endswith("=first"):
            return {"errcode": 42001}
        if code in used or code == "expired":
            return {"errcode": 40029}
        used.add(code)
        return {"errcode": 0, "phone_info": {"watermark": {"appid": "other" if code == "wrong-app" else "wx-test"},
                "countryCode": "86", "purePhoneNumber": "oops" if code == "malformed" else "13900009981"}}

    monkeypatch.setattr(wx, "_post", post)
    return calls


def test_exchange_cache_and_token_rotation(upstream):
    assert wx.exchange_phone("first-grant", "wx-test") == "+8613900009981"
    assert wx.exchange_phone("expired-token", "wx-test") == "+8613900009981"
    assert wx.exchange_phone("third-grant", "wx-test") == "+8613900009981"
    token_calls = [body for path, body in upstream if path == "/cgi-bin/stable_token"]
    assert [body["force_refresh"] for body in token_calls] == [False, True]
    with pytest.raises(HTTPException) as err:
        wx.exchange_phone("first-grant", "wx-test")
    assert err.value.status_code == 400


@pytest.mark.parametrize("code,appid,status", [("", "wx-test", 400), ("expired", "wx-test", 400),
                          ("wrong-app", "wx-test", 502), ("malformed", "wx-test", 502), ("valid", "other-id", 503)])
def test_rejects_invalid_grants(upstream, code, appid, status):
    with pytest.raises(HTTPException) as err:
        wx.exchange_phone(code, appid)
    assert err.value.status_code == status


def test_no_secret_makes_no_external_request(upstream, monkeypatch):
    monkeypatch.delenv("SELFIT_WECHAT_APP_SECRET")
    with pytest.raises(HTTPException) as err:
        wx.exchange_phone("grant", "wx-test")
    assert err.value.status_code == 503
    assert not upstream


def test_unconfigured_wechat_endpoints_keep_other_logins_usable(upstream, monkeypatch):
    monkeypatch.delenv("SELFIT_WECHAT_APP_SECRET")
    grant = {"code": "not-used", "appid": "wx-test"}
    with TestClient(app) as client:
        assert client.post("/auth/wechat/phone", json=grant).status_code == 503
        assert client.post("/auth/wechat/bind-phone", json=grant).status_code == 401
        manual = client.post("/auth/phone/direct", json={"phone": "13900009982"}).raise_for_status().json()
        headers = {"Authorization": "Bearer " + manual["access_token"]}
        assert client.post("/auth/wechat/bind-phone", json=grant, headers=headers).status_code == 503
        assert client.get("/auth/me", headers=headers).json()["user"]["user_id"] == manual["user"]["user_id"]
        assert not upstream


def test_binding_stops_if_session_revoked_during_exchange(upstream, monkeypatch):
    with TestClient(app) as client:
        token = client.post("/auth/guest").raise_for_status().json()["access_token"]
        headers = {"Authorization": "Bearer " + token}

        def exchange(code, appid):
            auth.revoke_token(token)
            return "+8613900009981"

        monkeypatch.setattr("app.main.exchange_phone", exchange)
        grant = {"code": "revoked", "appid": "wx-test"}
        assert client.post("/auth/wechat/bind-phone", json=grant, headers=headers).status_code == 401
        assert not any(user.get("phone_e164") for user in auth._load_store()["users"])


def test_binding_does_not_replace_another_phone(upstream):
    with TestClient(app) as client:
        manual = client.post("/auth/phone/direct", json={"phone": "13900009982"}).raise_for_status().json()
        headers = {"Authorization": "Bearer " + manual["access_token"]}
        grant = {"code": "another-number", "appid": "wx-test"}
        assert client.post("/auth/wechat/bind-phone", json=grant, headers=headers).status_code == 409
        assert client.get("/auth/me", headers=headers).json()["user"]["phone_e164"] == "+8613900009982"


def test_wechat_sign_in_keeps_existing_web_data_and_entitlement(upstream):
    with TestClient(app) as client:
        web = client.post("/auth/phone/direct", json={"phone": "13900009981"}).raise_for_status().json()
        uid = web["user"]["user_id"]
        invite = auth.create_invite_code(1, "Cross-platform fixture", 1)
        client.post("/auth/invite/upgrade", headers={"Authorization": "Bearer " + web["access_token"]},
                    json={"invite_code": invite["code"]}).raise_for_status()
        with storage.user_storage(uid):
            closet.update_user_preferences({"current_model_id": "self"})
            closet._write_tryon_records_manifest({"records": [{"record_id": "from-web"}]})

        mini = client.post("/auth/wechat/phone", json={"appid": "wx-test", "code": "cross-platform"}).raise_for_status().json()
        assert mini["user"]["user_id"] == uid and mini["user"]["beta_qualified"]
        headers = {"Authorization": "Bearer " + mini["access_token"]}
        assert client.get("/selfit/try-on/preferences", headers=headers).raise_for_status().json()["current_model_id"] == "self"
        assert [r["record_id"] for r in client.get("/selfit/try-on/records", headers=headers).raise_for_status().json()["records"]] == ["from-web"]
        active = [u["user_id"] for u in auth._load_store()["users"] if u.get("phone_e164") == "+8613900009981" and u["status"] == "active"]
        assert active == [uid]


def test_existing_account_and_verified_binding(upstream, monkeypatch):
    def bearer(login):
        return {"Authorization": "Bearer " + login["access_token"]}

    grant = {"appid": "wx-test", "device_id": "wechat-new-device-001"}
    with TestClient(app) as client:
        old = client.post("/auth/phone/direct", json={"phone": "13900009981", "device_id": "legacy-device-001"}).raise_for_status().json()
        monkeypatch.setenv("SELFIT_AUTH_ALLOW_PHONE_DIRECT", "0")
        fresh = client.post("/auth/wechat/phone", json={**grant, "code": "first", "phone": "13900009982"}).raise_for_status().json()
        assert fresh["user"]["user_id"] == old["user"]["user_id"]
        assert client.get("/auth/me", headers=bearer(old)).status_code == 401
        assert client.post("/auth/phone/resume", json={"device_id": "legacy-device-001"}).status_code == 404
        assert client.get("/auth/me", headers=bearer(fresh)).status_code == 200
        assert client.post("/auth/wechat/phone", json={**grant, "code": "first"}).status_code == 400
        assert client.post("/auth/wechat/bind-phone", json={**grant, "code": "bind"}).status_code == 401
        guest = client.post("/auth/guest").raise_for_status().json()
        assert client.post("/auth/bind-phone", json={"phone": "13900009981"}, headers=bearer(guest)).status_code == 403
        monkeypatch.setenv("SELFIT_AUTH_ALLOW_PHONE_DIRECT", "1")
        assert client.post("/auth/phone/direct", json={"phone": "13900009981"}).status_code == 403
        assert client.post("/auth/phone/verify", json={"phone": "13900009981", "code": "0000"}).status_code == 403
        binding = client.post("/auth/wechat/bind-phone", json={**grant, "code": "bind"}, headers=bearer(guest)).raise_for_status().json()
        assert binding["user"]["user_id"] == guest["user"]["user_id"]
        assert binding["merged"] and client.get("/auth/me", headers=bearer(binding)).status_code == 200
        assert client.get("/auth/me", headers=bearer(guest)).status_code == 401
        assert client.get("/auth/me", headers=bearer(fresh)).status_code == 401
        again = client.post("/auth/wechat/phone", json={**grant, "code": "next"}).raise_for_status().json()
        assert again["user"]["user_id"] == binding["user"]["user_id"]
