#!/usr/bin/env bash
# =============================================================================
# setup_db.sh : PortFlow DB 초기 구성 (재실행 가능)
#   1) portflow DB 생성  2) 역할 생성  3) 스키마·권한  4) ref·bronze 테이블  5) silver 테이블  6) gold View
# 실행: 프로젝트 루트에서  bash sql/setup_db.sh
# 접속: admin(superuser)으로 유닉스 소켓 접속 (pg_hba.conf의 peer 인증)
# 보안: .env의 비밀번호는 환경변수로만 전달하고 화면·명령줄 인자에 남기지 않는다
# =============================================================================
set -euo pipefail

cd "$(dirname "$0")/.."

PG_BIN="${PG_BIN:-/opt/homebrew/opt/postgresql@17/bin}"

if [[ ! -f .env ]]; then
    echo "[오류] .env 파일이 없습니다. .env.example을 복사해 값을 채우세요." >&2
    exit 1
fi

# .env의 값을 환경변수로 내보낸다 (psql의 \getenv가 읽음)
set -a
source .env
set +a

# -X: ~/.psqlrc 무시, -q: 조용히, ON_ERROR_STOP: 오류 시 즉시 중단
PSQL=("$PG_BIN/psql" -X -q -v ON_ERROR_STOP=1)

echo "[1/6] 데이터베이스 생성"
"${PSQL[@]}" -d postgres -f sql/00_create_database.sql
echo "[2/6] 역할 생성"
"${PSQL[@]}" -d postgres -f sql/01_roles.sql
echo "[3/6] 스키마·권한"
"${PSQL[@]}" -d "$PG_DB" -f sql/02_schemas_privileges.sql
echo "[4/6] ref·bronze 테이블"
"${PSQL[@]}" -d "$PG_DB" -f sql/03_ref_bronze_tables.sql
echo "[5/6] silver 테이블"
"${PSQL[@]}" -d "$PG_DB" -f sql/04_silver_tables.sql
echo "[6/6] gold View"
"${PSQL[@]}" -d "$PG_DB" -f sql/05_gold_views.sql
echo "완료"
