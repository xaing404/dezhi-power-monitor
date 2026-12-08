#!/usr/bin/env python3
"""从解包后的小程序源码里提取接口情报。

输出四类结果：
    1. 绝对域名（含 https/wss，排除 CDN/统计噪声）
    2. 路径字面量（/a/b、web/a/b、app/a/b 三种写法都收）
    3. 鉴权线索（baseURL、header 名、token/sign 相关变量、wx.request 调用点）
    4. 余额候选端点排序（按 room/balance/surplus/remain/电费 等关键词加权）

用法::

    python recon/extract_api.py ./unpacked
    python recon/extract_api.py ./unpacked --out recon_report.json
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Iterable

TEXT_EXT = {".js", ".ts", ".json", ".wxml", ".wxss", ".html", ".vue"}

URL_RE = re.compile(r"""https?://[a-zA-Z0-9._\-:]+(?:/[a-zA-Z0-9._\-/{}$?=&%]*)?|wss?://[a-zA-Z0-9._\-:]+""")
# 路径字面量：以 / 开头或 以 web|app|wx|mini|api 开头，至少两级
PATH_RE = re.compile(
    r"""["'`]((?:/)?(?:web|app|wx|mini|api|electric|community|room|device|user|bill|pay|order)/[a-zA-Z0-9/_{}$.\-]{1,70})["'`]"""
)
BASEURL_RE = re.compile(r"""baseURL\s*[:=]\s*["'`]([^"'`]{1,120})["'`]""")
HEADER_HINT_RE = re.compile(r"""(?:header|headers)\s*[:=]\s*\{([^}]{0,300})\}""", re.S)
WX_REQUEST_RE = re.compile(r"""wx\.request\s*\(\s*\{(.{0,600}?)\}\s*\)""", re.S)
SIGN_RE = re.compile(r"""\b(sign|signature|nonce|timestamp|ts|appKey|appSecret|secretKey|encrypt)\b""", re.I)

NOISE_HOSTS = {
    "www.w3.org", "feross.org", "lodash.com", "github.com", "npms.io",
    "underscorejs.org", "element.eleme.io", "beian.miit.gov.cn",
    "webapi.amap.com", "js.foundation", "fengyuanchen.github.io",
    "clipboardjs.com", "mths.be", "www.microsoft.com", "www.google.cn",
    "at.alicdn.com", "res.wx.qq.com", "dldir1.qq.com",
}

BALANCE_WORDS = [
    ("balance", 6), ("surplus", 6), ("remain", 5), ("remaining", 5),
    ("money", 3), ("amount", 3), ("fee", 2), ("charge", 2),
    ("electric", 2), ("room", 2), ("query", 1), ("detail", 1), ("info", 1),
    ("余额", 6), ("剩余", 6), ("电费", 4),
]
NEGATIVE_WORDS = [("list", -1), ("page", -1), ("export", -3), ("delete", -5), ("update", -4),
                  ("add", -4), ("refund", -3), ("statistic", -2), ("record", -2)]


def iter_text_files(root: Path) -> Iterable[Path]:
    for path in root.rglob("*"):
        if path.is_file() and path.suffix.lower() in TEXT_EXT and path.stat().st_size < 12 * 1024 * 1024:
            yield path


def score_path(path: str) -> int:
    low = path.lower()
    score = 0
    for word, weight in BALANCE_WORDS:
        if word in low:
            score += weight
    for word, weight in NEGATIVE_WORDS:
        if word in low:
            score += weight
    return score


