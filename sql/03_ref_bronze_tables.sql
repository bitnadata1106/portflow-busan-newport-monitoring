-- =============================================================================
-- 03_ref_bronze_tables.sql
-- 목적: 부두 기준 정보(ref) + 원본 보존 계층(bronze) 테이블 생성
-- 실행: admin이 portflow DB에 접속해서 실행 (sql/setup_db.sh)
-- 재실행: 가능 (테이블이 있으면 건너뛰고, 기준 데이터는 최신 값으로 갱신)
-- =============================================================================

-- -----------------------------------------------------------------------------
-- ref.terminal : 부두 기준 정보
-- 파이썬 코드에 하드코딩하던 "파일명 → 부두 번호" 매핑을 데이터로 관리한다
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS ref.terminal (
    terminal_id      smallint PRIMARY KEY CHECK (terminal_id BETWEEN 1 AND 7),
    operator_code    text NOT NULL UNIQUE,   -- 운영사 약칭 (PNIT 등)
    terminal_label   text NOT NULL UNIQUE,   -- 화면 표시명 (신항1부두 등)
    file_name_prefix text NOT NULL UNIQUE,   -- 수집 파일명 접두어로 부두를 식별
    note             text
);

COMMENT ON TABLE  ref.terminal                  IS '부산신항 7개 부두 기준 정보';
COMMENT ON COLUMN ref.terminal.operator_code    IS '운영사 약칭';
COMMENT ON COLUMN ref.terminal.terminal_label   IS '화면 표시명';
COMMENT ON COLUMN ref.terminal.file_name_prefix IS '수집 파일명 접두어 (예: PNIT_1부두.xls → PNIT)';

-- step8: 자동 수집 여부 (이미 만든 DB에도 붙도록 ADD COLUMN IF NOT EXISTS)
-- BNCT는 robots.txt가 자동 접근을 거부(Disallow: /)하므로 자동 수집하지 않는다 (수동 파일은 적재 가능)
ALTER TABLE ref.terminal ADD COLUMN IF NOT EXISTS auto_collect boolean NOT NULL DEFAULT true;
COMMENT ON COLUMN ref.terminal.auto_collect IS
    '1시간 주기 자동 수집 대상 여부 (false: 사이트 정책상 제외, 수동 파일만 적재)';

INSERT INTO ref.terminal (terminal_id, operator_code, terminal_label, file_name_prefix, auto_collect) VALUES
    (1, 'PNIT', '신항1부두', 'PNIT', true),
    (2, 'PNC',  '신항2부두', 'PNC',  true),
    (3, 'HJNC', '신항3부두', 'HJNC', true),
    (4, 'HPNT', '신항4부두', 'HPNT', true),
    (5, 'BNCT', '신항5부두', 'BNCT', false),
    (6, 'BCT',  '신항6부두', 'BCT',  true),
    (7, 'DGT',  '신항7부두', 'DGT',  true)
ON CONFLICT (terminal_id) DO UPDATE
    SET operator_code    = EXCLUDED.operator_code,
        terminal_label   = EXCLUDED.terminal_label,
        file_name_prefix = EXCLUDED.file_name_prefix,
        auto_collect     = EXCLUDED.auto_collect;

-- -----------------------------------------------------------------------------
-- bronze.raw_file : 수집 파일 단위 기록 (스냅샷 × 부두당 1행)
-- 성공·실패를 모두 기록해서 "어느 부두가 언제 마지막으로 수집됐는지"를 알 수 있게 한다
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS bronze.raw_file (
    file_id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    snapshot_id      text        NOT NULL CHECK (snapshot_id ~ '^\d{8}_\d{2}$'),
    terminal_id      smallint    NOT NULL REFERENCES ref.terminal (terminal_id),
    collected_at     timestamptz NOT NULL,
    loaded_at        timestamptz NOT NULL DEFAULT now(),
    source_file_name text        NOT NULL,
    file_hash        text,
    detected_format  text        CHECK (detected_format IN ('xlsx', 'html', 'xml')),
    header_row_index integer,
    row_count        integer     CHECK (row_count >= 0),
    status           text        NOT NULL CHECK (status IN ('success', 'failed')),
    error_msg        text,
    -- 같은 스냅샷·부두는 1건만: 이중 적재를 DB가 막는다 (재적재는 삭제 후 INSERT)
    CONSTRAINT uq_raw_file_snapshot_terminal UNIQUE (snapshot_id, terminal_id),
    -- 실패면 사유가 반드시 있어야 한다
    CONSTRAINT ck_raw_file_failed_has_msg CHECK (status = 'success' OR error_msg IS NOT NULL)
);

COMMENT ON TABLE  bronze.raw_file                  IS '수집 파일 단위 기록 (스냅샷 × 부두당 1행, 성공·실패 모두)';
COMMENT ON COLUMN bronze.raw_file.snapshot_id      IS '수집 배치 시각 KST, YYYYMMDD_HH';
COMMENT ON COLUMN bronze.raw_file.collected_at     IS '원본 파일을 부두 사이트에서 받은 시각';
COMMENT ON COLUMN bronze.raw_file.loaded_at        IS 'DB에 적재한 시각';
COMMENT ON COLUMN bronze.raw_file.file_hash        IS '원본 파일 바이트의 md5';
COMMENT ON COLUMN bronze.raw_file.detected_format  IS '파일 내용으로 판별한 실제 형식 (확장자와 다를 수 있음)';
COMMENT ON COLUMN bronze.raw_file.header_row_index IS '헤더로 탐지된 행 번호 (0부터)';

-- 부두별 최신 수집 조회용 (대시보드의 "마지막 수집 시각")
CREATE INDEX IF NOT EXISTS ix_raw_file_terminal_collected
    ON bronze.raw_file (terminal_id, collected_at DESC);

-- -----------------------------------------------------------------------------
-- bronze.raw_row : 원본 행 보존 (원본 헤더명 → 원본 값을 jsonb로 그대로)
-- 부두마다 컬럼 구성이 달라서 공통 컬럼을 두지 않는다. 표준화는 silver에서 한다.
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS bronze.raw_row (
    file_id           bigint  NOT NULL REFERENCES bronze.raw_file (file_id) ON DELETE CASCADE,
    source_row_number integer NOT NULL CHECK (source_row_number >= 1),
    raw_data          jsonb   NOT NULL,
    row_hash          text    NOT NULL,
    PRIMARY KEY (file_id, source_row_number)
);

COMMENT ON TABLE  bronze.raw_row                   IS '원본 행 보존 (헤더명: 값 jsonb)';
COMMENT ON COLUMN bronze.raw_row.source_row_number IS '헤더 다음 행부터 1로 시작하는 데이터 행 번호';
COMMENT ON COLUMN bronze.raw_row.raw_data          IS '{원본 헤더명: 원본 값} 그대로';
COMMENT ON COLUMN bronze.raw_row.row_hash          IS 'raw_data의 md5 (행 내용 변경 감지용)';
