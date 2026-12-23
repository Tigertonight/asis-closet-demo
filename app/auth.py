from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.ops import env_flag, env_int, is_public_demo_mode, local_beta_access_enabled
from app.storage import LOCAL_USER_ID, ROOT_DIR, hydrate_user_from_demo_data, sanitize_user_id


AUTH_DIR = ROOT_DIR / "outputs" / "auth"
AUTH_STORE_PATH = AUTH_DIR / "auth_store.json"
ADMIN_PASSWORD_PATH = AUTH_DIR / "admin_password.json"
ADMIN_COOKIE_NAME = "selfit_admin_session"
ADMIN_CONSOLE_USER_ID = "admin_console"
ADMIN_MIN_PASSWORD_LEN = 6
DEFAULT_LOCAL_PHONE = "+8600000000000"
TOKEN_TTL_HOURS = 24
CODE_TTL_MINUTES = 10
MAX_CODE_ATTEMPTS = 5
# 内测（邀请码）账号：30 天滑动过期，活跃用户不掉登录态。
INVITE_SESSION_TTL_HOURS = 24 * 30
INVITE_SESSION_RENEW_THRESHOLD = 0.5
# 共享邀请码 + 席位制：每个码最多绑定 max_seats 个账号（user），码本身也会过期。
DEFAULT_INVITE_MAX_SEATS = 20
DEFAULT_INVITE_CODE_EXPIRY_DAYS = 30
INVITE_CODE_ID_LENGTH = 16
DEVICE_ID_MIN_LENGTH = 8
DEVICE_ID_MAX_LENGTH = 128

# 登录记录中的性别仅作为旧账号的回退值；用户声明保存在 selfit 账号画像中，
# 通过 _public_user 统一提供给后续业务接口。
USER_GENDERS = {"female", "male"}
DEFAULT_USER_GENDER = "female"

_bearer = HTTPBearer(auto_error=False)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _normalize_phone(phone: str) -> str:
    text = str(phone or "").strip()
    digits = re.sub(r"\D", "", text)
    # 带显式 + 前缀的按 E.164 国际号码处理（如海外用户）。
    if text.startswith("+") and 8 <= len(digits) <= 15:
        return f"+{digits}"
    # 不带前缀的裸输入按中国大陆手机号校验：1 + 第二位 3-9 + 共 11 位。
    # 只认 1 开头会放行 10x/12x 等未启用号段，位数不对也会被误当国际号建号。
    if re.fullmatch(r"1[3-9]\d{9}", digits):
        return f"+86{digits}"
    raise HTTPException(status_code=400, detail="手机号格式不正确")


def _hash_secret(secret: str) -> str:
    salt = os.getenv("SELFIT_AUTH_SECRET", "selfit-local-auth-secret")
    if is_public_demo_mode() and salt == "selfit-local-auth-secret":
        raise HTTPException(status_code=500, detail="认证密钥未配置，请联系 demo 管理员。")
    return hmac.new(salt.encode("utf-8"), secret.encode("utf-8"), hashlib.sha256).hexdigest()


