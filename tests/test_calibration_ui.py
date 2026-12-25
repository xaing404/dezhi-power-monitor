"""用本机可选的 Playwright + Chromium 渲染合成余额，全部浏览器请求由 Flask 测试客户端接管。"""

from datetime import timedelta
from urllib.parse import urlsplit

import pytest

pytest.importorskip("flask")
playwright = pytest.importorskip("playwright.sync_api")
from test_dashboard import NOW, URL, client, record, store


@pytest.fixture(scope="module")
def browser():
    with playwright.sync_playwright() as pw:
        try:
            instance = pw.chromium.launch()
        except playwright.Error as err:
            if "Executable doesn't exist" in str(err):
                pytest.skip("本机未安装 Playwright Chromium")
            raise
        yield instance
        instance.close()


@pytest.fixture
def dashboard(browser, store):
    record(store, NOW - timedelta(hours=1), "2.1")
    record(store, NOW, "2.0")
    web = client(store.path)
    payload = web.get(URL).json
    payload["balance"].update(
        runtime="3.0 小时（0.1 天）", runtime_until="2026-12-12T01:00:00+08:00",
        recharge_hint="建议 12-11 23:30 前充值",
        calibration={"samples": 72, "factor": 1.045},
        runtime_range=dict(earliest="2026-12-11T22:00:00+08:00", latest="2026-12-12T05:00:00+08:00",
                           minutes=240, samples=41, source="replay"),
    )
    page = browser.new_page(timezone_id="America/New_York")

    def route(request):
        path = urlsplit(request.request.url).path
        if path == URL:
            request.fulfill(json=payload)
        else:
            response = web.get(path)
            request.fulfill(status=response.status_code, body=response.data, content_type=response.content_type)

    page.route("**/*", route)
    page.goto("http://dashboard.test/")
    page.wait_for_function("document.getElementById('balance').textContent === '2.00'", timeout=4000)
    yield page, payload
    page.close()


def test_error_range_keeps_asymmetric_beijing_endpoints_and_separate_advice(dashboard):
    page, _ = dashboard
    text = page.locator("main").inner_text()
    assert "12月12日 01:00" in text and "建议 12-11 23:30 前充值" in text
    assert "12月11日 22:00" in text and "12月12日 05:00" in text
    assert "回放 41 次" in text and "90% 的误差在 4 小时内" in text
    assert "72 小时" in text and "上调 4.5%" in text


def test_scenario_is_not_presented_as_an_observed_percentile_on_mobile(dashboard):
    page, payload = dashboard
    payload["balance"].update(
        runtime_until="2027-01-01T00:15:00+08:00", calibration={"samples": 128, "factor": 0.97},
        runtime_range=dict(earliest="2026-12-31T18:01:00+08:00", latest="2027-01-01T10:42:00+08:00",
                           minutes=627, samples=37, source="scenario"),
    )
    page.evaluate("refresh()")
    for width in (320, 390, 768, 1024, 1440):
        page.set_viewport_size({"width": width, "height": 830})
        text = page.locator("main").inner_text()
        assert "12月31日 18:01" in text and "2027年1月1日 10:42" in text
        assert "日耗偏差" in text and "仅供参考" in text and "90%" not in text
        assert "下调 3%" in text
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


def test_refresh_clears_old_range_and_does_not_invent_precision(dashboard):
    page, payload = dashboard
    balance = payload["balance"]
    balance["runtime_range"]["source"] = "observed"
    page.evaluate("refresh()")
    assert "实测余额回算 41 个样本" in page.locator("main").inner_text()
    assert "重叠" in page.locator("main").inner_text()
    balance["runtime_range"] = None
    page.evaluate("refresh()")
    text = page.locator("main").inner_text()
    assert "样本不足" in text and "05:00" not in text
    payload["stale"] = True
    page.evaluate("refresh()")
    text = page.locator("main").inner_text()
    assert "样本不足" not in text and "上调" not in text and "建议" not in text
    payload["stale"] = False
    del balance["runtime_range"], balance["calibration"]
    page.evaluate("refresh()")
    text = page.locator("main").inner_text()
    assert "12月12日 01:00" in text and "样本不足" not in text and "上调" not in text


def test_invalid_range_does_not_hide_valid_eta_or_keep_old_endpoints(dashboard):
    page, payload = dashboard
    payload["balance"]["runtime_range"]["latest"] = 0
    page.evaluate("refresh()")
    text = page.locator("main").inner_text()
    assert "12月12日 01:00" in text and "12月12日 05:00" not in text
    assert page.locator("#refresh-failure").is_hidden()
