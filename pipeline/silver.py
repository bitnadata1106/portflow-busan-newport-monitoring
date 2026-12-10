"""
Silver 표준화: bronze의 부두별 원본 행을 7개 부두 공통 규격(silver.berth_schedule)으로 바꾼다.

  bronze.raw_row ({원본 헤더: 원본 문자열})
     -> 헤더 이름 기준 매핑, 합쳐진 셀 분리, 날짜(KST)·숫자 변환
     -> call_key / vessel_voyage_key 생성, 검증(is_valid, error_msg)
     -> silver.berth_schedule (부두별 트랜잭션) + silver.load_log (부두별 결과)

설계 원칙
  - 위치가 아닌 "원본 헤더 이름"으로 매핑한다. 사이트가 컬럼 순서를 바꿔도 틀린 값이 들어가지 않는다.
  - 필수 컬럼이 사라지면 그 부두만 failed로 기록하고 다른 부두는 계속 처리한다.
  - 검증에 걸린 행도 버리지 않는다 (is_valid=false + 사유). 사용 여부는 gold가 정한다.
  - 공통 규격에 없는 원본 컬럼은 extra(jsonb)에 원본 값 그대로 보존한다.
  - 원본에 없는 값은 지어내지 않는다 (예: 2·3부두 상태값은 NULL, 시각으로 추정하지 않음).

코드 출처 (README의 코드 출처 표와 일치)
  - parse_workload / to_int / calc_eta_work_date / 검증 규칙
      : 팀 프로젝트 02_bronze_to_silver.ipynb (팀원 작성)
        * parse_workload는 isdigit 검사 때문에 음수(-4)가 사라지던 것을 정수 변환 시도로 수정
  - TERMINAL_SPECS : 팀원 COLUMN_MAP(위치 기반 col_1..)을 원본 헤더 이름 기반으로 다시 작성
  - 부두별 트랜잭션·실패 기록 패턴, connect / load_terminals : 본인 (step2)

실행 (프로젝트 루트에서)
  .venv/bin/python pipeline/silver.py --snapshot 20261210_18
"""
from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from psycopg.types.json import Jsonb

from bronze import KST, SNAPSHOT_PATTERN, Terminal, load_terminals
from db import connect

# 결측으로 볼 원본 값 (7부두 문자열 "null", 7부두 작업완료시간 "-")
MISSING_TOKENS = {"", "null", "-"}
STATUS_VALUES = {"PLANNED", "ARRIVED", "WORKING", "DEPARTED"}
WORK_DAY_START_HOUR = 6          # 운영일 기준: 오전 6시 (eta_work_date)

# 이 표준 필드가 원본에서 사라지면 그 부두는 failed (조용히 NULL로 채우지 않음)
REQUIRED_FIELDS = {"berth", "vessel_name", "eta", "etd", "mother_vessel"}

# 특수 처리(셀 하나 -> 여러 표준 필드)가 채우는 필드
SPECIAL_PROVIDES = {
    "voyage":        {"voyage_in", "voyage_out"},                   # '206N/207S'
    "_mv_voyage":    {"mother_vessel", "voyage_in", "voyage_out"},  # 'YONS-001/2026 (26200W/26201E)'
    "_vessel_route": {"vessel_name", "route"},                      # 'EDISON(ACSAE)'
    "_workload":     {"discharge", "loading", "shift"},             # '1,762 / 1,790 / 2,372'
}
DATETIME_FIELDS = ("eta", "etd", "closing", "source_updated_at")
INT_FIELDS = ("discharge", "loading", "shift")


def _norm(header: str) -> str:
    """헤더 비교용: 공백·줄바꿈을 모두 제거. '선명\\n(ROUTE)' -> '선명(ROUTE)'"""
    return re.sub(r"\s+", "", str(header))


# =============================================================================
# 1. 부두별 매핑 규칙 (키: 정규화한 원본 헤더 -> 표준 필드 또는 특수 처리)
# =============================================================================
@dataclass(frozen=True)
class Spec:
    columns: dict[str, str]
    known_extra: frozenset[str] = frozenset()   # extra로 보내는 게 정상인 컬럼 (경고 안 함)
    voyage_sep: str = "/"                       # 선사항차 구분자


