"""Windows DPAPI 封装：用当前用户凭据加密本地 token。

为什么不用 Fernet：需要额外依赖 cryptography，而项目目标是零额外依赖。
DPAPI 由系统提供，密文只能被同一 Windows 用户的登录凭据解开，
比「明文 + chmod 0600」在 Windows 上实际得多（NTFS 权限对管理员仍可见）。

跨平台时自动降级：protect/unprotect 返回 None，由 TokenStore 决定回退策略。
"""

from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes

IS_WINDOWS = sys.platform == "win32"
CRYPTPROTECT_UI_FORBIDDEN = 0x01


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [
        ("cbData", wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_char)),
    ]


def _to_blob(data: bytes) -> _DATA_BLOB:
    buffer = ctypes.create_string_buffer(data, len(data))
    return _DATA_BLOB(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char)))


def _from_blob(blob: _DATA_BLOB) -> bytes:
    try:
        return ctypes.string_at(blob.pbData, blob.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(blob.pbData)


def available() -> bool:
    return IS_WINDOWS


def protect(data: bytes, entropy: bytes | None = None) -> bytes | None:
    """返回 DPAPI 密文；不可用时返回 None。"""
    if not IS_WINDOWS:
        return None
    blob_in = _to_blob(data)
    blob_out = _DATA_BLOB()
    entropy_blob = _to_blob(entropy) if entropy else None
    ok = ctypes.windll.crypt32.CryptProtectData(
        ctypes.byref(blob_in),
        None,
        ctypes.byref(entropy_blob) if entropy_blob else None,
        None,
        None,
        CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(blob_out),
    )
    if not ok:
        return None
    return _from_blob(blob_out)


def unprotect(blob: bytes, entropy: bytes | None = None) -> bytes | None:
    """解密 DPAPI 密文；失败返回 None。"""
    if not IS_WINDOWS:
        return None
    blob_in = _to_blob(blob)
    blob_out = _DATA_BLOB()
    entropy_blob = _to_blob(entropy) if entropy else None
    ok = ctypes.windll.crypt32.CryptUnprotectData(
        ctypes.byref(blob_in),
        None,
        ctypes.byref(entropy_blob) if entropy_blob else None,
        None,
        None,
        CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(blob_out),
    )
    if not ok:
        return None
    return _from_blob(blob_out)