def _load_store() -> dict[str, Any]:
    if not AUTH_STORE_PATH.exists():
        return {"version": 1, "users": [], "phone_login_codes": [], "auth_sessions": [], "invite_codes": []}
    try:
        data = json.loads(AUTH_STORE_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data.setdefault("version", 1)
            data.setdefault("users", [])
            data.setdefault("phone_login_codes", [])
            data.setdefault("auth_sessions", [])
            data.setdefault("invite_codes", [])
            for user in data["users"]:
                if isinstance(user, dict) and user.get("gender") not in USER_GENDERS:
                    user["gender"] = DEFAULT_USER_GENDER
            return data
    except json.JSONDecodeError:
        pass
    return {"version": 1, "users": [], "phone_login_codes": [], "auth_sessions": [], "invite_codes": []}


def _write_store(data: dict[str, Any]) -> None:
    AUTH_DIR.mkdir(parents=True, exist_ok=True)
    tmp_path = AUTH_STORE_PATH.with_name(f"{AUTH_STORE_PATH.name}.{secrets.token_urlsafe(8)}.tmp")
    tmp_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp_path.replace(AUTH_STORE_PATH)


def ensure_local_user() -> dict[str, Any]:
    data = _load_store()
    for user in data["users"]:
        if user.get("user_id") == LOCAL_USER_ID:
            return user
    now = _now_iso()
    user = {
        "user_id": LOCAL_USER_ID,
        "phone_e164": DEFAULT_LOCAL_PHONE,
        "status": "active",
        "gender": DEFAULT_USER_GENDER,
        "created_at": now,
        "last_login_at": now,
    }
    data["users"].append(user)
    _write_store(data)
    return user


def start_phone_login(phone: str) -> dict[str, Any]:
    phone_e164 = _normalize_phone(phone)
    code = os.getenv("SELFIT_AUTH_DEV_CODE", "0000")
    now = datetime.now(timezone.utc)
    code_id = secrets.token_urlsafe(12)
    data = _load_store()
    data["phone_login_codes"].append(
        {
            "code_id": code_id,
            "phone_e164": phone_e164,
            "code_hash": _hash_secret(code),
            "expires_at": (now + timedelta(minutes=CODE_TTL_MINUTES)).isoformat(),
            "attempt_count": 0,
            "consumed_at": None,
            "created_at": now.isoformat(),
        }
    )
    _write_store(data)
    response = {
        "status": "sent",
        "phone_e164": phone_e164,
        "code_id": code_id,
        "expires_in_seconds": CODE_TTL_MINUTES * 60,
    }
    if env_flag("SELFIT_AUTH_RETURN_DEV_CODE", not is_public_demo_mode()):
        response["dev_code"] = code
    return response


def client_ip_from_request(request: Request) -> str:
    real_ip = (request.headers.get("x-real-ip") or "").strip()
    if real_ip:
        return real_ip
    forwarded = (request.headers.get("x-forwarded-for") or "").strip()
    if forwarded:
        return forwarded.split(",")[-1].strip()
    return request.client.host if request.client else "unknown"


def _invite_codes() -> list[str]:
    raw = os.getenv("SELFIT_INVITE_CODES", "")
    return [item.strip() for item in raw.split(",") if item.strip()]


def _normalize_device_id(device_id: str | None) -> str:
    text = str(device_id or "").strip()
    if not DEVICE_ID_MIN_LENGTH <= len(text) <= DEVICE_ID_MAX_LENGTH:
        raise HTTPException(status_code=400, detail="设备标识异常，请刷新页面后重试")
    return "".join(ch if ch.isalnum() or ch in {"_", "-"} else "_" for ch in text)


def _seed_invite_codes(data: dict[str, Any]) -> bool:
    """把 SELFIT_INVITE_CODES 环境变量里的码物化成持久记录（只补不删）。

    邀请码属于服务器数据（席位、过期时间、备注都可能在后台调整），
    必须落盘而不能每次读 env。
    """
    existing = {str(item.get("code") or "") for item in data.get("invite_codes", [])}
    created = False
    now = datetime.now(timezone.utc)
    for code in _invite_codes():
        if code in existing:
            continue
        data["invite_codes"].append(
            {
                "code_id": secrets.token_urlsafe(8),
                "code": code,
                "max_seats": max(1, env_int("SELFIT_INVITE_MAX_SEATS", DEFAULT_INVITE_MAX_SEATS)),
                "expires_at": (now + timedelta(days=max(1, env_int("SELFIT_INVITE_EXPIRY_DAYS", DEFAULT_INVITE_CODE_EXPIRY_DAYS)))).isoformat(),
                "status": "active",
                "note": "seed",
                "created_at": now.isoformat(),
            }
        )
        created = True
    return created


def _find_active_invite_record(data: dict[str, Any], submitted: str) -> tuple[dict[str, Any] | None, str]:
    """按码找记录。返回 (record, reject_reason)；reject_reason 为空表示可用。"""
    for record in data.get("invite_codes", []):
        if hmac.compare_digest(submitted, str(record.get("code") or "")):
            if record.get("status") != "active":
                return None, "exhausted"
            expires_at = _parse_iso(record.get("expires_at"))
            if expires_at is not None and expires_at < datetime.now(timezone.utc):
                return None, "exhausted"
            return record, ""
    return None, "invalid"


def _invite_seat_usage(data: dict[str, Any], code_id: str) -> int:
    return sum(
        1
        for item in data["users"]
        if item.get("invite_code_id") == code_id and item.get("status") == "active"
    )


def _find_user_by_device(data: dict[str, Any], device_id: str) -> dict[str, Any] | None:
    return next(
        (
            item
            for item in data["users"]
            if item.get("device_id") == device_id and item.get("status") == "active"
        ),
        None,
    )


def _issue_session(
    data: dict[str, Any],
    user: dict[str, Any],
    now: datetime,
    provider: str,
    client_ip: str | None,
) -> str:
    # 正式登录（手机号/邀请码/验证码）统一 30 天滑动过期：用户要求「一个月不用登录」，
    # 活跃期间滑动续期不掉线。游客（无交互身份）与 admin 保持 24 小时短会话。
    persistent = provider in {"invite", "phone_direct", "phone_code", "wechat_phone"}
    ttl_hours = INVITE_SESSION_TTL_HOURS if persistent else TOKEN_TTL_HOURS
    token = secrets.token_urlsafe(32)
    session = {
        "session_id": secrets.token_urlsafe(12),
        "user_id": user["user_id"],
        "token_hash": _hash_secret(token),
        "status": "active",
        "auth_provider": provider,
        "source_ip": client_ip,
        "created_at": now.isoformat(),
        "expires_at": (now + timedelta(hours=ttl_hours)).isoformat(),
        "ttl_hours": ttl_hours,
        "sliding": persistent,
        "revoked_at": None,
    }
    data["auth_sessions"].append(session)
    return token


def verify_invite_login(invite_code: str, client_ip: str, device_id: str | None = None) -> dict[str, Any]:
    """邀请码登录（内测主入口）。

    身份 = 邀请码 + 设备本地 device_id（前端生成并持久化），与 IP 无关：
    同一 WiFi 下不同设备不再串号；同一设备重登不消耗席位。
    席位按「该码绑定的活跃账号数」计，新账号才占席位；码过期/席满只拦新用户，
    已绑定老用户始终可以重新登录。
    """
    submitted = str(invite_code or "").strip()
    if not submitted:
        raise HTTPException(status_code=400, detail="请输入邀请码")

    now = datetime.now(timezone.utc)
    data = _load_store()
    if _seed_invite_codes(data):
        _write_store(data)
        data = _load_store()

    device = _normalize_device_id(device_id)
    user = _find_user_by_device(data, device)
    if user is not None and bool(user.get("beta_qualified")):
        # 老评委回访：即使码已过期/席满也不拦截，直接续登录（否则评委会被锁在门外）。
        user["last_login_at"] = now.isoformat()
        hydrate_user_from_demo_data(str(user["user_id"]))
        token = _issue_session(data, user, now, "invite", client_ip)
        _write_store(data)
        return {
            "status": "ok",
            "access_token": token,
            "token_type": "bearer",
            "expires_in_seconds": INVITE_SESSION_TTL_HOURS * 3600,
            "user": _public_user(user),
        }

    record, reject = _find_active_invite_record(data, submitted)
    if reject == "invalid":
        raise HTTPException(status_code=400, detail="邀请码不正确，请检查后重试")
    if reject == "exhausted" or record is None:
        raise HTTPException(status_code=410, detail="该邀请码名额已用尽或已过期，请使用其他邀请码")

    if user is not None:
        # 同一设备上已有的普通手机号账号，输码后原地升级为内测账号（占 1 席位）。
        if _invite_seat_usage(data, record["code_id"]) >= int(record.get("max_seats") or DEFAULT_INVITE_MAX_SEATS):
            raise HTTPException(status_code=410, detail="该邀请码名额已用尽或已过期，请使用其他邀请码")
        user["beta_qualified"] = True
        user["invite_code_id"] = record["code_id"]
        user["last_login_at"] = now.isoformat()
    else:
        if _invite_seat_usage(data, record["code_id"]) >= int(record.get("max_seats") or DEFAULT_INVITE_MAX_SEATS):
            raise HTTPException(status_code=410, detail="该邀请码名额已用尽或已过期，请使用其他邀请码")
        user = {
            "user_id": sanitize_user_id("u_i" + secrets.token_hex(8)),
            "phone_e164": None,
            "status": "active",
            "auth_provider": "invite",
            "source_ip": client_ip,
            "device_id": device,
            "invite_code_id": record["code_id"],
            "beta_qualified": True,
            "gender": DEFAULT_USER_GENDER,
            "created_at": now.isoformat(),
            "last_login_at": now.isoformat(),
        }
        data["users"].append(user)

    hydrate_user_from_demo_data(str(user["user_id"]))
    token = _issue_session(data, user, now, "invite", client_ip)
    _write_store(data)
    return {
        "status": "ok",
        "access_token": token,
        "token_type": "bearer",
        "expires_in_seconds": INVITE_SESSION_TTL_HOURS * 3600,
        "user": _public_user(user),
    }


def create_guest_session(client_ip: str) -> dict[str, Any]:
    """Give each visitor an isolated identity without an interactive login."""
    now = datetime.now(timezone.utc)
    data = _load_store()
    user = {"user_id": "guest_" + secrets.token_hex(16), "status": "active",
            "gender": DEFAULT_USER_GENDER,
            "created_at": now.isoformat(), "last_login_at": now.isoformat()}
    data["users"].append(user)
    token = _issue_session(data, user, now, "guest", client_ip)
    _write_store(data)
    return {"status": "ok", "access_token": token, "token_type": "bearer",
            "expires_in_seconds": TOKEN_TTL_HOURS * 3600, "user": _public_user(user)}


def _phone_direct_enabled() -> bool:
    # 线下路演默认放开免短信验证码的手机号直接登录；正式运营可设 SELFIT_AUTH_ALLOW_PHONE_DIRECT=0 关闭。
    return env_flag("SELFIT_AUTH_ALLOW_PHONE_DIRECT", True)


def verify_phone_direct_login(phone: str, client_ip: str, device_id: str | None = None) -> dict[str, Any]:
    """手机号直接登录（无短信验证码、无 PIN）。

    适用前提：账号当前是"一次性测试 + 数据收集"定位——登录只为把测试资料
    挂到手机号上（user_id = 手机号哈希），账号内无历史回看等资产可盗。
    正式版接入短信验证码/微信登录后应设 SELFIT_AUTH_ALLOW_PHONE_DIRECT=0。

    账号规则：手机号即唯一账号（跨设备、跨 IP 同一手机号同一账号）。
    device_id 可选：登录时把设备绑定到账号，之后 token 过期可凭设备静默续登。
    """

    if not _phone_direct_enabled():
        raise HTTPException(status_code=503, detail="手机号直接登录未开启，请使用验证码登录")
    return _login_with_phone(phone, client_ip, device_id, "phone_direct")


def login_with_wechat_phone(phone: str, client_ip: str, device_id: str | None = None) -> dict[str, Any]:
    return _login_with_phone(phone, client_ip, device_id, "wechat_phone")


def _login_with_phone(phone: str, client_ip: str, device_id: str | None, provider: str) -> dict[str, Any]:
    phone_e164 = _normalize_phone(phone)
    now = datetime.now(timezone.utc)
    data = _load_store()
    user = next(
        (
            item
            for item in data["users"]
            if item.get("phone_e164") == phone_e164 and item.get("status") == "active"
        ),
        None,
    )
    if user is None:
        user_id = sanitize_user_id(
            "u_" + hashlib.sha256(phone_e164.encode("utf-8")).hexdigest()[:16]
        )
        user = next(
            (item for item in data["users"] if item.get("user_id") == user_id),
            None,
        )
        if user is None:
            user = {
                "user_id": user_id,
                "phone_e164": phone_e164,
                "status": "active",
                "auth_provider": provider,
                "source_ip": client_ip,
                "gender": DEFAULT_USER_GENDER,
                "created_at": now.isoformat(),
                "last_login_at": now.isoformat(),
            }
            data["users"].append(user)
        else:
            if user.get("status") != "active" or user.get("phone_e164") not in (phone_e164, None):
                raise HTTPException(status_code=409, detail="账号状态已变化，请联系 Selfit")
            user["phone_e164"] = phone_e164

    if provider == "wechat_phone":
        if not user.get("wechat_phone_verified"):
            _revoke_user_sessions(data, user["user_id"])
            user.pop("device_id", None)
        user["wechat_phone_verified"] = True
    elif user.get("wechat_phone_verified"):
        raise HTTPException(403, "请使用微信授权手机号登录")
    user["last_login_at"] = now.isoformat()
    if not user.get("source_ip"):
        user["source_ip"] = client_ip
    # 设备绑定：同一手机号换设备登录时覆盖绑定（后登的设备为准）。
    normalized_device = _normalize_device_id(device_id) if device_id else None
    if normalized_device:
        user["device_id"] = normalized_device

    hydrate_user_from_demo_data(str(user["user_id"]))
    token = _issue_session(data, user, now, provider, client_ip)
    _write_store(data)
    return {
        "status": "ok",
        "access_token": token,
        "token_type": "bearer",
        "expires_in_seconds": INVITE_SESSION_TTL_HOURS * 3600,
        "user": _public_user(user),
    }


def resume_phone_session(device_id: str, client_ip: str | None) -> dict[str, Any]:
    """手机号账号的静默续登：token 过期后凭已绑定设备换新 token。

    与邀请码静默重登同思路：设备即此账号的信任凭证。只对绑定了 device_id
    的手机号账号生效；同一设备多次续登不受限（换手机号登录会重绑设备）。
    """

    normalized_device = _normalize_device_id(device_id)
    now = datetime.now(timezone.utc)
    data = _load_store()
    user = next(
        (
            item
            for item in data["users"]
            if item.get("device_id") == normalized_device
            and item.get("phone_e164")
            and item.get("status") == "active"
        ),
        None,
    )
    if user is None:
        raise HTTPException(status_code=404, detail="此设备没有可恢复的登录")
    user["last_login_at"] = now.isoformat()
    hydrate_user_from_demo_data(str(user["user_id"]))
    provider = "wechat_phone" if user.get("wechat_phone_verified") else "phone_direct"
    token = _issue_session(data, user, now, provider, client_ip)
    _write_store(data)
    return {
        "status": "ok",
        "access_token": token,
        "token_type": "bearer",
        "expires_in_seconds": INVITE_SESSION_TTL_HOURS * 3600,
        "user": _public_user(user),
    }


def _find_active_user(data: dict[str, Any], user_id: str) -> dict[str, Any] | None:
    return next(
        (item for item in data["users"] if item.get("user_id") == user_id and item.get("status") == "active"),
        None,
    )


def _revoke_user_sessions(data: dict[str, Any], user_id: str) -> None:
    for session in data["auth_sessions"]:
        if session.get("user_id") == user_id and session.get("status") == "active":
            session["status"] = "revoked"
            session["revoked_at"] = _now_iso()


def bind_phone_to_current_user(
    current_user: dict[str, Any],
    phone: str,
    client_ip: str,
    device_id: str | None = None,
    *, wechat_verified: bool = False,
) -> dict[str, Any]:
    """给当前登录账号绑定手机号（内测数据找回的唯一路径）。

    - 手机号没有别的账号：当前账号直接挂上手机号（数据零迁移，内测资格保留）。
    - 手机号已有账号：双边数据合并——文件补拷、清单按 id 去重（冲突取 updated_at 新者），
      当前账号为幸存身份；旧账号标记 merged 并吊销其会话，手机号登录随后落到幸存账号。
    """
    phone_e164 = _normalize_phone(phone)
    now = datetime.now(timezone.utc)
    data = _load_store()
    current = _find_active_user(data, str(current_user.get("user_id") or ""))
    if current is None:
        raise HTTPException(status_code=401, detail="请先登录")

    if current.get("wechat_phone_verified") and not wechat_verified:
        raise HTTPException(403, "请使用微信授权绑定手机号")
    if wechat_verified and current.get("phone_e164") not in (None, phone_e164):
        raise HTTPException(409, "当前账号已有其他手机号，请退出后使用微信手机号登录")
    merged = False
    if current.get("phone_e164") != phone_e164:
        other = next(
            (
                item
                for item in data["users"]
                if item.get("phone_e164") == phone_e164 and item.get("status") == "active" and item.get("user_id") != current["user_id"]
            ),
            None,
        )
        if other is not None:
            if other.get("wechat_phone_verified") and not wechat_verified:
                raise HTTPException(403, "请使用微信授权绑定手机号")
            from app.storage import merge_user_data

            merge_user_data(str(other["user_id"]), str(current["user_id"]))
            current["beta_qualified"] = bool(current.get("beta_qualified")) or bool(other.get("beta_qualified"))
            if not current.get("invite_code_id") and other.get("invite_code_id"):
                current["invite_code_id"] = other.get("invite_code_id")
            other["status"] = "merged"
            other["merged_into"] = current["user_id"]
            other["merged_at"] = now.isoformat()
            other["phone_e164"] = None
            _revoke_user_sessions(data, str(other["user_id"]))
            merged = True
        current["phone_e164"] = phone_e164

    if wechat_verified:
        current["wechat_phone_verified"] = True
        current.pop("device_id", None)
        _revoke_user_sessions(data, str(current["user_id"]))
    if device_id and not current.get("device_id"):
        current["device_id"] = _normalize_device_id(device_id)
    current["last_login_at"] = now.isoformat()
    result = {"status": "ok", "merged": merged, "user": _public_user(current)}
    if wechat_verified:
        result["access_token"] = _issue_session(data, current, now, "wechat_phone", client_ip)
        result["token_type"] = "bearer"
    _write_store(data)
    return result


def upgrade_with_invite(
    current_user: dict[str, Any],
    invite_code: str,
    client_ip: str,
    device_id: str | None = None,
) -> dict[str, Any]:
    """普通手机号账号在解锁页输邀请码：原地升级为内测账号（占 1 席位，数据不迁移）。"""
    submitted = str(invite_code or "").strip()
    if not submitted:
        raise HTTPException(status_code=400, detail="请输入邀请码")

    now = datetime.now(timezone.utc)
    data = _load_store()
    if _seed_invite_codes(data):
        _write_store(data)
        data = _load_store()

    # 注意：必须在 seed 重载之后再取 user 引用，否则改动会写回旧对象。
    current = _find_active_user(data, str(current_user.get("user_id") or ""))
    if current is None:
        raise HTTPException(status_code=401, detail="请先登录")
    if bool(current.get("beta_qualified")):
        # 已是内测账号：幂等返回，不重复校验码、不占新席位。
        return {"status": "ok", "user": _public_user(current)}

    record, reject = _find_active_invite_record(data, submitted)
    if reject == "invalid":
        raise HTTPException(status_code=400, detail="邀请码不正确，请检查后重试")
    if reject == "exhausted" or record is None:
        raise HTTPException(status_code=410, detail="该邀请码名额已用尽或已过期，请使用其他邀请码")

    if _invite_seat_usage(data, record["code_id"]) >= int(record.get("max_seats") or DEFAULT_INVITE_MAX_SEATS):
        raise HTTPException(status_code=410, detail="该邀请码名额已用尽或已过期，请使用其他邀请码")
    current["beta_qualified"] = True
    current["invite_code_id"] = record["code_id"]
    current["invite_bound_at"] = now.isoformat()
    if device_id and not current.get("device_id"):
        current["device_id"] = _normalize_device_id(device_id)
    current["last_login_at"] = now.isoformat()
    _write_store(data)
    return {"status": "ok", "user": _public_user(current)}


def _invite_seat_holders(data: dict[str, Any], code_id: str) -> list[dict[str, Any]]:
    """占用该邀请码席位的账号（含已停用，管理后台核对用）。"""

    holders = []
    for item in data["users"]:
        if item.get("invite_code_id") != code_id:
            continue
        holders.append(
            {
                "user_id": item.get("user_id"),
                "phone_e164": item.get("phone_e164"),
                "status": item.get("status"),
                "created_at": item.get("created_at"),
                "last_login_at": item.get("last_login_at"),
                "bound_at": item.get("invite_bound_at") or item.get("created_at"),
            }
        )
    holders.sort(key=lambda row: str(row.get("bound_at") or ""), reverse=True)
    return holders


def list_invite_codes() -> list[dict[str, Any]]:
    """管理后台：邀请码列表（含席位用量）。"""
    data = _load_store()
    if _seed_invite_codes(data):
        _write_store(data)
    records = []
    for record in data.get("invite_codes", []):
        records.append(
            {
                "code_id": record.get("code_id"),
                "code": record.get("code"),
                "max_seats": int(record.get("max_seats") or DEFAULT_INVITE_MAX_SEATS),
                "seats_used": _invite_seat_usage(data, str(record.get("code_id") or "")),
                "expires_at": record.get("expires_at"),
                "status": record.get("status"),
                "note": record.get("note") or "",
                "created_at": record.get("created_at"),
            }
        )
    records.sort(key=lambda item: str(item.get("created_at") or ""), reverse=True)
    return records


def create_invite_code(max_seats: int, note: str, expires_in_days: int) -> dict[str, Any]:
    """管理后台：新建邀请码（不可猜测的 10 位大写十六进制）。"""
    now = datetime.now(timezone.utc)
    data = _load_store()
    record = {
        "code_id": secrets.token_urlsafe(8),
        "code": secrets.token_hex(INVITE_CODE_ID_LENGTH // 2).upper(),
        "max_seats": max(1, min(int(max_seats or DEFAULT_INVITE_MAX_SEATS), 500)),
        "expires_at": (now + timedelta(days=max(1, int(expires_in_days or DEFAULT_INVITE_CODE_EXPIRY_DAYS)))).isoformat(),
        "status": "active",
        "note": str(note or "")[:120],
        "created_at": now.isoformat(),
    }
    data["invite_codes"].append(record)
    _write_store(data)
    return {
        "code_id": record["code_id"],
        "code": record["code"],
        "max_seats": record["max_seats"],
        "seats_used": 0,
        "expires_at": record["expires_at"],
        "status": record["status"],
        "note": record["note"],
        "created_at": record["created_at"],
    }


def update_invite_code(code_id: str, max_seats: int | None = None, status: str | None = None) -> dict[str, Any]:
    """管理后台：调整席位 / 停用启用邀请码。"""
    data = _load_store()
    record = next((item for item in data.get("invite_codes", []) if item.get("code_id") == code_id), None)
    if record is None:
        raise HTTPException(status_code=404, detail="邀请码不存在")
    if max_seats is not None:
        record["max_seats"] = max(1, min(int(max_seats), 500))
    if status in {"active", "disabled"}:
        record["status"] = status
    _write_store(data)
    return {
        "code_id": record["code_id"],
        "code": record["code"],
        "max_seats": int(record.get("max_seats") or DEFAULT_INVITE_MAX_SEATS),
        "seats_used": _invite_seat_usage(data, code_id),
        "expires_at": record.get("expires_at"),
        "status": record.get("status"),
        "note": record.get("note") or "",
        "created_at": record.get("created_at"),
    }


def verify_phone_login(phone: str, code: str) -> dict[str, Any]:
    phone_e164 = _normalize_phone(phone)
    submitted_code = str(code or "").strip()
    now = datetime.now(timezone.utc)
    data = _load_store()
    if any(user.get("wechat_phone_verified") and user.get("phone_e164") == phone_e164 for user in data["users"]):
        raise HTTPException(403, "请使用微信授权手机号登录")
    candidates = [
        item
        for item in data["phone_login_codes"]
        if item.get("phone_e164") == phone_e164 and not item.get("consumed_at")
    ]
    candidates.sort(key=lambda item: item.get("created_at", ""), reverse=True)
    login_code = candidates[0] if candidates else None
    if login_code is None:
        raise HTTPException(status_code=400, detail="验证码不存在或已失效")
    expires_at = _parse_iso(login_code.get("expires_at"))
    if expires_at is None or expires_at < now:
        raise HTTPException(status_code=400, detail="验证码已过期")
    if int(login_code.get("attempt_count") or 0) >= MAX_CODE_ATTEMPTS:
        raise HTTPException(status_code=400, detail="验证码尝试次数过多")
    mock_codes = set()
    if env_flag("SELFIT_AUTH_ALLOW_MOCK_CODES", not is_public_demo_mode()):
        mock_codes = {item.strip() for item in os.getenv("SELFIT_AUTH_MOCK_CODES", "0000,0001").split(",") if item.strip()}
    code_matches = submitted_code in mock_codes or hmac.compare_digest(str(login_code.get("code_hash") or ""), _hash_secret(submitted_code))
    if not code_matches:
        login_code["attempt_count"] = int(login_code.get("attempt_count") or 0) + 1
        _write_store(data)
        raise HTTPException(status_code=400, detail="验证码不正确")

    user = _find_or_create_user(data, phone_e164, now)
    hydrate_user_from_demo_data(str(user["user_id"]))
    login_code["consumed_at"] = now.isoformat()
    token = _issue_session(data, user, now, "phone_code", None)
    _write_store(data)
    return {
        "status": "ok",
        "access_token": token,
        "token_type": "bearer",
        "expires_in_seconds": INVITE_SESSION_TTL_HOURS * 3600,
        "user": _public_user(user),
    }


def _find_or_create_user(data: dict[str, Any], phone_e164: str, now: datetime) -> dict[str, Any]:
    if phone_e164 == DEFAULT_LOCAL_PHONE:
        for user in data["users"]:
            if user.get("user_id") == LOCAL_USER_ID:
                user["phone_e164"] = DEFAULT_LOCAL_PHONE
                user["last_login_at"] = now.isoformat()
                return user
        user = {
            "user_id": LOCAL_USER_ID,
            "phone_e164": DEFAULT_LOCAL_PHONE,
            "status": "active",
            "gender": DEFAULT_USER_GENDER,
            "created_at": now.isoformat(),
            "last_login_at": now.isoformat(),
        }
        data["users"].append(user)
        return user
    for user in data["users"]:
        if user.get("phone_e164") == phone_e164:
            user["last_login_at"] = now.isoformat()
            return user
    user_id = sanitize_user_id("u_" + hashlib.sha256(phone_e164.encode("utf-8")).hexdigest()[:16])
    user = {
        "user_id": user_id,
        "phone_e164": phone_e164,
        "status": "active",
        "gender": DEFAULT_USER_GENDER,
        "created_at": now.isoformat(),
        "last_login_at": now.isoformat(),
    }
    data["users"].append(user)
    return user


def _public_user(user: dict[str, Any]) -> dict[str, Any]:
    from app.selfit_gender import account_gender
    return {
        "user_id": user.get("user_id"),
        "phone_e164": user.get("phone_e164"),
        "status": user.get("status"),
        "beta_qualified": bool(user.get("beta_qualified")) or local_beta_access_enabled(),
        "gender": account_gender(user),
        "created_at": user.get("created_at"),
        "last_login_at": user.get("last_login_at"),
    }


def resolve_token(token: str) -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    data = _load_store()
    token_hash = _hash_secret(token)
    session = next(
        (
            item
            for item in data["auth_sessions"]
            if item.get("token_hash") == token_hash and item.get("status") == "active" and not item.get("revoked_at")
        ),
        None,
    )
    if session is None:
        raise HTTPException(status_code=401, detail="请先登录")
    expires_at = _parse_iso(session.get("expires_at"))
    if expires_at is None or expires_at < now:
        session["status"] = "expired"
        _write_store(data)
        raise HTTPException(status_code=401, detail="登录已过期，请重新登录")
    if session.get("sliding"):
        # 滑动续期：剩余不到一半 TTL 就顺延，活跃内测用户不掉登录态。
        ttl_hours = float(session.get("ttl_hours") or INVITE_SESSION_TTL_HOURS)
        remaining = (expires_at - now).total_seconds()
        if remaining < ttl_hours * 3600 * INVITE_SESSION_RENEW_THRESHOLD:
            session["expires_at"] = (now + timedelta(hours=ttl_hours)).isoformat()
            _write_store(data)
    user = next((item for item in data["users"] if item.get("user_id") == session.get("user_id")), None)
    if user is None or user.get("status") != "active":
        raise HTTPException(status_code=401, detail="用户不可用")
    return _public_user(user)


def revoke_token(token: str) -> dict[str, Any]:
    data = _load_store()
    token_hash = _hash_secret(token)
    for session in data["auth_sessions"]:
        if session.get("token_hash") == token_hash and session.get("status") == "active":
            session["status"] = "revoked"
            session["revoked_at"] = _now_iso()
            _write_store(data)
            return {"status": "logged_out"}
    return {"status": "logged_out"}


async def get_current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
) -> dict[str, Any]:
    if credentials is None or not credentials.credentials:
        raise HTTPException(status_code=401, detail="请先登录")
    return resolve_token(credentials.credentials)


async def get_optional_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
) -> dict[str, Any] | None:
    if credentials is None or not credentials.credentials:
        return None
    return resolve_token(credentials.credentials)


