"""Exchange a one-use mini program phone grant on the Selfit server."""
import http.client
import json
import os
import re
import threading
import time
from urllib.parse import urlencode

from fastapi import HTTPException

_token_lock = threading.Lock()
_cached = None


def _post(path, payload):
    connection = http.client.HTTPSConnection("api.weixin.qq.com", timeout=7)
    try:
        connection.request("POST", path, json.dumps(payload).encode(), {"Content-Type": "application/json"})
        response = connection.getresponse()
        raw = response.read(65537)
        if response.status != 200 or len(raw) > 65536:
            raise ValueError()
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError()
        return data
    except (OSError, http.client.HTTPException, ValueError):
        raise HTTPException(503, "暂时无法连接微信，请重新授权后再试") from None
    finally:
        connection.close()


def _token(appid, secret, rejected=None):
    global _cached
    with _token_lock:
        if _cached and _cached[:2] == (appid, secret) and _cached[3] > time.monotonic() and _cached[2] != rejected:
            return _cached[2]
        result = _post("/cgi-bin/stable_token", {
            "grant_type": "client_credential", "appid": appid, "secret": secret,
            "force_refresh": rejected is not None,
        })
        token, ttl = result.get("access_token"), result.get("expires_in")
        if not isinstance(token, str) or not token or not isinstance(ttl, int) or ttl <= 0:
            raise HTTPException(503, "微信手机号服务暂不可用，可使用邀请码登录")
        _cached = (appid, secret, token, time.monotonic() + max(0, ttl - 120))
        return token


def exchange_phone(code, client_appid):
    appid = os.getenv("SELFIT_WECHAT_APP_ID", "").strip()
    secret = os.getenv("SELFIT_WECHAT_APP_SECRET", "").strip()
    if not appid or not secret or client_appid != appid:
        raise HTTPException(503, "当前小程序尚未开通微信手机号登录，可使用邀请码登录")
    if not isinstance(code, str) or not code.strip() or len(code) > 512:
        raise HTTPException(400, "请重新授权微信手机号")
    token = _token(appid, secret)
    for attempt in range(2):
        result = _post("/wxa/business/getuserphonenumber?" + urlencode({"access_token": token}), {"code": code})
        err = result.get("errcode")
        if err == 0:
            break
        if attempt == 0 and err in (40001, 40014, 42001):
            token = _token(appid, secret, rejected=token)
            continue
        if err in (40029, 40163, 42003):
            raise HTTPException(400, "授权已失效，请再次点击微信手机号授权")
        raise HTTPException(503, "微信手机号服务暂不可用，可使用邀请码登录")
    info = result.get("phone_info")
    if not isinstance(info, dict) or not isinstance(info.get("watermark"), dict) or info["watermark"].get("appid") != appid:
        raise HTTPException(502, "微信手机号校验失败，请重新授权")
    country, number = info.get("countryCode"), info.get("purePhoneNumber")
    if (
        not isinstance(country, str) or not re.fullmatch(r"[1-9][0-9]{0,2}", country)
        or not isinstance(number, str) or not re.fullmatch(r"[0-9]+", number)
        or not 8 <= len(country + number) <= 15
    ):
        raise HTTPException(502, "微信返回的手机号格式不正确")
    return "+" + country + number
