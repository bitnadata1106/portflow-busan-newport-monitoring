"""
1시간 주기 수집기: 부두 사이트에서 선석 스케줄 파일을 받아 bronze → silver → JSON까지 실행한다.

  사이트(부두별 방식)  ->  data/raw/YYYYMMDD_HH/{접두어}_{N}부두.{xls|xlsx}
                       ->  bronze.py → silver.py → export_json.py (기존 코드 그대로 호출)

부두별 받는 방법 (2026-12-10 조사, 사람이 누르던 '조회 → 엑셀' 버튼과 같은 요청)
  1 PNIT, 4 HPNT : 같은 시스템. 조회 페이지의 CSRF 토큰을 받아 엑셀 주소(vslScheduleList_excel.jsp)로 POST
  2 PNC          : 검색 POST → 화면 표(#cont_middle) HTML → ExcelDown.pnc로 POST ('다운' 버튼과 같은 동작)
  3 HJNC         : 엑셀 주소(/berthScheduleT/download)로 JSON POST
  6 BCT, 7 DGT   : 엑셀을 서버가 아니라 브라우저가 만든다 → Playwright로 설치된 Chrome을 화면 없이 띄워
                   날짜 입력 → 조회 → 엑셀 버튼을 누르고 내려받은 파일을 저장
  5 BNCT         : robots.txt가 자동 접근을 거부(Disallow: /) → 요청하지 않음 (ref.terminal.auto_collect=false)
                   사람이 받은 파일을 그 시각 폴더에 넣고 --no-download로 다시 돌리면 적재된다

원칙
  - 조회 범위: 오늘 ~ 오늘+3일 (KST). 부두당 1시간에 1번만 요청하고, 실패하면 10초 뒤 1번만 다시 시도
  - 한 부두가 실패해도 나머지는 계속 (실패는 bronze가 '파일 없음'으로 기록 → 화면에 경고)
  - 받은 파일은 저장 전에 bronze 파서와 silver 헤더 검사로 확인 (오류·로그인 페이지를 원본으로 남기지 않음)
  - HTTPS 인증서 검증은 끄지 않는다. python.org Python은 macOS 인증서 저장소를 쓰지 않으므로
    truststore로 macOS 키체인을 쓰게 한다

실행 (프로젝트 루트에서)
  .venv/bin/python pipeline/collect.py                          # 지금 시각 스냅샷 수집 + 적재
  .venv/bin/python pipeline/collect.py --dry-run --out /tmp/x   # 받기만 (DB에 넣지 않음, 검증용)
  .venv/bin/python pipeline/collect.py --snapshot 20261211_09 --no-download   # 폴더에 있는 파일만 다시 적재
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import io
import logging
import re
import sys
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Callable

import truststore

truststore.inject_into_ssl()   # requests보다 먼저: HTTPS 검증에 macOS 키체인 사용

import requests  # noqa: E402
from lxml import html as lxml_html  # noqa: E402

import bronze  # noqa: E402
import export_json  # noqa: E402
import silver  # noqa: E402
from bronze import KST, SNAPSHOT_PATTERN, detect_format, parse_file  # noqa: E402
from db import PROJECT_ROOT, connect  # noqa: E402

RAW_ROOT = PROJECT_ROOT / "data" / "raw"
LOG_DIR = PROJECT_ROOT / "logs"
RANGE_DAYS = 3                 # 조회 범위: 오늘 ~ 오늘+3일
TIMEOUT_S = 30
RETRY_WAIT_S = 10
# 일반 브라우저 문자열 (개인정보·연락처는 넣지 않는다)
USER_AGENT = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
EXT_BY_FORMAT = {"xlsx": ".xlsx", "html": ".xls", "xml": ".xml", "xls": ".xls"}

log = logging.getLogger("collect")


class CollectError(Exception):
    """사이트 응답이 기대한 파일이 아닐 때."""


# =============================================================================
# 1. 부두별 다운로드 (반환: 파일 바이트)
# =============================================================================
def new_session() -> requests.Session:
    s = requests.Session()
    s.headers["User-Agent"] = USER_AGENT
    return s


def _ok(r: requests.Response, what: str) -> requests.Response:
    if r.status_code != 200:
        where = f" → {r.headers.get('Location')}" if r.is_redirect else ""
        raise CollectError(f"{what}: HTTP {r.status_code}{where}")
    return r


def fetch_jsp(host: str, tmn_cod: str, start: date, end: date) -> bytes:
    """1부두 PNIT, 4부두 HPNT: 조회 페이지 → CSRF 토큰 → 엑셀 주소로 같은 세션 POST."""
    base = f"https://{host}/infoservice/vessel"
    with new_session() as s:
        page = _ok(s.get(f"{base}/vslScheduleList.jsp", timeout=TIMEOUT_S), "조회 페이지").text
        m = re.search(r"name: 'CSRF_TOKEN', value:'([^']+)'", page)
        if not m:
            raise CollectError("CSRF 토큰을 찾지 못함 (페이지 구조 변경 확인)")
        form = {
            "isSearch": "Y", "page": "1", "URI": "", "userID": "", "groupID": "U999",
            "tmnCod": tmn_cod, "strdStDate": start.isoformat(), "strdEdDate": end.isoformat(),
            "route": "", "CSRF_TOKEN": m.group(1),
        }
        r = s.post(f"{base}/vslScheduleList_excel.jsp", data=form, timeout=TIMEOUT_S,
                   headers={"Referer": f"{base}/vslScheduleList.jsp"}, allow_redirects=False)
        return _ok(r, "엑셀 다운로드").content


def fetch_pnc(start: date, end: date) -> bytes:
    """2부두 PNC: 검색 결과 화면의 표(#cont_middle)를 '다운' 버튼처럼 ExcelDown.pnc로 보낸다."""
    page_url = "https://svc.pncport.com/info/CMS/Ship/Info.pnc?mCode=MN014"
    with new_session() as s:
        _ok(s.get(page_url, timeout=TIMEOUT_S), "조회 페이지")
        form = {"STARTDATE": start.strftime("%Y%m%d"), "ENDDATE": end.strftime("%Y%m%d"),
                "ROUTE": "", "OPERATOR": "", "ROWCOUNT": "500"}
        r = _ok(s.post(page_url, data=form, timeout=TIMEOUT_S, headers={"Referer": page_url}), "검색")
        doc = lxml_html.fromstring(r.content)
        found = doc.xpath('//*[@id="cont_middle"]')
        if not found:
            raise CollectError("검색 결과 표(#cont_middle)를 찾지 못함 (페이지 구조 변경 확인)")
        cm = found[0]
        content = (cm.text or "") + "".join(lxml_html.tostring(c, encoding="unicode") for c in cm)
        data = {"content": content, **{f"content_style{i}": "" for i in range(1, 6)}}
        r = s.post("https://svc.pncport.com/info/CMS/ExcelDown.pnc", data=data,
                   timeout=TIMEOUT_S, headers={"Referer": page_url})
        return _ok(r, "엑셀 다운로드").content


def fetch_hjnc(start: date, end: date) -> bytes:
    """3부두 HJNC: 엑셀 버튼이 보내는 JSON 요청과 같다."""
    base = "https://www.hjnc.co.kr/esvc/vessel/berthScheduleT"
    with new_session() as s:
        _ok(s.get(base, timeout=TIMEOUT_S), "조회 페이지")
        body = {"startDate": start.isoformat(), "endDate": end.isoformat(), "sort": "ETB", "dateType": None}
        r = s.post(f"{base}/download", json=body, timeout=TIMEOUT_S, headers={"Referer": base})
        return _ok(r, "엑셀 다운로드").content


# ---------- 브라우저 자동 조작 (6·7부두) ----------
class Browser:
    """필요할 때 한 번만 Chrome을 띄운다 (HTTP로 받는 부두만 돌 때는 띄우지 않음)."""

    def __init__(self):
        self._pw = self._browser = None

    def new_page(self):
        if self._browser is None:
            from playwright.sync_api import sync_playwright
            self._pw = sync_playwright().start()
            # 설치된 Google Chrome 사용 (playwright install로 브라우저를 따로 받지 않음)
            self._browser = self._pw.chromium.launch(channel="chrome", headless=True)
        ctx = self._browser.new_context(accept_downloads=True, locale="ko-KR", timezone_id="Asia/Seoul",
                                        user_agent=USER_AGENT, viewport={"width": 1400, "height": 900})
        page = ctx.new_page()
        page.set_default_timeout(TIMEOUT_S * 1000)
        page.on("dialog", lambda d: (log.warning("  사이트 알림창: %s", d.message), d.accept()))
        return page

    def close(self):
        if self._browser is not None:
            self._browser.close()
            self._pw.stop()


def _download_bytes(page, click: Callable[[], None]) -> bytes:
    with page.expect_download(timeout=60_000) as dl:
        click()
    path = dl.value.path()          # Playwright 임시 폴더에 저장된 파일
    return Path(path).read_bytes()


def fetch_dgt(browser: Browser, start: date, end: date) -> bytes:
    """7부두 DGT: 기준 시작일·종료일 입력, 모선항차 비움 → 조회 → 엑셀."""
    page = browser.new_page()
    try:
        page.goto("https://info.dgtbusan.com/DGT/esvc/vessel/berthScheduleT", wait_until="networkidle")
        # 날짜칸에 달력 위젯이 붙어 있어 fill()은 값이 지워진다 → 값을 넣고 change 이벤트를 보낸다
        page.evaluate(
            """([f, t]) => {
                for (const [id, v] of [['#fromDate', f], ['#toDate', t]]) {
                    const el = document.querySelector(id);
                    el.value = v;
                    el.dispatchEvent(new Event('change', { bubbles: true }));
                }
            }""", [start.isoformat(), end.isoformat()])
        with page.expect_response(lambda r: "vesselSchedule" in r.url) as resp:
            page.click("#btnSearch")
        if resp.value.status != 200:
            raise CollectError(f"조회: HTTP {resp.value.status}")
        page.wait_for_timeout(1500)   # 표가 다 그려진 뒤 엑셀 (사이트가 화면 표에서 엑셀을 만든다)
        return _download_bytes(page, lambda: page.click("#btnExcel"))
    finally:
        page.context.close()


BCT_FORM = "#mainframe_vframeset_hframeset_bodyframe_workframe_IST010_form_div_"
BCT_MENU = ("#mainframe_vframeset_hframeset_leftframe_form_grd_menu_body_gridrow_1"
            "_cell_1_0_controltreeTextBoxElement")   # 본선현황 > 선석 배정현황 (목록)


def fetch_bct(browser: Browser, start: date, end: date) -> bytes:
    """6부두 BCT (Nexacro): 선석 배정현황(목록) → 기간 입력 → 조회 → Excel저장."""
    page = browser.new_page()
    try:
        page.goto("https://info.bct2-4.com/infoservice/index.html", wait_until="networkidle")
        page.click(BCT_MENU)
        for name, d in (("stsFrdate", start), ("stsTodate", end)):
            box = f"{BCT_FORM}work_div_background_divGroupBox_cal_{name}_calendaredit_input"
            page.click(box)
            page.keyboard.press("Meta+A")
            page.keyboard.type(d.strftime("%Y%m%d"))
            page.keyboard.press("Tab")
            if page.input_value(box) != d.isoformat():
                raise CollectError(f"기간 입력 실패: {name}={page.input_value(box)!r}")
        page.click(f"{BCT_FORM}commBtn_btn_findTextBoxElement")
        page.wait_for_timeout(4000)   # Nexacro 표 조회 완료 대기
        return _download_bytes(
            page, lambda: page.click(f"{BCT_FORM}work_div_background_divGroupBox_btn_excelTextBoxElement"))
    finally:
        page.context.close()


# 부두 접두어(ref.terminal.file_name_prefix) → 받는 함수
FETCHERS: dict[str, Callable[[Browser, date, date], bytes]] = {
    "PNIT": lambda b, s, e: fetch_jsp("www.pnitl.com", "P", s, e),
    "PNC": lambda b, s, e: fetch_pnc(s, e),
    "HJNC": lambda b, s, e: fetch_hjnc(s, e),
    "HPNT": lambda b, s, e: fetch_jsp("www.hpnt.co.kr", "H", s, e),
    "BCT": fetch_bct,
    "DGT": fetch_dgt,
}


# =============================================================================
# 2. 받은 파일 확인 후 저장
# =============================================================================
@dataclass
class TerminalRow:
    terminal_id: int
    code: str
    prefix: str
    auto_collect: bool


def load_terminals() -> list[TerminalRow]:
    with connect("etl") as conn:
        rows = conn.execute(
            "SELECT terminal_id, operator_code, file_name_prefix, auto_collect "
            "FROM ref.terminal ORDER BY terminal_id").fetchall()
    return [TerminalRow(*r) for r in rows]


def save_checked(t: TerminalRow, data: bytes, folder: Path) -> tuple[Path, int]:
    """bronze 파서와 silver 헤더 검사를 통과한 파일만 저장한다. 반환: (경로, 행 수)."""
    if not data:
        raise CollectError("빈 응답")
    fmt = detect_format(data)
    if fmt not in EXT_BY_FORMAT:
        raise CollectError(f"알 수 없는 파일 형식: {fmt}")
    path = folder / f"{t.prefix}_{t.terminal_id}부두{EXT_BY_FORMAT[fmt]}"
    # 숨김 임시 파일 (bronze는 '.'로 시작하는 파일을 건너뜀). 확장자는 유지해야 openpyxl이 연다
    tmp = path.with_name(".tmp_" + path.name)
    tmp.write_bytes(data)
    try:
        parsed = parse_file(tmp)
        silver.check_headers(silver.TERMINAL_SPECS[t.code], parsed.headers)   # 필수 헤더 없으면 예외
        if not parsed.records:
            log.warning("  %s: 데이터 행 0개 (조회 범위에 배가 없거나 사이트 변경)", t.code)
        tmp.replace(path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    return path, len(parsed.records)


def collect_one(t: TerminalRow, browser: Browser, folder: Path, start: date, end: date) -> bool:
    for attempt in (1, 2):
        try:
            began = time.monotonic()
            data = FETCHERS[t.code](browser, start, end)
            path, rows = save_checked(t, data, folder)
            log.info("  [성공] %s → %s (%d행, %.1f초)", t.code, path.name, rows, time.monotonic() - began)
            return True
        except Exception as e:  # 이 부두만 실패 처리하고 다음 부두로
            log.warning("  [실패 %d/2] %s: %s: %s", attempt, t.code, type(e).__name__, e)
            if attempt == 1:
                time.sleep(RETRY_WAIT_S)
    return False


def download_all(terminals: list[TerminalRow], folder: Path, start: date, end: date) -> dict[str, bool]:
    folder.mkdir(parents=True, exist_ok=True)
    results: dict[str, bool] = {}
    browser = Browser()
    try:
        for t in terminals:
            if not t.auto_collect:
                log.info("  [제외] %s: 자동 수집 제외 (사이트 정책). 수동 파일만 적재", t.code)
                continue
            if t.code not in FETCHERS:
                log.warning("  [건너뜀] %s: 받는 방법이 정의되지 않음", t.code)
                continue
            if any(folder.glob(f"{t.prefix}_*")):   # 같은 시각에 이미 받은 파일이 있으면 다시 요청하지 않음
                log.info("  [있음] %s: 이 스냅샷 파일이 이미 있어 다시 받지 않음", t.code)
                results[t.code] = True
                continue
            results[t.code] = collect_one(t, browser, folder, start, end)
    finally:
        browser.close()
    return results


# =============================================================================
# 3. 기존 파이프라인 호출 (bronze → silver → export)
# =============================================================================
class _LogWriter(io.TextIOBase):
    """bronze·silver·export가 print한 내용을 수집 로그로 보낸다."""

    def write(self, s: str) -> int:
        for line in s.rstrip("\n").splitlines():
            if line.strip():
                log.info("    %s", line)
        return len(s)


def run_step(name: str, fn: Callable[[list[str]], int], argv: list[str]) -> int:
    with contextlib.redirect_stdout(_LogWriter()):
        try:
            rc = fn(argv)
        except Exception as e:
            log.exception("[%s] 오류: %s", name, e)
            return 2
    log.info("[%s] 종료 코드 %s", name, rc)
    return rc


def setup_logging(today: str) -> None:
    LOG_DIR.mkdir(exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S")
    for h in (logging.StreamHandler(sys.stdout),
              logging.FileHandler(LOG_DIR / f"collect_{today}.log", encoding="utf-8")):
        h.setFormatter(fmt)
        log.addHandler(h)
    log.setLevel(logging.INFO)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="부두 사이트에서 스케줄 파일을 받아 bronze→silver→JSON 실행")
    p.add_argument("--snapshot", help="스냅샷 YYYYMMDD_HH (기본: 지금 KST 시각의 정시)")
    p.add_argument("--no-download", action="store_true", help="받지 않고 폴더에 있는 파일만 적재")
    p.add_argument("--dry-run", action="store_true", help="받기만 하고 DB에는 넣지 않음 (검증용)")
    p.add_argument("--out", type=Path, help="--dry-run 저장 폴더 (기본: data/raw/<snapshot>)")
    p.add_argument("--only", nargs="+", metavar="CODE", help="일부 부두만 (예: --only PNIT DGT)")
    args = p.parse_args(argv)

    now = datetime.now(KST)
    snapshot = args.snapshot or now.strftime("%Y%m%d_%H")
    if not SNAPSHOT_PATTERN.match(snapshot):
        p.error(f"스냅샷 형식이 아닙니다: {snapshot} (예: 20261210_18)")
    setup_logging(now.strftime("%Y%m%d"))

    # 실행이 겹치지 않게 잠금 (앞 실행이 길어져 다음 정시와 만나는 경우)
    lock = open(LOG_DIR / ".collect.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log.warning("이미 수집이 실행 중이라 이번 실행은 건너뜀")
        return 0

    folder = args.out if (args.dry_run and args.out) else RAW_ROOT / snapshot
    start = now.date()
    end = start + timedelta(days=RANGE_DAYS)
    log.info("[collect] snapshot=%s 조회 %s ~ %s → %s", snapshot, start, end, folder)

    if not args.no_download:
        terminals = load_terminals()
        if args.only:
            terminals = [t for t in terminals if t.code in set(args.only)]
        results = download_all(terminals, folder, start, end)
        ok = sum(results.values())
        log.info("[collect] 받기 성공 %d/%d개 부두 %s", ok, len(results),
                 [c for c, v in results.items() if not v] or "")
    if args.dry_run:
        return 0
    if not folder.is_dir() or not any(f for f in folder.iterdir() if not f.name.startswith(".")):
        log.error("[collect] 적재할 파일이 없음: %s", folder)
        return 1

    # bronze는 받지 못한 부두(BNCT 포함)를 '파일 없음'으로 기록하고 종료 코드 1을 돌려준다
    # → 일부 부두 실패는 정상 흐름이므로 다음 단계를 계속 진행한다
    run_step("bronze", bronze.main, ["--input", str(folder), "--snapshot", snapshot])
    run_step("silver", silver.main, ["--snapshot", snapshot])
    rc = run_step("export", export_json.main, [])
    return 0 if rc == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
