/*
 * 시간표 다운로드: 범위 선택 팝업 → data/history.json → 엑셀(xlsx)
 *
 * history.json은 pipeline/export_json.py가 gold.v_schedule_history(최근 30일 기항별
 * 마지막으로 알려진 스케줄)에서 과거 15일 ~ 미래 48시간만 골라 만든 파일이다.
 * 대시보드는 가벼운 schedule.json만 읽고, 이 파일은 다운로드할 때만 받는다.
 *
 * app.js의 kstParts, nowTime, HOUR와 xlsx.js의 XLSX를 사용한다 (index.html에서 먼저 불러옴).
 */
"use strict";

const HISTORY_URL = "data/history.json";
const PAST_MS = 15 * 24 * HOUR;      // 고를 수 있는 범위: 과거 15일 (export_json.py HISTORY_PAST)
const FUTURE_MS = 48 * HOUR;         //                    미래 48시간 (export_json.py HISTORY_FUTURE)
const MINUTE = 60 * 1000;

// ---------------------------------------------------------------------------
// 입력칸(datetime-local)은 시간대 없는 'YYYY-MM-DDTHH:MM' 값이다.
// 보는 사람 PC의 시간대와 관계없이 항상 KST로 읽고 쓴다.
// ---------------------------------------------------------------------------
function toKstInput(d) {
  const p = kstParts(d);
  return `${p.year}-${p.month}-${p.day}T${p.hour}:${p.minute}`;
}
function fromKstInput(s) {
  if (!/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$/.test(s)) return null;
  const d = new Date(`${s}:00+09:00`);
  return Number.isNaN(d.getTime()) ? null : d;
}
function fmtKst(d) {                     // '2026-12-10 22:53'
  const p = kstParts(d);
  return `${p.year}-${p.month}-${p.day} ${p.hour}:${p.minute}`;
}
const floorMinute = (t) => new Date(Math.floor(t / MINUTE) * MINUTE);
const ceilMinute = (t) => new Date(Math.ceil(t / MINUTE) * MINUTE);
function kstMidnight(d) {               // d가 속한 KST 날짜의 00:00
  const p = kstParts(d);
  return new Date(`${p.year}-${p.month}-${p.day}T00:00:00+09:00`);
}

// 고를 수 있는 범위 (분 단위로 안쪽으로 맞춤)
function allowedRange(now) {
  return { min: ceilMinute(now - PAST_MS), max: floorMinute(now.getTime() + FUTURE_MS) };
}

// 빠른 선택 (모두 허용 범위 안으로 자름)
function presetRange(name, now) {
  const { min, max } = allowedRange(now);
  const clamp = (d) => new Date(Math.min(Math.max(d, min), max));
  const start = floorMinute(now.getTime());
  switch (name) {
    case "today": {
      const s = kstMidnight(now);
      return { from: clamp(s), to: clamp(new Date(s.getTime() + 24 * HOUR)) };
    }
    case "past7": return { from: clamp(new Date(now - 7 * 24 * HOUR)), to: start };
    case "next48": return { from: start, to: max };
    case "all": return { from: min, to: max };
    default: return { from: start, to: clamp(new Date(start.getTime() + 24 * HOUR)) };  // 기본: 지금~24시간
  }
}

function validateRange(from, to, now) {
  const { min, max } = allowedRange(now);
  if (!from || !to) return "시작과 끝 시각을 모두 입력하세요.";
  if (from >= to) return "시작 시각이 끝 시각보다 앞서야 합니다.";
  if (from < min || to > max) {
    return `선택할 수 있는 범위는 ${fmtKst(min)} ~ ${fmtKst(max)} (KST) 입니다.`;
  }
  return null;
}

// ---------------------------------------------------------------------------
// 엑셀 내용 (화면과 같은 순서·문구). 상태 컬럼은 넣지 않는다:
// 과거 기간까지 포함하므로 '지금 기준 상태'가 의미 없기 때문.
// ---------------------------------------------------------------------------
const COLS_MAIN = ["부두명", "ETA 접안예정시각", "선박명", "vessel", "ETD 출항예정시각", "변경"];
const COLS_CHANGE = [...COLS_MAIN, "감지 시각"];
const COL_WIDTHS = [11, 17, 26, 10, 17, 46, 14];

// 포함 기준: 접안 기간(ETA~ETD)이 선택 범위와 겹치는 배. ETD가 없으면 ETA로 판단
// (export_json.py HISTORY_SQL과 같은 방향의 조건)
function overlaps(r, from, to) {
  if (!r.eta) return false;
  return r.eta <= to && (r.etd ?? r.eta) >= from;
}

