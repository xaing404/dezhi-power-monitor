from datetime import datetime, timedelta, timezone
from decimal import Decimal
import sqlite3

import pytest

pytest.importorskip("flask")

from dezhi.dashboard import DashboardStore
from dezhi.models import BalanceReading, Room
from dezhi.store import ReadingStore
from dezhi.webapp import create_app


NOW = datetime(2026, 12, 11, 22, tzinfo=timezone(timedelta(hours=8)))
CODE = "fixture-private-room"
URL = "/api/dashboard"


@pytest.fixture
def store(tmp_path):
    return ReadingStore(tmp_path / "observations.db")


def client(path, clock=lambda: NOW):
    return create_app(database=path, room_code=CODE, clock=clock).test_client()


def record(store, at, amount, code=CODE):
    if amount == "NaN":  # 仅旧库可能存在，绕过新写入校验构造故障数据
        with store._conn() as conn:
            conn.execute("INSERT INTO readings(room_code,amount,unit,fetched_at) VALUES (?,?,'CNY',?)",
                         (code, amount, at.isoformat()))
        return
    store.save(BalanceReading(Decimal(amount), fetched_at=at, room=Room(room_code=code)))


def test_home_ranges_and_room_scope(store, monkeypatch):
    for days, amount in [(30, "14.00"), (7, "13.00"), (2, "12.89"), (1, "12.12"),
                         (0, "12.34")]:
        record(store, NOW - timedelta(days=days), amount)
    record(store, NOW + timedelta(seconds=1), "99", code="other-room")
    monkeypatch.setenv("DEZHI_TOKEN", "fixture-secret")
    web = client(store.path)
    home = web.get("/")
    assert home.status_code == 200
    assert all(text in home.text for text in ("当前余额", "预计可用时间", "近 24 小时估算电费",
                                             "近 7 天花费", "余额走势", "最近告警"))
    assert web.get("/assets/dashboard.js").status_code == 200
    assert web.get("/assets/dashboard.css").status_code == 200
    assert web.get("/assets/../../observations.db").status_code == 404
    for range_name, count in [("24h", 2), ("7d", 4), ("30d", 5)]:
        response = web.get(URL, query_string={"range": range_name, "room": "other-room"})
        assert response.headers["Cache-Control"] == "no-store"
        assert response.json["balance"]["amount"] == "12.34"
        assert CODE not in response.text and "fixture-secret" not in response.text
        points = response.json["trend"]["points"]
        assert len(points) == count
        assert points[0]["at"] < points[-1]["at"]
        assert points[-1]["break_before"]
    assert web.get(URL).json == web.get(URL + "?range=24h").json
    assert web.get(URL + "?range=invalid").status_code == 400
    assert web.post(URL).status_code == 405


def test_dense_trend_retains_extremes_recharge_and_last(store):
    start = NOW - timedelta(hours=1)
    for seconds, amount in enumerate(["4", "1", "40", "2", "3", "5", "6", "7"]):
        record(store, start + timedelta(seconds=seconds), amount)
    payload = client(store.path).get(URL).json
    points = payload["trend"]["points"]
    assert [point["amount"] for point in points] == ["4.00", "1.00", "40.00", "7.00"]
    assert all(not point["break_before"] for point in points)
    assert payload["insights"]["sample_count"] == 8
    assert payload["insights"]["change"] == "1.00"


def test_recent_expense_recharge_and_last_sample_anchor(store):
    for hours, amount in [(18, "12"), (12, "10"), (6, "28"), (0, "25")]:
        record(store, NOW - timedelta(hours=hours), amount)
    response = client(store.path, lambda: NOW + timedelta(hours=2)).get(URL).json
    assert response["balance"]["expense_24h"] is None
    assert response["stale"]
    record(store, NOW + timedelta(hours=9), "32")
    earlier = client(store.path, lambda: NOW + timedelta(hours=9)).get(URL).json
    assert earlier["balance"]["expense_24h"] is None
    record(store, NOW + timedelta(hours=25), "35")
    later = client(store.path, lambda: NOW + timedelta(hours=25)).get(URL).json
    assert later["balance"]["expense_24h"] is None


@pytest.mark.parametrize(("prior", "current", "expected"), [
    ("33", "12", "72.0 小时（3.0 天）"),
    ("12", "12", "暂无可用估算"),
    ("22", "1", "6.0 小时（0.2 天）"),
    ("16.75", "1", "8.0 小时（0.3 天）"),
    ("12", "0", "0 小时（余额已耗尽）"),
    ("12", "-1", "0 小时（余额已耗尽）"),
])
def test_runtime_daily_summary_caliber(store, prior, current, expected):
    first_at = NOW - timedelta(hours=126)
    for step in range(43):
        amount = Decimal(prior) + (Decimal(current) - Decimal(prior)) * step / 42
        record(store, first_at + timedelta(hours=3 * step), amount)
    assert client(store.path).get(URL).json["balance"]["runtime"] == expected


