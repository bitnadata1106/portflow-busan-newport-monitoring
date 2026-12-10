"""
Bronze 적재기: 7개 부두 원본 스케줄 파일을 "값을 바꾸지 않고" bronze에 적재한다.

  원본 파일 1개  ->  bronze.raw_file 1행 (수집 기록: 성공/실패, 해시, 행 수)
  원본 데이터 행 ->  bronze.raw_row N행 ({원본 헤더명: 원본 값} jsonb)

표준화(컬럼 매핑, 날짜·숫자 변환, 키 생성)는 하지 않는다. 그건 silver의 일이다.

코드 출처 (README의 코드 출처 표와 일치)
  - read_raw_table / read_nexacro_xml / apply_header
      : 팀 프로젝트 01_azureblob_to_bronze.ipynb (본인 작성)을 로컬용으로 수정
        * Azure Blob 복사 함수 삭제, 확장자 대신 파일 내용으로 형식 판별
        * HTML은 pd.read_html 대신 lxml로 셀 텍스트를 그대로 읽음 (숫자 변환 방지)
        * 부두별 고정 헤더 규칙(TERMINAL_HEADER_RULES) 대신 '선석' 행 자동 탐지
  - make_row_hash : 팀 프로젝트 02_bronze_to_silver.ipynb (팀원 작성) 규칙 그대로

실행 (프로젝트 루트에서)
  .venv/bin/python pipeline/bronze.py --input original_data_202612 --snapshot 20261210_18
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import warnings
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import openpyxl
import pandas as pd
from lxml import html as lxml_html
from psycopg.types.json import Jsonb

from db import connect

KST = ZoneInfo("Asia/Seoul")
HEADER_MARKER = "선석"       # 7개 부두 헤더에 공통으로 있는 컬럼명
HEADER_SEARCH_ROWS = 5       # 헤더를 찾을 상위 행 수
SNAPSHOT_PATTERN = re.compile(r"^\d{8}_\d{2}$")

# openpyxl이 스타일 정보 없는 xlsx에서 내는 경고 (데이터와 무관)
warnings.filterwarnings("ignore", message="Workbook contains no default style")


# =============================================================================
# 1. 파일 읽기
# =============================================================================
def detect_format(data: bytes) -> str:
    """파일 내용(앞부분)으로 실제 형식을 판별한다. 확장자는 믿지 않는다.

    예) 1·2·4부두의 .xls는 실제로 HTML이고, 6부두는 xml에서 xlsx로 바뀌었다.
    """
    if data[:2] == b"PK":                      # xlsx = zip 압축 파일
        return "xlsx"
    if data[:4] == b"\xd0\xcf\x11\xe0":        # 진짜 구형 바이너리 xls (OLE)
        raise ValueError("구형 바이너리 xls 형식은 지원하지 않습니다 (형식 변경 확인 필요)")
    head = data[:8192].lower()
    if b"nexacroplatform" in head:             # Nexacro 데이터셋 XML
        return "xml"
    if b"<table" in data.lower():
        return "html"
    raise ValueError("알 수 없는 파일 형식입니다 (xlsx/html/xml 아님)")


def decode_html(data: bytes) -> str:
    """[본인 코드 재사용] 잘못 표기된 인코딩(udf-8) 보정 후 utf-8, 실패 시 cp949로 디코딩."""
    content = data.replace(b"udf-8", b"utf-8").replace(b"UDF-8", b"UTF-8")
    try:
        return content.decode("utf-8")
    except UnicodeDecodeError:
        return content.decode("cp949", errors="replace")


def _cell_text(value) -> str | None:
    """셀 값을 문자열로. 앞뒤 공백만 제거하고 빈 값은 None. 그 외 변환은 하지 않는다."""
    if value is None:
        return None
    if isinstance(value, datetime):            # 엑셀 날짜 셀인 경우 (현재 원본은 모두 텍스트)
        text = value.strftime("%Y-%m-%d %H:%M:%S")
    elif isinstance(value, float) and value.is_integer():
        text = str(int(value))                 # 엑셀 숫자 셀 271.0 -> "271" (표시값과 동일)
    else:
        text = str(value)
    text = text.strip()
    return text or None


def read_html_rows(text: str) -> list[list[str | None]]:
    """HTML 표의 모든 행을 셀 텍스트 그대로 읽는다.

    pd.read_html은 숫자를 정수로 바꾸고("1717" -> 1717) 쉼표를 지우며 <th>를 컬럼으로
    올려버리므로, Bronze 원본 보존 원칙에 맞지 않아 lxml로 직접 읽는다.
    """
    doc = lxml_html.fromstring(text)
    tables = doc.xpath("//table")
    if not tables:
        raise ValueError("HTML에서 표(<table>)를 찾지 못했습니다")
    rows = []
    for tr in tables[0].xpath(".//tr"):        # 기존 코드와 같이 첫 번째 표 사용
        cells = tr.xpath("./th|./td")
        for c in cells:                        # 병합 셀이 생기면 컬럼이 밀리므로 실패 처리
            if int(c.get("colspan", 1) or 1) > 1 or int(c.get("rowspan", 1) or 1) > 1:
                raise ValueError("병합 셀(colspan/rowspan)이 있습니다 (형식 변경 확인 필요)")
        rows.append([_cell_text(c.text_content()) for c in cells])
    return rows


def read_xlsx_rows(path: Path) -> list[list[str | None]]:
    """첫 번째 시트의 셀 값을 그대로 읽는다.

    read_only=True를 쓰지 않는 이유: read_only 모드는 파일에 저장된 시트 크기(dimension)를
    믿는데, 3부두(HJNC) 파일은 이 값이 'A1'로 잘못 저장되어 있어 1행만 읽힌다.
    파일이 수십 KB라 일반 모드로 실제 셀을 모두 읽어도 부담이 없다.
    """
    wb = openpyxl.load_workbook(path, read_only=False, data_only=True)
    try:
        ws = wb.worksheets[0]
        return [[_cell_text(v) for v in row] for row in ws.iter_rows(values_only=True)]
    finally:
        wb.close()


def read_nexacro_xml(local_path) -> pd.DataFrame:
    """[본인 코드 그대로 재사용] Nexacro Platform 데이터셋 XML 전용 파서.
    ColumnInfo에서 컬럼 순서를 먼저 확정한 뒤, 그 순서대로 Row를 채운다.
    -> 특정 행에 일부 Col 태그가 비어 있어도(예: 옵션값 없음) 컬럼이 밀리지 않는다.
    (6부두는 2026-12 기준 xlsx로 바뀌었지만 형식이 되돌아갈 경우를 대비해 유지)
    """
    tree = ET.parse(local_path)
    root = tree.getroot()

    def clean(tag):
        return tag.split("}")[-1]

    # 1) ColumnInfo에서 컬럼 순서 확정
    column_order = []
    for elem in root.iter():
        if clean(elem.tag) == "ColumnInfo":
            for col in elem:
                if clean(col.tag) == "Column":
                    col_id = col.attrib.get("id")
                    if col_id:
                        column_order.append(col_id)
            break  # 첫 ColumnInfo만 사용 (Dataset이 여러 개일 경우 대비)

    if not column_order:
        raise ValueError("ColumnInfo에서 컬럼 정의를 찾지 못했습니다.")

    # 2) Row 단위로 값 채우기 (컬럼 순서 고정)
    rows = []
    for elem in root.iter():
        if clean(elem.tag) == "Row":
            row = {col_id: None for col_id in column_order}
            for child in elem:
                col_id = child.attrib.get("id")
                if col_id in row:
                    row[col_id] = child.text
            rows.append(row)

    # 3) 컬럼 순서를 명시적으로 지정해 DataFrame 생성
    df = pd.DataFrame(rows, columns=column_order)
    return df


def read_raw_table(path: Path, fmt: str) -> pd.DataFrame:
    """[본인 코드 재사용·수정] 형식별로 읽어 '헤더 처리 없는' 문자열 표를 반환한다.

    반환 DataFrame의 컬럼은 0, 1, 2 ... 이고 헤더 행도 데이터 행처럼 들어 있다.
    xml은 ColumnInfo의 컬럼 id를 0행에 넣어 같은 모양으로 맞춘다.
    """
    if fmt == "xlsx":
        rows = read_xlsx_rows(path)
    elif fmt == "html":
        rows = read_html_rows(decode_html(path.read_bytes()))
    elif fmt == "xml":
        df = read_nexacro_xml(path)
        rows = [list(df.columns)] + [[_cell_text(v) for v in r] for r in df.itertuples(index=False)]
    else:
        raise ValueError(f"지원하지 않는 형식: {fmt}")
    if not rows:
        raise ValueError("파일에 행이 없습니다")
    return pd.DataFrame(rows, dtype=object)    # 길이가 다른 행은 None으로 채워짐


# =============================================================================
# 2. 헤더 처리
# =============================================================================
def _norm(value) -> str:
    return re.sub(r"\s+", "", str(value)) if value is not None else ""


def find_header_row(raw: pd.DataFrame, fmt: str) -> int:
    """헤더 행 번호(0부터)를 찾는다.

    기존 코드는 부두별 고정 규칙(1행/2행/헤더 없음)을 썼지만 부두 사이트 형식이
    바뀌면 조용히 틀린 값이 들어간다. 그래서 '선석' 셀이 있는 행을 헤더로 찾고,
    못 찾으면 오류를 내서 해당 부두를 실패로 기록한다.
    """
    if fmt == "xml":                           # xml은 ColumnInfo가 곧 헤더 (0행에 넣어둠)
        return 0
    for i in range(min(HEADER_SEARCH_ROWS, len(raw))):
        if any(_norm(v) == HEADER_MARKER for v in raw.iloc[i]):
            return i
    raise ValueError(f"상위 {HEADER_SEARCH_ROWS}행에서 헤더('{HEADER_MARKER}' 셀)를 찾지 못했습니다")


def apply_header(raw: pd.DataFrame, header_idx: int) -> tuple[list[str], list[tuple[int, dict]]]:
    """[본인 apply_header_rule의 header_row 모드 재사용] 헤더 다음 행부터 데이터로 만든다.

    - 헤더명은 원본 그대로 보존 (줄바꿈·괄호 포함). 정규화는 silver에서 한다.
    - 같은 헤더명이 또 나오면 '_2', '_3' 접미어 (jsonb 키가 덮어써지지 않게)
    - 헤더가 빈 칸이면 'col_N'
    - 모든 값이 빈 행은 제외. 행 번호는 원본 위치를 유지 (헤더 다음 행 = 1)
    """
    header_values = raw.iloc[header_idx].tolist()
    names: list[str] = []
    seen: dict[str, int] = {}
    for j, h in enumerate(header_values):
        base = h if h is not None else f"col_{j + 1}"
        seen[base] = seen.get(base, 0) + 1
        names.append(base if seen[base] == 1 else f"{base}_{seen[base]}")

    records = []
    for offset, values in enumerate(raw.iloc[header_idx + 1:].itertuples(index=False), start=1):
        row = {name: _cell_text(v) for name, v in zip(names, values)}
        if any(v is not None for v in row.values()):
            records.append((offset, row))
    return names, records


def make_row_hash(row_dict: dict) -> str:
    """[팀원 코드 재사용] 행 내용의 md5. 키 순서를 정렬해 같은 내용이면 같은 해시."""
    row_str = json.dumps(row_dict, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.md5(row_str.encode()).hexdigest()


# =============================================================================
# 3. 파일 1개 파싱 (DB와 무관, 단독 테스트 가능)
# =============================================================================
@dataclass
class ParsedFile:
    fmt: str
    header_idx: int
    headers: list[str]
    records: list[tuple[int, dict]] = field(default_factory=list)
    file_hash: str = ""


def parse_file(path: Path) -> ParsedFile:
    data = path.read_bytes()
    fmt = detect_format(data)
    raw = read_raw_table(path, fmt)
    header_idx = find_header_row(raw, fmt)
    headers, records = apply_header(raw, header_idx)
    return ParsedFile(fmt, header_idx, headers, records, hashlib.md5(data).hexdigest())


# =============================================================================
# 4. 부두 매핑 + DB 적재
# =============================================================================
@dataclass
class Terminal:
    terminal_id: int
    operator_code: str
    label: str
    prefix: str

    @property
    def display(self) -> str:
        return f"{self.label} ({self.operator_code})"


def load_terminals(conn) -> list[Terminal]:
    """부두 기준 정보를 DB(ref.terminal)에서 읽는다. 매핑을 코드에 하드코딩하지 않는다."""
    rows = conn.execute(
        "SELECT terminal_id, operator_code, terminal_label, file_name_prefix "
        "FROM ref.terminal ORDER BY terminal_id"
    ).fetchall()
    return [Terminal(*r) for r in rows]


def match_terminal(file_name: str, terminals: list[Terminal]) -> Terminal | None:
    """파일명의 첫 '_' 앞부분이 접두어와 정확히 같은 부두. (PNIT_1부두.xls -> PNIT)

    startswith가 아니라 정확 일치라서 BCT와 BNCT처럼 비슷한 이름이 섞이지 않는다.
    """
    token = file_name.split("_", 1)[0].upper()
    return next((t for t in terminals if t.prefix.upper() == token), None)


def _file_collected_at(path: Path | None) -> datetime:
    """원본을 받은 시각 = 파일 수정 시각(KST). 파일이 없으면 현재 시각."""
    if path is None:
        return datetime.now(KST)
    return datetime.fromtimestamp(path.stat().st_mtime, tz=KST)


def _existing_status(conn, snapshot_id: str, terminal_id: int) -> str | None:
    row = conn.execute(
        "SELECT status FROM bronze.raw_file WHERE snapshot_id = %s AND terminal_id = %s FOR UPDATE",
        (snapshot_id, terminal_id),
    ).fetchone()
    return row[0] if row else None


def save_success(conn, snapshot_id: str, terminal: Terminal, path: Path, parsed: ParsedFile) -> None:
    """부두 1개 성공 적재: 기존 기록 삭제 -> raw_file 1행 -> raw_row N행 (한 트랜잭션)."""
    with conn.transaction():
        conn.execute(
            "DELETE FROM bronze.raw_file WHERE snapshot_id = %s AND terminal_id = %s",
            (snapshot_id, terminal.terminal_id),
        )  # ON DELETE CASCADE로 raw_row도 함께 삭제
        file_id = conn.execute(
            """
            INSERT INTO bronze.raw_file
                (snapshot_id, terminal_id, collected_at, source_file_name, file_hash,
                 detected_format, header_row_index, row_count, status)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'success')
            RETURNING file_id
            """,
            (snapshot_id, terminal.terminal_id, _file_collected_at(path), path.name,
             parsed.file_hash, parsed.fmt, parsed.header_idx, len(parsed.records)),
        ).fetchone()[0]
        with conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO bronze.raw_row (file_id, source_row_number, raw_data, row_hash) "
                "VALUES (%s, %s, %s, %s)",
                [(file_id, n, Jsonb(row), make_row_hash(row)) for n, row in parsed.records],
            )


def save_failure(conn, snapshot_id: str, terminal: Terminal, path: Path | None,
                 error_msg: str, fmt: str | None = None, source_name: str = "(파일 없음)") -> str:
    """부두 1개 실패 기록. 같은 스냅샷에 이미 성공 기록이 있으면 덮어쓰지 않고 보존한다.

    반환: 'failed' (실패 기록함) 또는 'kept' (기존 성공 보존)
    """
    with conn.transaction():
        if _existing_status(conn, snapshot_id, terminal.terminal_id) == "success":
            return "kept"
        conn.execute(
            "DELETE FROM bronze.raw_file WHERE snapshot_id = %s AND terminal_id = %s",
            (snapshot_id, terminal.terminal_id),
        )
        conn.execute(
            """
            INSERT INTO bronze.raw_file
                (snapshot_id, terminal_id, collected_at, source_file_name,
                 file_hash, detected_format, status, error_msg)
            VALUES (%s, %s, %s, %s, %s, %s, 'failed', %s)
            """,
            (snapshot_id, terminal.terminal_id, _file_collected_at(path),
             path.name if path else source_name,
             hashlib.md5(path.read_bytes()).hexdigest() if path else None,
             fmt, error_msg[:1000]),
        )
    return "failed"


def load_one_terminal(conn, snapshot_id: str, terminal: Terminal, files: list[Path]) -> bool:
    """부두 1개 처리. 다른 부두와 독립적으로 성공/실패한다. 반환: 성공 여부."""
    if not files:
        status, msg = save_failure(conn, snapshot_id, terminal, None, "파일 없음"), "파일 없음"
        _report(terminal, status, msg=msg)
        return False
    if len(files) > 1:
        names = ", ".join(p.name for p in files)
        msg = f"파일 중복: {names}"
        status = save_failure(conn, snapshot_id, terminal, None, msg, source_name="(파일 중복)")
        _report(terminal, status, msg=msg)
        return False

    path = files[0]
    fmt = None
    try:
        fmt = detect_format(path.read_bytes())
        parsed = parse_file(path)
        save_success(conn, snapshot_id, terminal, path, parsed)
    except Exception as e:  # 이 부두만 실패 처리하고 다음 부두로 계속
        msg = f"{type(e).__name__}: {e}"
        _report(terminal, save_failure(conn, snapshot_id, terminal, path, msg, fmt), fmt=fmt, msg=msg)
        return False

    _report(terminal, "success", fmt=parsed.fmt, header_idx=parsed.header_idx, rows=len(parsed.records))
    return True


def _report(terminal: Terminal, status: str, fmt=None, header_idx=None, rows=None, msg="") -> None:
    labels = {"success": "success", "failed": "FAILED", "kept": "FAILED (기존 성공 기록 보존)"}
    hdr = f"헤더 {header_idx}행" if header_idx is not None else "-"
    cnt = f"{rows:>3}행" if rows is not None else "  -"
    print(f"  {terminal.display:<18} {fmt or '-':<5} {hdr:<7} {cnt}  {labels[status]}"
          + (f"  | {msg}" if msg else ""))


# =============================================================================
# 5. 실행
# =============================================================================
def parse_args(argv=None):
    p = argparse.ArgumentParser(description="부두 원본 스케줄 파일을 bronze에 적재")
    p.add_argument("--input", required=True, type=Path, help="원본 파일 폴더")
    p.add_argument("--snapshot", required=True,
                   help="수집 배치 시각 KST, YYYYMMDD_HH (예: 20261210_18)")
    args = p.parse_args(argv)
    if not SNAPSHOT_PATTERN.match(args.snapshot):
        p.error("--snapshot 형식은 YYYYMMDD_HH 입니다")
    try:
        datetime.strptime(args.snapshot, "%Y%m%d_%H")
    except ValueError:
        p.error(f"--snapshot이 올바른 날짜·시각이 아닙니다: {args.snapshot}")
    if not args.input.is_dir():
        p.error(f"폴더가 없습니다: {args.input}")
    return args


def main(argv=None) -> int:
    args = parse_args(argv)
    files = sorted(p for p in args.input.iterdir() if p.is_file() and not p.name.startswith("."))

    with connect("etl") as conn:
        terminals = load_terminals(conn)
        by_terminal: dict[int, list[Path]] = {t.terminal_id: [] for t in terminals}
        unknown = []
        for path in files:
            t = match_terminal(path.name, terminals)
            (by_terminal[t.terminal_id] if t else unknown).append(path)

        print(f"[bronze] snapshot={args.snapshot}  input={args.input}  파일 {len(files)}개")
        results = [load_one_terminal(conn, args.snapshot, t, by_terminal[t.terminal_id])
                   for t in terminals]

        total = conn.execute(
            "SELECT count(*) FROM bronze.raw_row r JOIN bronze.raw_file f USING (file_id) "
            "WHERE f.snapshot_id = %s", (args.snapshot,),
        ).fetchone()[0]

    for path in unknown:
        print(f"  [경고] 부두를 알 수 없는 파일은 건너뜀: {path.name}")
    print(f"[bronze] 성공 {sum(results)}/{len(results)}개 부두, 이 스냅샷 원본 행 {total}행")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
