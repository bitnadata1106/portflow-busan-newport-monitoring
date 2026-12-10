-- =============================================================================
-- 05_gold_views.sql
-- 목적: 대시보드(assets/dashboard_preview_schedule.png)에 필요한 서비스용 View
-- 실행: admin이 portflow DB에 접속해서 실행 (sql/setup_db.sh)
-- 재실행: 가능. View는 데이터를 저장하지 않으므로 지우고 다시 만든다
-- 권한: 02의 ALTER DEFAULT PRIVILEGES로 portflow_reader에 SELECT가 자동 부여됨
--       View는 소유자(admin) 권한으로 silver를 읽으므로 reader는 silver를 직접 볼 수 없다
--
-- 확정 규칙 (2026-12-10)
--   상태   : 시각 기준. 접안중 ETA<=현재<ETD / 곧 접안 현재<ETA<=현재+2h / 접안예정 그 외
--            ETD가 지난 배는 표시하지 않는다. 사이트 상태값은 쓰지 않는다
--   오늘   : KST 자정 기준 달력일
--   변경   : 직전 스냅샷 대비 (최근 30일 안에서만 비교)
--   vessel : 화면의 vessel 컬럼 = 선석(berth)
--   사이트마다 "오늘" 조회 범위가 달라서 화면 범위는 ETA/ETD 시각으로 정한다
-- =============================================================================

DROP VIEW IF EXISTS gold.v_schedule_change CASCADE;   -- 이 View에 기대는 View도 함께 지움
DROP VIEW IF EXISTS gold.v_terminal_status CASCADE;

-- -----------------------------------------------------------------------------
-- ① 기준 시각: 평소엔 now(), 검증할 때는 SET portflow.as_of = '2026-12-10 21:30+09'
-- -----------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION gold.as_of() RETURNS timestamptz
LANGUAGE sql STABLE AS $$
    SELECT coalesce(nullif(current_setting('portflow.as_of', true), '')::timestamptz, now())
$$;
COMMENT ON FUNCTION gold.as_of() IS
    '대시보드 기준 시각. 세션 설정 portflow.as_of가 있으면 그 시각(검증용), 없으면 now()';

-- -----------------------------------------------------------------------------
-- ② 모든 silver 행을 직전 스냅샷과 비교 (시각과 무관, 변경 이력 전체)
-- -----------------------------------------------------------------------------
CREATE VIEW gold.v_schedule_change AS
WITH snaps AS (            -- 정제에 성공한 스냅샷과 그 시각 (KST)
    SELECT DISTINCT snapshot_id,
           to_timestamp(snapshot_id, 'YYYYMMDD_HH24')::timestamp AT TIME ZONE 'Asia/Seoul' AS snapshot_at
    FROM silver.load_log
    WHERE status = 'success'
),
prev AS (                  -- 각 스냅샷의 직전 스냅샷 (30일 이내)
    SELECT s.snapshot_id,
           (SELECT p.snapshot_id FROM snaps p
            WHERE p.snapshot_id < s.snapshot_id
              AND p.snapshot_at >= s.snapshot_at - interval '30 days'
            ORDER BY p.snapshot_id DESC LIMIT 1) AS prev_snapshot_id
    FROM snaps s
),
matched AS (
    SELECT c.*,
           pv.prev_snapshot_id,
           m.terminal_id AS prev_terminal_id, m.berth AS prev_berth,
           m.eta AS prev_eta, m.etd AS prev_etd, m.closing AS prev_closing,
           m.match_type,
           (m.snapshot_id IS NOT NULL) AS has_prev,
           (m.snapshot_id IS NOT NULL AND
            (m.discharge, m.loading, m.shift) IS DISTINCT FROM (c.discharge, c.loading, c.shift)) AS workload_changed
    FROM silver.berth_schedule c
    LEFT JOIN prev pv USING (snapshot_id)
    LEFT JOIN LATERAL (    -- 확정 매칭 순서: call_key 우선, 없으면 vessel_voyage_key (같은 부두 우선)
        SELECT p.*,
               CASE WHEN p.call_key = c.call_key THEN 'call_key' ELSE 'vessel_voyage_key' END AS match_type
        FROM silver.berth_schedule p
        JOIN silver.load_log pl
          ON pl.snapshot_id = p.snapshot_id AND pl.terminal_id = p.terminal_id AND pl.status = 'success'
        WHERE p.snapshot_id = pv.prev_snapshot_id
          AND (p.call_key = c.call_key OR p.vessel_voyage_key = c.vessel_voyage_key)
        ORDER BY (p.call_key = c.call_key) DESC NULLS LAST,
                 (p.terminal_id = c.terminal_id) DESC,
                 p.source_row_number
        LIMIT 1
    ) m ON true
),
flagged AS (               -- 비교는 양쪽 값이 모두 있을 때만 (결측을 변경으로 오인하지 않음)
    SELECT x.*,
           NOT x.has_prev AS is_new,
           coalesce(x.prev_terminal_id <> x.terminal_id, false) AS terminal_changed,
           coalesce(x.prev_eta <> x.eta, false) AS eta_changed,
           coalesce(x.prev_etd <> x.etd, false) AS etd_changed,
           coalesce(x.prev_closing <> x.closing, false) AS closing_changed,
           coalesce(upper(regexp_replace(x.prev_berth, '\s', '', 'g'))
                    <> upper(regexp_replace(x.berth, '\s', '', 'g')), false) AS berth_changed
    FROM matched x
)
SELECT
    snapshot_id, terminal_id, source_row_number, collected_at,
    call_key, call_key_type, vessel_voyage_key,
    mother_vessel, vessel_name, vessel_name_norm, voyage_in, voyage_out,
    berth, carrier, route, eta, etd, closing, discharge, loading, shift,
    status AS site_status, is_valid, error_msg,
    prev_snapshot_id, match_type, prev_terminal_id, prev_berth, prev_eta, prev_etd,
    is_new, eta_changed, berth_changed, terminal_changed,
    etd_changed, closing_changed, workload_changed,      -- 지금 화면엔 안 쓰지만 다음 기능용
    array_remove(ARRAY[
        CASE WHEN eta_changed THEN 'ETA변경' END,
        CASE WHEN berth_changed AND NOT terminal_changed THEN 'vessel 변경' END,  -- 부두가 바뀌면 선석은 당연히 다름
        CASE WHEN terminal_changed THEN '부두변경' END
    ], NULL) AS change_labels
