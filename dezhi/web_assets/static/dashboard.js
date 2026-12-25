"use strict";

const byId = (id) => document.getElementById(id);
const buttons = [...document.querySelectorAll("[data-range]")];
const canvas = byId("chart");
const context = canvas.getContext("2d");
const fullDate = new Intl.DateTimeFormat("zh-CN", {
  timeZone: "Asia/Shanghai", year: "numeric", month: "2-digit", day: "2-digit",
  hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23",
});
const shortDate = new Intl.DateTimeFormat("zh-CN", {
  timeZone: "Asia/Shanghai", month: "2-digit", day: "2-digit",
});
const shortTime = new Intl.DateTimeFormat("zh-CN", {
  timeZone: "Asia/Shanghai", hour: "2-digit", minute: "2-digit", hourCycle: "h23",
});

let range = "24h";
let timer;
let pending = false;
let chartData = null;
let drawnPoints = [];
let activePoint = -1;
let zoom = null;
let brush = null;
let keyboardAnchor = null;
let plotBounds = null;

const tip = byId("chart-tip");
let tipScrollY;
function hideTip() {
  tip.hidden = true;
}

function showTip(x, y, title, value, note = "") {
  tipScrollY = window.scrollY;
  tip.children[0].textContent = title;
  tip.children[1].textContent = value;
  tip.children[2].textContent = note;
  tip.hidden = false;
  const { width, height } = tip.getBoundingClientRect();
  const gap = 16;
  const left = x + width + gap + 8 <= document.documentElement.clientWidth
    ? x + gap : x - width - gap;
  tip.style.left = `${Math.max(8, left)}px`;
  tip.style.top = `${Math.max(8, Math.min(y - height / 2, innerHeight - height - 8))}px`;
}

function bindBarTip(entry, column, title, value, note) {
  function show() {
    const rect = column.getBoundingClientRect();
    showTip(rect.left + rect.width / 2, rect.top, title, value, note);
  }
  entry.addEventListener("pointerenter", show);
  entry.addEventListener("pointerleave", hideTip);
  entry.addEventListener("focusin", show);
  entry.addEventListener("focusout", hideTip);
}
window.addEventListener("resize", hideTip);
window.addEventListener("scroll", () => {
  // A queued scroll event can arrive after the pointer enters a newly visible bar.
  if (window.scrollY !== tipScrollY) hideTip();
});
document.addEventListener("pointerdown", event => {
  if (!event.target.closest("#chart, .bars li")) hideTip();
});
document.addEventListener("keydown", event => {
  if (event.key === "Escape") hideTip();
});

function setStatus(text, tone = "neutral") {
  const status = byId("data-status");
  status.textContent = text;
  status.dataset.tone = tone;
}

function metric(id, value, unit, empty = "数据不足") {
  const node = byId(id);
  node.classList.toggle("fallback", value == null);
  node.classList.toggle("long", value != null && String(value).length >= 7);
  node.textContent = value ?? empty;
  if (value != null) {
    const label = document.createElement("small");
    label.textContent = unit;
    node.append(label);
  }
}

function comparison(id, title, delta, suffix, risingCostsMore = false) {
  const node = byId(id);
  node.textContent = title;
  const change = document.createElement("strong");
  const amount = Number(delta);
  change.textContent = delta == null ? "—" : !amount ? "持平"
    : `${amount > 0 ? "↑" : "↓"} ${Math.abs(amount).toFixed(risingCostsMore ? 1 : 2)}${suffix}`;
  if (amount) change.className = (amount < 0) === risingCostsMore ? "positive" : "negative";
  node.append(change);
}

// Timestamps from the dashboard are already in Beijing time, independent of the browser's timezone.
function forecastTime(stamp, sampledAt, previous = null) {
  const parts = typeof stamp === "string" && stamp.match(/^(\d{4})-(\d{2})-(\d{2})T(\d{2}:\d{2}):\d{2}\+08:00$/);
  if (!parts || !Number.isFinite(Date.parse(stamp))) return "";
  const [, year, month, day, minute] = parts;
  if (previous && stamp.slice(0, 10) === previous.slice(0, 10)) return minute;
  const prefix = year === sampledAt?.slice(0, 4) ? "" : `${year}年`;
  return `${prefix}${Number(month)}月${Number(day)}日 ${minute}`;
}

