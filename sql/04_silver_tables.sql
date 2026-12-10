-- =============================================================================
-- 04_silver_tables.sql
-- 목적: 7개 부두 공통 규격 스케줄 테이블(silver.berth_schedule)과
--       부두별 정제 결과 기록(silver.load_log) 생성
-- 실행: admin이 portflow DB에 접속해서 실행 (sql/setup_db.sh)
-- 재실행: 가능 (이미 있으면 건너뜀)
-- 권한: 02의 ALTER DEFAULT PRIVILEGES로 portflow_etl에 DML이 자동 부여됨
-- =============================================================================

-- -----------------------------------------------------------------------------
-- 1) silver.berth_schedule : 1행 = 스냅샷 1개 안의 선박 기항 1건
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS silver.berth_schedule (
    -- 수집 메타 (bronze.raw_file / raw_row에서 복사)
    snapshot_id        text        NOT NULL CHECK (snapshot_id ~ '^\d{8}_\d{2}$'),
    terminal_id        smallint    NOT NULL REFERENCES ref.terminal (terminal_id),
    collected_at       timestamptz NOT NULL,
    parsed_at          timestamptz NOT NULL DEFAULT now(),
    source_file_name   text        NOT NULL,
    source_row_number  integer     NOT NULL CHECK (source_row_number >= 1),
    row_hash           text        NOT NULL,

    -- 식별
    mother_vessel      text,
    voyage_in          text,
    voyage_out         text,
    vessel_name        text,
    vessel_name_norm   text,
    call_key           text,
    call_key_type      text        NOT NULL
                       CHECK (call_key_type IN ('terminal_call', 'vessel_voyage', 'unidentified')),
    vessel_voyage_key  text,

    -- 스케줄 (모두 KST 기준으로 해석해 저장)
    berth              text,
    carrier            text,
    route              text,
    eta                timestamptz,
    etd                timestamptz,
    closing            timestamptz,
    eta_work_date      date,

    -- 작업량
    discharge          integer,
    loading            integer,
    shift              integer,

    -- 상태
    status_raw         text,
    status             text CHECK (status IN ('PLANNED', 'ARRIVED', 'WORKING', 'DEPARTED')),
    source_updated_at  timestamptz,

    -- 품질
    is_valid           boolean     NOT NULL,
    error_msg          text,

    -- 공통 규격에 없는 원본 컬럼 (원본 값 그대로)
    extra              jsonb       NOT NULL DEFAULT '{}'::jsonb,

    PRIMARY KEY (snapshot_id, terminal_id, source_row_number),
    CHECK (is_valid OR error_msg IS NOT NULL),
    CHECK ((call_key IS NULL) = (call_key_type = 'unidentified'))
);

-- 같은 스냅샷에 같은 기항이 두 번 들어오는 것(7월 이중 적재)을 DB가 막는다
CREATE UNIQUE INDEX IF NOT EXISTS berth_schedule_snapshot_call_key_uq
    ON silver.berth_schedule (snapshot_id, call_key)
    WHERE call_key IS NOT NULL;

-- gold 변경 감지: 같은 키의 직전 스냅샷 찾기
CREATE INDEX IF NOT EXISTS berth_schedule_call_key_idx
    ON silver.berth_schedule (call_key, snapshot_id);
CREATE INDEX IF NOT EXISTS berth_schedule_vessel_voyage_key_idx
    ON silver.berth_schedule (vessel_voyage_key, snapshot_id);

COMMENT ON TABLE  silver.berth_schedule IS '7개 부두 공통 규격 선석 스케줄 (1행 = 스냅샷 × 선박 기항)';
COMMENT ON COLUMN silver.berth_schedule.call_key IS
    '기항 식별 키: 모선항차 있으면 T{부두}:{모선항차}, 없으면 V:{선박명}:{입항항차}/{출항항차}, 둘 다 없으면 NULL';
COMMENT ON COLUMN silver.berth_schedule.vessel_voyage_key IS
    '보조 키: {정규화 선박명}:{입항항차}/{출항항차}. 부두 이동 연결·재매칭용';
COMMENT ON COLUMN silver.berth_schedule.eta_work_date IS
    '(ETA - 6시간)의 날짜. 운영일 집계용이며 키에는 쓰지 않음';
COMMENT ON COLUMN silver.berth_schedule.status IS
    'PLANNED/ARRIVED/WORKING/DEPARTED. 원본에 상태 컬럼이 없는 부두(2·3)는 NULL (추정하지 않음)';
COMMENT ON COLUMN silver.berth_schedule.extra IS
    '공통 규격에 없는 원본 컬럼과 날짜 셀 뒤 비고 문구 (원본 값 그대로)';

-- -----------------------------------------------------------------------------
-- 2) silver.load_log : 스냅샷 × 부두별 정제 결과
--    silver에 행이 없을 때 "정제 실패"인지 "배가 사라짐"인지 gold가 구분하는 근거
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS silver.load_log (
    snapshot_id    text        NOT NULL CHECK (snapshot_id ~ '^\d{8}_\d{2}$'),
    terminal_id    smallint    NOT NULL REFERENCES ref.terminal (terminal_id),
    status         text        NOT NULL CHECK (status IN ('success', 'failed', 'skipped')),
    row_count      integer     CHECK (row_count >= 0),
    invalid_count  integer     CHECK (invalid_count >= 0),
    error_msg      text,
    parsed_at      timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (snapshot_id, terminal_id),
    CHECK (status = 'success' OR error_msg IS NOT NULL)
);

COMMENT ON TABLE silver.load_log IS
    '스냅샷 × 부두별 silver 정제 결과 (success / failed: 정제 오류 / skipped: bronze 수집 실패)';
