"""异常体系。

平台所有业务错误都走 HTTP 200 + 信封体（code/msg/data/success），
因此业务异常与传输异常必须分开处理：
  - 传输异常可重试
  - 业务异常重试无意义（除 103 未登录可触发一次重新登录）
"""

from __future__ import annotations

from typing import Any


class DezhiError(Exception):
    """所有本库异常的基类。"""


class TransportError(DezhiError):
    """网络层失败：DNS、TLS、超时、连接重置、5xx。可重试。"""

    def __init__(self, message: str, *, status: int | None = None, retryable: bool = True):
        super().__init__(message)
        self.status = status
        self.retryable = retryable


class CircuitOpenError(DezhiError):
    """熔断器打开：连续失败达到阈值，冷却期内直接拒绝请求，不再打第三方接口。"""

    def __init__(self, failures: int, retry_after: float):
        super().__init__(
            f"熔断中（连续失败 {failures} 次），{retry_after:.0f}s 后恢复"
        )
        self.failures = failures
        self.retry_after = retry_after


class ApiError(DezhiError):
    """业务层失败：信封 code != 100。"""

    def __init__(self, code: Any, msg: str, *, path: str = "", payload: Any = None):
        super().__init__(f"[{code}] {msg}" + (f" @ {path}" if path else ""))
        self.code = code
        self.msg = msg
        self.path = path
        self.payload = payload


class AuthError(ApiError):
    """code 103：未登录 / token 失效 / 角色无权。"""


class ParamError(ApiError):
    """code 999：参数校验失败，通常意味着字段名或类型猜错了。"""


class EndpointNotFound(DezhiError):
    """HTTP 404 且返回 Spring 默认错误体：路径未映射，端点不存在。"""

    def __init__(self, path: str, body: str = ""):
        super().__init__(f"endpoint not mapped: {path}")
        self.path = path
        self.body = body


class ParseError(DezhiError):
    """拿到了 data，但结构不符合预期，无法抽出余额字段。"""


class NotifyError(DezhiError):
    """通知发送失败：SMTP 连不上、认证失败、收件人未配置。"""


class DeliveryUnknown(NotifyError):
    """正文提交后缺少明确回执，不允许自动重投。"""


class ConfigError(DezhiError):
    """配置非法：阈值关系倒置、负数间隔等，启动时就该失败而不是运行到一半才炸。"""