_PNIT_HPNT_COLUMNS = {
    "선석": "berth", "선사": "carrier", "모선항차": "mother_vessel", "선사항차": "voyage",
    "선명": "vessel_name", "ROUTE": "route",
    "접안(예정)일시": "eta", "출항(예정)일시": "etd", "반입마감시한": "closing",
    "양하": "discharge", "적하": "loading", "Shift": "shift", "상태": "status_raw",
}

TERMINAL_SPECS: dict[str, Spec] = {
    "PNIT": Spec(_PNIT_HPNT_COLUMNS, frozenset({"AMP", "Head(Bridge)Stern"})),
    "PNC": Spec(
        {"선석": "berth", "운항선사": "carrier", "모선코드": "mother_vessel", "선사항차": "voyage",
         "모선명": "vessel_name", "항로": "route",
         "접안(예정)일시": "eta", "출항(예정)일시": "etd", "반입마감일시": "closing",
         "양하수량": "discharge", "선적수량": "loading", "Shift": "shift",
         "업데이트일시": "source_updated_at"},
        frozenset({"No.", "작업서류", "접안방향", "줄잡이업체"}),
    ),
    "HJNC": Spec(
        {"선석": "berth", "선사": "carrier", "모선항차": "mother_vessel", "선사항차": "voyage",
         "선박명": "vessel_name", "항로": "route",
         "입항일시": "eta", "출항일시": "etd", "반입마감일시": "closing",   # 입항일시 = ETA (현직자 확인)
         "양하": "discharge", "선적": "loading", "S/H": "shift"},
        frozenset({"No", "전배", "접안", "반입시작일시", "작업시작일시", "작업완료일시"}),
        voyage_sep="-",                                                    # '104E-104E'
    ),
    "HPNT": Spec(_PNIT_HPNT_COLUMNS, frozenset({"AMP", "반입시작일시"})),
    "BNCT": Spec(
        {"선석": "berth", "선사": "carrier",
         "모선항차(선사항차)Head(Bridge)Stern": "_mv_voyage", "선명(ROUTE)": "_vessel_route",
         "접안(예정)일시": "eta", "출항(예정)일시": "etd", "반입마감시한": "closing",
         "작업량양하/적하/Shift": "_workload", "상태": "status_raw"},
    ),
    "BCT": Spec(
        {"선석": "berth", "선사": "carrier", "모선/항차": "mother_vessel",
         "입항": "voyage_in", "출항": "voyage_out", "모선명": "vessel_name", "ROUTE": "route",
         "접안예정시간(ETB)": "eta", "출항예정시간(ETD)": "etd", "CCT": "closing",  # CCT = 반입마감 (현직자 확인)
         "양하": "discharge", "적하": "loading", "이적": "shift", "상태": "status_raw"},
        frozenset({"No", "검역", "전배TML", "줄잡이업체"}),
    ),
    "DGT": Spec(
        {"선석": "berth", "선사코드": "carrier", "모선항차(선사항차)": "_mv_voyage",
         "모선명": "vessel_name", "항로": "route",
         "접안예정일시": "eta", "출항예정일시": "etd", "반입마감시간": "closing",
         "작업량양하/적하/Shift": "_workload", "상태": "status_raw"},
        frozenset({"Head(Bridge)Stern", "반입시작시간", "작업시작시간", "작업완료시간"}),
    ),
}


class SilverError(Exception):
    """부두 단위로 정제를 중단해야 하는 오류 (헤더 변경, 키 중복 등)"""


