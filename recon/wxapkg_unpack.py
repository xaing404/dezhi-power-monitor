#!/usr/bin/env python3
"""PC 微信小程序包（.wxapkg）解密 + 解包。

为什么要这一步：小程序的所有接口路径、参数名、签名算法都在
`app-service.js` 里，拿到源码比抓包更完整（抓包只能看到走过的分支）。

PC 微信（含 4.x / xwechat）的包以 `V1MMWX` 开头，加密方式是**混合**的
（见 BlackTrace/pc_wxapkg_decrypt 的原理说明）：

    1. key = PBKDF2-HMAC-SHA1(pass=appid, salt=b"saltiest", iter=1000, dkLen=32)
    2. 前 1024 字节：AES-256-CBC 解密，IV = b"the iv: 16 bytes"
    3. 1024 字节之后：逐字节 XOR，key = appid 的倒数第二个字符
       （appid 长度 < 2 时用 0x66）

早期实现常被写成「整包 AES」或「整包 XOR」，在真实包上必然解不出 0xBE。
本脚本以混合算法为主，同时保留整包两种变体作为兜底，并用首字节 0xBE 自校验。

用法::

    # 1. 找到包（微信需先在本机打开过该小程序）
    #    微信 4.x: %APPDATA%\\Tencent\\xwechat\\radium\\users\\<hash>\\applet\\packages\\<appid>\\<ver>\\__APP__.wxapkg
    #    微信 3.x: %USERPROFILE%\\Documents\\WeChat Files\\Applet\\<appid>\\<ver>\\__APP__.wxapkg
    python recon/wxapkg_unpack.py scan
    python recon/wxapkg_unpack.py unpack --wxid wxf7d9ee1a63b806a0 --in __APP__.wxapkg --out ./unpacked
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import struct
import sys
from pathlib import Path

MAGIC_ENCRYPTED = b"V1MMWX"
MAGIC_PLAIN = 0xBE
IV = b"the iv: 16 bytes"
SALT = b"saltiest"
AES_PREFIX = 1024


# --------------------------------------------------------------------- crypto
def _derive_key(wxid: str, iterations: int = 1000) -> bytes:
    return hashlib.pbkdf2_hmac("sha1", wxid.encode("utf-8"), SALT, iterations, 32)


def _xor(data: bytes, key: int = 0x36) -> bytes:
    return bytes(b ^ key for b in data)


def _aes_cbc_decrypt(key: bytes, data: bytes, iv: bytes = IV) -> bytes:
    from Crypto.Cipher import AES  # pycryptodome

    if len(data) % 16:
        data = data[: len(data) - (len(data) % 16)]
    return AES.new(key, AES.MODE_CBC, iv).decrypt(data)


def _hybrid_decrypt(body: bytes, wxid: str) -> bytes:
    """微信 PC 端真实算法：前 1024B AES（PKCS#7 填充），其余按 appid 倒数第二字符 XOR。

    注意：AES 段解密后必须去掉 PKCS#7 填充（通常 1 字节）。少去这一字节会让
    后续文件表整体错位，表现为解析到第 28 条左右时 nameLen 变成天文数字。
    """
    key = _derive_key(wxid, 1000)
    head = _aes_cbc_decrypt(key, body[:AES_PREFIX])
    pad = head[-1] if head else 0
    if 1 <= pad <= 16 and head.endswith(bytes([pad]) * pad):
        head = head[:-pad]
    xor_key = ord(wxid[-2]) if len(wxid) >= 2 else 0x66
    return head + _xor(body[AES_PREFIX:], xor_key)


def decrypt_package(blob: bytes, wxid: str) -> tuple[bytes, str]:
    """返回 (明文包, 采用的分支说明)。以首字节 0xBE 作为成功判据。"""
    if not blob.startswith(MAGIC_ENCRYPTED):
        return blob, "already-plain"

    body = blob[len(MAGIC_ENCRYPTED):]
    attempts = {
        "hybrid(1024AES+xor)": lambda: _hybrid_decrypt(body, wxid),
        # 兜底：极老版本可能是整包 XOR 后 AES，或整包 AES
        "xor->aes": lambda: _aes_cbc_decrypt(_derive_key(wxid, 10000), _xor(body)),
        "aes->xor": lambda: _xor(_aes_cbc_decrypt(_derive_key(wxid, 10000), body)),
    }
    for name, fn in attempts.items():
        try:
            out = fn()
        except Exception:  # noqa: BLE001 - 解密失败属正常分支
            continue
        if out and out[0] == MAGIC_PLAIN:
            return out, name

    raise SystemExit(
        "解密失败：所有分支都没有得到 0xBE 魔数。\n"
        "排查顺序：\n"
        "  1. --wxid 是否为 Applet/packages 下的 appid（wx 开头 18 位），不是小程序名称；\n"
        "  2. 包是否完整（重新在电脑版微信打开一次）；\n"
        "  3. 是否微信换了算法 —— 此时改用抓包路线 recon/capture_addon.py。"
    )


# ---------------------------------------------------------------------- unpack
def parse_wxapkg(blob: bytes) -> list[tuple[str, bytes]]:
    if not blob or blob[0] != MAGIC_PLAIN:
        raise SystemExit(f"不是合法的 wxapkg（首字节 {blob[:1]!r}）")
    if len(blob) < 18:
        raise SystemExit("包体过短")

    # 头部 14 字节：magic(1) + info1(4) + indexLen(4) + bodyLen(4) + 0xED(1)
    magic, _info1, _index_len, _body_len, sep = struct.unpack(">BIIIB", blob[:14])
    if sep != 0xED:
        raise SystemExit(f"分隔符异常：{sep:#x}，可能不是标准包")

    file_count = struct.unpack(">I", blob[14:18])[0]
    if not 0 < file_count < 100000:
        raise SystemExit(f"文件数异常：{file_count}")

    pos = 18
    entries: list[tuple[str, int, int]] = []
    for _ in range(file_count):
        (name_len,) = struct.unpack(">I", blob[pos:pos + 4])
        pos += 4
        name = blob[pos:pos + name_len].decode("utf-8", errors="replace")
        pos += name_len
        offset, size = struct.unpack(">II", blob[pos:pos + 8])
        pos += 8
        entries.append((name, offset, size))

    files: list[tuple[str, bytes]] = []
    for name, offset, size in entries:
        files.append((name, blob[offset:offset + size]))
    return files


def safe_join(root: Path, name: str) -> Path:
    clean = name.replace("\\", "/").lstrip("/")
    parts = [p for p in clean.split("/") if p not in ("", ".", "..")]
    return root.joinpath(*parts)


def unpack(blob: bytes, out_dir: Path) -> int:
    files = parse_wxapkg(blob)
    out_dir.mkdir(parents=True, exist_ok=True)
    written = 0
    for name, data in files:
        target = safe_join(out_dir, name)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        written += 1
    return written


# ------------------------------------------------------------------------ scan
WECHAT_ROOTS = [
    # 微信 4.x（xwechat）：radium/users/<hash>/applet/packages/<appid>/<ver>/__APP__.wxapkg
    Path(os.path.expanduser("~")) / "AppData" / "Roaming" / "Tencent" / "xwechat" / "radium" / "users",
    # 微信 3.x
    Path(os.path.expanduser("~")) / "Documents" / "WeChat Files" / "Applet",
    Path(os.path.expanduser("~")) / "Documents" / "xwechat_files",
    Path(os.path.expanduser("~")) / "AppData" / "Roaming" / "Tencent" / "WeChat" / "Applet",
]


def scan() -> list[dict]:
    found: list[dict] = []
    for root in WECHAT_ROOTS:
        if not root.exists():
            continue
        for pkg in root.rglob("*.wxapkg"):
            found.append(
                {
                    "path": str(pkg),
                    "size": pkg.stat().st_size,
                    "wxid": pkg.parent.parent.name if pkg.parent.parent else "",
                }
            )
    return found


def cmd_scan(_: argparse.Namespace) -> int:
    items = scan()
    if not items:
        print("未找到 wxapkg。请先在【电脑版微信】里打开一次该小程序，再重试。")
        print("已尝试目录：")
        for root in WECHAT_ROOTS:
            print(f"  - {root}  {'存在' if root.exists() else '不存在'}")
        return 2
    items.sort(key=lambda x: x["size"], reverse=True)
    print(f"{'SIZE':>10}  {'WXID':24} PATH")
    for item in items:
        print(f"{item['size']:>10}  {item['wxid']:24} {item['path']}")
    print(f"\n共 {len(items)} 个包。取体积最大的那个通常是主包（__APP__.wxapkg）。")
    return 0


def cmd_unpack(args: argparse.Namespace) -> int:
    src = Path(args.input)
    blob = src.read_bytes()
    print(f"读取 {src} ({len(blob)}B)")
    plain, how = decrypt_package(blob, args.wxid)
    print(f"解密分支：{how}，明文 {len(plain)}B")
    out = Path(args.out)
    count = unpack(plain, out)
    print(f"解出 {count} 个文件 -> {out.resolve()}")
    print("\n下一步：python recon/extract_api.py " + str(out))
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="wxapkg 解密与解包")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("scan", help="扫描本机小程序包").set_defaults(func=cmd_scan)

    sp = sub.add_parser("unpack", help="解密并解包")
    sp.add_argument("--wxid", required=True, help="小程序 appid，wx 开头")
    sp.add_argument("--in", dest="input", required=True)
    sp.add_argument("--out", dest="out", default="./unpacked")
    sp.set_defaults(func=cmd_unpack)

    args = p.parse_args(argv)
    return int(args.func(args) or 0)


if __name__ == "__main__":
    sys.exit(main())
