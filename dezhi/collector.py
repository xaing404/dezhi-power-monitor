"""Collect one real balance and publish a minimal, atomic snapshot."""

import argparse
import json
import logging
import os
import tempfile
import time
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from threading import Event
from urllib.parse import urlsplit

import requests

from .balance import dig

log = logging.getLogger("dezhi.collector")
BALANCE_PATH = "/api/applet/user/bill/roomOverviewDetail"
BALANCE_FIELD = "chargeTypeDetail.balance"
INTERVAL_SECONDS = 30 * 60
MAX_BALANCE = Decimal(10_000_000)
SNAPSHOT = Path("/data/readings.json")


class CollectionError(Exception):
    """Only fixed error codes, safe to log."""


def read_settings():
    base = os.environ.get("DEZHI_BASE_URL", "").strip()
    room_id = os.environ.get("DEZHI_ROOM_ID", "").strip()
    room_type = os.environ.get("DEZHI_ROOM_TYPE", "").strip()
    try:
        origin = urlsplit(base)
        valid_origin = (
            origin.scheme == "https"
            and origin.hostname
            and origin.hostname != "dm.example-electric.com"
            and origin.port in (None, 443)
            and origin.username is None
            and origin.password is None
            and origin.path in ("", "/")
            and not origin.query
            and not origin.fragment
            and not any(char.isspace() or char == "\\" for char in base)
        )
    except ValueError:
        valid_origin = False
    if not valid_origin or not room_id or not room_type:
        raise CollectionError("invalid_settings")

    token_file = os.environ.get("DEZHI_TOKEN_FILE")
    if not token_file or not Path(token_file).is_absolute():
        raise CollectionError("invalid_token_file")
    try:
        with open(token_file, encoding="ascii") as source:
            token = source.read(1025).strip()
    except (OSError, UnicodeError):
        raise CollectionError("invalid_token_file") from None
    if not token or len(token) > 1024 or any(not 33 <= ord(char) <= 126 for char in token):
        raise CollectionError("invalid_token_file")
    return base.rstrip("/") + BALANCE_PATH, {"roomId": room_id, "roomType": room_type}, token


def fetch_balance(session, url, room, token):
    try:
        response = session.get(
            url,
            params=room,
            headers={"Accept": "application/json", "token": token},
            timeout=(5, 10),
            verify=True,
            allow_redirects=False,
        )
    except requests.RequestException:
        raise CollectionError("network_error") from None
    if response.status_code == 401:
        raise CollectionError("token_rejected")
    if response.status_code != 200:
        raise CollectionError("upstream_http_error")

    try:
        envelope = response.json(parse_float=Decimal)
    except ValueError:
        raise CollectionError("invalid_response") from None
    code = dig(envelope, "code")
    if code in (103, "103"):
        raise CollectionError("token_rejected")
    if code not in (100, "100"):
        raise CollectionError("upstream_query_failed")

    try:
        amount = Decimal(str(dig(envelope, f"data.{BALANCE_FIELD}")))
    except InvalidOperation:
        raise CollectionError("invalid_balance") from None
    if not amount.is_finite() or abs(amount) > MAX_BALANCE:
        raise CollectionError("invalid_balance")
    cents = amount * 100
    if cents != cents.to_integral_value():
        raise CollectionError("invalid_balance")
    return int(cents)


def publish_snapshot(path: Path, cents: int):
    sample = [{"balanceCents": cents, "updatedAt": datetime.now(timezone.utc).isoformat()}]
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=path.parent, prefix=".reading-", mode="w", encoding="utf-8", delete=False
        ) as output:
            temporary = Path(output.name)
            json.dump(sample, output, separators=(",", ":"))
        temporary.chmod(0o640)
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description="采集单一授权宿舍的真实余额并更新只读快照")
    parser.add_argument("--once", action="store_true", help="仅执行一次采集")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    try:
        url, room, token = read_settings()
    except CollectionError as exc:
        log.error("%s", exc)
        return 1

    with requests.Session() as session:
        session.trust_env = False
        while True:
            try:
                cents = fetch_balance(session, url, room, token)
                publish_snapshot(SNAPSHOT, cents)
            except CollectionError as exc:
                log.warning("%s", exc)
                if args.once:
                    return 1
                if str(exc) == "token_rejected":
                    Event().wait()
            except OSError:
                log.error("snapshot_write_error")
                if args.once:
                    return 1
            else:
                log.info("snapshot_updated")
                if args.once:
                    return 0
            time.sleep(INTERVAL_SECONDS)


if __name__ == "__main__":
    raise SystemExit(main())