FROM flagged;

COMMENT ON VIEW gold.v_schedule_change IS
    '모든 스냅샷 행 × 직전 스냅샷 비교 (call_key → vessel_voyage_key 순 매칭, 30일 이내). is_new는 변경으로 세지 않음';

-- -----------------------------------------------------------------------------
-- ③ 부두별 최신성: 마지막 성공 수집과 최근 시도 결과
-- -----------------------------------------------------------------------------
CREATE VIEW gold.v_terminal_status AS
SELECT t.terminal_id, t.operator_code, t.terminal_label,
       ls.snapshot_id  AS last_success_snapshot_id,
       ls.collected_at AS last_success_collected_at,
       la.snapshot_id  AS last_attempt_snapshot_id,
       la.status       AS last_attempt_status,
       la.error_msg    AS last_attempt_error
FROM ref.terminal t
LEFT JOIN LATERAL (
    SELECT l.snapshot_id, f.collected_at
    FROM silver.load_log l
    JOIN bronze.raw_file f ON f.snapshot_id = l.snapshot_id AND f.terminal_id = l.terminal_id
    WHERE l.terminal_id = t.terminal_id AND l.status = 'success'
    ORDER BY l.snapshot_id DESC LIMIT 1
) ls ON true
LEFT JOIN LATERAL (
    SELECT l.snapshot_id, l.status, l.error_msg
    FROM silver.load_log l
    WHERE l.terminal_id = t.terminal_id
    ORDER BY l.snapshot_id DESC LIMIT 1
) la ON true;

COMMENT ON VIEW gold.v_terminal_status IS
    '부두별 마지막 성공 스냅샷·수집 시각과 최근 시도 결과 (데이터가 오래됐거나 실패했음을 화면에 표시하는 근거)';

-- -----------------------------------------------------------------------------
-- ④ 화면 원본: 부두마다 마지막으로 성공한 스냅샷의 행 (시각과 무관, JSON 내보내기 원천)
-- -----------------------------------------------------------------------------
CREATE VIEW gold.v_schedule_latest AS
SELECT ts.operator_code, ts.terminal_label, sc.*
FROM gold.v_terminal_status ts
JOIN gold.v_schedule_change sc
  ON sc.terminal_id = ts.terminal_id AND sc.snapshot_id = ts.last_success_snapshot_id;

COMMENT ON VIEW gold.v_schedule_latest IS
    '부두별 최신 성공 스냅샷의 스케줄 + 직전 스냅샷 대비 변경 라벨';

