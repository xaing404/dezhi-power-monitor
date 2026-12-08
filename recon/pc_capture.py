#!/usr/bin/env python3
"""PC 端一键抓包：临时设系统代理 → 启 mitmdump → 等小程序请求 → 恢复代理。

为什么需要它：C 端登录是「短信 + wx.login code」，脚本无法构造，只能复用一次真实会话。
本脚本只做三件事，且保证可回滚：

    1. 备份当前系统代理设置（HKCU Internet Settings）
    2. 指向 127.0.0.1:8080，启动 mitmdump + recon/capture_addon.py
    3. 抓到 /api/applet/** 的成功响应后，立刻恢复代理并退出

用法::

    python recon/pc_capture.py                # 抓包，成功后打印 token
    python recon/pc_capture.py --save-token   # 同时写入 .state/token.json
    python recon/pc_capture.py --timeout 300  # 等待上限（秒）

前置：
    pip install mitmproxy
    并把 %USERPROFILE%\\.mitmproxy\\mitmproxy-ca-cert.cer 安装到「当前用户 → 受信任的根证书颁发机构」
    （双击证书 → 安装证书 → 当前用户 → 浏览 → 受信任的根证书颁发机构）

注意：Windows 上修改系统代理不需要管理员权限；脚本退出时一定会恢复。
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import subprocess
import sys
import time
from pathlib import Path

PROXY_KEY = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"
CAPTURE_FILE = Path("capture.jsonl")
TOKEN_FILE = Path(".state/token.json")


# --------------------------------------------------------------------- proxy
def _read_proxy() -> dict[str, object]:
    import winreg

    state: dict[str, object] = {"ProxyEnable": 0, "ProxyServer": "", "ProxyOverride": ""}
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, PROXY_KEY, 0, winreg.KEY_READ) as key:
        for name in list(state):
            try:
                state[name] = winreg.QueryValueEx(key, name)[0]
            except FileNotFoundError:
                pass
    return state


def _write_proxy(enable: int, server: str, override: str) -> None:
    import winreg

    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, PROXY_KEY, 0, winreg.KEY_WRITE) as key:
        winreg.SetValueEx(key, "ProxyEnable", 0, winreg.REG_DWORD, int(enable))
        winreg.SetValueEx(key, "ProxyServer", 0, winreg.REG_SZ, server)
        winreg.SetValueEx(key, "ProxyOverride", 0, winreg.REG_SZ, override)
    _broadcast()


def _broadcast() -> None:
    INTERNET_OPTION_SETTINGS_CHANGED = 39
    INTERNET_OPTION_REFRESH = 37
    wininet = ctypes.windll.wininet
    wininet.InternetSetOptionW(0, INTERNET_OPTION_SETTINGS_CHANGED, 0, 0)
    wininet.InternetSetOptionW(0, INTERNET_OPTION_REFRESH, 0, 0)


def restore_proxy(state: dict[str, object]) -> None:
    _write_proxy(
        int(state.get("ProxyEnable") or 0),
        str(state.get("ProxyServer") or ""),
        str(state.get("ProxyOverride") or ""),
    )
    print(f"[proxy] 已恢复：enable={state.get('ProxyEnable')} server={state.get('ProxyServer') or '(空)'}")


# ------------------------------------------------------------------ capture
def check_mitmproxy() -> list[str]:
    """返回可执行的 mitmdump 命令前缀，兼容脚本不在 PATH 的情况。"""
    import shutil

    exe = shutil.which("mitmdump")
    if exe:
        cmd = [exe]
    else:
        # pip 把脚本装在 python.exe 同级的 Scripts 目录，通常不在 PATH
        candidate = Path(sys.executable).parent / "Scripts" / "mitmdump.exe"
        if candidate.exists():
            cmd = [str(candidate)]
        else:
            cmd = [sys.executable, "-m", "mitmproxy.tools.main"]

    try:
        out = subprocess.run(cmd + ["--version"], capture_output=True, text=True, timeout=30)
    except (FileNotFoundError, OSError):
        print("未找到 mitmdump。先执行：pip install mitmproxy", file=sys.stderr)
        raise SystemExit(2)
    if out.returncode != 0:
        print("mitmdump 无法启动：\n" + (out.stderr or out.stdout)[:400], file=sys.stderr)
        raise SystemExit(2)
    first = (out.stdout or out.stderr).strip().splitlines()
    print("[mitm] " + (first[0] if first else "ok"))
    return cmd


def wait_for_capture(proc: subprocess.Popen, timeout: int) -> dict | None:
    deadline = time.time() + timeout
    offset = 0
    if CAPTURE_FILE.exists():
        offset = CAPTURE_FILE.stat().st_size
    seen: list[str] = []
    while time.time() < deadline:
        if proc.poll() is not None:
            print("[mitm] 进程已退出，检查端口是否被占用", file=sys.stderr)
            return None
        if CAPTURE_FILE.exists():
            with open(CAPTURE_FILE, "r", encoding="utf-8", errors="ignore") as fh:
                fh.seek(offset)
                for line in fh:
                    offset += len(line.encode("utf-8"))
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except ValueError:
                        continue
                    path = rec.get("path", "")
                    if path not in seen:
                        seen.append(path)
                        print(f"[hit] {rec.get('method')} {path} -> {rec.get('status')}")
                    if "/api/applet/" in path and rec.get("status") == 200:
                        body = rec.get("resp_body", "")
                        if '"code":100' in body.replace(" ", ""):
                            return rec
        time.sleep(0.5)
    print(f"[timeout] {timeout}s 内没抓到 /api/applet/** 的成功响应")
    if seen:
        print("[debug] 已捕获路径：")
        for p in seen[:20]:
            print("   ", p)
    return None


def extract_token(rec: dict) -> str | None:
    headers = rec.get("req_headers") or {}
    for key, value in headers.items():
        if key.lower() == "token" and value and value != "<redacted>":
            return value
    return None


# --------------------------------------------------------------------- main
def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="PC 端抓取小程序 token")
    p.add_argument("--port", type=int, default=8080)
    p.add_argument("--timeout", type=int, default=300)
    p.add_argument("--save-token", action="store_true")
    p.add_argument("--filter", default="delixi")
    args = p.parse_args(argv)

    mitm_cmd = check_mitmproxy()
    backup = _read_proxy()
    print(f"[proxy] 当前：enable={backup.get('ProxyEnable')} server={backup.get('ProxyServer') or '(空)'}")

    addon = Path(__file__).with_name("capture_addon.py")
    env = os.environ.copy()
    env["DEZHI_FILTER"] = args.filter
    env["DEZHI_KEEP_SECRETS"] = "1"
    env["DEZHI_CAPTURE"] = str(CAPTURE_FILE)
    env["DEZHI_CURL"] = "capture.curl.sh"

    proc = subprocess.Popen(
        mitm_cmd + ["-q", "-p", str(args.port), "-s", str(addon)],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    time.sleep(2)

    _write_proxy(1, f"127.0.0.1:{args.port}", "<local>")
    print(f"[proxy] 已指向 127.0.0.1:{args.port}")
    print()
    print(">>> 现在请在【电脑版微信】打开「德智用电」小程序，首页下拉刷新一次，等 3 秒")
    print()

    rec: dict | None = None
    try:
        rec = wait_for_capture(proc, args.timeout)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        restore_proxy(backup)

    if not rec:
        print("\n未获取到 token。可能原因：")
        print("  1. 微信没走系统代理 —— 在 微信设置→通用→代理 里手动填 127.0.0.1:%d" % args.port)
        print("  2. CA 证书未信任 —— 安装 %USERPROFILE%\\.mitmproxy\\mitmproxy-ca-cert.cer")
        print("  3. 小程序本身有证书固定 —— 改用手机抓包（docs/03 第 2.3 节）")
        return 1

    token = extract_token(rec)
    if not token:
        print("抓到请求但没有 token 头，检查 addon 是否以 DEZHI_KEEP_SECRETS=1 运行")
        return 1

    print()
    print(f"[ok] 抓到 {rec.get('path')}")
    print(f"[token] {token[:6]}...({len(token)}B)")
    if args.save_token:
        TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
        TOKEN_FILE.write_text(
            json.dumps({"token": token, "saved_at": int(time.time()), "source": "pc_capture"},
                       ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        try:
            os.chmod(TOKEN_FILE, 0o600)
        except OSError:
            pass
        print(f"[save] 已写入 {TOKEN_FILE}")
    else:
        print("[hint] 加 --save-token 可直接写入 .state/token.json")
    return 0


if __name__ == "__main__":
    sys.exit(main())