function renderForecastWindow(balance) {
  const panel = byId("forecast-window");
  if (!panel) return;
  const span = byId("runtime-range");
  const source = byId("range-source");
  const status = byId("calibration");
  span.replaceChildren();
  source.textContent = status.textContent = "";
  const bounds = balance?.runtime_range;
  const calibration = balance?.calibration;
  panel.hidden = !bounds && !calibration;
  if (panel.hidden) return;

  if (Number.isInteger(calibration?.samples) && calibration.samples >= 0 &&
      Number.isFinite(calibration.factor) && calibration.factor > 0) {
    const delta = Math.round((calibration.factor - 1) * 1000) / 10;
    const adjustment = delta ? `首日预计耗费速率${delta > 0 ? "上调" : "下调"} ${Math.abs(delta)}%` : "沿用原耗费速率";
    status.textContent = `已核对 ${calibration.samples} 小时 · ${adjustment}`;
  }
  if (!bounds) {
    span.textContent = "历史样本不足，暂不估算范围";
    return;
  }
  const {earliest, latest, samples, minutes} = bounds;
  const start = forecastTime(earliest, balance.fetched_at);
  const end = start && forecastTime(latest, balance.fetched_at, earliest);
  if (!start || !end || earliest > balance.runtime_until || latest < balance.runtime_until ||
      !Number.isInteger(minutes) || minutes < 1 ||
      !Number.isInteger(samples) || samples < 1 || !["scenario", "replay", "observed"].includes(bounds.source)) {
    panel.hidden = true;
    return;
  }
  const first = document.createElement("time");
  const last = document.createElement("time");
  first.dateTime = earliest;
  first.textContent = start;
  last.dateTime = latest;
  last.textContent = end;
  span.append(first, " 至 ", last);
  if (bounds.source === "scenario") {
    source.textContent = `按 ${samples} 组历史日耗偏差推算 · 仅供参考`;
  } else {
    const hours = Math.floor(minutes / 60);
    const rest = minutes % 60;
    const margin = [hours && `${hours} 小时`, rest && `${rest} 分钟`].filter(Boolean).join(" ");
    const method = bounds.source === "replay" ? `历史回放 ${samples} 次` : `实测余额回算 ${samples} 个样本（可能重叠）`;
    source.textContent = `${method} · 至少 90% 的误差在 ${margin}内`;
  }
}

function renderRuntimeUntil(balance) {
  const hint = byId("recharge-hint");
  if (hint) {
    hint.textContent = balance?.recharge_hint || "";
    hint.hidden = !hint.textContent;
  }
  const label = byId("runtime-until");
  const time = byId("runtime-until-time");
  if (!label || !time) return;
  const eta = balance?.runtime_until;
  const text = forecastTime(eta, balance?.fetched_at);
  label.hidden = !text;
  renderForecastWindow(text ? balance : null);
  if (!text) {
    time.removeAttribute("datetime");
    time.textContent = "";
    return;
  }
  time.dateTime = eta;
  time.textContent = text;
}

