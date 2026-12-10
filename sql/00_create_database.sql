-- =============================================================================
-- 00_create_database.sql
-- 목적: PortFlow 전용 데이터베이스 생성
-- 실행: admin(superuser)이 postgres DB에 접속해서 실행 (sql/setup_db.sh)
-- 재실행: 가능 (이미 있으면 생성은 건너뛰고 설정만 다시 적용)
-- =============================================================================

-- CREATE DATABASE는 IF NOT EXISTS를 지원하지 않으므로,
-- "없을 때만 CREATE 문을 만들어 실행"하는 psql의 \gexec 방식을 쓴다.
SELECT 'CREATE DATABASE portflow ENCODING ''UTF8'''
WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = 'portflow')
\gexec

-- 모든 시각은 KST 기준으로 다룬다 (이 DB에 접속하는 세션의 기본 시간대)
ALTER DATABASE portflow SET timezone = 'Asia/Seoul';

-- 기본값은 "모든 역할(PUBLIC)이 접속 가능"이므로 회수하고,
-- 필요한 역할에만 02_schemas_privileges.sql에서 CONNECT를 준다 (최소 권한)
REVOKE CONNECT, TEMPORARY ON DATABASE portflow FROM PUBLIC;
