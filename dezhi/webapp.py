"""WSGI entry point for the single-room dashboard."""

from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo

from flask import Flask, jsonify, render_template, request

from .dashboard import RANGES, DashboardStore, dashboard_data, electricity_data


def create_app(
    *,
    database: str | Path = "/data/readings.db",
    room_code: str | None = None,
    interval_minutes: int | None = None,
    clock: Callable[[], datetime] | None = None,
) -> Flask:
    app = Flask(__name__, static_folder="web_assets/static", static_url_path="/assets",
                template_folder="web_assets/templates")
    code = room_code if room_code is not None else os.environ.get("DEZHI_WEB_ROOM_CODE", "").strip()
    if not code:
        raise ValueError("须配置 DEZHI_WEB_ROOM_CODE")
    if interval_minutes is None:
        interval_minutes = int(os.environ.get("DEZHI_WEB_INTERVAL_MINUTES", "30"))
    if interval_minutes <= 0:
        raise ValueError("DEZHI_WEB_INTERVAL_MINUTES 须为正整数")

    store = DashboardStore(Path(database))
    local_tz = ZoneInfo("Asia/Shanghai")
    interval = timedelta(minutes=interval_minutes)

    @app.after_request
    def response_headers(response):
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'"
        )
        response.headers["X-Content-Type-Options"] = "nosniff"
        if request.path in {"/api/dashboard", "/api/electricity"}:
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/")
    def index():
        return render_template("dashboard.html")

    @app.get("/api/dashboard")
    def dashboard():
        range_name = request.args.get("range", "24h")
        if range_name not in RANGES:
            return jsonify(error="请选择 24 小时、7 天或 30 天"), 400
        now = clock().astimezone(local_tz) if clock else datetime.now(local_tz)
        try:
            return jsonify(dashboard_data(store, code, range_name, now, interval))
        except sqlite3.Error as exc:
            app.logger.warning("看板数据库暂不可用 (%s)", type(exc).__name__)
            return jsonify(error="数据暂不可用"), 503

    @app.get("/api/electricity")
    def electricity():
        now = clock().astimezone(local_tz) if clock else datetime.now(local_tz)
        try:
            reading = electricity_data(store, code, now, interval)
        except sqlite3.Error as exc:
            app.logger.warning("电费数据库暂不可用 (%s)", type(exc).__name__)
            return jsonify(error="数据暂不可用"), 503
        if reading is None:
            return jsonify(error="暂无电费数据"), 404
        return jsonify(reading)

    return app