def check_headers(spec: Spec, headers: list[str]) -> list[str]:
    """원본 헤더가 매핑 규칙과 맞는지 확인한다. 필수 필드가 빠지면 SilverError, 그 외는 경고 목록."""
    present = {_norm(h) for h in headers}
    missing = [h for h in spec.columns if h not in present]
    lost = set()
    for h in missing:
        target = spec.columns[h]
        lost |= SPECIAL_PROVIDES.get(target, {target})
    if lost & REQUIRED_FIELDS:
        raise SilverError(f"필수 헤더 없음: {', '.join(missing)} (사이트 형식 변경 확인 필요)")

    warnings = [f"매핑 헤더 없음(NULL로 처리): {h}" for h in missing]
    unknown = sorted(h for h in headers
                     if _norm(h) not in spec.columns and _norm(h) not in spec.known_extra)
    warnings += [f"새 컬럼은 extra에 보존: {h!r}" for h in unknown]
    return warnings


# =============================================================================
# 2. 값 변환
# =============================================================================
def clean(value) -> str | None:
    """앞뒤 공백 제거, 결측 표기('', 'null', '-')는 None."""
    if value is None:
        return None
    s = str(value).strip()
    return None if s.lower() in MISSING_TOKENS else s


_DT_RE = re.compile(
    r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})\s+(\d{1,2}):(\d{2})(?::(\d{2}))?"
)


def parse_kst(value: str) -> tuple[datetime | None, str | None]:
    """셀 앞부분의 날짜·시각을 KST로 해석. 반환: (시각, 뒤에 붙은 비고 문구)

    '2026/12/07 17:00' / '2026-12-07 17:00' / '2026.12.07 17:00' 모두 허용.
    원본은 한국 부두 사이트의 벽시계 시각이므로 KST를 붙인다 (UTC 변환 아님).
    읽지 못하면 ValueError.
    """
    m = _DT_RE.match(value)
    if not m:
        raise ValueError(value)
    y, mo, d, h, mi, sec = (int(g) if g else 0 for g in m.groups())
    dt = datetime(y, mo, d, h, mi, sec, tzinfo=KST)
    rest = " ".join(value[m.end():].split())
    return dt, (rest or None)


def to_int(val) -> int | None:
    """팀원 코드: 쉼표 제거 후 정수. 실패하면 None."""
    try:
        return int(str(val).strip().replace(",", ""))
    except (TypeError, ValueError):
        return None


def parse_workload(val: str):
    """팀원 코드 수정: '1,015 / 960 / 12' -> (1015, 960, 12)

    원래는 isdigit()로 검사해서 '-4' 같은 음수가 None이 됐다. 음수도 검증 대상이므로 보존한다.
    """
    parts = [p.strip() for p in re.split(r"\s*/\s*|／|｜|\|", str(val).strip()) if p.strip()]
    if len(parts) != 3:
        raise ValueError(val)
    nums = [to_int(p) for p in parts]
    if any(n is None for n in nums):
        raise ValueError(val)
    return tuple(nums)


def calc_eta_work_date(eta: datetime | None) -> date | None:
    """팀원 코드: ETA에서 6시간을 뺀 날짜 = 항만 운영일. 집계용 (키에는 쓰지 않음)."""
    return (eta - timedelta(hours=WORK_DAY_START_HOUR)).date() if eta else None


def split_voyage(value: str | None, sep: str) -> tuple[str | None, str | None]:
    """'206N/207S' -> ('206N', '207S'), 'null/033E' -> (None, '033E').
    구분자가 없으면 (값, None): 출항항차를 지어내지 않는다."""
    if value is None:
        return None, None
    if sep not in value:
        return value, None
    a, b = value.split(sep, 1)
    return clean(a), clean(b)


_MV_VOYAGE_RE = re.compile(r"^(?P<mv>[^\s(]*)\s*\((?P<voy>[^)]*)\)\s*(?P<rest>.*)$", re.S)
_VESSEL_ROUTE_RE = re.compile(r"^(?P<name>.*?)\s*\((?P<route>[^()]*)\)\s*$", re.S)


def norm_vessel_name(name: str | None) -> str | None:
    """대문자 + 연속 공백 1개로."""
    return " ".join(name.upper().split()) if name else None


