"""端点探测：区分「路径不存在」与「存在但未授权」。

判据（基于实测的 Spring Boot + 自定义信封）：
    404 + {"status":404,"path":...}  -> 路径未映射，端点不存在
    code 100                          -> 命中且可用
    code 999「参数不能为空」          -> 命中（只是参数不对），端点存在
    code 103「请先登录」              -> 全局过滤器拦截，无法据此判断路径是否存在
    405                               -> 路径存在但方法不对，端点存在

注意：103 不具备判别力，因为网关的登录拦截器可能在路由前就返回。
所以真正有价值的是 100 / 999 / 405 三种信号。
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, asdict
from typing import Any, Iterable

import requests

from .client import GatewayClient
from .errors import ApiError, AuthError, EndpointNotFound, ParamError, TransportError

log = logging.getLogger("dezhi.probe")

# 已确认的 C 端端点（docs/05-端点结论.md）。真实值优先，探测用于回归与排障。
PRESETS: list[tuple[str, str]] = [
    ("GET", "api/applet/user/bill/overview"),
    ("GET", "api/applet/user/bill/roomOverviewDetail"),
    ("GET", "api/applet/user/bill/deviceBalance"),
    ("GET", "api/applet/user/detail"),
    ("POST", "api/applet/user/phone/wx/login"),
    ("POST", "api/applet/user/send/code"),
    ("POST", "api/web/account/login"),
]


@dataclass
class ProbeResult:
    method: str
    path: str
    verdict: str          # mapped | auth_required | missing | error | transport
    http: int | None = None
    code: Any = None
    msg: str = ""
    note: str = ""

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _classify(exc: Exception) -> ProbeResult | None:
    if isinstance(exc, EndpointNotFound):
        return ProbeResult("", exc.path, "missing", http=404, msg="path not mapped")
    if isinstance(exc, ParamError):
        return ProbeResult("", exc.path, "mapped", code=exc.code, msg=exc.msg,
                           note="端点存在，参数名/类型需修正")
    if isinstance(exc, AuthError):
        return ProbeResult("", exc.path, "auth_required", code=exc.code, msg=exc.msg,
                           note="被登录拦截器拦截，无法判断路径是否存在")
    if isinstance(exc, ApiError):
        return ProbeResult("", exc.path, "mapped", code=exc.code, msg=exc.msg)
    if isinstance(exc, TransportError):
        return ProbeResult("", "", "transport", http=exc.status, msg=str(exc))
    return None


def probe_one(client: GatewayClient, method: str, path: str,
              params: dict[str, Any] | None = None) -> ProbeResult:
    try:
        data = client.request(method, path, params=params, retries=0)
        size = len(json.dumps(data, ensure_ascii=False, default=str)) if data is not None else 0
        return ProbeResult(method, path, "mapped", http=200, code=100,
                           msg=f"data {size}B", note="命中且鉴权通过")
    except Exception as exc:  # noqa: BLE001 - 分类器需要兜住所有分支
        result = _classify(exc)
        if result is None:
            return ProbeResult(method, path, "error", msg=f"{type(exc).__name__}: {exc}")
        result.method = method
        result.path = result.path or path
        return result


def probe_many(client: GatewayClient, targets: Iterable[tuple[str, str]],
               params: dict[str, Any] | None = None) -> list[ProbeResult]:
    out: list[ProbeResult] = []
    for method, path in targets:
        result = probe_one(client, method, path, params=params)
        out.append(result)
        log.info("%-4s %-45s %s", method, path, result.verdict)
    return out


def summarize(results: list[ProbeResult]) -> dict[str, int]:
    stats: dict[str, int] = {}
    for item in results:
        stats[item.verdict] = stats.get(item.verdict, 0) + 1
    return stats