function renderBalance({balance, stale, history, insights, daily_spend: daily, trend}) {
  const empty = balance ? "数据不足" : "—";
  byId("balance").textContent = balance?.amount ?? "—";
  const balanceNode = byId("balance").parentElement;
  balanceNode.classList.toggle("long", (balance?.amount?.length ?? 0) > 7);
  balanceNode.parentElement.dataset.depleted = Boolean(balance && Number(balance.amount) <= 0);
  comparison("balance-change", "较上次", insights?.change, " 元");
  const runtime = balance?.runtime?.match(/^((?:不足 )?[\d.]+) 小时（(.+)）$/);
  const days = runtime?.[2].endsWith(" 天") ? runtime[2] : null;
  const dayLabel = byId("runtime-days");
  dayLabel.hidden = !days && runtime?.[1] !== "0";
  dayLabel.textContent = !days ? "0 天" : days === "0.0 天" ? "不足 0.1 天" : `约 ${days}`;
  metric("runtime", runtime?.[1], "小时", balance?.runtime ?? "—");
  renderRuntimeUntil(stale ? null : balance);
  byId("runtime-note").textContent = runtime && !days ? runtime[2]
    : balance?.runtime_basis?.note || "按有效采样估算";
  metric("today", insights?.today, "元", empty);
  const hasToday = daily?.sampled_at.slice(0, 10) === trend.end.slice(0, 10);
  byId("today-note").textContent = hasToday
    ? `00:00 至 ${shortTime.format(new Date(daily.sampled_at))}` : "今日暂无有效采样";
  if (insights?.today != null && daily?.days.at(-1)?.gapSeconds) {
    byId("today-note").append(" · 含断采补算");
  }
  metric("expense", balance?.expense_24h, "元", empty);
  comparison("expense-change", "较前 24 小时", insights?.delta_pct, "%", true);
  if (insights?.previous_24h != null && insights.delta_pct == null) {
    byId("expense-change").textContent = `前 24 小时 ${insights.previous_24h} 元`;
  }
  if ((balance?.expense_24h != null && balance.gap_seconds_24h) ||
      (insights?.previous_24h != null && balance?.gap_seconds_previous)) {
    byId("expense-change").append(" · 含断采补算");
  }
  metric("average", insights?.avg7, "元", empty);
  byId("history-start").textContent = history
    ? `本地记录始于 ${fullDate.format(new Date(history.first_at))} · 每 60 秒刷新`
    : "本地电表记录 · 每 60 秒刷新";
  byId("average-note").textContent = "按有效采样时长折算";
  if (history && history.valid_seconds < history.required_hours * 3600) {
    const covered = Math.floor(history.valid_seconds / 360) / 10;
    byId("average-note").textContent = `有效采样 ${covered} / ${history.required_hours} 小时`;
    if (balance?.runtime === "数据不足") {
      byId("runtime-note").textContent = `需 ${history.required_hours} 小时有效采样`;
    }
  }
  byId("sample-time").textContent = balance
    ? `最后采集 · ${fullDate.format(new Date(balance.fetched_at))}` : "最后采集 · —";
  if (stale) setStatus("数据可能已过期", "warning");
  else if (balance) setStatus("数据正常", "good");
  else setStatus("暂无读数");
}

const pageSize = 4;
let alertPage = 0;
let alertItems = [];
function renderAlerts(alerts) {
  alertItems = alerts;
  const total = Math.ceil(alerts.length / pageSize);
  alertPage = Math.max(0, Math.min(alertPage, total - 1));
  const start = alertPage * pageSize;
  const rows = alerts.slice(start, start + pageSize).map((alert) => {
    const row = document.createElement("tr");
    const date = alert.at && new Date(alert.at);
    const time = date ? fullDate.format(date).slice(5) : "—";
    const value = alert.amount == null ? "—" : `${alert.amount} ${alert.unit}`;
    for (const text of [time, alert.type, value]) {
      row.insertCell().textContent = text;
    }
    if (date) row.cells[0].title = fullDate.format(date);
    const badge = document.createElement("span");
    const tone = alert.status === "已触发" ? (alert.type === "余额恢复" ? "recovered" : "triggered")
      : alert.status === "待处理" ? "pending" : "";
    badge.className = `badge ${tone}`;
    badge.textContent = alert.status;
    row.insertCell().append(badge);
    return row;
  });
  byId("alert-rows").replaceChildren(...rows);
  byId("alerts-table").hidden = rows.length === 0;
  byId("alert-pager").hidden = rows.length === 0;
  byId("alert-page").textContent = `最近 ${alerts.length} 条 · ${alertPage + 1} / ${total}`;
  byId("prev-alerts").disabled = alertPage === 0;
  byId("next-alerts").disabled = alertPage + 1 >= total;
  byId("alerts-empty").hidden = rows.length > 0;
  byId("alerts-empty").textContent = "暂无告警记录";
}
for (const [id, direction] of [["prev-alerts", -1], ["next-alerts", 1]]) {
  byId(id).addEventListener("click", () => {
    alertPage += direction;
    renderAlerts(alertItems);
  });
}

