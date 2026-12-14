"""维护脚本离线验收，使用模拟的容器检查结果。"""

import ast
from datetime import datetime, timedelta, timezone
import importlib.util
import json
from pathlib import Path
import sys

import pytest
import yaml

from scripts import acceptance, backtest_runtime
from scripts.check_email_compat import numeric_problems

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def verify():
    spec = importlib.util.spec_from_file_location("verify", ROOT / "scripts/verify-upgrade.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_no_shadowed_test_functions():
    for path in (ROOT / "tests").glob("test_*.py"):
        root = ast.parse(path.read_text(encoding="utf-8-sig"))
        for owner in [root, *(n for n in ast.walk(root) if isinstance(n, ast.ClassDef))]:
            names = [fn.name for fn in owner.body
                     if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) and fn.name.startswith("test_")]
            assert len(names) == len(set(names)), path.name


@pytest.mark.parametrize("plain", [
    "当前余额：1.00 元 上一次余额：2.00 元 余额变化：+1.00 元",
    "当前余额：1.00 元 上一次余额：2.00 元 余额变化：-1.00 kWh",
    "当前余额：1.00 元 上一次余额：2.00 元 余额变化：数据不足",
    "当前余额：2.00 元 上一次余额：1.00 元 余额变化：-1.00 元",
    "当前余额：1.00 元 上一次余额：2.00 元 余额变化：-1.00 元 1.00 元",
])
def test_semantic_mail_comparison(plain):
    html = "当前电费余额 1.00 元 上一次余额 2.00 元 余额变化 −1.00 元"
    assert numeric_problems(html, plain)
    assert not numeric_problems(html, "当前余额：1.00 元 上一次余额：2.00 元 本次余额变化：-1.00 元")


def test_public_and_strict_material_checks(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(acceptance, "ROOT", tmp_path)
    monkeypatch.setattr(acceptance, "CHECKS",
                        [c for c in acceptance.CHECKS if c.item in ("P0-1", "P0-2")])
    assert acceptance.run(False, False) == 0
    assert "SKIP 2" in capsys.readouterr().out
    assert acceptance.run(False, False, strict=True) == 1
    out = capsys.readouterr().out
    assert "FAIL" in out and "P0-1" in out


def test_backtest_missing_file_is_not_created(tmp_path, monkeypatch, review_cfg):
    source = tmp_path / "missing" / "db"
    monkeypatch.setattr(backtest_runtime, "load_config", lambda _: review_cfg)
    monkeypatch.setattr(sys, "argv", ["backtest", "--db", str(source)])
    assert backtest_runtime.main() == 2
    assert not source.parent.exists()


def test_backtest_readonly_database_and_output_guard(ledger, monkeypatch, review_cfg):
    data = ledger.path.read_bytes()
    monkeypatch.setattr(backtest_runtime, "load_config", lambda _: review_cfg)
    for flags in ([], ["--json", str(ledger.path)], ["--step", "0"], ["--horizon", "nan"]):
        monkeypatch.setattr(sys, "argv", ["backtest", *flags])
        assert backtest_runtime.main() != 0
        assert ledger.path.read_bytes() == data


def test_verify_target_room_only_snapshot_and_no_private_outputs(
        verify, ledger, instant, sample, capsys, monkeypatch, review_cfg):
    import dezhi.config
    ledger.save(sample("2"))
    with ledger._conn() as conn:
        conn.execute("INSERT INTO readings(room_code,amount,unit,fetched_at) VALUES (?,?,?,?)",
                     ("other", "9", "CNY", (instant + timedelta(hours=5)).isoformat()))
    ledger.meta_set("private", "SECRET")
    before = ledger.path.read_bytes()
    monkeypatch.setattr(dezhi.config, "load_config", lambda _: review_cfg)
    script = verify.SNIPPET.replace('"/app/.state/readings.db"', repr(ledger.path.as_posix()))
    exec(script, {})
    captured = capsys.readouterr().out
    result = json.loads(captured)
    assert result["last_at"] == instant.isoformat()
    assert "SECRET" not in captured and "email_body" not in result and "meta" not in result
    assert ledger.path.read_bytes() == before


@pytest.mark.parametrize("case", ["ok", "wrong", "readonly", "bind", "future", "old",
                                  "missing_baseline", "invalid_baseline", "wrong_digest"])
def test_upgrade_rejects_wrong_volume_or_stale_target(verify, case, tmp_path, monkeypatch):
    mount = {"Name": "other" if case == "wrong" else "dezhi-state",
             "Destination": "/app/.state", "Type": "bind" if case == "bind" else "volume",
             "RW": case != "readonly"}
    age = {"future": -1, "old": 4}.get(case, 0.5)
    payload = dict(version="1.8.2", integrity="ok", count=3, alerts=0,
                   last_at=(datetime.now(timezone.utc) - timedelta(hours=age)).isoformat(),
                   has_runtime_row=True, has_matplotlib=True)
    image = "dezhi-electricity:1.8.2-dashboard-private"
    def fake(cmd):
        if cmd[1] == "inspect":
            return 0, f"running|{image}|sha256:abc|{json.dumps([mount])}"
        return 0, json.dumps(payload)

    argv = ["verify", "--expect-version", payload["version"], "--expect-image", image]
    if case.endswith("_baseline"):
        path = tmp_path / "baseline"
        if case == "invalid_baseline":
            path.write_text("{}")
        argv += ["--baseline", str(path)]
    if case == "wrong_digest":
        argv += ["--expect-id", "sha256:different"]
    monkeypatch.delenv("DEZHI_IMAGE", raising=False)
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setattr(verify, "run", fake)
    assert verify.main() == (0 if case == "ok" else 1)


def test_deployment_default_consistency():
    data = yaml.safe_load((ROOT / "docker-compose.yaml").read_text(encoding="utf8"))
    service = data["services"]["dezhi"]
    private = service["image"].split(":-")[1].rstrip("}")
    for filename in ["scripts/build-private-image.ps1", "scripts/verify-upgrade.py"]:
        assert private in (ROOT / filename).read_text(encoding="utf8")
    for filename in ["Dockerfile", "Dockerfile.private"]:
        source = (ROOT / filename).read_text(encoding="utf8")
        assert "CMD " + json.dumps(service["command"]) in source
        assert "HEALTHCHECK " in source


def test_missing_state_must_match_its_field():
    assert numeric_problems("当前余额 数据不足", "上一次余额：数据不足")
    assert not numeric_problems("当前余额 数据不足", "当前余额：数据不足")
