/*
 * PortFlow 정적 대시보드
 *
 * data/schedule.json(pipeline/export_json.py가 gold View에서 만든 파일)을 읽어 그린다.
 * 시각에 따라 달라지는 값(상태, 카드)은 gold SQL과 "같은 규칙"으로 브라우저가 매분 다시 계산한다.
 * 규칙을 바꿀 때는 sql/05_gold_views.sql의 대응 View도 함께 바꾼다.
 *
 * 검증용: ?asof=2026-12-10T21:30:00%2B09:00  → 시계를 그 시각으로 고정
 */
"use strict";

const DATA_URL = "data/schedule.json";
const HOUR = 3600 * 1000;
const SOON_MS = 2 * HOUR;            // '곧 접안' 기준 (gold: interval '2 hours')
const WINDOW_MS = 24 * HOUR;         // 표 범위: 접안 중 + 24시간 이내 접안 (gold: interval '24 hours')
const STALE_MS = 2 * HOUR;           // 1시간 주기 수집 + 여유. 이보다 오래되면 경고
const RENDER_EVERY_MS = 60 * 1000;   // 상태·카드 재계산
const FETCH_EVERY_MS = 5 * 60 * 1000;

const params = new URLSearchParams(location.search);
const FIXED_NOW = params.get("asof") ? new Date(params.get("asof")) : null;
const nowTime = () => (FIXED_NOW ? new Date(FIXED_NOW) : new Date());

// ---------------------------------------------------------------------------
// KST 변환 (gold: AT TIME ZONE 'Asia/Seoul')
// 보는 사람 PC의 시간대와 관계없이 항상 한국 시각으로 계산한다.
// ---------------------------------------------------------------------------
const KST_FMT = new Intl.DateTimeFormat("en-CA", {
  timeZone: "Asia/Seoul",
  year: "numeric", month: "2-digit", day: "2-digit",
  hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23",
});

function kstParts(d) {
  const o = {};
  for (const p of KST_FMT.formatToParts(d)) o[p.type] = p.value;
  return o;
}
function kstDateKey(d) {                 // 'YYYY-MM-DD' (KST 달력일)
  const p = kstParts(d);
  return `${p.year}-${p.month}-${p.day}`;
}
function fmtMonthDayTime(d) {            // '12월 10일 18:40' (gold: eta_text / etd_text)
  const p = kstParts(d);
  return `${Number(p.month)}월 ${Number(p.day)}일 ${p.hour}:${p.minute}`;
}

// ---------------------------------------------------------------------------
// 규칙 (gold.v_dashboard_schedule / gold.v_dashboard_summary 와 1:1 대응)
// ---------------------------------------------------------------------------
// 표 범위 (gold.v_dashboard_schedule WHERE): 출항 전이고 ETA <= 현재+24h
// → 접안 중인 배 + 앞으로 24시간 안에 접안할 배
function inScope(r, now) {
  if (!r.eta || !r.etd) return false;
  return r.etd > now && r.eta - now <= WINDOW_MS;
}

// 상태: 시각 기준
const STATUS = {
  BERTHED: "🟢 접안중",
  SOON: "⚪ 곧 접안",
  PLANNED: "🟡 접안예정",
};
function statusOf(r, now) {
  if (r.eta <= now) return "BERTHED";
  if (r.eta - now <= SOON_MS) return "SOON";
  return "PLANNED";
}

// 카드 (gold.v_dashboard_summary): 표 범위와 별개로 하루 전체 기준
function summarize(rows, now) {
  const today = kstDateKey(now);
  const sailing = rows.filter((r) => r.eta && r.etd && r.etd > now);
  return {
    todayArrivals: rows.filter((r) => r.eta && kstDateKey(r.eta) === today).length,
    berthed: sailing.filter((r) => r.eta <= now).length,
    soon: sailing.filter((r) => r.eta > now && r.eta - now <= SOON_MS).length,
    changed: rows.filter((r) => r.change_detected_at && kstDateKey(r.change_detected_at) === today).length,
  };
}