def norm_mother_vessel(mv: str | None) -> str | None:
    """대문자 + 공백 전부 제거."""
    return re.sub(r"\s+", "", mv.upper()) if mv else None


# =============================================================================
# 3. 행 1개 표준화
# =============================================================================
@dataclass
class Row:
    values: dict = field(default_factory=dict)
    extra: dict = field(default_factory=dict)
    errors: list = field(default_factory=list)


def standardize_row(terminal_id: int, spec: Spec, raw: dict) -> Row:
    out = Row()
    v = out.values

    for header, raw_value in raw.items():
        target = spec.columns.get(_norm(header))
        if target is None:                       # 공통 규격에 없는 컬럼 -> 원본 그대로 보존
            out.extra[header] = raw_value
            continue
        val = clean(raw_value)
        if val is None:
            continue

        if target in DATETIME_FIELDS:
            try:
                v[target], note = parse_kst(val)
                if note:                         # 2부두: 날짜 뒤 '선적(반입)은 005항차 입니다.'
                    out.extra[f"비고:{header}"] = note
            except ValueError:
                out.errors.append(f"{target} 날짜 형식 오류({val!r})")
        elif target in INT_FIELDS:
            n = to_int(val)
            if n is None:
                out.errors.append(f"{target} 숫자 아님({val!r})")
            v[target] = n
        elif target == "voyage":
            v["voyage_in"], v["voyage_out"] = split_voyage(val, spec.voyage_sep)
        elif target == "_mv_voyage":             # 5·7부두: '모선항차 (입항/출항)' [+ H(B)S]
            m = _MV_VOYAGE_RE.match(val)
            if m:
                v["mother_vessel"] = clean(m["mv"])
                v["voyage_in"], v["voyage_out"] = split_voyage(clean(m["voy"]), "/")
                if clean(m["rest"]):
                    out.extra["Head (Bridge) Stern"] = m["rest"].strip()
            elif "(" not in val:
                v["mother_vessel"] = val
            else:
                out.errors.append(f"모선항차 셀 형식 오류({val!r})")
        elif target == "_vessel_route":          # 5부두: '선명(ROUTE)'
            m = _VESSEL_ROUTE_RE.match(val)
            if m:
                v["vessel_name"], v["route"] = clean(m["name"]), clean(m["route"])
            else:
                v["vessel_name"] = val
        elif target == "_workload":              # 5·7부두: '양하 / 적하 / Shift'
            try:
                v["discharge"], v["loading"], v["shift"] = parse_workload(val)
            except ValueError:
                out.errors.append(f"작업량 형식 오류({val!r})")
        else:
            v[target] = val

    # --- 정규화·파생 ---
    v["mother_vessel"] = norm_mother_vessel(v.get("mother_vessel"))
    v["vessel_name_norm"] = norm_vessel_name(v.get("vessel_name"))
    status_raw = v.get("status_raw")
    v["status"] = status_raw.upper() if status_raw and status_raw.upper() in STATUS_VALUES else None
    v["eta_work_date"] = calc_eta_work_date(v.get("eta"))

    # --- 키 (확정 규칙) ---
    mv, name = v["mother_vessel"], v["vessel_name_norm"]
    vin, vout = v.get("voyage_in"), v.get("voyage_out")
    voyage_part = f"{(vin or '').upper()}/{(vout or '').upper()}"
    if mv:
        v["call_key"], v["call_key_type"] = f"T{terminal_id}:{mv}", "terminal_call"
    elif name and (vin or vout):
        v["call_key"], v["call_key_type"] = f"V:{name}:{voyage_part}", "vessel_voyage"
    else:
        v["call_key"], v["call_key_type"] = None, "unidentified"
    v["vessel_voyage_key"] = f"{name}:{voyage_part}" if name else None

    # --- 검증 (팀원 규칙 재사용; 행은 버리지 않는다) ---
    errs = out.errors
    eta, etd, closing = v.get("eta"), v.get("etd"), v.get("closing")
    if not name:
        errs.append("선박명 없음")
    if eta is None and not any(e.startswith("eta ") for e in errs):
        errs.append("ETA 없음")
    if eta and etd and etd < eta:
        errs.append("ETD가 ETA보다 빠름")
    if eta and closing and closing > eta:
        errs.append("반입마감이 ETA보다 늦음")
    for col in INT_FIELDS:
        if v.get(col) is not None and v[col] < 0:
            errs.append(f"{col} 음수")
    if v["call_key"] is None:
        errs.append("기항 식별 불가(call_key 없음)")
    if status_raw and v["status"] is None:
        out.extra["경고:상태값"] = f"알 수 없는 상태값 {status_raw!r}"
    return out


