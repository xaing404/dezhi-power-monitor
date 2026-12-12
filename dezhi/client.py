"""德智用电 API 网关客户端。

实测约定（2026-12）：
    base_url  : https://<host>          （主机根，不含 /api）
    path      : api/applet/**（C 端）或 api/web/**（B 端）
    method    : POST 为主，Content-Type: application/x-www-form-urlencoded
    auth      : header  token: <login_token>
    envelope  : {"code":100,"msg":"请求成功","data":...,"success":true}
    code 103  : 请先登录
    code 999  : 参数不能为空

设计要点：
    1. 端点路径全部走配置，抓包拿到真实路径后无需改代码。
    2. 业务错误不重试；103 触发一次 token 刷新后重放。
    3. 内置最小请求间隔（令牌桶），避免对第三方服务造成压力。
    4. 日志默认对 token 做脱敏。
"""

from __future__ import annotations

import json
import logging
import random
import threading
import time
from typing import Any, Callable, Mapping
from urllib.parse import urljoin, urlsplit

import requests

from .config import DEFAULTS
from .errors import (
    ConfigError,
    ApiError,
    AuthError,
    CircuitOpenError,
    EndpointNotFound,
    ParamError,
    TransportError,
)

log = logging.getLogger("dezhi.client")

SUCCESS_CODES = {100}
AUTH_CODES = {103}
PARAM_CODES = {999}
RETRY_STATUS = {429, 500, 502, 503, 504}


def redact(value: str | None, keep: int = 6) -> str:
    """token 脱敏，日志里只保留前 6 位。"""
    if not value:
        return "<empty>"
    if len(value) <= keep:
        return "*" * len(value)
    return f"{value[:keep]}...({len(value)}B)"


class RateLimiter:
    """进程内最小间隔限流，线程安全。"""

    def __init__(self, min_interval: float = 0.4):
        self.min_interval = max(0.0, float(min_interval))
        self._lock = threading.Lock()
        self._last = 0.0

    def wait(self) -> None:
        if self.min_interval <= 0:
            return
        with self._lock:
            delta = time.monotonic() - self._last
            if delta < self.min_interval:
                time.sleep(self.min_interval - delta)
            self._last = time.monotonic()


class CircuitBreaker:
    """连续失败熔断：默认 3 次失败 → 冷却 600s。

    只统计「基础设施失败」（连接异常、5xx、429）。业务错误（999/其他 code）
    说明网络是通的，不计入失败，反而会重置计数。
    """

    def __init__(self, threshold: int = 3, cooldown: float = 600.0,
                 clock: Callable[[], float] = time.monotonic):
        self.threshold = max(1, int(threshold))
        self.cooldown = max(0.0, float(cooldown))
        self._clock = clock
        self._failures = 0
        self._opened_at = None
        self._lock = threading.Lock()

    @property
    def failures(self) -> int:
        return self._failures

    def guard(self) -> None:
        with self._lock:
            if self._opened_at is None:
                return
            elapsed = self._clock() - self._opened_at
            if elapsed >= self.cooldown:
                # 冷却结束，半开：允许一次试探
                self._failures = 0
                self._opened_at = None
                return
            raise CircuitOpenError(self._failures, self.cooldown - elapsed)

    def record_failure(self) -> None:
        with self._lock:
            self._failures += 1
            if self._failures >= self.threshold and self._opened_at is None:
                self._opened_at = self._clock()
                log.warning("circuit opened after %d consecutive failures", self._failures)

    def record_success(self) -> None:
        with self._lock:
            if self._failures:
                log.debug("circuit reset")
            self._failures = 0
            self._opened_at = None