function renderTrend(trend) {
  if (chartData?.rangeName !== range) zoom = null;
  chartData = { ...trend, rangeName: range };
  if (zoom && !trend.points.some((point) => {
    const at = Date.parse(point.at);
    return at >= zoom[0] && at <= zoom[1];
  })) zoom = null;
  brush = null;
  keyboardAnchor = null;
  activePoint = -1;
  byId("chart-empty").textContent = "这个时间范围暂无读数";
  canvas.hidden = trend.points.length === 0;
  byId("chart-empty").hidden = !canvas.hidden;
  byId("chart-selection").hidden = canvas.hidden;
  byId("chart-controls").hidden = canvas.hidden;
  drawChart();
}

// Use the same three divisions for both charts. Unknown intervals keep a dash.
function barScale(axis, values) {
  const peak = Math.max(0, ...values);
  const target = (peak || 30) / 3;
  const magnitude = 10 ** Math.floor(Math.log10(target));
  const step = Math.ceil(magnitude * [1, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10].find(n => n * magnitude >= target));
  byId(axis).replaceChildren(...[3, 2, 1, 0].map(level => {
    const tick = document.createElement("span");
    tick.textContent = String(Number((level * step / 100).toFixed(3)));
    return tick;
  }));
  return 3 * step;
}

function bar(cents, maximum) {
  const el = document.createElement("span");
  el.className = cents == null ? "bar missing" : "bar";
  el.style.height = `${100 * (cents ?? 0) / maximum}%`;
  return el;
}

function renderDailySpend(dailySpend, today, history) {
  const firstDate = history?.first_at.slice(0, 10);
  const days = (dailySpend?.days ?? []).filter(day => !firstDate || day.date >= firstDate);
  const valid = days.filter(day => day.spendCents != null).length;
  byId("spend-legend").textContent = days.length
    ? `可估算 ${valid} / ${days.length} 天${valid < days.length ? " · — 采样不足" : ""}` : "按自然日估算";
  byId("spend-empty").textContent = days.length ? "采样不足，暂无每日估算" : "暂无采样数据";
  byId("spend-empty").hidden = valid > 0;
  byId("spend-chart").hidden = !valid;
  byId("spend-caption").hidden = !valid;
  if (!valid) return;
  const values = days.map(day => day.spendCents);
  const maximum = barScale("spend-axis", values);
  const peak = Math.max(...values.filter(n => n != null));
  const entries = days.map(day => {
    const entry = document.createElement("li");
    const stamp = document.createElement("time");
    stamp.dateTime = day.date;
    stamp.textContent = day.date.slice(5).replace("-", "/");
    if (day.date === today) {
      entry.className = "latest";
      stamp.textContent = "今天";
    }
    const column = bar(day.spendCents, maximum);
    const label = document.createElement("strong");
    label.textContent = day.spendCents == null ? "—" : (day.spendCents / 100).toFixed(2);
    if (day.spendCents == null) label.setAttribute("aria-label", "数据不足");
    column.append(label);
    entry.append(stamp, column);
    const value = day.spendCents == null ? "采样不足"
      : `估算花费 ${label.textContent} 元${day.gapSeconds ? " · 含断采补算" : ""}`;
    const note = day.date === dailySpend.sampled_at.slice(0, 10)
      ? `截至 ${shortTime.format(new Date(dailySpend.sampled_at))}` : "";
    entry.tabIndex = 0;
    entry.setAttribute("aria-label", `${day.date} ${value} ${note}`);
    bindBarTip(entry, column, day.date, value, note);
    return entry;
  });
  byId("spend-days").replaceChildren(...entries);
  byId("spend-peak").textContent = Number.isFinite(peak)
    ? `单日最高 ${(peak / 100).toFixed(2)} 元` : "采样不足，暂无估算";
  const date = new Date(dailySpend.sampled_at);
  byId("spend-as-of").textContent = `截至 ${shortDate.format(date)} ${shortTime.format(date)}`;
  fitDayLabels();
}

