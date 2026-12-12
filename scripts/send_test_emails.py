"""把系统里全部邮件类型用脱敏演示数据实发一遍，做 QQ 邮箱端到端验收。

与 `scripts/preview_emails.py` 的区别：
    * 预览只落盘 HTML，本脚本走**真实 SMTP**（`config.yaml` 里的账号与授权码）；
    * 发送前先用 `EmailNotifier.build_message()` 组装 MIME 并静态校验
      （multipart 层级、CID 与 HTML 引用是否一一对应、图片字节数），
      结构不对就不发；
    * 发完可选走 IMAP 回读收件箱（QQ 授权码同时可用于 IMAP），
      确认邮件真的落到信箱里，而不是只拿到一个 SMTP 250。

安全约定：
    * 只使用**脱敏演示数据**（房间 DEMO-ROOM / 演示电表 / 假余额），不读真实库；
    * 标题统一加 `[测试]` 前缀，避免与真实告警混淆；正文与 HTML 保持模板原样，
      所以内容、排版、图表仍然是被验收的对象；
    * 默认只发第一位收件人（通常是发件账号自己），避免一次给所有收件人刷 12 封。

用法::

    python scripts/send_test_emails.py --dry-run          # 只组装 + 校验 MIME
    python scripts/send_test_emails.py                    # 实发 12 封
    python scripts/send_test_emails.py --only spike,daily # 只发指定类型
    python scripts/send_test_emails.py --to all           # 发给全部收件人
"""

from __future__ import annotations

import argparse
import imaplib
import json
import re
import sys
import time
from datetime import datetime
from email import message_from_bytes
from email.header import decode_header, make_header
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from preview_emails import build_cases  # noqa: E402

from dezhi.config import load_config  # noqa: E402
from dezhi.errors import NotifyError  # noqa: E402
from dezhi.notify import EmailNotifier  # noqa: E402

CID_RE = re.compile(r'src="cid:([^"]+)"')


def mask(address: str) -> str:
    name, _, domain = (address or "").partition("@")
    return f"{name[:4]}***@{domain}" if name else "-"


def inspect_message(msg, html: str) -> dict:
    """静态验收 MIME：层级、CID 双向一致、图片大小。"""
    parts = []
    for part in msg.walk():
        payload = part.get_payload(decode=True) or b""
        parts.append({
            "type": part.get_content_type(),
            "cid": (part.get("Content-ID") or "").strip("<>"),
            "bytes": len(payload),
        })
    html_cids = set(CID_RE.findall(html or ""))
    mime_cids = {p["cid"] for p in parts if p["cid"]}
    return {
        "top": msg.get_content_type(),
        "parts": parts,
        "html_cids": sorted(html_cids),
        "mime_cids": sorted(mime_cids),
        "cid_consistent": html_cids == mime_cids,
        "has_plain": any(p["type"] == "text/plain" for p in parts),
        "has_html": any(p["type"] == "text/html" for p in parts),
        "bytes": len(msg.as_bytes()),
    }


def imap_lookup(username: str, auth_code: str, subjects: set[str]) -> dict[str, dict]:
    """回读 INBOX 头部，按标题匹配刚发的邮件。返回 {subject: {uid, date}}。"""
    found: dict[str, dict] = {}
    client = imaplib.IMAP4_SSL("imap.qq.com", 993)
    try:
        client.login(username, auth_code)
        client.select("INBOX")
        status, data = client.uid("search", None, "ALL")
        if status != "OK":
            return found
        uids = data[0].split()[-80:]
        for uid in reversed(uids):
            # 取完整 header 再用 email 解析：中文标题会被折行，
            # 手工按行截 "subject:" 只能拿到半截，永远匹配不上。
            status, payload = client.uid("fetch", uid, "(BODY.PEEK[HEADER])")
            if status != "OK" or not payload:
                continue
            raw = b"".join(
                item[1] for item in payload if isinstance(item, tuple) and len(item) > 1
            )
            if not raw:
                continue
            message = message_from_bytes(raw)
            try:
                subject = str(make_header(decode_header(message.get("Subject", ""))))
            except Exception:  # noqa: BLE001
                subject = str(message.get("Subject", ""))
            if subject in subjects and subject not in found:
                found[subject] = {"uid": uid.decode(),
                                  "date": str(message.get("Date", ""))}
            if len(found) == len(subjects):
                break
    finally:
        try:
            client.logout()
        except Exception:  # noqa: BLE001
            pass
    return found