def test_runtime_withholds_a_number_when_data_stale(store):
    for step in range(43):
        record(store, NOW - timedelta(hours=126 - 3 * step), Decimal("33") - Decimal("0.5") * step)
    web = client(store.path, lambda: NOW + timedelta(minutes=60))
    payload = web.get(URL).json
    assert payload["stale"]
    assert payload["balance"]["runtime"] == "数据过期，暂不预测"


def test_insufficient_and_empty_windows_and_freshness(store):
    now = NOW
    web = client(store.path, lambda: now)
    empty = web.get(URL).json
    assert empty["balance"] is None
    assert empty["history"] is None
    assert empty["daily_spend"] is None
    assert empty["insights"] is None
    record(store, NOW, "12")
    payload = web.get(URL).json
    assert payload["balance"]["runtime"] == "数据不足"
    assert payload["history"] == {"first_at": NOW.isoformat(), "valid_seconds": 0, "required_hours": 126}
    assert payload["balance"]["expense_24h"] is None
    assert payload["insights"]["change"] is None
    assert payload["insights"]["sample_count"] == 1
    assert payload["insights"]["coverage_pct"] == 0
    assert [item["spend"] for item in payload["insights"]["hourly"]] == [None] * 24
    assert len(payload["trend"]["points"]) == 1
    now += timedelta(minutes=59)
    assert not web.get(URL).json["stale"]
    now += timedelta(minutes=1)
    assert web.get(URL).json["stale"]
    record(store, now, "11")
    assert not web.get(URL).json["stale"]


def test_short_history_reports_only_real_coverage_independent_of_chart_range(store):
    start = NOW - timedelta(hours=90)
    record(store, start - timedelta(days=8), "80", code="other-room")
    record(store, start - timedelta(days=3), "NaN")
    for i in range(46):
        record(store, start + timedelta(hours=i * 2), Decimal("20") - Decimal(i) / 10)
    web = client(store.path)
    for name in ("24h", "7d", "30d"):
        data = web.get(URL + "?range=" + name).json
        assert data["history"] == {"first_at": start.isoformat(), "valid_seconds": 90 * 3600,
                                   "required_hours": 126}
        assert data["insights"]["avg7"] is None
        assert data["balance"]["runtime"] == "310.0 小时（12.9 天）"
        assert data["balance"]["runtime_basis"]["window_hours"] == 24
        assert all(day["spendCents"] is None for day in data["daily_spend"]["days"]
                   if day["date"] < start.date().isoformat())


def test_recent_alerts_are_scoped_and_ordered(store):
    for _ in range(9):
        store.add_alert(CODE, Decimal("3"), status="sent", reason="old", created_at=NOW)
    store.add_alert(CODE, Decimal("2"), status="deferred", reason="test", kind="balance_level_3", created_at=NOW)
    store.add_alert(CODE, Decimal("34"), status="cancelled", reason="test", kind="balance_recovered", created_at=NOW)
    store.add_alert(CODE, Decimal("5"), status="sent", reason="test", kind="hourly_spike", created_at=NOW)
    store.add_alert("other-room", Decimal("1"), status="sent", reason="test", created_at=NOW)
    alerts = client(store.path).get(URL).json["alerts"]
    assert len(alerts) == 10
    assert [alert["status"] for alert in alerts[:3]] == ["已触发", "已撤销", "待处理"]
    assert [alert["type"] for alert in alerts[:3]] == ["短时高耗", "余额恢复", "3 级余额预警"]
    assert alerts[0]["unit"] == "元/小时" and alerts[1]["unit"] == "元"


def test_missing_database_and_locked_reads_recover(tmp_path):
    path = tmp_path / "not-yet.db"
    web = client(path)
    assert web.get(URL).status_code == 503
    assert not path.exists()
    store = ReadingStore(path)
    with sqlite3.connect(path) as connection:
        connection.execute("BEGIN EXCLUSIVE")
        assert web.get(URL).status_code == 503
    record(store, NOW, "9")
    assert web.get(URL).json["balance"]["amount"] == "9.00"


