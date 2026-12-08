#!/usr/bin/env python3
"""极简 HTTPS MITM 代理（无第三方依赖，openssl 生成证书）。

用途：当 mitmproxy 装不上时的兜底方案。只做一件事——
把经过代理的 HTTP 请求头抓下来，命中 /api/applet/** 就退出并打印 token。

原理：
    CONNECT host:443 → 回 200 → 用临时签发的证书与客户端握手 →
    与上游建 TLS → 双向转发；同时在客户端→上游方向解析首个请求头。

限制（够用就好）：
    - 只支持 HTTP/1.1（ALPN 只报 http/1.1，浏览器/微信会自动降级）
    - 不做内容解码、不落响应体
    - 若客户端做证书固定（pinning），握手会失败，需改用真机抓包

用法::

    python recon/mini_mitm.py --port 8080 --once
    # 另开终端把系统代理指向 127.0.0.1:8080，打开小程序

首次运行会在 recon/certs/ 下生成 CA：
    recon/certs/ca.crt   ← 需要安装到「当前用户 → 受信任的根证书颁发机构」
    recon/certs/ca.key
"""

from __future__ import annotations

import argparse
import json
import socket
import ssl
import subprocess
import sys
import threading
import time
from pathlib import Path

CERT_DIR = Path(__file__).with_name("certs")
CA_CRT = CERT_DIR / "ca.crt"
CA_KEY = CERT_DIR / "ca.key"
RECORD = Path("capture.jsonl")

_print_lock = threading.Lock()
_stop = threading.Event()


def log(msg: str) -> None:
    with _print_lock:
        print(msg, flush=True)


# --------------------------------------------------------------------- certs
def ensure_ca() -> None:
    CERT_DIR.mkdir(parents=True, exist_ok=True)
    if CA_CRT.exists() and CA_KEY.exists():
        return
    log("[ca] 生成根证书 …")
    subprocess.run(
        [
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
            "-keyout", str(CA_KEY), "-out", str(CA_CRT), "-days", "3650",
            "-subj", "/CN=Dezhi Debug CA/O=local",
            "-addext", "basicConstraints=critical,CA:TRUE",
            "-addext", "keyUsage=critical,keyCertSign,cRLSign",
        ],
        check=True, capture_output=True,
    )
    log(f"[ca] {CA_CRT}")


def issue_cert(host: str) -> tuple[Path, Path]:
    crt = CERT_DIR / f"{host}.crt"
    key = CERT_DIR / f"{host}.key"
    if crt.exists() and key.exists():
        return crt, key

    csr = CERT_DIR / f"{host}.csr"
    ext = CERT_DIR / f"{host}.ext"
    ext.write_text(
        f"subjectAltName=DNS:{host}\n"
        "basicConstraints=CA:FALSE\n"
        "keyUsage=digitalSignature,keyEncipherment\n"
        "extendedKeyUsage=serverAuth\n",
        encoding="utf-8",
    )
    subprocess.run(
        ["openssl", "req", "-new", "-newkey", "rsa:2048", "-nodes",
         "-keyout", str(key), "-out", str(csr), "-subj", f"/CN={host}"],
        check=True, capture_output=True,
    )
    subprocess.run(
        ["openssl", "x509", "-req", "-in", str(csr), "-CA", str(CA_CRT),
         "-CAkey", str(CA_KEY), "-CAcreateserial", "-out", str(crt),
         "-days", "365", "-extfile", str(ext)],
        check=True, capture_output=True,
    )
    return crt, key


# -------------------------------------------------------------------- parsing
def parse_headers(buf: bytes) -> tuple[str, str, dict[str, str]] | None:
    end = buf.find(b"\r\n\r\n")
    if end < 0:
        return None
    head = buf[:end].decode("latin-1", "replace")
    lines = head.split("\r\n")
    if not lines:
        return None
    parts = lines[0].split(" ")
    if len(parts) < 2:
        return None
    method, target = parts[0], parts[1]
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            headers[k.strip()] = v.strip()
    return method, target, headers


def pump(src: socket.socket, dst: socket.socket, on_first: callable | None) -> None:
    try:
        while not _stop.is_set():
            data = src.recv(65536)
            if not data:
                break
            if on_first is not None:
                on_first(data)
                on_first = None
            dst.sendall(data)
    except OSError:
        pass
    finally:
        try:
            dst.shutdown(socket.SHUT_WR)
        except OSError:
            pass