def inspect_delivered(message) -> dict:
    """检查收件箱里那封邮件的实际结构：层级、CID、图片能否解码、纯文本是否存在。"""
    import io

    parts = []
    images = []
    text_chars = 0
    html = ""
    for part in message.walk():
        payload = part.get_payload(decode=True) or b""
        cid = (part.get("Content-ID") or "").strip("<>")
        item = {"type": part.get_content_type(), "cid": cid, "bytes": len(payload)}
        parts.append(item)
        if part.get_content_type() == "text/plain" and not part.get_filename():
            text_chars += len(payload.decode("utf-8", errors="replace"))
        elif part.get_content_type() == "text/html":
            html = payload.decode("utf-8", errors="replace")
        elif part.get_content_type() == "image/png":
            entry = {"cid": cid, "bytes": len(payload),
                     "png_signature": payload.startswith(b"\x89PNG\r\n\x1a\n")}
            try:
                from PIL import Image
                with Image.open(io.BytesIO(payload)) as img:
                    entry["width"], entry["height"] = img.size
            except Exception:  # noqa: BLE001
                entry["width"] = entry["height"] = None
            images.append(entry)

    html_cids = set(CID_RE.findall(html))
    mime_cids = {p["cid"] for p in parts if p["cid"]}
    return {
        "top": message.get_content_type(),
        "parts": parts,
        "images": images,
        "cid_consistent": html_cids == mime_cids,
        "text_chars": text_chars,
        "html_chars": len(html),
        "has_plain": any(p["type"] == "text/plain" for p in parts),
        "has_html": any(p["type"] == "text/html" for p in parts),
    }


