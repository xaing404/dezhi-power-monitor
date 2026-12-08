#!/usr/bin/env python3
"""mitmproxy 抓包插件：只落盘目标域名的请求/响应，直接产出可复放的 curl。

启动::

    set DEZHI_FILTER=delixi
    set DEZHI_KEEP_SECRETS=1          # 需要复放就保留 token；否则默认脱敏
    mitmproxy -s recon/capture_addon.py -p 8080

手机端把 Wi-Fi 代理指向 <电脑IP>:8080，安装 mitmproxy 证书后打开小程序。
Android 7+ 用户证书不被信任时，用 Frida/r0capture 方案（见 docs/03）。

产物：
    capture.jsonl   全量记录
    capture.curl.sh 可直接执行的 curl 列表
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any

try:
    from mitmproxy import http
except ImportError:  # 允许在没有 mitmproxy 的环境里 import 本文件做静态检查
    http = None  # type: ignore

OUT = Path(os.environ.get("DEZHI_CAPTURE", "capture.jsonl"))
CURL_OUT = Path(os.environ.get("DEZHI_CURL", "capture.curl.sh"))
FILTER = os.environ.get("DEZHI_FILTER", "delixi")
KEEP_SECRETS = os.environ.get("DEZHI_KEEP_SECRETS", "0") == "1"

SECRET_HEADERS = {"token", "authorization", "cookie", "set-cookie", "x-token", "satoken"}
INTERESTING = re.compile(r"(balance|surplus|remain|money|amount|room|bill|login|token|user|home)", re.I)


def _headers_dict(headers: Any) -> dict[str, str]:
    out: dict[str, str] = {}
    for key, value in headers.items():
        out[key] = value if (KEEP_SECRETS or key.lower() not in SECRET_HEADERS) else "<redacted>"
    return out


def _body_text(message: Any, limit: int = 20000) -> str:
    try:
        text = message.get_text(strict=False) or ""
    except Exception:  # noqa: BLE001
        return "<binary>"
    if len(text) > limit:
        return text[:limit] + f"...<truncated {len(text) - limit}B>"
    return text


class DezhiDumper:
    def __init__(self) -> None:
        self.count = 0
        self.hits: list[dict] = []

    def response(self, flow: "http.HTTPFlow") -> None:
        host = flow.request.pretty_host
        if FILTER and FILTER not in host:
            return

        req = flow.request
        resp = flow.response
        record = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "method": req.method,
            "url": req.pretty_url,
            "host": host,
            "path": req.path.split("?")[0],
            "query": dict(req.query),
            "req_headers": _headers_dict(req.headers),
            "req_body": _body_text(req),
            "status": resp.status_code if resp else None,
            "resp_headers": _headers_dict(resp.headers) if resp else {},
            "resp_body": _body_text(resp) if resp else "",
        }
        with open(OUT, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")

        self.count += 1
        if INTERESTING.search(record["path"]):
            self.hits.append(record)
            print(f"[{record['status']}] {record['method']} {record['path']}  <- 候选")

    def done(self) -> None:
        if not self.hits:
            print(f"\n抓包结束：共 {self.count} 条，但没有命中关键词的请求。")
            print("排查：小程序是否走了独立代理？是否命中了 FILTER 域名？")
            return

        lines = ["#!/usr/bin/env bash", "# 由 capture_addon.py 生成，直接执行可复放", "set -u", ""]
        for rec in self.hits:
            lines.append(f"# {rec['method']} {rec['path']}")
            parts = [f"curl -sS -X {rec['method']} '{rec['url']}'"]
            for key, value in rec["req_headers"].items():
                if key.lower() in {"content-length", "host", "connection", "accept-encoding"}:
                    continue
                parts.append(f"  -H '{key}: {value}'")
            body = rec["req_body"]
            if body and rec["method"] in {"POST", "PUT", "PATCH"}:
                if body.lstrip().startswith("{"):
                    parts.append(f"  -H 'Content-Type: application/json'")
                    parts.append(f"  --data-raw '{body[:4000]}'")
                else:
                    parts.append(f"  --data-raw '{body[:4000]}'")
            lines.append(" \\\n".join(parts))
            lines.append("")
        CURL_OUT.write_text("\n".join(lines), encoding="utf-8")
        try:
            os.chmod(CURL_OUT, 0o755)
        except OSError:
            pass

        print(f"\n抓包结束：共 {self.count} 条，候选 {len(self.hits)} 条")
        print(f"-> {OUT.resolve()}")
        print(f"-> {CURL_OUT.resolve()}")


addons = [DezhiDumper()]
