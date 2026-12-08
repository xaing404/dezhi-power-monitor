#!/usr/bin/env python3
"""HAR -> curl / requests 代码，方便把浏览器或 Charles 导出的请求直接复放。

用法::

    python recon/har2curl.py capture.har --host delixi
    python recon/har2curl.py capture.har --host delixi --json out.json
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

SKIP_HEADERS = {"content-length", "host", "connection", "accept-encoding", "cookie"}


def iter_entries(har: dict, host_filter: str) -> list[dict]:
    entries = har.get("log", {}).get("entries", [])
    out = []
    for entry in entries:
        request = entry.get("request", {})
        url = request.get("url", "")
        if host_filter and host_filter not in url:
            continue
        out.append(request)
    return out


def to_curl(request: dict) -> str:
    method = request.get("method", "GET")
    url = request.get("url", "")
    parts = [f"curl -sS -X {method} '{url}'"]
    headers = {h["name"]: h["value"] for h in request.get("headers", [])}
    for key, value in headers.items():
        if key.lower() in SKIP_HEADERS:
            continue
        parts.append(f"  -H '{key}: {value}'")
    post = request.get("postData", {}).get("text")
    if post:
        parts.append(f"  --data-raw '{post[:4000]}'")
    return " \\\n".join(parts)


def to_python(request: dict) -> str:
    method = request.get("method", "GET").lower()
    url = request.get("url", "")
    headers = {h["name"]: h["value"] for h in request.get("headers", [])
               if h["name"].lower() not in SKIP_HEADERS}
    post = request.get("postData", {}).get("text")
    lines = ["import requests", "", f"url = {url!r}"]
    lines.append(f"headers = {json.dumps(headers, ensure_ascii=False)}")
    if post:
        lines.append(f"data = {post!r}")
        lines.append(f"resp = requests.{method}(url, headers=headers, data=data, timeout=10)")
    else:
        lines.append(f"resp = requests.{method}(url, headers=headers, timeout=10)")
    lines.append("print(resp.status_code, resp.text[:500])")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="HAR 转 curl")
    p.add_argument("har")
    p.add_argument("--host", default="", help="只保留 URL 含该子串的请求")
    p.add_argument("--json", help="额外输出结构化 JSON")
    args = p.parse_args(argv)

    har = json.loads(Path(args.har).read_text(encoding="utf-8", errors="ignore"))
    requests_ = iter_entries(har, args.host)
    if not requests_:
        print("没有匹配的请求", file=sys.stderr)
        return 2

    print("#!/usr/bin/env bash")
    print("set -u")
    for req in requests_:
        print()
        print(f"# {req.get('method')} {req.get('url')}")
        print(to_curl(req))

    print("\n\n# ---------- Python ----------")
    for req in requests_[:5]:
        print()
        print(to_python(req))

    if args.json:
        Path(args.json).write_text(
            json.dumps(requests_, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(f"\n# 结构化结果 -> {args.json}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