function buildSheetRows(data, from, to, downloadedAt) {
  const S = XLSX.S;
  const codes = new Map(data.terminals.map((t) => [t.terminal_id, t.code]));
  const termName = (id) => `${codes.get(id) ?? "?"}(${id})`;      // 화면의 변경 표와 같은 'BNCT(5)'
  const rows = data.schedules.filter((r) => overlaps(r, from, to));

  const changed = rows
    .filter((r) => r.change_items.length > 0)
    .sort((a, b) => (b.change_detected_at - a.change_detected_at) || (a.eta - b.eta));
  const all = rows.slice().sort((a, b) => (a.terminal_id - b.terminal_id) || (a.eta - b.eta));

  const text = (v) => ({ v: v ?? "", s: S.TEXT });
  const date = (d) => (d ? { v: d, s: S.DATE } : { v: "", s: S.TEXT });
  const change = (r) => ({ v: r.change_items.join(" · "), s: S.CHANGE });
  const header = (cols) => cols.map((c) => ({ v: c, s: S.HEAD }));
  const base = (r) => [text(termName(r.terminal_id)), date(r.eta), text(r.vessel_name),
    text(r.vessel), date(r.etd), change(r)];

  const out = [
    [{ v: "PortFlow", s: S.TITLE }],
    [{ v: `다운로드 시각: ${fmtKst(downloadedAt)} KST` }],
    [{ v: `조회 범위: ${fmtKst(from)} ~ ${fmtKst(to)} (KST) · 접안 기간(ETA~ETD)이 범위와 겹치는 선박` }],
    [{ v: `데이터 기준: 마지막 갱신 ${data.last_refreshed_at ? fmtKst(new Date(data.last_refreshed_at)) : "-"} KST` }],
    [{ v: "부산신항 7개 부두 운영사가 공개한 선석 스케줄을 수집해 재구성한 참고용 자료입니다. "
        + "공식 운영 정보가 아니며, 정확한 정보는 각 부두 운영사 사이트에서 확인하세요.", s: S.NOTE }],
    [],
    [{ v: `변경된 스케줄 ${changed.length}건`, s: S.SECTION }],
    header(COLS_CHANGE),
  ];
  if (changed.length === 0) out.push([{ v: "해당 기간에 변경된 스케줄이 없습니다", s: S.NOTE }]);
  for (const r of changed) out.push([...base(r), date(r.change_detected_at)]);

  out.push([], [{ v: `부두별 스케줄 ${all.length}건`, s: S.SECTION }], header(COLS_MAIN));
  if (all.length === 0) out.push([{ v: "해당 기간에 스케줄이 없습니다", s: S.NOTE }]);
  for (const r of all) out.push(base(r));

  return { rows: out, changedCount: changed.length, allCount: all.length };
}

async function fetchHistory() {
  const res = await fetch(HISTORY_URL, { cache: "no-store" });
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  const json = await res.json();
  for (const r of json.schedules) {
    r.eta = r.eta ? new Date(r.eta) : null;
    r.etd = r.etd ? new Date(r.etd) : null;
    r.change_items = r.change_items || [];
    r.change_detected_at = r.change_detected_at ? new Date(r.change_detected_at) : null;
  }
  return json;
}

// 엑셀 바이트와 파일명을 만든다 (저장과 분리해 검증에서도 그대로 쓸 수 있게)
async function makeScheduleWorkbook(from, to) {
  const downloadedAt = nowTime();
  const data = await fetchHistory();
  const sheet = buildSheetRows(data, from, to, downloadedAt);
  const bytes = XLSX.build({
    sheetName: "스케줄", rows: sheet.rows, colWidths: COL_WIDTHS, rowHeights: { 1: 26 },
    when: downloadedAt,
  });
  const p = kstParts(downloadedAt);
  const filename = `PortFlow_스케줄_${p.year}${p.month}${p.day}_${p.hour}${p.minute}.xlsx`;
  return { bytes, filename, ...sheet };
}

// ---------------------------------------------------------------------------
// 팝업
// ---------------------------------------------------------------------------
(function setupDownloadDialog() {
  const dlg = document.getElementById("download-dialog");
  const openBtn = document.getElementById("download-open");
  if (!dlg || !openBtn) return;
  const fromInput = document.getElementById("dl-from");
  const toInput = document.getElementById("dl-to");
  const msg = document.getElementById("dl-msg");
  const hint = document.getElementById("dl-hint");
  const submit = document.getElementById("dl-submit");

  function setRange({ from, to }) {
    fromInput.value = toKstInput(from);
    toInput.value = toKstInput(to);
    msg.textContent = "";
  }

  openBtn.addEventListener("click", () => {
    const now = nowTime();
    const { min, max } = allowedRange(now);
    for (const input of [fromInput, toInput]) {
      input.min = toKstInput(min);
      input.max = toKstInput(max);
    }
    hint.textContent = `선택 가능: ${fmtKst(min)} ~ ${fmtKst(max)} (KST, 과거 15일 ~ 미래 48시간)`;
    setRange(presetRange("default", now));
    submit.disabled = false;
    dlg.showModal();
  });

  dlg.querySelectorAll("[data-preset]").forEach((b) =>
    b.addEventListener("click", () => setRange(presetRange(b.dataset.preset, nowTime()))));

  document.getElementById("dl-cancel").addEventListener("click", () => dlg.close());

  dlg.querySelector("form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const from = fromInput.value ? fromKstInput(fromInput.value) : null;
    const to = toInput.value ? fromKstInput(toInput.value) : null;
    const err = validateRange(from, to, nowTime());
    if (err) { msg.textContent = err; return; }

    submit.disabled = true;
    msg.textContent = "엑셀 파일을 만드는 중…";
    try {
      const wb = await makeScheduleWorkbook(from, to);
      XLSX.save(wb.bytes, wb.filename);
      dlg.close();
    } catch (ex) {
      console.error("엑셀 다운로드 실패", ex);
      msg.textContent = "데이터를 불러오지 못했습니다. 잠시 후 다시 시도하세요.";
    } finally {
      submit.disabled = false;
    }
  });
})();