def test_read_transaction_blocks_mutation_without_migrating_legacy_alerts(store):
    with sqlite3.connect(store.path) as connection:
        connection.execute("DROP TABLE alerts")
        connection.execute("CREATE TABLE alerts (id INTEGER, room_code TEXT, amount TEXT, status TEXT, created_at TEXT)")
        connection.execute("INSERT INTO alerts VALUES (1, ?, '3', 'sent', ?)", (CODE, NOW.isoformat()))
    before = store.path.read_bytes()
    reader = DashboardStore(store.path)
    with reader.snapshot() as snapshot, pytest.raises(sqlite3.OperationalError, match="readonly"):
        snapshot.connection.execute("DELETE FROM alerts")
    assert client(store.path).get(URL).json["alerts"][0]["type"] == "余额偏低"
    assert store.path.read_bytes() == before
    record(store, NOW, "8")
    assert client(store.path).get(URL).json["balance"]["amount"] == "8.00"


def test_electricity_insights_only_measure_valid_intervals_and_split_at_beijing_midnight(store):
    at = NOW.replace(hour=21)
    for hours in range(168, -1, -2):
        record(store, at - timedelta(hours=hours), Decimal("12") + Decimal(hours) / 4)
    record(store, at + timedelta(minutes=1), "0.01", code="other-room")
    record(store, NOW + timedelta(days=2), "0.02")
    store.save(BalanceReading(Decimal("0.03"), unit="USD", fetched_at=NOW, room=Room(room_code=CODE)))
    store.save(BalanceReading(Decimal("0.04"), unit="kWh", fetched_at=at - timedelta(hours=1),
                              room=Room(room_code=CODE)))

    web = client(store.path, lambda: at + timedelta(minutes=5))
    response = web.get("/api/electricity?room=other-room")
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    assert response.json["source"] == "DEZHI"
    assert response.json["balanceCents"] == 1200
    assert response.json["updatedAt"] == at.isoformat()
    assert CODE not in response.text
    assert response.json["insights"] == {
        "runtimeState": "ESTIMATED", "runtimeWindowHours": 168, "runtimeMinutes": 2880,
        "todaySpendCents": 475, "dailyAverageCents": 600,
        "balanceHistory": [
            {"updatedAt": (at - timedelta(hours=hours)).isoformat(), "balanceCents": 1200 + hours * 25}
            for hours in range(24, -1, -2)
        ],
        "dailySpend": [{"date": (at - timedelta(days=days)).date().isoformat(),
                        "spendCents": 600 if days else 475} for days in range(6, -1, -1)],
    }
    dashboard = web.get(URL + "?range=30d").json
    assert dashboard["daily_spend"] == {
        "sampled_at": at.isoformat(),
        "days": response.json["insights"]["dailySpend"],
    }
    # All panels use the same valid series, excluding future and non-CNY rows.
    assert dashboard["balance"]["amount"] == "12.00"
    assert dashboard["balance"]["expense_24h"] == "5.50"
    assert dashboard["trend"]["points"][-1]["at"] == at.isoformat()
    assert len(dashboard["trend"]["points"]) == 85
    assert dashboard["insights"]["change"] is None
    assert dashboard["insights"]["delta_pct"] == -8.3
    assert dashboard["insights"]["today"] == "4.75"

    other_day = client(store.path, lambda: at + timedelta(hours=4)).get("/api/electricity").json
    assert other_day["stale"]
    assert other_day["insights"]["runtimeState"] == "STALE"
    assert other_day["insights"]["todaySpendCents"] is None
    assert other_day["insights"]["dailySpend"][-1]["spendCents"] == 475


def test_electricity_insights_exclude_recharge_and_long_gaps(store):
    web = client(store.path)
    assert web.get("/api/electricity").status_code == 404
    midnight = NOW.replace(hour=0)
    for offset, amount in [(0, "30"), (2, "29"), (4, "40"), (5, "39"), (17, "35"), (22, "34")]:
        record(store, midnight + timedelta(hours=offset), amount)
    insights = web.get("/api/electricity").json["insights"]
    assert insights["todaySpendCents"] is None
    assert insights["dailyAverageCents"] is None
    assert insights["runtimeState"] == "STALE"
    assert all(day["spendCents"] is None for day in insights["dailySpend"])
    assert web.get(URL).json["daily_spend"]["days"] == insights["dailySpend"]


