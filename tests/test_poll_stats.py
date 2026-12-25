"""检查按计划主查时刻归组的 24 小时统计，不用零散读数推断补查。"""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from types import SimpleNamespace

import cli
from dezhi.store import ReadingStore


START = datetime(2026, 12, 25, 1, 45, tzinfo=timezone(timedelta(hours=8)))
HOUR = timedelta(hours=1)
MIN = timedelta(minutes=1)


def report(cfg, at, capsys):
    assert cli.main(["poll-stats", "--at", at.isoformat(), "--json"]) == 0
    out = capsys.readouterr().out
    assert cfg["room"]["code"] not in out
    return json.loads(out)


def test_empty_stats_do_not_treat_old_45_minute_retries_as_primaries(
        review_cfg, ledger, sample, monkeypatch, capsys):
    monkeypatch.setattr(cli, "load_config", lambda _: review_cfg)
    ledger.save(sample(10, at=START - 5 * MIN))
    ledger.save(sample(9, at=START))
    data = report(review_cfg, START + 5 * MIN, capsys)
    assert data["primary"] == data["rechecks"] == 0
    assert data["recheck_rate_pct"] is None


def test_stats_pair_retries_across_restart_and_expire_whole_cycles(
        review_cfg, ledger, monkeypatch, capsys):
    monkeypatch.setattr(cli, "load_config", lambda _: review_cfg)
    room = review_cfg["room"]["code"]
    value = Decimal("9.99")
    cli.record_poll(ledger, room, START, value, value)
    cli.record_poll(ledger, room, START + 5 * MIN, value, value)
    t = START + 23 * HOUR
    _, pending = cli.record_poll(ledger, room, t, value, value)
    assert pending
    # 重启和报表唤醒都不占主查/补查名额，补查仍与该小时主查比较。
    fresh = ReadingStore(ledger.path)
    _, pending = cli.record_poll(fresh, room, t + 2 * MIN, value, value - 1)
    assert pending
    assert cli._sleep_seconds({"watch": {"hourly_meter": True}}, t + 2 * MIN,
                              0, 3600, 0, recheck=pending) == 180
    _, pending = cli.record_poll(fresh, room, t + 5 * MIN, value - 1, value - 1)
    assert not pending
    cli.record_poll(fresh, room, t + 5 * MIN + timedelta(seconds=20), value - 1, value - 1)
    older = report(review_cfg, t + 3 * MIN, capsys)
    assert older["primary"] == 2 and older["rechecks"] == 1 and older["pending"] == 1
    assert older["recheck_changed"] == 0 and older["recheck_rate_pct"] == 50.0
    cli.record_poll(fresh, room, t + HOUR, value - 1, value - 2)
    cli.record_poll(fresh, "other", t + HOUR, value, value)
    # 滚动窗口左端开放，前一天 01:50 的补查随 01:45 的主查一起移出。
    current = report(review_cfg, t + HOUR, capsys)
    assert current["primary"] == 2 and current["changed"] == 1
    assert current["rechecks"] == current["recheck_changed"] == 1
    assert current["recheck_unchanged"] == current["pending"] == 0
    assert "9.99" not in json.dumps(current)


def test_failures_and_baseline_are_not_counted_as_changes(review_cfg, ledger, monkeypatch, capsys):
    monkeypatch.setattr(cli, "load_config", lambda _: review_cfg)
    room = review_cfg["room"]["code"]
    value = Decimal("1")
    for h, before, after in [(0, None, value), (1, value, None), (2, value, value), (3, value, value)]:
        _, pending = cli.record_poll(ledger, room, START + h * HOUR, before, after)
        assert pending == (h >= 2)
    cli.record_poll(ledger, room, START + 2 * HOUR + 5 * MIN, value, None)
    data = report(review_cfg, START + 4 * HOUR, capsys)
    assert data["primary"] == 4 and data["initial"] == 1 and data["failed"] == 1
    assert data["recheck_failed"] == data["rechecks"] == 1
    assert data["changed"] == data["recheck_changed"] == 0
    assert data["recheck_rate_pct"] == 25.0
    assert data["missed"] == 1 and data["pending"] == 0
    ledger.purge(days=1, now=START + 2 * 24 * HOUR, vacuum=False)
    assert report(review_cfg, START + 4 * HOUR, capsys)["primary"] == 0


def test_watch_one_day_reports_changes_and_only_one_retry_even_when_it_stays_flat(
        review_cfg, ledger, sample, monkeypatch, capsys):
    review_cfg["watch"]["hourly_meter"] = True
    review_cfg["stats"]["morning_summary"].update(enabled=True, at="09:30")
    review_cfg["stats"]["daily_summary"].update(enabled=True, at="22:00")
    review_cfg["notify"]["channels"] = ["log"]
    wall = START - 35 * MIN
    stop = wall + 24 * HOUR
    amount = Decimal("20")
    requests = []

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return wall.astimezone(tz)

    def sleep(seconds):
        nonlocal wall
        assert seconds > 0
        wall += timedelta(seconds=seconds)

    def collect(**kwargs):
        nonlocal amount
        if wall >= stop:
            raise KeyboardInterrupt
        requests.append(wall.strftime("%H:%M"))
        # 17、18 时延迟更新，19 时两次都持平。
        if ((wall.minute == 45 and wall.hour not in (17, 18, 19))
                or (wall.minute == 50 and wall.hour in (17, 18))):
            amount -= Decimal("0.10")
        reading = sample(amount, at=wall)
        ledger.save(reading)
        return reading

    svc = SimpleNamespace(store=ledger, notifier=cli.EmailNotifier(review_cfg),
                          balance=collect, cfg=review_cfg)
    monkeypatch.setattr(cli, "datetime", Clock)
    monkeypatch.setattr(cli, "time", SimpleNamespace(monotonic=lambda: 0, sleep=sleep))
    monkeypatch.setattr(cli, "load_config", lambda _: review_cfg)
    monkeypatch.setattr(cli, "DezhiService", lambda _: svc)
    monkeypatch.setattr(cli, "_maybe_summaries", lambda *args: None)
    assert cli.main(["watch"]) == 0
    assert [t for t in requests if not t.endswith(":45")] == [
        "01:10", "09:30", "17:50", "18:50", "19:50", "22:00"]
    assert len(requests) == 30
    logs = capsys.readouterr().out
    assert logs.count(" 补查=变化") == 2 and logs.count(" 补查=持平") == 1
    data = report(review_cfg, stop, capsys)
    assert (data["primary"], data["changed"], data["unchanged"]) == (24, 21, 3)
    assert (data["rechecks"], data["recheck_changed"], data["recheck_unchanged"]) == (3, 2, 1)
    assert data["recheck_rate_pct"] == 12.5
    assert data["missed"] == data["pending"] == 0