class GatewayClient:
    def __init__(
        self,
        base_url: str,
        *,
        token: str | None = None,
        header_name: str = "token",
        timeout: float = 10.0,
        verify_tls: bool = True,
        min_interval: float = 0.4,
        max_retries: int = 3,
        circuit_threshold: int = 3,
        circuit_cooldown: float = 600.0,
        user_agent: str = "dezhi-probe/1.0",
        signer: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
        on_unauthorized: Callable[["GatewayClient"], str | None] | None = None,
        session: requests.Session | None = None,
    ):
        self.base_url = base_url.rstrip("/")
        self.header_name = header_name
        self.timeout = timeout
        self.verify_tls = verify_tls
        self.max_retries = max(0, int(max_retries))
        self.user_agent = user_agent
        self.signer = signer
        self.on_unauthorized = on_unauthorized
        self._token = token
        self._limiter = RateLimiter(min_interval)
        self.breaker = CircuitBreaker(circuit_threshold, circuit_cooldown)
        self._session = session or requests.Session()
        if hasattr(self._session, "headers"):
            self._session.headers.update({"User-Agent": user_agent})

    # ---------------------------------------------------------------- token
    @property
    def token(self) -> str | None:
        return self._token

    @token.setter
    def token(self, value: str | None) -> None:
        self._token = value

    # -------------------------------------------------------------- request
    def request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        data: Mapping[str, Any] | None = None,
        json_body: Any = None,
        need_auth: bool = True,
        retries: int | None = None,
        raw: bool = False,
    ) -> Any:
        """发一次请求并解信封。返回 data 字段（raw=True 返回整个响应体）。"""
        url = path if path.startswith(("http://", "https://")) else f"{self.base_url}/{path.lstrip('/')}"
        if need_auth or data or json_body:
            try:
                base, target = urlsplit(self.base_url), urlsplit(url)
                safe = (
                    self.verify_tls and base.scheme == target.scheme == "https"
                    and base.hostname and base.hostname == target.hostname
                    and (base.port or 443) == (target.port or 443)
                    and base.hostname.rstrip(".") != urlsplit(DEFAULTS["gateway"]["base_url"]).hostname
                    and base.username is None and target.username is None
                    and "\\" not in url and not path.startswith("//")
                )
            except ValueError:
                safe = False
            if not safe:
                raise ConfigError("请配置启用证书校验的实际 HTTPS 网关，认证请求必须同源")
        attempt = 0
        limit = self.max_retries if retries is None else max(0, retries)
        refreshed = False

        while True:
            attempt += 1
            self.breaker.guard()
            self._limiter.wait()
            headers = {"Accept": "application/json"}
            if need_auth and self._token:
                headers[self.header_name] = self._token

            payload = dict(data or {})
            if self.signer is not None:
                payload = dict(self.signer(payload))

            try:
                resp = self._session.request(
                    method.upper(),
                    url,
                    params=params,
                    data=payload if json_body is None else None,
                    json=json_body,
                    headers=headers,
                    timeout=self.timeout,
                    verify=self.verify_tls,
                    allow_redirects=False,
                )
            except requests.RequestException as exc:
                self.breaker.record_failure()
                if attempt <= limit:
                    self._backoff(attempt)
                    continue
                raise TransportError(type(exc).__name__, retryable=True) from None

            # ---- 429：按方案要求退避 ≥60s，且只重试一次
            if 300 <= resp.status_code < 400:
                raise TransportError("拒绝网关重定向", status=resp.status_code, retryable=False)
            if resp.status_code == 429:
                self.breaker.record_failure()
                if attempt <= 1 and limit >= 1:
                    wait = self._retry_after(resp, default=60.0)
                    wait = max(60.0, wait)
                    log.warning("429 限流，退避 %.0fs 后重试一次", wait)
                    time.sleep(min(wait, 300.0))
                    continue
                raise TransportError(
                    f"HTTP 429 rate limited on {path}", status=429, retryable=False
                )

            # ---- 其他 5xx：指数退避
            if resp.status_code in RETRY_STATUS:
                self.breaker.record_failure()
                if attempt <= limit:
                    self._sleep_retry_after(resp, attempt)
                    continue
                raise TransportError(
                    f"HTTP {resp.status_code} on {path}", status=resp.status_code, retryable=True
                )

            if resp.status_code == 404 and self._looks_like_spring_404(resp):
                self.breaker.record_success()
                raise EndpointNotFound(path)

            if resp.status_code >= 400:
                self.breaker.record_success()
                raise TransportError(
                    f"HTTP {resp.status_code} on {path}",
                    status=resp.status_code,
                    retryable=False,
                )

            # ---- 业务层
            try:
                body = resp.json()
            except ValueError as exc:
                self.breaker.record_success()
                raise ApiError("non-json", "网关未返回 JSON", path=path) from exc

            self.breaker.record_success()

            if not self._is_envelope(body):
                return body if raw else body

            code = body.get("code")
            msg = "网关业务错误"
            if not isinstance(code, (str, int)) or not str(code).isdigit():
                raise ApiError("invalid", "网关状态码异常")
            if body.get("success") is False and code in SUCCESS_CODES:
                raise ApiError(code, "网关返回失败状态")

            if code in SUCCESS_CODES:
                return body if raw else body.get("data")

            if code in AUTH_CODES:
                if need_auth and not refreshed and self.on_unauthorized is not None:
                    refreshed = True
                    new_token = self.on_unauthorized(self)
                    if new_token:
                        self._token = new_token
                        continue
                raise AuthError(code, msg, path=path, payload=body)

            if code in PARAM_CODES:
                raise ParamError(code, msg, path=path, payload=body)

            raise ApiError(code, msg, path=path, payload=body)

    # --------------------------------------------------------------- helper
    def get(self, path: str, **kw) -> Any:
        return self.request("GET", path, **kw)

    def post(self, path: str, **kw) -> Any:
        return self.request("POST", path, **kw)

    def ping(self) -> dict[str, Any]:
        """不带业务含义的连通性探测，返回 {reachable, code, msg}。"""
        try:
            self.get("api/web/commons/enums/forbidden", need_auth=False, retries=0)
            return {"reachable": True, "code": 100, "msg": "ok"}
        except ApiError as exc:
            return {"reachable": True, "code": exc.code, "msg": exc.msg}
        except EndpointNotFound as exc:
            return {"reachable": True, "code": 404, "msg": str(exc)}
        except TransportError as exc:
            return {"reachable": False, "code": None, "msg": str(exc)}

    @staticmethod
    def _is_envelope(body: Any) -> bool:
        return isinstance(body, dict) and "code" in body and (
            "data" in body or "msg" in body or "success" in body
        )

    @staticmethod
    def _looks_like_spring_404(resp: requests.Response) -> bool:
        try:
            body = resp.json()
        except ValueError:
            return False
        return isinstance(body, dict) and body.get("status") == 404 and "path" in body

    @staticmethod
    def _backoff(attempt: int) -> None:
        delay = min(8.0, 0.5 * (2 ** (attempt - 1))) + random.uniform(0, 0.25)
        log.debug("retry in %.2fs", delay)
        time.sleep(delay)

    @staticmethod
    def _retry_after(resp: requests.Response, default: float = 60.0) -> float:
        try:
            return float(resp.headers.get("Retry-After", ""))
        except ValueError:
            return default

    @staticmethod
    def _sleep_retry_after(resp: requests.Response, attempt: int) -> None:
        wait = GatewayClient._retry_after(resp, default=0.0)
        if wait <= 0:
            wait = min(8.0, 0.5 * (2 ** (attempt - 1))) + random.uniform(0, 0.25)
        time.sleep(min(wait, 30.0))


def build_url(base_url: str, path: str) -> str:
    return urljoin(base_url.rstrip("/") + "/", path.lstrip("/"))


def dump(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=2, default=str)
