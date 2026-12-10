-- =============================================================================
-- 02_schemas_privileges.sql
-- 목적: 메달리온 계층 스키마 생성 + 역할별 권한 부여
--   ref    : 기준 정보 (부두 목록 등)
--   bronze : 원본 파일·행 보존
--   silver : 7개 부두 공통 규격 스케줄
--   gold   : 대시보드용 View
-- 실행: admin이 portflow DB에 접속해서 실행 (sql/setup_db.sh)
-- 소유자: 모든 스키마·테이블은 admin 소유. DDL(생성·변경·삭제)은 admin만 한다.
-- 재실행: 가능
-- =============================================================================

-- public 스키마에는 아무도 객체를 만들지 못하게 한다
REVOKE ALL ON SCHEMA public FROM PUBLIC;

CREATE SCHEMA IF NOT EXISTS ref;
CREATE SCHEMA IF NOT EXISTS bronze;
CREATE SCHEMA IF NOT EXISTS silver;
CREATE SCHEMA IF NOT EXISTS gold;

COMMENT ON SCHEMA ref    IS '기준 정보: 부두 목록 등';
COMMENT ON SCHEMA bronze IS '원본 보존: 수집 파일 기록과 원본 행(jsonb)';
COMMENT ON SCHEMA silver IS '정제: 7개 부두 공통 규격 스케줄';
COMMENT ON SCHEMA gold   IS '서비스: 대시보드·JSON 내보내기용 View';

-- DB 접속 권한 (00에서 PUBLIC 접속을 회수했으므로 필요한 역할에만 부여)
GRANT CONNECT ON DATABASE portflow TO portflow_etl, portflow_reader;

-- -----------------------------------------------------------------------------
-- portflow_etl: ref 조회, bronze·silver 데이터 읽기/쓰기 (CREATE 권한 없음 = DDL 불가)
-- -----------------------------------------------------------------------------
GRANT USAGE ON SCHEMA ref, bronze, silver TO portflow_etl;
GRANT SELECT ON ALL TABLES IN SCHEMA ref TO portflow_etl;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA bronze, silver TO portflow_etl;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA bronze, silver TO portflow_etl;

-- -----------------------------------------------------------------------------
-- portflow_reader: gold만 조회. bronze·silver는 볼 수 없다.
-- gold View는 소유자(admin) 권한으로 silver를 읽으므로 reader에게 silver 권한이 필요 없다.
-- -----------------------------------------------------------------------------
GRANT USAGE ON SCHEMA gold TO portflow_reader;
GRANT SELECT ON ALL TABLES IN SCHEMA gold TO portflow_reader;

-- -----------------------------------------------------------------------------
-- 기본 권한: admin이 "앞으로" 만들 테이블·시퀀스에도 위 권한이 자동 적용되게 한다
-- (GRANT ... ON ALL TABLES는 이미 있는 테이블에만 적용되기 때문)
-- -----------------------------------------------------------------------------
ALTER DEFAULT PRIVILEGES IN SCHEMA ref
    GRANT SELECT ON TABLES TO portflow_etl;
ALTER DEFAULT PRIVILEGES IN SCHEMA bronze, silver
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO portflow_etl;
ALTER DEFAULT PRIVILEGES IN SCHEMA bronze, silver
    GRANT USAGE, SELECT ON SEQUENCES TO portflow_etl;
ALTER DEFAULT PRIVILEGES IN SCHEMA gold
    GRANT SELECT ON TABLES TO portflow_reader;