def analyze(root: Path) -> dict:
    hosts: Counter[str] = Counter()
    paths: Counter[str] = Counter()
    base_urls: Counter[str] = Counter()
    headers: Counter[str] = Counter()
    sign_hits: Counter[str] = Counter()
    wx_calls: list[dict] = []
    per_file: dict[str, list[str]] = defaultdict(list)

    for file in iter_text_files(root):
        try:
            text = file.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        rel = str(file.relative_to(root))

        for url in URL_RE.findall(text):
            host = re.sub(r"^(https?|wss?)://", "", url).split("/")[0].split(":")[0]
            if host and host not in NOISE_HOSTS:
                hosts[host] += 1

        for raw in PATH_RE.findall(text):
            norm = raw.lstrip("/")
            if len(norm) < 5 or norm.count("/") < 1:
                continue
            paths[norm] += 1
            per_file[norm].append(rel)

        for base in BASEURL_RE.findall(text):
            base_urls[base] += 1

        for block in HEADER_HINT_RE.findall(text):
            for key in re.findall(r"""["']?([A-Za-z][A-Za-z0-9_\-]{2,20})["']?\s*:""", block):
                headers[key] += 1

        for token in SIGN_RE.findall(text):
            sign_hits[token.lower()] += 1

        for match in WX_REQUEST_RE.finditer(text):
            snippet = re.sub(r"\s+", " ", match.group(1))[:400]
            wx_calls.append({"file": rel, "snippet": snippet})

    ranked = sorted(
        ({"path": p, "score": score_path(p), "count": c, "files": sorted(set(per_file[p]))[:5]}
         for p, c in paths.items()),
        key=lambda x: (-x["score"], x["path"]),
    )

    return {
        "root": str(root.resolve()),
        "hosts": hosts.most_common(40),
        "base_urls": base_urls.most_common(20),
        "path_count": len(paths),
        "paths": [{"path": p, "count": c} for p, c in paths.most_common(300)],
        "balance_candidates": [r for r in ranked if r["score"] >= 6][:25],
        "header_names": headers.most_common(25),
        "sign_hits": sign_hits.most_common(15),
        "wx_request_calls": wx_calls[:30],
    }


def render_markdown(report: dict) -> str:
    lines: list[str] = ["# 小程序接口情报提取结果", ""]
    lines.append(f"源码目录：`{report['root']}`")
    lines.append("")

    lines += ["## 1. 域名", "", "| 域名 | 命中次数 |", "|---|---|"]
    for host, count in report["hosts"]:
        lines.append(f"| `{host}` | {count} |")
    lines.append("")

    lines += ["## 2. baseURL 声明", ""]
    if report["base_urls"]:
        for base, count in report["base_urls"]:
            lines.append(f"- `{base}` × {count}")
    else:
        lines.append("- 未发现显式 baseURL，可能硬编码在请求函数里或由环境变量注入")
    lines.append("")

    lines += ["## 3. 余额候选端点（按关键词加权）", "", "| 分数 | 路径 | 出现次数 |", "|---|---|---|"]
    for item in report["balance_candidates"]:
        lines.append(f"| {item['score']} | `{item['path']}` | {item['count']} |")
    if not report["balance_candidates"]:
        lines.append("| - | 未命中关键词，需人工在 wx.request 调用点附近查找 |")
    lines.append("")

    lines += ["## 4. 请求头 / 鉴权线索", ""]
    lines.append("候选 header 名：" + ", ".join(f"`{k}`" for k, _ in report["header_names"][:12]))
    lines.append("")
    lines.append("签名相关词频：" + ", ".join(f"`{k}`×{v}" for k, v in report["sign_hits"]))
    lines.append("")

    lines += ["## 5. wx.request 调用点（前 10 条）", "", "```js"]
    for call in report["wx_request_calls"][:10]:
        lines.append(f"// {call['file']}")
        lines.append(call["snippet"])
        lines.append("")
    lines.append("```")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="从小程序源码提取接口情报")
    p.add_argument("root", help="解包后的目录")
    p.add_argument("--out", default="recon_report.json")
    p.add_argument("--md", default="recon_report.md")
    p.add_argument("--candidates", default="candidates.txt")
    args = p.parse_args(argv)

    root = Path(args.root)
    if not root.exists():
        print(f"目录不存在：{root}", file=sys.stderr)
        return 2

    report = analyze(root)
    Path(args.out).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    Path(args.md).write_text(render_markdown(report), encoding="utf-8")
    Path(args.candidates).write_text(
        "\n".join(item["path"] for item in report["balance_candidates"]) + "\n", encoding="utf-8"
    )

    print(f"域名 {len(report['hosts'])} 个，路径 {report['path_count']} 条，"
          f"余额候选 {len(report['balance_candidates'])} 条")
    print(f"-> {args.out}\n-> {args.md}\n-> {args.candidates}")
    print("\nTop 候选：")
    for item in report["balance_candidates"][:8]:
        print(f"  [{item['score']:>2}] {item['path']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