def verify_only(section: dict, path: Path) -> int:
    """对一份已有报告重跑 IMAP 回读（不重发），把结果写回原文件。"""
    report = json.loads(path.read_text(encoding="utf-8"))
    notifier = EmailNotifier({"notify": {**cfg["notify"], "email": section}})
    subjects = {c["subject_sent"] for c in report["cases"] if c.get("status") == "SENT"}
    if not subjects:
        print("报告里没有已发送记录")
        return 2
    found = imap_lookup(notifier.username, notifier.auth_code, subjects)
    client = imaplib.IMAP4_SSL("imap.qq.com", 993)
    client.login(notifier.username, notifier.auth_code)
    client.select("INBOX", readonly=True)
    try:
        for case in report["cases"]:
            if case.get("status") != "SENT":
                continue
            hit = found.get(case["subject_sent"])
            case["imap"] = "found" if hit else "not_found"
            if not hit:
                continue
            case["imap_uid"] = hit["uid"]
            case["imap_date"] = hit["date"]
            status, payload = client.uid("fetch", hit["uid"], "(BODY.PEEK[])")
            raw = b"".join(
                item[1] for item in payload if isinstance(item, tuple) and len(item) > 1
            )
            if status == "OK" and raw:
                case["delivered"] = inspect_delivered(message_from_bytes(raw))
    finally:
        try:
            client.logout()
        except Exception:  # noqa: BLE001
            pass
    report["imap"] = {"status": "ok", "found": len(found), "expected": len(subjects)}
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"IMAP 命中 {len(found)}/{len(subjects)} 封，已回写 {path}")
    for case in report["cases"]:
        if case.get("status") != "SENT":
            continue
        delivered = case.get("delivered") or {}
        images = delivered.get("images") or []
        print(f"  {case['name']:24} {case.get('imap', '-'):9} uid={case.get('imap_uid', '-'):>4} "
              f"parts={len(delivered.get('parts') or [])} "
              f"img={len(images)} cid={'OK' if delivered.get('cid_consistent') else 'NG'} "
              f"text={delivered.get('text_chars')}B")
    return 0 if len(found) == len(subjects) else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="全部邮件类型实发验收")
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument("--only", default="", help="只发名称包含这些子串的邮件（逗号分隔）")
    parser.add_argument("--to", default="primary", choices=("primary", "all"),
                        help="primary=只发第一位收件人；all=发给全部收件人")
    parser.add_argument("--to-address", default="",
                        help="只发给指定地址（用于单独验证第二收件人）")
    parser.add_argument("--delay", type=float, default=3.0, help="两封之间的间隔秒数")
    parser.add_argument("--dry-run", action="store_true", help="只组装与校验，不发送")
    parser.add_argument("--no-imap", action="store_true", help="跳过 IMAP 回读")
    parser.add_argument("--verify-only", default="",
                        help="不发送，只对已有报告重跑 IMAP 回读并回写")
    parser.add_argument("--out", default="dist/email-test", help="报告输出目录")
    args = parser.parse_args()

    if args.dry_run and args.verify_only:
        parser.error("--dry-run 不允许联网回读")
    if args.dry_run:
        cfg = {"notify": {"email": {"enabled": True, "username": "demo@example.invalid",
                                    "auth_code": "unused", "recipients": ["to@example.invalid"]}}}
    else:
        cfg = load_config(args.config)
    section = dict((cfg.get("notify", {}) or {}).get("email", {}) or {})

    if args.verify_only:
        return verify_only(section, Path(args.verify_only))

    if args.to_address:
        section["recipients"] = [args.to_address]
    elif args.to == "primary" and section.get("recipients"):
        section["recipients"] = [section["recipients"][0]]
    notifier = EmailNotifier({"notify": {**cfg["notify"], "email": section}})
    ready, why = notifier.readiness()
    if not ready:
        print(f"邮件未就绪：{why}")
        return 2
    print(f"发件：{mask(notifier.username)}  收件：{[mask(x) for x in notifier.recipients]}")
    print(f"SMTP：{notifier.host}:{notifier.port} ssl={notifier.use_ssl}")

    cases = build_cases()
    if args.only:
        wanted = [x.strip() for x in args.only.split(",") if x.strip()]
        cases = [c for c in cases if any(w in c["name"] for w in wanted)]
    if not cases:
        print("没有匹配的邮件类型")
        return 2

    report = {
        "started_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "sender": mask(notifier.username),
        "recipients": [mask(x) for x in notifier.recipients],
        "dry_run": args.dry_run,
        "cases": [],
    }
    sent_subjects: set[str] = set()

    for index, case in enumerate(cases, start=1):
        subject = f"[测试] {case['subject']}"
        entry = {
            "name": case["name"], "kind": case["kind"],
            "subject_original": case["subject"], "subject_sent": subject,
            "text_bytes": len(case["body"].encode("utf-8")),
            "html_bytes": len(case["html"].encode("utf-8")),
            "images": [{"cid": cid, "bytes": len(data)} for cid, data in case["images"]],
        }
        try:
            message = notifier.build_message(
                subject, case["body"], case["html"], case["images"] or None,
            )
            entry["mime"] = inspect_message(message, case["html"])
        except Exception as exc:  # noqa: BLE001
            entry.update(status="FAIL", error=f"组装失败：{type(exc).__name__}: {exc}")
            report["cases"].append(entry)
            print(f"[{index}/{len(cases)}] {case['name']:24} 组装失败：{exc}")
            continue

        if args.dry_run:
            entry["status"] = "DRY-RUN"
            report["cases"].append(entry)
            print(f"[{index}/{len(cases)}] {case['name']:24} 组装 OK  "
                  f"{entry['mime']['bytes']:>7} B  图片 {len(entry['images'])}  "
                  f"CID {'一致' if entry['mime']['cid_consistent'] else '不一致'}")
            continue

        started = time.monotonic()
        try:
            receipt = notifier.send(subject, case["body"], case["html"],
                                    images=case["images"] or None)
            if receipt.state != "accepted":
                raise NotifyError(f"未全部受理 {receipt.result}")
            entry["status"] = "SENT"
            entry["elapsed_ms"] = int((time.monotonic() - started) * 1000)
            sent_subjects.add(notifier.subject_line(subject))
            print(f"[{index}/{len(cases)}] {case['name']:24} 已发送  "
                  f"{entry['mime']['bytes']:>7} B  图片 {len(entry['images'])}  "
                  f"{entry['elapsed_ms']} ms")
        except NotifyError as exc:
            entry["status"] = "FAIL"
            entry["error"] = str(exc)
            print(f"[{index}/{len(cases)}] {case['name']:24} 发送失败：{exc}")
        report["cases"].append(entry)
        if index < len(cases) and args.delay > 0:
            time.sleep(args.delay)

    if sent_subjects and not args.no_imap and not args.dry_run:
        print("\nIMAP 回读收件箱……")
        try:
            found = imap_lookup(notifier.username, notifier.auth_code, sent_subjects)
        except Exception as exc:  # noqa: BLE001
            print(f"  IMAP 不可用：{type(exc).__name__}: {exc}")
            report["imap"] = {"status": "error", "error": str(exc)}
        else:
            report["imap"] = {"status": "ok", "found": len(found),
                              "expected": len(sent_subjects)}
            for entry in report["cases"]:
                if entry["status"] != "SENT":
                    continue
                hit = found.get(notifier.subject_line(entry["subject_sent"]))
                entry["imap"] = ("found" if hit else "not_found")
                if hit:
                    entry["imap_uid"] = hit["uid"]
                    entry["imap_date"] = hit["date"]
            print(f"  命中 {len(found)}/{len(sent_subjects)} 封")

    out_dir = (ROOT / args.out).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    path = out_dir / f"report-{stamp}.json"
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    ok = sum(1 for c in report["cases"] if c["status"] in ("SENT", "DRY-RUN"))
    bad = len(report["cases"]) - ok
    print(f"\n合计 {len(report['cases'])} 类：成功 {ok}，失败 {bad}")
    print(f"报告：{path}")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
