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
--   변경   : 직전 스냅샷과 비교해 변경을 감지하고(최근 30일 안), 화면에는 그 기항의
--            "마지막 변경"을 이전→현재 문구로 계속 표시 (다음 변경이 생기면 교체)
--   표     : 접안 중 + 지금부터 24시간 이내 접안 (출항한 배 제외)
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

-- ETA 변경 문구: 'ETA 18:00→18:40 (+40분)', 날짜가 다르면 'ETA 12/10 23:00→12/11 00:00 (+1시간)'
-- 문구 형식은 이 함수 한 곳에서만 정한다 (화면은 받은 문구를 그대로 그림)
CREATE OR REPLACE FUNCTION gold.fmt_eta_change(prev_eta timestamptz, cur_eta timestamptz) RETURNS text
LANGUAGE sql STABLE AS $$
    WITH v AS (
        SELECT (prev_eta AT TIME ZONE 'Asia/Seoul') AS p,
               (cur_eta  AT TIME ZONE 'Asia/Seoul') AS c,
               round(extract(epoch FROM cur_eta - prev_eta) / 60)::int AS m
    )
    SELECT 'ETA '
        || CASE WHEN p::date = c::date
                THEN to_char(p, 'HH24:MI') || '→' || to_char(c, 'HH24:MI')
                ELSE to_char(p, 'FMMM/FMDD HH24:MI') || '→' || to_char(c, 'FMMM/FMDD HH24:MI') END
        || ' (' || CASE WHEN m >= 0 THEN '+' ELSE '-' END          -- +: 늦어짐, -: 당겨짐
        || concat_ws(' ',
               CASE WHEN abs(m) / 60 > 0 THEN (abs(m) / 60) || '시간' END,
               CASE WHEN abs(m) % 60 > 0 THEN (abs(m) % 60) || '분' END)
        || ')'
    FROM v
$$;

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
          AND (p.call_key = c.call_key
               -- vessel_voyage_key로 잇는 것은 "직전 행이 이번 스냅샷에서 사라졌을 때"만 (부두 이동)
               -- 같은 항차가 두 부두에 연달아 기항(전배)하면 양쪽 행이 모두 남아 있으므로 잇지 않는다
               -- 직전 행의 부두가 이번에 수집 실패/제외라면 사라졌는지 알 수 없으므로 잇지 않는다
               OR (p.vessel_voyage_key = c.vessel_voyage_key
                   AND EXISTS (SELECT 1 FROM silver.load_log cl
                               WHERE cl.snapshot_id = c.snapshot_id AND cl.terminal_id = p.terminal_id
                                 AND cl.status = 'success')
                   AND NOT EXISTS (SELECT 1 FROM silver.berth_schedule n
                                   WHERE n.snapshot_id = c.snapshot_id AND n.call_key = p.call_key)))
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
    ], NULL) AS change_labels,
    -- 화면용 이전→현재 문구 (라벨과 같은 조건)
    array_remove(ARRAY[
        CASE WHEN eta_changed THEN gold.fmt_eta_change(prev_eta, eta) END,
        CASE WHEN berth_changed AND NOT terminal_changed THEN 'vessel ' || prev_berth || '→' || berth END,
        CASE WHEN terminal_changed THEN
            '부두 ' || (SELECT r.operator_code FROM ref.terminal r WHERE r.terminal_id = prev_terminal_id)
            || '→' || (SELECT r.operator_code FROM ref.terminal r WHERE r.terminal_id = flagged.terminal_id) END
    ], NULL) AS change_items
FROM flagged;

COMMENT ON VIEW gold.v_schedule_change IS
    '모든 스냅샷 행 × 직전 스냅샷 비교 (call_key → vessel_voyage_key 순 매칭, 30일 이내). is_new는 변경으로 세지 않음. change_items = 이전→현재 문구';

-- -----------------------------------------------------------------------------
-- ③ 부두별 최신성: 마지막 성공 수집과 최근 시도 결과
-- -----------------------------------------------------------------------------
CREATE VIEW gold.v_terminal_status AS
SELECT t.terminal_id, t.operator_code, t.terminal_label,
       t.auto_collect,                              -- false면 화면에 '자동 수집 제외' 표시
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
-- ③-2 한 기항의 "마지막 변경" 1건 (④ 화면 원본과 ④-2 이력이 같은 규칙을 쓰도록 한 곳에 둠)
--      같은 call_key 또는 vessel_voyage_key(부두 이동도 이어짐), 기준 스냅샷 이전 30일 안,
--      변경 문구가 있는 가장 최근 행
-- -----------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION gold.last_change(p_call_key text, p_vvk text, p_snapshot_id text)
RETURNS TABLE (change_items text[], collected_at timestamptz, snapshot_id text)
LANGUAGE sql STABLE AS $$
    SELECT h.change_items, h.collected_at, h.snapshot_id
    FROM gold.v_schedule_change h
    WHERE (h.call_key = p_call_key OR h.vessel_voyage_key = p_vvk)
      AND h.snapshot_id <= p_snapshot_id
      AND to_timestamp(h.snapshot_id, 'YYYYMMDD_HH24')
          >= to_timestamp(p_snapshot_id, 'YYYYMMDD_HH24') - interval '30 days'
      AND cardinality(h.change_items) > 0
    ORDER BY h.snapshot_id DESC
    LIMIT 1
$$;
COMMENT ON FUNCTION gold.last_change(text, text, text) IS
    '기항(call_key·vessel_voyage_key)의 마지막 변경 1건: 이전→현재 문구, 감지 시각, 스냅샷';