class Handler(threading.Thread):
    def __init__(self, conn: socket.socket, addr, args):
        super().__init__(daemon=True)
        self.conn = conn
        self.addr = addr
        self.args = args

    def run(self) -> None:
        try:
            self.conn.settimeout(30)
            buf = b""
            while b"\r\n\r\n" not in buf:
                chunk = self.conn.recv(4096)
                if not chunk:
                    return
                buf += chunk
                if len(buf) > 65536:
                    return

            head = buf.split(b"\r\n\r\n", 1)[0].decode("latin-1", "replace")
            first = head.split("\r\n")[0]
            if not first.upper().startswith("CONNECT "):
                self.conn.sendall(b"HTTP/1.1 405 Only CONNECT\r\n\r\n")
                return

            host_port = first.split(" ")[1]
            host, _, port_s = host_port.partition(":")
            port = int(port_s or 443)

            self.conn.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")

            crt, key = issue_cert(host)
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(certfile=str(crt), keyfile=str(key))
            ctx.set_alpn_protocols(["http/1.1"])
            client_tls = ctx.wrap_socket(self.conn, server_side=True)

            upstream = socket.create_connection((host, port), timeout=15)
            up_ctx = ssl.create_default_context()
            up_ctx.check_hostname = False
            up_ctx.verify_mode = ssl.CERT_NONE
            up_ctx.set_alpn_protocols(["http/1.1"])
            upstream_tls = up_ctx.wrap_socket(upstream, server_hostname=host)

            captured: dict = {}

            def on_first(data: bytes) -> None:
                parsed = parse_headers(data)
                if not parsed:
                    return
                method, target, headers = parsed
                captured.update(method=method, path=target.split("?")[0], headers=headers, host=host)
                if self.args.filter and self.args.filter not in host:
                    return
                log(f"[hit] {method} https://{host}{target}")
                if "/api/applet/" in target:
                    if self._record(captured):
                        _stop.set()

            t1 = threading.Thread(target=pump, args=(client_tls, upstream_tls, on_first), daemon=True)
            t2 = threading.Thread(target=pump, args=(upstream_tls, client_tls, None), daemon=True)
            t1.start(); t2.start()
            t1.join(); t2.join()
        except (ssl.SSLError, OSError) as exc:
            log(f"[skip] {self.addr[0]} {type(exc).__name__}: {exc}")
        finally:
            try:
                self.conn.close()
            except OSError:
                pass

    def _record(self, cap: dict) -> bool:
        token = ""
        for key, value in (cap.get("headers") or {}).items():
            if key.lower() == "token":
                token = value
                break
        rec = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "method": cap.get("method"),
            "host": cap.get("host"),
            "path": cap.get("path"),
            "req_headers": cap.get("headers") or {},
            "status": None,
            "resp_body": "",
        }
        with open(self.args.out, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        if not token:
            return False
        log("")
        log(f"[token] {token[:6]}...({len(token)}B)")
        log(f"[out] {self.args.out}")
        if self.args.token_file:
            Path(self.args.token_file).parent.mkdir(parents=True, exist_ok=True)
            Path(self.args.token_file).write_text(
                json.dumps({"token": token, "saved_at": int(time.time()), "source": "mini_mitm"},
                           ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            log(f"[save] {self.args.token_file}")
        return True


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="极简 HTTPS MITM 代理")
    p.add_argument("--port", type=int, default=8080)
    p.add_argument("--filter", default="delixi")
    p.add_argument("--out", default=str(RECORD))
    p.add_argument("--token-file", default="")
    p.add_argument("--once", action="store_true", help="命中 /api/applet/** 后退出")
    p.add_argument("--timeout", type=int, default=600, help="总运行时长上限（秒）")
    args = p.parse_args(argv)

    ensure_ca()
    print()
    print("=" * 62)
    print(" 把系统代理指向 127.0.0.1:%d，并在浏览器打开 http://mitm.it 装证书" % args.port)
    print(" 或手动安装：%s" % CA_CRT)
    print(" 然后打开小程序，首页下拉刷新")
    print("=" * 62)
    print()

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", args.port))
    srv.listen(100)
    srv.settimeout(1.0)

    deadline = time.time() + args.timeout
    while time.time() < deadline and not _stop.is_set():
        try:
            conn, addr = srv.accept()
        except socket.timeout:
            continue
        Handler(conn, addr, args).start()

    srv.close()
    if not _stop.is_set():
        log("[timeout] 未命中 /api/applet/**")
        return 1
    time.sleep(0.5)
    return 0


if __name__ == "__main__":
    sys.exit(main())