-- -----------------------------------------------------------------------------
-- ⑤ 화면 표: 기준 시각(as_of)으로 표시 범위와 상태를 정함
-- -----------------------------------------------------------------------------
CREATE VIEW gold.v_dashboard_schedule AS
WITH t AS (
    SELECT gold.as_of() AS now_ts,
           (gold.as_of() AT TIME ZONE 'Asia/Seoul')::date AS today
)
SELECT
    l.terminal_id, l.operator_code, l.terminal_label,
    CASE WHEN l.eta <= t.now_ts                      THEN 'BERTHED'
         WHEN l.eta <= t.now_ts + interval '2 hours' THEN 'SOON'
         ELSE 'PLANNED' END AS status_code,
    CASE WHEN l.eta <= t.now_ts                      THEN '🟢 접안중'
         WHEN l.eta <= t.now_ts + interval '2 hours' THEN '⚪ 곧 접안'
         ELSE '🟡 접안예정' END AS status_label,
    l.eta,
    to_char(l.eta AT TIME ZONE 'Asia/Seoul', 'FMMM"월" FMDD"일" HH24:MI') AS eta_text,
    l.vessel_name,
    l.berth AS vessel,
    l.etd,
    to_char(l.etd AT TIME ZONE 'Asia/Seoul', 'FMMM"월" FMDD"일" HH24:MI') AS etd_text,
    l.change_labels,
    array_to_string(l.change_labels, ', ') AS change_text,
    l.call_key, l.snapshot_id, l.collected_at,
    t.now_ts AS as_of
FROM gold.v_schedule_latest l
CROSS JOIN t
WHERE l.eta IS NOT NULL AND l.etd IS NOT NULL
  AND l.etd > t.now_ts                                            -- 출항한 배 제외
  AND ((l.eta AT TIME ZONE 'Asia/Seoul')::date = t.today          -- 오늘 접안 (KST 달력일)
       OR l.eta <= t.now_ts + interval '2 hours')                 -- 접안 중 + 자정 넘어 곧 접안
ORDER BY l.terminal_id, l.eta;

COMMENT ON VIEW gold.v_dashboard_schedule IS
    '대시보드 부두별 표: 상태(시각 기준), ETA, 선박명, vessel(=선석), ETD, 변경. 기준 시각은 gold.as_of()';

-- -----------------------------------------------------------------------------
-- ⑥ 상단 + 카드 4개 (1행)
-- -----------------------------------------------------------------------------
CREATE VIEW gold.v_dashboard_summary AS
WITH t AS (
    SELECT gold.as_of() AS now_ts,
           (gold.as_of() AT TIME ZONE 'Asia/Seoul')::date AS today
)
SELECT
    (SELECT max(last_success_collected_at) FROM gold.v_terminal_status) AS last_refreshed_at,
    t.now_ts AS as_of,
    (SELECT count(*) FROM gold.v_schedule_latest l
      WHERE (l.eta AT TIME ZONE 'Asia/Seoul')::date = t.today)           AS today_arrivals,
    (SELECT count(*) FROM gold.v_dashboard_schedule WHERE status_code = 'BERTHED') AS berthed_now,
    (SELECT count(*) FROM gold.v_dashboard_schedule WHERE status_code = 'SOON')    AS arriving_2h,
    (SELECT count(*) FROM gold.v_dashboard_schedule
      WHERE cardinality(change_labels) > 0)                             AS changed_today
FROM t;

COMMENT ON VIEW gold.v_dashboard_summary IS
    '상단 마지막 갱신 시각 + 카드(오늘 접안 예정 / 현재 접안 중 / 2시간 이내 접안 / 오늘 스케줄 변경)';

-- -----------------------------------------------------------------------------
-- ⑦ 부두별 얇은 View
-- -----------------------------------------------------------------------------
CREATE VIEW gold.v_dashboard_schedule_t1 AS SELECT * FROM gold.v_dashboard_schedule WHERE terminal_id = 1;
CREATE VIEW gold.v_dashboard_schedule_t2 AS SELECT * FROM gold.v_dashboard_schedule WHERE terminal_id = 2;
CREATE VIEW gold.v_dashboard_schedule_t3 AS SELECT * FROM gold.v_dashboard_schedule WHERE terminal_id = 3;
CREATE VIEW gold.v_dashboard_schedule_t4 AS SELECT * FROM gold.v_dashboard_schedule WHERE terminal_id = 4;
CREATE VIEW gold.v_dashboard_schedule_t5 AS SELECT * FROM gold.v_dashboard_schedule WHERE terminal_id = 5;
CREATE VIEW gold.v_dashboard_schedule_t6 AS SELECT * FROM gold.v_dashboard_schedule WHERE terminal_id = 6;
CREATE VIEW gold.v_dashboard_schedule_t7 AS SELECT * FROM gold.v_dashboard_schedule WHERE terminal_id = 7;