// Very long values get their own rows rather than truncating amounts.
function fitDayLabels() {
  const list = byId("spend-days");
  if (!list.offsetWidth) return;
  const chart = byId("spend-chart");
  chart.classList.remove("as-list");
  const size = list.clientWidth / list.childElementCount;
  const crowded = Array.from(list.querySelectorAll("strong,time")).some(el => el.offsetWidth > size - 2);
  chart.classList.toggle("as-list", crowded);
}
new ResizeObserver(fitDayLabels).observe(byId("spend-chart").parentElement);

function renderHours(insights) {
  const hours = insights?.hourly ?? [];
  byId("hour-empty").textContent = "暂无采样数据";
  byId("hour-empty").hidden = hours.length > 0;
  byId("hour-chart").hidden = !hours.length;
  byId("hour-footer").hidden = !hours.length;
  if (!hours.length) return;

  const list = byId("hour-bars");
  const focused = list.contains(document.activeElement);
  const previous = list.querySelector('[aria-pressed="true"]')?.dataset.start;
  const cents = hours.map(h => h.spend == null ? null : Math.round(Number(h.spend) * 100));
  const maximum = barScale("hour-axis", cents);
  const largest = Math.max(...cents.filter(c => c != null));
  const peak = largest > 0 ? cents.indexOf(largest) : -1;
  const entries = hours.map((hour, i) => {
    const entry = document.createElement("li");
    const start = Date.parse(hour.start);
    const slot = `${shortDate.format(start)} ${shortTime.format(start)}–${shortTime.format(start + 3600000)}`;
    const button = document.createElement("button");
    button.dataset.start = hour.start;
    const value = hour.spend == null ? "数据不足" : `${hour.spend} 元`;
    const description = `${i === peak ? "峰值 · " : ""}${slot}　${value}`;
    button.setAttribute("aria-label", description);
    const column = bar(cents[i], maximum);
    button.append(column);
    entry.append(button);
    bindBarTip(entry, column, slot, hour.spend == null ? "采样不足" : `估算电费 ${value}`,
      i === peak ? "近 24 小时峰值" : "");
    if (i % 4 === 0) {
      const stamp = document.createElement("time");
      stamp.dateTime = hour.start;
      stamp.textContent = shortTime.format(start);
      entry.append(stamp);
    }
    return entry;
  });
  list.replaceChildren(...entries);
  const choices = Array.from(list.querySelectorAll("button"));
  function select(index) {
    choices.forEach((item, i) => {
      item.setAttribute("aria-pressed", String(i === index));
      item.tabIndex = i === index ? 0 : -1;
    });
    byId("hour-detail").textContent = choices[index].getAttribute("aria-label");
  }
  choices.forEach((item, i) => {
    for (const event of ["pointerenter", "click", "focus"]) item.addEventListener(event, () => select(i));
    item.addEventListener("keydown", event => {
      if (!["ArrowLeft", "ArrowRight"].includes(event.key)) return;
      event.preventDefault();
      choices[i + (event.key === "ArrowLeft" ? -1 : 1)]?.focus();
    });
  });
  const retained = hours.findIndex(hour => hour.start === previous);
  const initial = retained >= 0 ? retained : peak >= 0 ? peak : hours.length - 1;
  select(initial);
  if (focused) choices[initial].focus({preventScroll: true});
  byId("sample-count").textContent = `${insights.sample_count} 条读数`;
  byId("coverage-label").textContent = `有效覆盖 ${insights.coverage_pct}%`;
  byId("coverage").value = insights.coverage_pct;
  byId("coverage").dataset.low = insights.coverage_pct < 75;
}