# =============================================================================
# 4. 부두별 적재 (1부두 = 1트랜잭션)
# =============================================================================
INSERT_COLUMNS = [
    "snapshot_id", "terminal_id", "collected_at", "parsed_at", "source_file_name",
    "source_row_number", "row_hash",
    "mother_vessel", "voyage_in", "voyage_out", "vessel_name", "vessel_name_norm",
    "call_key", "call_key_type", "vessel_voyage_key",
    "berth", "carrier", "route", "eta", "etd", "closing", "eta_work_date",
    "discharge", "loading", "shift",
    "status_raw", "status", "source_updated_at",
    "is_valid", "error_msg", "extra",
]
INSERT_SQL = (
    f"INSERT INTO silver.berth_schedule ({', '.join(INSERT_COLUMNS)}) "
    f"VALUES ({', '.join('%(' + c + ')s' for c in INSERT_COLUMNS)})"
)
UPSERT_LOG_SQL = """
    INSERT INTO silver.load_log
        (snapshot_id, terminal_id, status, row_count, invalid_count, error_msg, parsed_at)
    VALUES (%s, %s, %s, %s, %s, %s, %s)
    ON CONFLICT (snapshot_id, terminal_id) DO UPDATE SET
        status = EXCLUDED.status, row_count = EXCLUDED.row_count,
        invalid_count = EXCLUDED.invalid_count, error_msg = EXCLUDED.error_msg,
        parsed_at = EXCLUDED.parsed_at
"""
DELETE_SQL = "DELETE FROM silver.berth_schedule WHERE snapshot_id = %s AND terminal_id = %s"


def build_rows(snapshot_id: str, t: Terminal, spec: Spec, file_rec: dict,
               raw_rows: list, parsed_at: datetime) -> list[dict]:
    rows = []
    for source_row_number, raw_data, row_hash in raw_rows:
        r = standardize_row(t.terminal_id, spec, raw_data)
        rec = {c: None for c in INSERT_COLUMNS}
        rec.update(r.values)
        rec.update(
            snapshot_id=snapshot_id, terminal_id=t.terminal_id,
            collected_at=file_rec["collected_at"], parsed_at=parsed_at,
            source_file_name=file_rec["source_file_name"],
            source_row_number=source_row_number, row_hash=row_hash,
            is_valid=not r.errors, error_msg=", ".join(r.errors) or None,
            extra=Jsonb(r.extra),
        )
        rows.append(rec)

    # 같은 부두·스냅샷에 같은 기항이 2번 = 이중 적재 같은 이상. 조용히 넘기지 않는다
    seen = {}
    for rec in rows:
        k = rec["call_key"]
        if k and k in seen:
            raise SilverError(f"call_key 중복: {k} (원본 {seen[k]}행, {rec['source_row_number']}행)")
        seen[k] = rec["source_row_number"]
    return rows


def _report(t: Terminal, status: str, rows=None, invalid=None, msg="") -> None:
    counts = f"{rows:>3}행  무효 {invalid}" if rows is not None else " " * 11
    print(f"  {t.display:<20} {counts}  {status}{('  ' + msg) if msg else ''}")


