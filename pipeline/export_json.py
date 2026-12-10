"""
JSON 내보내기: gold View를 읽어 정적 대시보드(docs/)가 쓸 JSON 파일을 만든다.

  gold.v_schedule_latest + gold.v_terminal_status  ->  docs/data/schedule.json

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

# 다음 수집 전까지 화면에 들어올 수 있는 배만 내보낸다 (오늘·내일 ETA).
# 오늘 ETA인 배는 이미 출항했어도 포함: '오늘 접안 예정' 카드가 gold.v_dashboard_summary와 같도록.
SCHEDULE_SQL = """
WITH t AS (
    SELECT gold.as_of() AS now_ts,
           (gold.as_of() AT TIME ZONE 'Asia/Seoul')::date AS today
)
SELECT l.terminal_id, l.vessel_name, l.berth, l.eta, l.etd, l.change_labels
FROM gold.v_schedule_latest l
CROSS JOIN t
WHERE l.eta IS NOT NULL
  AND (l.etd > t.now_ts OR (l.eta AT TIME ZONE 'Asia/Seoul')::date = t.today)
  AND l.eta < ((t.today + 2)::timestamp AT TIME ZONE 'Asia/Seoul')
ORDER BY l.terminal_id, l.eta
"""

TERMINAL_SQL = """
SELECT terminal_id, operator_code, terminal_label,
       last_success_collected_at, last_attempt_status
FROM gold.v_terminal_status
ORDER BY terminal_id
"""


def iso_kst(dt: datetime | None) -> str | None:
    """'2026-12-10T21:18:24+09:00' 형식 (초 단위, KST)."""
    return dt.astimezone(KST).isoformat(timespec="seconds") if dt else None


def build_payload(conn) -> dict:
    generated_at = conn.execute("SELECT gold.as_of()").fetchone()[0]
    terminals = [
        {
            "terminal_id": tid,
            "code": code,
            "label": label,
            "last_success_at": iso_kst(last_ok),
            "last_attempt_status": status,          # success / failed / skipped (오류 원문은 제외)
        }
        for tid, code, label, last_ok, status in conn.execute(TERMINAL_SQL).fetchall()
    ]
    schedules = [
        {
            "terminal_id": tid,
            "vessel_name": name,
            "vessel": berth,                        # 화면의 vessel 컬럼 = 선석
            "eta": iso_kst(eta),
            "etd": iso_kst(etd),
            "change_labels": labels or [],
        }
        for tid, name, berth, eta, etd, labels in conn.execute(SCHEDULE_SQL).fetchall()
    ]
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
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".schedule_", suffix=".json")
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
    p.add_argument("--as-of", help="검증용 기준 시각 고정, 예: '2026-12-10 21:30+09'")
    args = p.parse_args(argv)

    with connect("reader") as conn:
        if args.as_of:
            conn.execute("SELECT set_config('portflow.as_of', %s, false)", (args.as_of,))
        payload = build_payload(conn)

    write_atomic(args.out, payload)
    print(f"[export] 기준 {payload['generated_at']}  스케줄 {len(payload['schedules'])}행, "
          f"부두 {len(payload['terminals'])}개 → {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