function drawChart() {
  if (!context || canvas.hidden || !chartData) return;
  const { width, height } = canvas.getBoundingClientRect();
  if (!width || !height) return;
  const scale = window.devicePixelRatio || 1;
  canvas.width = Math.round(width * scale);
  canvas.height = Math.round(height * scale);
  context.scale(scale, scale);

  const [startTime, endTime] = zoom ?? [Date.parse(chartData.start), Date.parse(chartData.end)];
  const points = chartData.points
    .map((point, index) => ({ ...point, time: Date.parse(point.at), sourceIndex: index }))
    .filter((point) => !zoom || point.time >= startTime && point.time <= endTime);
  const values = points.map((point) => Number(point.amount));
  const floor = Math.min(...values);
  const ceiling = Math.max(...values);
  const space = Math.max((ceiling - floor) * 0.14, 0.25);
  const low = floor - space;
  const high = ceiling + space;
  const shortRange = endTime - startTime <= 24 * 3600000;
  const left = width < 400 ? 41 : 55;
  const right = width - 12;
  const top = 12;
  const bottom = height - 30;
  plotBounds = { left, right, top, bottom };
  const x = (at) => startTime === endTime ? (left + right) / 2
    : left + (at - startTime) / (endTime - startTime) * (right - left);
  const y = (amount) => bottom - (amount - low) / (high - low) * (bottom - top);
  const columns = width < 475 ? 2 : 4;

  context.font = `${width < 400 ? 10 : width > 950 ? 14 : 12}px 'Segoe UI', sans-serif`;
  context.fillStyle = "#a3b3c9";
  for (let row = 0; row <= 4; row += 1) {
    const amount = low + (high - low) * row / 4;
    const offset = y(amount);
    context.strokeStyle = "#29384b";
    context.beginPath();
    context.moveTo(left, offset);
    context.lineTo(right, offset);
    context.stroke();
    context.fillText(amount.toFixed(2), 0, offset + 4, left - 6);
  }
  for (let column = 0; column <= columns; column += 1) {
    if (startTime === endTime && column !== columns / 2) continue;
    const stamp = startTime + (endTime - startTime) * column / columns;
    const date = shortRange ? shortTime.format(stamp) : shortDate.format(stamp);
    context.textAlign = column === 0 ? "left" : column === columns ? "right" : "center";
    context.fillText(date, x(stamp), height - 8);
  }

  drawnPoints = points.map((point) => ({ ...point, x: x(point.time), y: y(Number(point.amount)) }));
  const chosen = drawnPoints[activePoint] ?? drawnPoints.at(-1);
  const extent = brush && [brush.startX, brush.endX];
  if (extent && Math.abs(extent[1] - extent[0]) >= 8) {
    context.fillStyle = "#47e3c42b";
    context.fillRect(Math.min(...extent), top, Math.abs(extent[1] - extent[0]), bottom - top);
  }
  if (chosen) {
    context.strokeStyle = "#7eb2b8";
    context.setLineDash([4, 4]);
    context.beginPath();
    context.moveTo(chosen.x, top);
    context.lineTo(chosen.x, bottom);
    context.stroke();
    context.setLineDash([]);
  }
  const fade = context.createLinearGradient(0, top, 0, bottom);
  fade.addColorStop(0, "#3be5c345");
  fade.addColorStop(1, "#3be5c300");
  context.lineWidth = 2.4;
  context.lineJoin = "round";
  context.strokeStyle = "#47e3c4";
  // Close each area separately so a sampling gap stays empty.
  let segment = 0;
  drawnPoints.forEach((point, index) => {
    if (index === 0 || point.break_before) {
      segment = index;
      context.beginPath();
      context.moveTo(point.x, point.y);
    } else context.lineTo(point.x, point.y);
    if (!drawnPoints[index + 1] || drawnPoints[index + 1].break_before) {
      context.stroke();
      context.lineTo(point.x, bottom);
      context.lineTo(drawnPoints[segment].x, bottom);
      context.closePath();
      context.fillStyle = fade;
      context.fill();
    }
  });
  drawnPoints.forEach((point, index) => {
    const next = drawnPoints[index + 1];
    const isolated = (index === 0 || point.break_before) && (!next || next.break_before);
    if (isolated || point === chosen) {
      if (point === chosen) {
        context.fillStyle = "#4fe3c52e";
        context.beginPath();
        context.arc(point.x, point.y, 10, 0, 2 * Math.PI);
        context.fill();
      }
      context.fillStyle = "#47e3c4";
      context.beginPath();
      context.arc(point.x, point.y, point === chosen ? 5 : 3, 0, 2 * Math.PI);
      context.fill();
    }
  });

  byId("chart-reset").hidden = !zoom;
  byId("chart-range-label").textContent = zoom
    ? `${fullDate.format(startTime)} 至 ${fullDate.format(endTime)}`
    : "拖动框选时段";
  if (!chosen) return;
  const previous = chartData.points[chosen.sourceIndex - 1];
  const change = previous ? Math.round((Number(chosen.amount) - Number(previous.amount)) * 100) : 0;
  byId("chart-point-time").textContent = fullDate.format(new Date(chosen.at));
  byId("chart-point-balance").textContent = `余额 ${chosen.amount} 元`;
  byId("chart-point-change").textContent = chosen.break_before ? "采集断档 · 变化未计算"
    : !previous ? "此范围首条读数"
    : change === 0 ? "较前一图点持平"
    : `较前一图点${change < 0 ? "减少" : "上升"} ${(Math.abs(change) / 100).toFixed(2)} 元`;
}

