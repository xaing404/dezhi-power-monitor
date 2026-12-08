"""登录与 token 生命周期管理。

实测：token 通过请求头 `token` 传递，缺失时返回 code=103「请先登录」。
平台没有公开的 refresh 接口，因此策略是：
    1. 优先复用本地缓存的 token；
    2. 收到 103 时用账号密码重新登录换新 token，并重放原请求一次；
    3. 密码模式不可用时，退回「手工粘贴 token」模式（从小程序抓包获得）。
"""

from __future__ import annotations

import base64
import json
import logging
import os
import time
from pathlib import Path
from typing import Any

from . import secure
from .client import GatewayClient, redact
from .errors import ApiError, ParamError, TransportError

log = logging.getLogger("dezhi.auth")

TOKEN_KEYS = ("token", "accessToken", "access_token", "login_token", "satoken", "jwt")


class TokenStore:
    """token 持久化：Windows 走 DPAPI 加密，其他平台回退 0600 明文。

    文件格式：
        {"v":2,"enc":"dpapi","blob":"<base64>","saved_at":...,"username":...}
        {"v":1,"token":"<plain>",...}          # 旧格式，读到后自动迁移
    """

    ENTROPY = b"dezhi-token-v1"

    def __init__(self, path: str | os.PathLike[str]):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def load(self) -> dict[str, Any] | None:
        if not self.path.exists():
            return None
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            return None

        if data.get("enc") == "dpapi" and data.get("blob"):
            raw = secure.unprotect(base64.b64decode(data["blob"]), self.ENTROPY)
            if raw is None:
                log.warning("DPAPI 解密失败（可能换了 Windows 用户），忽略缓存 token")
                return None
            data["token"] = raw.decode("utf-8")
            return data

        if data.get("token"):
            # 旧格式：迁移为加密存储
            self.save(data["token"], username=data.get("username", ""),
                      extra={"migrated_from": "v1"})
            return data
        return None

    def save(self, token: str, *, username: str = "", extra: dict[str, Any] | None = None) -> None:
        payload: dict[str, Any] = {
            "saved_at": int(time.time()),
            "username": username,
            **(extra or {}),
        }
        blob = secure.protect(token.encode("utf-8"), self.ENTROPY)
        if blob is not None:
            payload.update({"v": 2, "enc": "dpapi", "blob": base64.b64encode(blob).decode("ascii")})
        else:
            payload.update({"v": 1, "token": token})
            log.warning("DPAPI 不可用，token 以明文保存（权限 0600）")

        tmp = self.path.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, self.path)
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    def clear(self) -> None:
        if self.path.exists():
            self.path.unlink()


def extract_token(data: Any) -> str | None:
    """登录返回体可能是字符串、字典或嵌套结构，逐一尝试。"""
    if isinstance(data, str) and len(data) > 8:
        return data
    if isinstance(data, dict):
        for key in TOKEN_KEYS:
            value = data.get(key)
            if isinstance(value, str) and len(value) > 8:
                return value
        for value in data.values():
            if isinstance(value, (dict, list)):
                found = extract_token(value)
                if found:
                    return found
    if isinstance(data, list):
        for item in data:
            found = extract_token(item)
            if found:
                return found
    return None


class Authenticator:
    def __init__(self, client: GatewayClient, cfg: dict[str, Any]):
        self.client = client
        self.cfg = cfg
        self.store = TokenStore(cfg["auth"].get("token_file", ".state/token.json"))
        self.username = cfg["auth"].get("username", "")
        self.password = cfg["auth"].get("password", "")

    # ------------------------------------------------------------------ load
    def bootstrap(self) -> str | None:
        """启动时确定 token：配置 > 环境 > 本地缓存。"""
        token = (self.cfg["auth"].get("token") or "").strip()
        if token:
            log.info("using token from config/env: %s", redact(token))
            self.client.token = token
            return token

        cached = self.store.load()
        if cached and cached.get("token"):
            ttl = float(self.cfg["auth"].get("token_ttl_hours", 12)) * 3600
            age = time.time() - float(cached.get("saved_at", 0))
            if age <= ttl:
                log.info("using cached token: %s (age %.1fh)", redact(cached["token"]), age / 3600)
                self.client.token = cached["token"]
                return cached["token"]
            if not (self.username and self.password):
                # TTL 只是本地启发值，服务端才是权威。没有密码可重登时，
                # 宁可先用旧 token 试一次，由 103 决定是否真的失效。
                log.warning(
                    "cached token age %.1fh > ttl %.1fh，无账号密码可重登，先尝试使用",
                    age / 3600, ttl / 3600,
                )
                self.client.token = cached["token"]
                return cached["token"]
            log.info("cached token expired (age %.1fh), re-login", age / 3600)
        return None

    # ----------------------------------------------------------------- login
    def login(self) -> str:
        path = self.cfg["auth"].get("login_path", "web/account/login")
        payload: dict[str, Any] = {
            "username": self.username,
            "password": self.password,
        }
        payload.update(self.cfg["auth"].get("extra_login_params") or {})
        if not self.username or not self.password:
            raise ApiError("config", "auth.username / auth.password 未配置，无法登录")

        log.info("login as %s via %s", self.username, path)
        try:
            data = self.client.post(path, data=payload, need_auth=False, retries=1)
        except ParamError as exc:
            raise ApiError(
                exc.code,
                f"{exc.msg}（字段名可能不是 username/password，"
                f"请在 auth.extra_login_params 里补 companyCode/code 等参数）",
                path=path,
                payload=exc.payload,
            ) from exc

        token = extract_token(data)
        if not token:
            raise ApiError("parse", f"登录成功但未找到 token 字段，返回体：{data!r}", path=path)

        self.client.token = token
        self.store.save(token, username=self.username, extra={"login_path": path})
        log.info("login ok, token=%s", redact(token))
        return token

    def ensure(self) -> str:
        token = self.bootstrap()
        if token:
            return token
        if not (self.username and self.password):
            # C 端没有密码入口，token 缺失时提示「配账号密码」只会误导使用者
            raise ApiError(
                "config",
                "无可用 token：本地缓存为空或已被清除，且未配置账号密码。"
                "C 端只能抓包获取，执行 python recon/pc_capture.py --save-token",
            )
        return self.login()

    def refresh(self, _client: GatewayClient | None = None) -> str | None:
        """供 client.on_unauthorized 回调使用；失败返回 None 让上层抛 103。"""
        try:
            return self.login()
        except (ApiError, TransportError) as exc:
            log.warning("refresh failed: %s", exc)
            return None

    def invalidate(self) -> None:
        self.client.token = None
        self.store.clear()