-- -----------------------------------------------------------------------------
-- ④ 화면 원본: 부두마다 마지막으로 성공한 스냅샷의 행 (시각과 무관, JSON 내보내기 원천)
-- -----------------------------------------------------------------------------
CREATE VIEW gold.v_schedule_latest AS
SELECT ts.operator_code, ts.terminal_label, sc.*,
       lc.change_items AS last_change_items,
       lc.collected_at AS last_change_at,          -- 그 변경을 감지한 수집 시각
       lc.snapshot_id  AS last_change_snapshot_id
FROM gold.v_terminal_status ts
JOIN gold.v_schedule_change sc
  ON sc.terminal_id = ts.terminal_id AND sc.snapshot_id = ts.last_success_snapshot_id
LEFT JOIN LATERAL gold.last_change(sc.call_key, sc.vessel_voyage_key, sc.snapshot_id) lc ON true;

COMMENT ON VIEW gold.v_schedule_latest IS
    '부두별 최신 성공 스냅샷의 스케줄 + 그 기항의 마지막 변경(이전→현재 문구, 감지 시각)';

-- -----------------------------------------------------------------------------
-- ④-2 이력: 최근 30일 스냅샷에서 기항마다 "마지막으로 알려진 스케줄" 1행 (엑셀 다운로드용)
--      사이트 조회 범위가 바뀌어 최신 스냅샷에서 사라진 배도 마지막으로 본 값으로 남는다
--      부두를 옮긴 배는 call_key가 달라지므로, 더 최근 스냅샷에 같은 vessel_voyage_key가
--      다른 call_key로 있으면 이전 부두 행을 뺀다 (항차가 빈 키 '이름:/'로는 잇지 않음)
-- -----------------------------------------------------------------------------
CREATE VIEW gold.v_schedule_history AS
WITH t AS (
    SELECT gold.as_of() AS now_ts
),
rows_in AS (               -- 기준 시각 이전 30일 안에 성공한 스냅샷의 행
    SELECT sc.*
    FROM gold.v_schedule_change sc
    JOIN silver.load_log l
      ON l.snapshot_id = sc.snapshot_id AND l.terminal_id = sc.terminal_id AND l.status = 'success'
    CROSS JOIN t
    WHERE to_timestamp(sc.snapshot_id, 'YYYYMMDD_HH24')::timestamp AT TIME ZONE 'Asia/Seoul'
          BETWEEN t.now_ts - interval '30 days' AND t.now_ts
),
last_seen AS (             -- 기항(call_key)마다 가장 최근 스냅샷의 행
    SELECT DISTINCT ON (call_key) *
    FROM rows_in
    ORDER BY call_key, snapshot_id DESC, source_row_number
)
SELECT r.terminal_id, ref.operator_code, ref.terminal_label,
       r.vessel_name, r.berth, r.eta, r.etd,
       lc.change_items AS last_change_items,
       lc.collected_at AS last_change_at,
       r.snapshot_id, r.call_key
FROM last_seen r
JOIN ref.terminal ref ON ref.terminal_id = r.terminal_id
LEFT JOIN LATERAL gold.last_change(r.call_key, r.vessel_voyage_key, r.snapshot_id) lc ON true
WHERE NOT EXISTS (         -- 부두를 옮겨 더 최근에 다른 call_key로 보인 기항은 이전 행 제외
    SELECT 1 FROM rows_in n
    WHERE n.vessel_voyage_key = r.vessel_voyage_key
      AND r.vessel_voyage_key NOT LIKE '%:/'
      AND n.call_key <> r.call_key
      AND n.snapshot_id > r.snapshot_id
);

COMMENT ON VIEW gold.v_schedule_history IS
    '최근 30일 기항별 마지막으로 알려진 스케줄 + 마지막 변경 (엑셀 다운로드 원천, 기준 시각은 gold.as_of())';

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
    l.last_change_items,
    array_to_string(l.last_change_items, ', ') AS change_text,
    l.last_change_at,
    l.call_key, l.snapshot_id, l.collected_at,
    t.now_ts AS as_of
FROM gold.v_schedule_latest l
CROSS JOIN t
WHERE l.eta IS NOT NULL AND l.etd IS NOT NULL
  AND l.etd > t.now_ts                                            -- 출항한 배 제외
  AND l.eta <= t.now_ts + interval '24 hours'                     -- 접안 중 + 24시간 이내 접안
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
    -- 카드는 표 범위와 별개로 하루 전체 기준 (v_schedule_latest에서 직접 셈)
    (SELECT count(*) FROM gold.v_schedule_latest l
      WHERE l.eta <= t.now_ts AND l.etd > t.now_ts)                      AS berthed_now,
    (SELECT count(*) FROM gold.v_schedule_latest l
      WHERE l.eta > t.now_ts AND l.eta <= t.now_ts + interval '2 hours') AS arriving_2h,
    (SELECT count(*) FROM gold.v_schedule_latest l                       -- 마지막 변경을 오늘 감지한 배
      WHERE (l.last_change_at AT TIME ZONE 'Asia/Seoul')::date = t.today) AS changed_today
FROM t;

COMMENT ON VIEW gold.v_dashboard_summary IS
    '상단 마지막 갱신 시각 + 카드(오늘 접안 예정 / 현재 접안 중 / 2시간 이내 접안 / 오늘 스케줄 변경)';

-- -----------------------------------------------------------------------------
-- ⑥-2 변경된 스케줄 표: 화면 표 범위 안의 배 중 변경 문구가 있는 배 (최근 감지 순)
-- -----------------------------------------------------------------------------
CREATE VIEW gold.v_dashboard_changes AS
SELECT * FROM gold.v_dashboard_schedule
WHERE change_text <> ''
ORDER BY last_change_at DESC, eta;

COMMENT ON VIEW gold.v_dashboard_changes IS '대시보드 상단 "변경된 스케줄" 표 (부두 구분 없이 변경 문구가 있는 배)';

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
