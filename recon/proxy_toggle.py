#!/usr/bin/env python3
"""系统代理开关（当前用户），带备份与恢复。

用法::

    python recon/proxy_toggle.py on 8080     # 指向 127.0.0.1:8080
    python recon/proxy_toggle.py off         # 恢复开启前的状态
    python recon/proxy_toggle.py status

备份写在 .state/proxy_backup.json；off 时优先用它恢复。
只改 HKCU\\...\\Internet Settings，不需要管理员权限。
"""

from __future__ import annotations

import ctypes
import json
import sys
from pathlib import Path

PROXY_KEY = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"
BACKUP = Path(".state/proxy_backup.json")


def _read() -> dict:
    import winreg

    state = {"ProxyEnable": 0, "ProxyServer": "", "ProxyOverride": ""}
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, PROXY_KEY, 0, winreg.KEY_READ) as key:
        for name in list(state):
            try:
                state[name] = winreg.QueryValueEx(key, name)[0]
            except FileNotFoundError:
                pass
    return state


def _write(enable: int, server: str, override: str) -> None:
    import winreg

    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, PROXY_KEY, 0, winreg.KEY_WRITE) as key:
        winreg.SetValueEx(key, "ProxyEnable", 0, winreg.REG_DWORD, int(enable))
        winreg.SetValueEx(key, "ProxyServer", 0, winreg.REG_SZ, server)
        winreg.SetValueEx(key, "ProxyOverride", 0, winreg.REG_SZ, override)
    wininet = ctypes.windll.wininet
    wininet.InternetSetOptionW(0, 39, 0, 0)   # SETTINGS_CHANGED
    wininet.InternetSetOptionW(0, 37, 0, 0)   # REFRESH


def main(argv: list[str]) -> int:
    cmd = argv[1] if len(argv) > 1 else "status"

    if cmd == "on":
        port = argv[2] if len(argv) > 2 else "8080"
        current = _read()
        BACKUP.parent.mkdir(parents=True, exist_ok=True)
        if not BACKUP.exists():
            BACKUP.write_text(json.dumps(current, ensure_ascii=False), encoding="utf-8")
        _write(1, f"127.0.0.1:{port}", "<local>")
        print(f"代理已开启 -> 127.0.0.1:{port}（原状态已备份）")
        return 0

    if cmd == "off":
        state = None
        if BACKUP.exists():
            try:
                state = json.loads(BACKUP.read_text(encoding="utf-8"))
            except ValueError:
                state = None
        if state is None:
            state = {"ProxyEnable": 0, "ProxyServer": "", "ProxyOverride": ""}
        _write(int(state.get("ProxyEnable") or 0),
               str(state.get("ProxyServer") or ""),
               str(state.get("ProxyOverride") or ""))
        if BACKUP.exists():
            BACKUP.unlink()
        print(f"代理已恢复：enable={state.get('ProxyEnable')} server={state.get('ProxyServer') or '(空)'}")
        return 0

    state = _read()
    print(f"ProxyEnable={state['ProxyEnable']} ProxyServer={state['ProxyServer'] or '(空)'}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