// ---------------------------------------------------------------------------
// 화면 그리기 (외부 데이터는 textContent로만 넣는다: HTML로 실행되지 않게)
// ---------------------------------------------------------------------------
let DATA = null;

function el(tag, className, text) {
  const e = document.createElement(tag);
  if (className) e.className = className;
  if (text !== undefined) e.textContent = text;
  return e;
}

function terminalWarning(t, now) {
  // 자동 수집 제외 부두(BNCT: robots.txt가 자동 접근 거부): 실패 경고 대신 제외 사실과 자료 시각
  if (t.auto_collect === false) {
    if (!t.last_success_at) return "자동 수집 제외 (사이트 정책)";
    const p = kstParts(new Date(t.last_success_at));
    return `자동 수집 제외 · 마지막 자료 ${Number(p.month)}/${Number(p.day)} ${p.hour}:${p.minute}`;
  }
  if (!t.last_success_at) return "⚠ 수집 데이터 없음";
  const last = new Date(t.last_success_at);
  if (t.last_attempt_status !== "success") {
    const p = kstParts(last);
    return `⚠ 최근 수집 실패 · 마지막 성공 ${p.hour}:${p.minute} 기준`;
  }
  if (now - last > STALE_MS) {
    return `⚠ ${Math.floor((now - last) / HOUR)}시간 전 데이터`;
  }
  return null;
}

// 변경 칸: 마지막 변경의 이전→현재 문구 (gold.fmt_eta_change 등에서 만든 그대로)
//  - 변경 표(detailed): 문구 한 줄에 하나 + 감지 시각(회색)
//  - 부두 표: 한 줄로 이어 쓰고 넘치면 '…' (행 높이 고정), 전체 문구는 마우스를 올리면 보임
function changeCell(r, now, detailed) {
  const td = el("td", detailed ? "change" : "change one-line");
  if (r.change_items.length === 0) return td;
  if (!detailed) {
    const text = r.change_items.join(" · ");
    td.append(el("span", "change-item", text));
    td.title = text;
    return td;
  }
  for (const item of r.change_items) td.append(el("div", "change-item", item));
  if (r.change_detected_at) {
    const d = r.change_detected_at;
    const p = kstParts(d);
    const when = kstDateKey(d) === kstDateKey(now)
      ? `${p.hour}:${p.minute}`
      : `${Number(p.month)}/${Number(p.day)} ${p.hour}:${p.minute}`;
    td.append(el("div", "change-at", `${when} 감지`));
  }
  return td;
}

const COLUMNS = ["상태", "ETA 접안예정시각", "선박명", "vessel", "ETD 출항예정시각", "변경"];

// 표 한 개: 머리줄 + 행. withTerminal이면 맨 앞에 '부두' 컬럼 (변경 표용)
function buildTable(rows, now, withTerminal, codeOf) {
  const table = el("table", withTerminal ? "with-terminal" : null);
  const head = el("tr");
  (withTerminal ? ["부두", ...COLUMNS] : COLUMNS).forEach((c) => head.append(el("th", null, c)));
  const thead = el("thead");
  thead.append(head);
  const body = el("tbody");
  for (const r of rows) body.append(renderRow(r, now, withTerminal ? codeOf(r.terminal_id) : null));
  table.append(thead, body);
  return table;
}

function renderRow(r, now, terminalCode) {
  const tr = el("tr");
  if (terminalCode !== null) tr.append(el("td", "terminal-code", terminalCode));
  tr.append(
    el("td", null, STATUS[statusOf(r, now)]),
    el("td", null, fmtMonthDayTime(r.eta)),
    el("td", "vessel-name", r.vessel_name ?? ""),
    el("td", null, r.vessel ?? ""),
    el("td", null, fmtMonthDayTime(r.etd)),
    changeCell(r, now, terminalCode !== null),
  );
  return tr;
}

function panelTitle(text, warn) {
  const h = el("div", "panel-title");
  h.append(el("span", "panel-name", text));
  if (warn) h.append(el("span", "panel-warn", warn));
  return h;
}