function selectPoint(index) {
  if (index !== activePoint) {
    activePoint = index;
    drawChart();
  } else if (!tip.hidden) return;
  const point = drawnPoints[index];
  if (!point || brush) return hideTip();
  const rect = canvas.getBoundingClientRect();
  showTip(rect.left + point.x, rect.top + point.y, byId("chart-point-time").textContent,
    byId("chart-point-balance").textContent, byId("chart-point-change").textContent);
}

function closestPoint(x) {
  return drawnPoints.reduce((best, point, index) => {
    if (best === -1 || Math.abs(point.x - x) < Math.abs(drawnPoints[best].x - x)) return index;
    return best;
  }, -1);
}

function pointerPosition(event) {
  const bounds = canvas.getBoundingClientRect();
  return { x: event.clientX - bounds.left, y: event.clientY - bounds.top };
}

function clampX(x) {
  return Math.min(plotBounds.right, Math.max(plotBounds.left, x));
}

function zoomTo(first, last) {
  if (!first || !last) return false;
  hideTip();
  zoom = [Math.min(first.time, last.time), Math.max(first.time, last.time)];
  activePoint = -1;
  drawChart();
  byId("chart-announcement").textContent = byId("chart-range-label").textContent;
  return true;
}

canvas.addEventListener("pointerdown", (event) => {
  if (event.button !== 0 || !plotBounds || !event.isPrimary) return;
  const { x, y } = pointerPosition(event);
  if (x < plotBounds.left || x > plotBounds.right || y < plotBounds.top || y > plotBounds.bottom) return;
  keyboardAnchor = null;
  hideTip();
  brush = { id: event.pointerId, startX: x, endX: x };
  canvas.setPointerCapture(event.pointerId);
  selectPoint(closestPoint(x));
});
canvas.addEventListener("pointermove", (event) => {
  if (!plotBounds) return;
  const { x, y } = pointerPosition(event);
  if (brush?.id === event.pointerId) {
    brush.endX = clampX(x);
    activePoint = closestPoint(brush.endX);
    drawChart();
  } else if (!brush && event.pointerType !== "touch") {
    selectPoint(x >= plotBounds.left && x <= plotBounds.right && y >= plotBounds.top && y <= plotBounds.bottom
      ? closestPoint(x) : -1);
  }
});
canvas.addEventListener("pointerup", (event) => {
  if (brush?.id !== event.pointerId) return;
  const { startX } = brush;
  const endX = clampX(pointerPosition(event).x);
  brush = null;
  if (Math.abs(endX - startX) < 8) {
    drawChart();
    selectPoint(activePoint);
    return;
  }
  const within = drawnPoints.filter((point) => point.x >= Math.min(startX, endX) && point.x <= Math.max(startX, endX));
  if (!zoomTo(within[0], within.at(-1))) {
    drawChart();
    byId("chart-range-label").textContent = "选中时段暂无读数，请重新框选";
    byId("chart-announcement").textContent = byId("chart-range-label").textContent;
  }
});
for (const name of ["pointercancel", "lostpointercapture"]) {
  canvas.addEventListener(name, (event) => {
    if (brush?.id !== event.pointerId) return;
    brush = null;
    drawChart();
  });
}
canvas.addEventListener("pointerleave", (event) => {
  if (!brush && event.pointerType !== "touch") selectPoint(-1);
});
canvas.addEventListener("keydown", (event) => {
  const direction = { ArrowLeft: -1, ArrowRight: 1 }[event.key];
  if (!direction || !drawnPoints.length) return;
  event.preventDefault();
  const index = activePoint < 0 ? drawnPoints.length - 1 : activePoint;
  keyboardAnchor = event.shiftKey ? keyboardAnchor ?? index : null;
  selectPoint(Math.min(drawnPoints.length - 1, Math.max(0, index + direction)));
  byId("chart-announcement").textContent = byId("chart-selection").textContent.replace(/\s+/g, " ").trim();
});
canvas.addEventListener("keyup", (event) => {
  if (event.key !== "Shift" || keyboardAnchor === null) return;
  if (keyboardAnchor !== activePoint) zoomTo(drawnPoints[keyboardAnchor], drawnPoints[activePoint]);
  keyboardAnchor = null;
});
canvas.addEventListener("blur", () => { keyboardAnchor = null; hideTip(); });
byId("chart-reset").addEventListener("click", () => {
  hideTip();
  zoom = null;
  activePoint = -1;
  drawChart();
  canvas.focus();
  byId("chart-announcement").textContent = "已恢复完整范围";
});
new ResizeObserver(drawChart).observe(canvas);

