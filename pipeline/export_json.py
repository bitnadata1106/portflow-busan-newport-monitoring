"""
JSON 내보내기: gold View를 읽어 정적 대시보드(docs/)가 쓸 JSON 파일을 만든다.

  gold.v_schedule_latest + gold.v_terminal_status   ->  docs/data/schedule.json (대시보드)
  gold.v_schedule_history + gold.v_terminal_status  ->  docs/data/history.json  (엑셀 다운로드)

왜 JSON인가
  GitHub Pages는 정적 파일만 제공한다. 브라우저가 DB에 직접 접속하면 접속 정보가 노출되므로,
  DB는 로컬에 두고 "결과 파일"만 공개 폴더에 둔다.

보안 원칙
  - reader 계정(gold 조회만 가능)으로만 접속한다.
  - docs/는 공개 폴더다. 화면에 쓰는 값만 넣는다
    (원본 파일명, 오류 메시지 원문, 해시, 키, 작업량은 넣지 않는다).

실행 (프로젝트 루트에서)
  .venv/bin/python pipeline/export_json.py
  .venv/bin/python pipeline/export_json.py --as-of "2026-12-10 21:30+09"   # 검증용 기준 시각 고정
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from datetime import datetime
from pathlib import Path

from bronze import KST
from db import PROJECT_ROOT, connect

DEFAULT_OUT = PROJECT_ROOT / "docs" / "data" / "schedule.json"
DEFAULT_HISTORY_OUT = PROJECT_ROOT / "docs" / "data" / "history.json"

# 엑셀 다운로드에서 고를 수 있는 범위 (화면 팝업과 같은 값: 과거 15일 ~ 미래 48시간)
HISTORY_PAST = "15 days"
HISTORY_FUTURE = "48 hours"

# 화면 표(접안 중 + 24시간 이내)에 들어올 수 있는 배만 내보낸다.
#  - ETA <= 기준 시각 + 48시간: JSON이 최대 24시간 늦게 갱신돼도 24시간 범위가 비지 않게
#  - 오늘 ETA인 배는 이미 출항했어도 포함: '오늘 접안 예정' 카드가 gold.v_dashboard_summary와 같도록
#  - 오늘 변경을 감지한 배는 ETA가 멀어도 포함: '오늘 스케줄 변경' 카드가 같도록
SCHEDULE_SQL = """
WITH t AS (
    SELECT gold.as_of() AS now_ts,
           (gold.as_of() AT TIME ZONE 'Asia/Seoul')::date AS today
)
SELECT l.terminal_id, l.vessel_name, l.berth, l.eta, l.etd,
       l.last_change_items, l.last_change_at
FROM gold.v_schedule_latest l
CROSS JOIN t
WHERE l.eta IS NOT NULL
  AND (   ((l.etd > t.now_ts OR (l.eta AT TIME ZONE 'Asia/Seoul')::date = t.today)
           AND l.eta <= t.now_ts + interval '48 hours')
       OR (l.last_change_at AT TIME ZONE 'Asia/Seoul')::date = t.today)
ORDER BY l.terminal_id, l.eta
"""

# 다운로드 범위와 접안 기간(ETA~ETD)이 겹칠 수 있는 기항만 내보낸다
# ETD가 비어 있으면 ETA로 판단한다
HISTORY_SQL = f"""
WITH t AS (SELECT gold.as_of() AS now_ts)
SELECT h.terminal_id, h.vessel_name, h.berth, h.eta, h.etd,
       h.last_change_items, h.last_change_at
FROM gold.v_schedule_history h
CROSS JOIN t
WHERE h.eta IS NOT NULL
  AND coalesce(h.etd, h.eta) >= t.now_ts - interval '{HISTORY_PAST}'
  AND h.eta <= t.now_ts + interval '{HISTORY_FUTURE}'
ORDER BY h.terminal_id, h.eta
"""

TERMINAL_SQL = """
SELECT terminal_id, operator_code, terminal_label,
       last_success_collected_at, last_attempt_status, auto_collect
FROM gold.v_terminal_status
ORDER BY terminal_id
"""


def iso_kst(dt: datetime | None) -> str | None:
    """'2026-12-10T21:18:24+09:00' 형식 (초 단위, KST)."""
    return dt.astimezone(KST).isoformat(timespec="seconds") if dt else None


def schedule_rows(conn, sql: str) -> list[dict]:
    """스케줄 행을 화면용 필드만 골라 dict로 바꾼다 (schedule.json, history.json 공통)."""
    return [
        {
            "terminal_id": tid,
            "vessel_name": name,
            "vessel": berth,                        # 화면의 vessel 컬럼 = 선석
            "eta": iso_kst(eta),
            "etd": iso_kst(etd),
            "change_items": items or [],             # 마지막 변경의 이전→현재 문구
            "change_detected_at": iso_kst(changed_at),
        }
        for tid, name, berth, eta, etd, items, changed_at in conn.execute(sql).fetchall()
    ]


def build_payload(conn, schedule_sql: str = SCHEDULE_SQL) -> dict:
    generated_at = conn.execute("SELECT gold.as_of()").fetchone()[0]
    terminals = [
        {
            "terminal_id": tid,
            "code": code,
            "label": label,
            "last_success_at": iso_kst(last_ok),
            "last_attempt_status": status,          # success / failed / skipped (오류 원문은 제외)
            "auto_collect": auto,                   # false: 사이트 정책상 자동 수집 제외 (BNCT)
        }
        for tid, code, label, last_ok, status, auto in conn.execute(TERMINAL_SQL).fetchall()
    ]
    schedules = schedule_rows(conn, schedule_sql)
    last_ok = [t["last_success_at"] for t in terminals if t["last_success_at"]]
    return {
        "generated_at": iso_kst(generated_at),
        "last_refreshed_at": max(last_ok) if last_ok else None,   # 같은 +09:00 형식이라 문자열 비교 가능
        "terminals": terminals,
        "schedules": schedules,
    }


def write_atomic(path: Path, payload: dict) -> None:
    """임시 파일에 다 쓴 뒤 이름을 바꾼다. 화면이 반쯤 쓴 JSON을 읽는 일을 막는다."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.stem}_", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="gold View를 정적 대시보드용 JSON으로 내보내기")
    p.add_argument("--out", type=Path, default=DEFAULT_OUT, help=f"출력 파일 (기본 {DEFAULT_OUT})")
    p.add_argument("--history-out", type=Path, default=DEFAULT_HISTORY_OUT,
                   help=f"엑셀 다운로드용 이력 파일 (기본 {DEFAULT_HISTORY_OUT})")
    p.add_argument("--as-of", help="검증용 기준 시각 고정, 예: '2026-12-10 21:30+09'")
    args = p.parse_args(argv)

    with connect("reader") as conn:
        if args.as_of:
            conn.execute("SELECT set_config('portflow.as_of', %s, false)", (args.as_of,))
        payload = build_payload(conn)
        history = build_payload(conn, HISTORY_SQL)

    write_atomic(args.out, payload)
    write_atomic(args.history_out, history)
    print(f"[export] 기준 {payload['generated_at']}  스케줄 {len(payload['schedules'])}행, "
          f"부두 {len(payload['terminals'])}개 → {args.out}")
    print(f"[export] 이력(과거 {HISTORY_PAST} ~ 미래 {HISTORY_FUTURE}) "
          f"{len(history['schedules'])}행 → {args.history_out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