def _load_admin_password_record() -> dict[str, Any] | None:
    if not ADMIN_PASSWORD_PATH.exists():
        return None
    try:
        data = json.loads(ADMIN_PASSWORD_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("hash"):
            return data
    except json.JSONDecodeError:
        pass
    return None


def set_admin_password(new_password: str) -> None:
    """写入新的管理员密码哈希（后台修改密码用，立即生效）。"""

    text = str(new_password or "")
    if len(text) < ADMIN_MIN_PASSWORD_LEN:
        raise HTTPException(
            status_code=400,
            detail=f"新密码至少 {ADMIN_MIN_PASSWORD_LEN} 位",
        )
    ADMIN_PASSWORD_PATH.parent.mkdir(parents=True, exist_ok=True)
    record = {"hash": _hash_secret(text), "updated_at": _now_iso()}
    ADMIN_PASSWORD_PATH.write_text(
        json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def verify_admin_password(password: str) -> bool:
    """管理员密码校验。

    优先级：后台修改过的密码文件 > SELFIT_ADMIN_PASSWORD 环境变量（初始种子）。
    env 密码首次验证成功后固化到文件，此后后台修改的密码优先生效。
    """

    text = str(password or "")
    record = _load_admin_password_record()
    if record is not None:
        return hmac.compare_digest(str(record.get("hash")), _hash_secret(text))
    env_password = os.getenv("SELFIT_ADMIN_PASSWORD", "")
    if env_password:
        set_admin_password(env_password)
        return hmac.compare_digest(_hash_secret(text), _hash_secret(env_password))
    return False


def admin_password_configured() -> bool:
    return _load_admin_password_record() is not None or bool(os.getenv("SELFIT_ADMIN_PASSWORD"))


def issue_admin_session(client_ip: str) -> str:
    """签发管理后台 session（auth_provider=admin，单例虚拟用户）。"""

    now = datetime.now(timezone.utc)
    data = _load_store()
    if not any(item.get("user_id") == ADMIN_CONSOLE_USER_ID for item in data["users"]):
        data["users"].append(
            {
                "user_id": ADMIN_CONSOLE_USER_ID,
                "phone_e164": None,
                "status": "active",
                "auth_provider": "admin",
                "gender": DEFAULT_USER_GENDER,
                "created_at": now.isoformat(),
                "last_login_at": now.isoformat(),
            }
        )
    token = _issue_session(data, {"user_id": ADMIN_CONSOLE_USER_ID}, now, "admin", client_ip)
    _write_store(data)
    return token


def revoke_admin_sessions() -> None:
    """改密码后吊销全部管理员 session，强制重新登录。"""

    data = _load_store()
    changed = False
    for session in data["auth_sessions"]:
        if session.get("auth_provider") == "admin" and session.get("status") == "active":
            session["status"] = "revoked"
            session["revoked_at"] = _now_iso()
            changed = True
    if changed:
        _write_store(data)


def admin_token_from_request(request: Request) -> str | None:
    """管理后台 token 解析：Bearer header 优先，其次 admin cookie（QA 页面用）。"""

    value = request.headers.get("authorization") or ""
    scheme, _, token = value.partition(" ")
    if scheme.lower() == "bearer" and token.strip():
        return token.strip()
    return request.cookies.get(ADMIN_COOKIE_NAME)


def resolve_admin_user(token: str) -> dict[str, Any]:
    """校验 admin session 并返回用户；邀请码/普通用户 token 一律 403。

    邀请码是发给外部评委的共享凭证，绝不能凭它进入管理后台
    （2026-09-10 安全修复：移除 invite 提供方的后台访问权）。
    """
    user = resolve_token(token)
    data = _load_store()
    token_hash = _hash_secret(token)
    session = next(
        (
            item
            for item in data["auth_sessions"]
            if item.get("token_hash") == token_hash and item.get("status") == "active"
        ),
        None,
    )
    if session is None or session.get("auth_provider") != "admin":
        raise HTTPException(status_code=403, detail="需要管理员权限")
    return user


async def get_admin_user(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
) -> dict[str, Any]:
    """管理后台鉴权：仅 admin 密码登录的内部账号可访问 /admin/api/*。

    普通用户（手机号登录）和邀请码用户即使拿到 token 也无权访问。
    """

    token = (credentials.credentials if credentials else "") or request.cookies.get(ADMIN_COOKIE_NAME)
    if not token:
        raise HTTPException(status_code=401, detail="请先登录管理后台")
    return resolve_admin_user(token)


def current_token_from_request(request: Request) -> str | None:
    value = request.headers.get("authorization") or ""
    scheme, _, token = value.partition(" ")
    if scheme.lower() != "bearer" or not token:
        return None
    return token.strip()