def load_one_terminal(conn, snapshot_id: str, t: Terminal, file_rec: dict | None,
                      parsed_at: datetime) -> bool:
    # bronze 단계에서 이미 실패한 부두: silver도 비우고 skipped로 기록
    if file_rec is None or file_rec["status"] != "success":
        msg = ("bronze 기록 없음" if file_rec is None
               else f"bronze 수집 실패: {file_rec['error_msg']}")
        with conn.transaction():
            conn.execute(DELETE_SQL, (snapshot_id, t.terminal_id))
            conn.execute(UPSERT_LOG_SQL, (snapshot_id, t.terminal_id, "skipped",
                                          None, None, msg, parsed_at))
        _report(t, "skipped", msg=msg)
        return False

    try:
        spec = TERMINAL_SPECS.get(t.operator_code)
        if spec is None:
            raise SilverError(f"매핑 규칙 없음: {t.operator_code}")
        raw_rows = conn.execute(
            "SELECT source_row_number, raw_data, row_hash FROM bronze.raw_row "
            "WHERE file_id = %s ORDER BY source_row_number", (file_rec["file_id"],),
        ).fetchall()
        headers = list(dict.fromkeys(h for _, raw, _ in raw_rows for h in raw))
        warnings = check_headers(spec, headers)
        rows = build_rows(snapshot_id, t, spec, file_rec, raw_rows, parsed_at)
        invalid = sum(not r["is_valid"] for r in rows)

        with conn.transaction():
            conn.execute(DELETE_SQL, (snapshot_id, t.terminal_id))
            with conn.cursor() as cur:
                cur.executemany(INSERT_SQL, rows)
            conn.execute(UPSERT_LOG_SQL, (snapshot_id, t.terminal_id, "success",
                                          len(rows), invalid, None, parsed_at))
    except Exception as e:  # noqa: BLE001 - 한 부두의 어떤 오류도 다른 부두를 멈추지 않게
        msg = f"{type(e).__name__}: {e}" if not isinstance(e, SilverError) else str(e)
        # 기존 silver 행은 지우지 않는다(정상 데이터 보존). 실패 사실만 기록
        with conn.transaction():
            conn.execute(UPSERT_LOG_SQL, (snapshot_id, t.terminal_id, "failed",
                                          None, None, msg, parsed_at))
        _report(t, "failed", msg=msg)
        return False

    _report(t, "success", len(rows), invalid)
    for w in warnings:
        print(f"      [경고] {w}")
    return True


# =============================================================================
# 5. 실행
# =============================================================================
def parse_args(argv=None):
    p = argparse.ArgumentParser(description="bronze 원본을 silver 공통 규격으로 정제")
    p.add_argument("--snapshot", required=True,
                   help="정제할 수집 배치 KST, YYYYMMDD_HH (예: 20261210_18)")
    args = p.parse_args(argv)
    if not SNAPSHOT_PATTERN.match(args.snapshot):
        p.error("--snapshot 형식은 YYYYMMDD_HH 입니다")
    return args


def main(argv=None) -> int:
    args = parse_args(argv)
    parsed_at = datetime.now(KST)

    with connect("etl") as conn:
        terminals = load_terminals(conn)
        cur = conn.execute(
            "SELECT terminal_id, file_id, status, error_msg, collected_at, source_file_name "
            "FROM bronze.raw_file WHERE snapshot_id = %s", (args.snapshot,),
        )
        cols = [d.name for d in cur.description]
        files = {r[0]: dict(zip(cols, r)) for r in cur.fetchall()}
        if not files:
            print(f"[silver] bronze에 스냅샷 {args.snapshot}이 없습니다. bronze.py를 먼저 실행하세요.")
            return 1

        print(f"[silver] snapshot={args.snapshot}")
        results = [load_one_terminal(conn, args.snapshot, t, files.get(t.terminal_id), parsed_at)
                   for t in terminals]
        total, invalid = conn.execute(
            "SELECT count(*), count(*) FILTER (WHERE NOT is_valid) "
            "FROM silver.berth_schedule WHERE snapshot_id = %s", (args.snapshot,),
        ).fetchone()

    print(f"[silver] 성공 {sum(results)}/{len(results)}개 부두, "
          f"이 스냅샷 silver {total}행 (무효 {invalid}행)")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