// 부두별 패널: 제목 줄(부두명) + 표 (gold.v_dashboard_schedule_t1..t7)
// 부두별 패널: [부두명(PNIT / 1부두) | 표] (gold.v_dashboard_schedule_t1..t7)
function renderTerminal(t, rows, now) {
  const panel = el("section", "panel terminal");
  const name = el("div", "terminal-name");
  name.append(el("div", null, t.code), el("div", null, `${t.terminal_id}부두`));
  const warn = terminalWarning(t, now);
  if (warn) name.append(el("div", "terminal-warn", warn));

  const body = el("div", "terminal-body");
  const shown = rows
    .filter((r) => r.terminal_id === t.terminal_id && inScope(r, now))
    .sort((a, b) => a.eta - b.eta);
  body.append(shown.length
    ? buildTable(shown, now, false)
    : el("div", "empty", "표시할 스케줄이 없습니다"));
  panel.append(name, body);
  return panel;
}

// 변경된 스케줄 패널: 표 범위 안의 배 중 변경 문구가 있는 배, 최근 감지 순
// (gold.v_dashboard_changes)
function renderChanges(rows, now, codeOf) {
  const shown = rows
    .filter((r) => inScope(r, now) && r.change_items.length > 0)
    .sort((a, b) => (b.change_detected_at - a.change_detected_at) || (a.eta - b.eta));
  const panel = el("section", "panel changes");
  panel.append(panelTitle(`변경된 스케줄 ${shown.length}건`));
  panel.append(shown.length
    ? buildTable(shown, now, true, codeOf)
    : el("div", "empty", "변경된 스케줄이 없습니다"));
  return panel;
}

function render() {
  if (!DATA) return;
  const now = nowTime();
  const rows = DATA.schedules;

  const s = summarize(rows, now);
  document.getElementById("c-today").textContent = s.todayArrivals;
  document.getElementById("c-berthed").textContent = s.berthed;
  document.getElementById("c-soon").textContent = s.soon;
  document.getElementById("c-changed").textContent = s.changed;

  if (DATA.last_refreshed_at) {
    const last = new Date(DATA.last_refreshed_at);
    const p = kstParts(last);
    document.getElementById("last-refreshed").textContent =
      kstDateKey(last) === kstDateKey(now) ? `${p.hour}:${p.minute}` : fmtMonthDayTime(last);
  }

  const codes = new Map(DATA.terminals.map((t) => [t.terminal_id, t.code]));
  document.getElementById("changes").replaceChildren(
    renderChanges(rows, now, (id) => `${codes.get(id) ?? "?"}(${id})`));
  document.getElementById("terminals").replaceChildren(
    ...DATA.terminals.map((t) => renderTerminal(t, rows, now)));
}

function tickClock() {
  const p = kstParts(nowTime());
  document.getElementById("clock-date").textContent = `${p.year}-${p.month}-${p.day}`;
  document.getElementById("clock-time").textContent = `${p.hour}:${p.minute}:${p.second} KST`;
}

async function load() {
  try {
    const res = await fetch(DATA_URL, { cache: "no-store" });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const json = await res.json();
    for (const r of json.schedules) {      // 문자열 시각을 Date로 한 번만 변환
      r.eta = r.eta ? new Date(r.eta) : null;
      r.etd = r.etd ? new Date(r.etd) : null;
      r.change_items = r.change_items || [];
      r.change_detected_at = r.change_detected_at ? new Date(r.change_detected_at) : null;
    }
    DATA = json;
    document.getElementById("load-error").hidden = true;
    render();
  } catch (err) {
    console.error("schedule.json 로드 실패", err);
    document.getElementById("load-error").hidden = false;
  }
}

document.getElementById("fixed-badge").hidden = !FIXED_NOW;
tickClock();
load();
if (!FIXED_NOW) {
  setInterval(tickClock, 1000);
  setInterval(render, RENDER_EVERY_MS);
}
setInterval(load, FETCH_EVERY_MS);