def test_dashboard_insights_anchor_to_latest_and_split_across_hours_and_midnight(store):
    at = NOW.replace(minute=15)
    # The last 24 h cost 7.20 versus 4.80 over the preceding 24 h. Seven days cost 36.
    for hours in range(168, -1, -2):
        drop = Decimal("0.30") * min(hours, 24) + Decimal("0.20") * max(0, hours - 24)
        record(store, at - timedelta(hours=hours), 12 + drop)
    record(store, at - timedelta(minutes=10), "42", code="other-room")
    web = client(store.path, lambda: at + timedelta(minutes=5))
    payload = web.get(URL).json
    assert payload["balance"]["expense_24h"] == "7.20"
    assert payload["insights"] == {
        "today": "6.68", "change": "-0.60", "avg7": "5.14",
        "previous_24h": "4.80", "delta_pct": 50.0,
        "sample_count": 13, "coverage_pct": 100,
        "hourly": [
            {"start": (at - timedelta(hours=hours)).isoformat(), "spend": "0.30"}
            for hours in range(24, 0, -1)
        ],
    }
    assert web.get(URL + "?range=30d").json["insights"] == payload["insights"]
    tomorrow = client(store.path, lambda: at + timedelta(hours=2)).get(URL).json
    assert tomorrow["insights"]["today"] is None
    assert tomorrow["insights"]["hourly"] == payload["insights"]["hourly"]


def test_dashboard_insights_include_partial_spans_but_skip_recharges_and_gaps(store):
    # The first span crosses the window boundary. A 45-minute span is enough
    # for a price, while the next, 44m59s long, counts only toward coverage.
    for seconds, amount in [
        (25 * 3600, "20"), (23 * 3600, "18"), (10 * 3600, "NaN"),
        (3 * 3600, "17"), (165 * 60, "30"), (120 * 60, "29.955"),
        (75 * 60 + 1, "29.60"), (60 * 60, "31"), (0, "31"),
    ]:
        record(store, NOW - timedelta(seconds=seconds), amount)
    insights = client(store.path).get(URL).json["insights"]
    assert insights["sample_count"] == 7
    assert insights["coverage_pct"] == 14.6  # 3h29m59s / 24h
    assert insights["change"] == "0.00"
    assert insights["today"] is None
    assert insights["avg7"] is None
    assert insights["previous_24h"] is None
    assert insights["delta_pct"] is None
    assert [item["spend"] for item in insights["hourly"]] == (
        ["1.00"] + [None] * 20 + ["0.05", None, "0.00"]
    )


@pytest.mark.parametrize(("prior", "middle", "current", "previous", "delta"), [
    ("10", "10", "8", None, None),   # 24 小时缺采，无法推断消费
    ("14", "10", "8", None, None),
])
def test_dashboard_insights_change_after_gap_and_previous_period(store, prior, middle, current, previous, delta):
    for hours, amount in [(48, prior), (24, middle), (0, current)]:
        record(store, NOW - timedelta(hours=hours), amount)
    insights = client(store.path).get(URL).json["insights"]
    assert insights["previous_24h"] == previous
    assert insights["delta_pct"] == delta
    assert insights["change"] is None
    assert insights["coverage_pct"] == 0


def test_dashboard_insights_need_current_period_coverage_to_compare(store):
    # 前期充分，本期有长断档，不能给出下降百分比。
    for h in range(47, 25, -1):
        record(store, NOW - timedelta(hours=h), 14 + Decimal(4) * (h - 25) / 23)
    for hours, amount in [(48, "18"), (25, "14"), (17, "12"), (0, "10")]:
        record(store, NOW - timedelta(hours=hours), amount)
    insights = client(store.path).get(URL).json["insights"]
    assert insights["previous_24h"] == "4.00"
    assert insights["delta_pct"] is None


def test_dashboard_insights_none_without_valid_currency_samples(store):
    store.save(BalanceReading(Decimal("10"), unit="kWh", fetched_at=NOW, room=Room(room_code=CODE)))
    dashboard = client(store.path).get(URL).json
    assert dashboard["insights"] is None
    assert dashboard["balance"] is None
    assert dashboard["trend"]["points"] == []


def test_dashboard_insights_support_legacy_balance_only_db_without_changing_it(tmp_path):
    path = tmp_path / "legacy.db"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE readings (room_code TEXT, fetched_at TEXT, amount TEXT)")
        db.executemany("INSERT INTO readings VALUES (?, ?, ?)", [
            (CODE, (NOW - timedelta(hours=1)).isoformat(), "8"),
            (CODE, (NOW - timedelta(minutes=30)).isoformat(), "invalid"),
            (CODE, NOW.isoformat(), "7.5"),
        ])
    before = path.read_bytes()
    insights = client(path).get(URL).json["insights"]
    assert insights["sample_count"] == 2
    assert insights["change"] is None
    assert insights["hourly"][-1]["spend"] is None
    assert path.read_bytes() == before
