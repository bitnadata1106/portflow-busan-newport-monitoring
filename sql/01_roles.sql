-- =============================================================================
-- 01_roles.sql
-- 목적: 파이프라인/조회용 로그인 역할 2개 생성 (최소 권한)
--   portflow_etl    : bronze·silver 적재 (데이터 쓰기만, 테이블 생성·삭제 불가)
--   portflow_reader : gold View 조회 전용 (JSON 내보내기, DBeaver 조회)
-- 실행: admin이 postgres DB에 접속해서 실행 (sql/setup_db.sh)
-- 보안: 비밀번호는 이 파일에 쓰지 않는다. setup_db.sh가 .env를 환경변수로 읽고,
--       psql의 \getenv로 가져온다. 명령줄 인자로도 넘기지 않는다.
-- 재실행: 가능 (역할이 있으면 생성은 건너뛰고 속성·비밀번호만 다시 적용)
-- =============================================================================

\getenv etl_pw PG_ETL_PASSWORD
\getenv reader_pw PG_READER_PASSWORD

\if :{?etl_pw}
\else
    \echo '[오류] PG_ETL_PASSWORD 환경변수가 없습니다. .env를 확인하세요.'
    \quit
\endif
\if :{?reader_pw}
\else
    \echo '[오류] PG_READER_PASSWORD 환경변수가 없습니다. .env를 확인하세요.'
    \quit
\endif

-- 역할 생성 (없을 때만)
SELECT 'CREATE ROLE portflow_etl LOGIN'
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'portflow_etl')
\gexec
SELECT 'CREATE ROLE portflow_reader LOGIN'
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'portflow_reader')
\gexec

-- 속성과 비밀번호 적용: 관리 권한(SUPERUSER, CREATEDB, CREATEROLE)은 명시적으로 없음
-- 비밀번호는 서버 설정(password_encryption = scram-sha-256)에 따라 해시로 저장된다
ALTER ROLE portflow_etl    WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT PASSWORD :'etl_pw';
ALTER ROLE portflow_reader WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT PASSWORD :'reader_pw';