let hasData = false;
async function refresh() {
  if (pending) return;
  clearTimeout(timer);
  pending = true;
  byId("refresh").disabled = true;
  const requested = range;
  try {
    const response = await fetch(`/api/dashboard?range=${requested}`, {
      cache: "no-store", signal: AbortSignal.timeout(10000),
    });
    if (!response.ok) throw new Error("读取失败");
    const data = await response.json();
    if (requested !== range) return;
    hideTip();
    renderBalance(data);
    renderHours(data.insights);
    renderTrend(data.trend);
    renderDailySpend(data.daily_spend, data.trend.end.slice(0, 10), data.history);
    renderAlerts(data.alerts);
    byId("refresh-failure").hidden = true;
    hasData = true;
  } catch {
    if (requested !== range) return;
    renderRuntimeUntil(null);
    if (hasData) {
      setStatus("刷新失败", "warning");
      const notice = byId("refresh-failure");
      const chartRange = buttons.find((button) => button.dataset.range === chartData.rangeName);
      notice.textContent = chartData.rangeName === range
        ? "暂时无法刷新，保留上次读取的数据"
        : `暂时无法刷新，趋势仍显示上次读取的 ${chartRange.textContent}范围`;
      notice.hidden = false;
    } else {
      setStatus("数据暂不可用", "warning");
      byId("chart-empty").textContent = "趋势数据暂不可用";
      byId("spend-empty").textContent = "花费数据暂不可用";
      byId("hour-empty").textContent = "分时数据暂不可用";
      byId("alerts-empty").textContent = "告警数据暂不可用";
    }
  } finally {
    pending = false;
    byId("refresh").disabled = false;
    if (requested !== range) void refresh();
    else timer = setTimeout(refresh, 60000);
  }
}

for (const button of buttons) {
  button.addEventListener("click", () => {
    if (button.dataset.range === range) return;
    range = button.dataset.range;
    for (const option of buttons) option.setAttribute("aria-pressed", String(option === button));
    if (!hasData) byId("chart-empty").textContent = "正在读取趋势";
    void refresh();
  });
}

byId("refresh").addEventListener("click", refresh);
const fullscreen = byId("fullscreen");
if (document.fullscreenEnabled) {
  fullscreen.hidden = false;
  fullscreen.addEventListener("click", async () => {
    try {
      if (document.fullscreenElement) await document.exitFullscreen();
      else await document.documentElement.requestFullscreen();
    } catch {
      byId("chart-announcement").textContent = "当前浏览器不允许全屏";
    }
  });
  document.addEventListener("fullscreenchange", () => {
    const active = Boolean(document.fullscreenElement);
    fullscreen.title = active ? "退出全屏" : "进入全屏";
    fullscreen.setAttribute("aria-label", fullscreen.title);
    fullscreen.setAttribute("aria-pressed", String(active));
  });
}
void refresh();
