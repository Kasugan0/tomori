-- 在 Alembic head 上初始化本地演示数据。psql -X -v ON_ERROR_STOP=1 --single-transaction -f seed.sql
-- tomori.seed_profile 取 base / basic / rich。tomori.seed_<role>_hash 可覆盖公开的演示口令散列。
-- 媒体目录使用原始 JPEG 字节。自然键冲突只复用带种子来源标记的实体。
SET LOCAL search_path = pg_catalog, public, pg_temp;
DROP TABLE IF EXISTS pg_temp.tomori_seed_config, pg_temp.tomori_seed_regions, pg_temp.tomori_seed_accounts,
    pg_temp.tomori_seed_scopes, pg_temp.tomori_seed_points, pg_temp.tomori_seed_assets, pg_temp.tomori_seed_tickets,
    pg_temp.tomori_seed_rounds, pg_temp.tomori_seed_evidences, pg_temp.tomori_seed_media,
    pg_temp.tomori_seed_inserted, pg_temp.tomori_seed_counts, pg_temp.tomori_seed_new_tickets;
CREATE TEMP TABLE tomori_seed_config (profile text CHECK (profile IN ('base','basic','rich')), seed_now timestamptz) ON COMMIT DROP;
INSERT INTO tomori_seed_config VALUES (
    coalesce(nullif(current_setting('tomori.seed_profile', true), ''), 'rich'),
    coalesce(nullif(current_setting('tomori.seed_now', true), '')::timestamptz, transaction_timestamp())
);
SELECT pg_advisory_xact_lock(6075159425424380740);

-- 插入前仅向上校准序列；无并发写入是前提。nextval/setval 不随事务回滚。
DO $$
DECLARE
    table_name text;
    sequence_name text;
    max_id bigint;
    sequence_value bigint;
    sequence_called boolean;
BEGIN
    FOREACH table_name IN ARRAY ARRAY[
        'roles', 'maintenance_regions', 'accounts', 'account_roles',
        'scope_authorizations', 'business_rules', 'lighting_points',
        'facility_assets', 'fault_tickets', 'fault_evidences', 'dispatch_records',
        'repair_processes', 'material_usages', 'acceptance_records', 'rework_orders',
        'notification_tasks', 'audit_logs'
    ] LOOP
        sequence_name := pg_get_serial_sequence(table_name, 'id');
        EXECUTE format('SELECT max(id) FROM %I', table_name) INTO max_id;
        EXECUTE format('SELECT last_value, is_called FROM %s', sequence_name)
            INTO sequence_value, sequence_called;
        IF max_id > sequence_value OR (max_id = sequence_value AND NOT sequence_called) THEN
            PERFORM setval(sequence_name::regclass, max_id, true);
        END IF;
    END LOOP;
END
$$;

INSERT INTO roles (code, name, description) VALUES
  ('ADMIN',      '系统运维管理员', '全域配置/工单与派单管理'),
  ('INSPECTOR',  '巡查员',         '现场巡查上报与 AI 候选确认'),
  ('TECHNICIAN', '维修员',         '接单维修与验收回执')
ON CONFLICT (code) DO NOTHING;

INSERT INTO business_rules (rule_code, version, rule_value, description, is_active) VALUES
  ('grading_rules', 1,
   '{"rules":[{"any":[{"fault_type":"ELECTRIC_HAZARD"},{"safety_flag":true},{"road_level":"EXPRESS","asset_importance_in":["CRITICAL","HIGH"]}],"rule_id":"R1_SAFETY_OR_EXPRESS_CRITICAL","priority":"P1"},{"any":[{"road_level":"EXPRESS"},{"road_level":"MAIN","fault_type_in":["FIXTURE_DAMAGED","LAMP_OUT"]},{"asset_importance_in":["CRITICAL","HIGH"]}],"rule_id":"R2_EXPRESS_OR_MAIN_CORE_OR_CRITICAL_ASSET","priority":"P2"},{"any":[{"road_level":"BRANCH","fault_type_in":["LAMP_OUT","OCCLUDED","FLICKERING","FIXTURE_DAMAGED"]},{"road_level":"MAIN","fault_type_in":["OCCLUDED","FLICKERING","OTHER"]}],"rule_id":"R3_BRANCH_OR_MAIN_MINOR","priority":"P3"}],"display_names":{"P1":"特急","P2":"加急","P3":"普通","P4":"观察"},"default_rule_id":"R4_FALLBACK_OBSERVATION","default_priority":"P4"}'::jsonb,
   '表驱动确定性故障分级规则（P1 特急 / P2 加急 / P3 普通 / P4 观察，D-12/D-13）', true),
  ('sla_policy', 1,
   '{"response_minutes":null,"applies_to_priorities":["P1","P2","P3","P4"],"emergency_notice_hours":24,"statutory_deadline_hours":48}'::jsonb,
   '郑州市令第 152 号第 19 条第 3 款法定 48 小时维修养护/督促基线与第 24 条第 2 款 24h 紧急手续标志（D-11）', true),
  ('dispatch_scoring_weights', 1,
   '{"weights":{"workload":0.4,"skill":0.35,"on_time_rate":0.25},"max_recommendations":10,"overload_penalty_factor":0.0}'::jsonb,
   '区域派单候选维修员推荐排序权重（纯辅助参考排序，不影响法定 48h 时限）', true),
  ('rework_policy', 1,
   '{"on_exceed_action":"FORCE_ADMIN_REVIEW","max_rework_rounds":2}'::jsonb,
   '返修阈值与超阈值强制人工复核策略（最大正常返修 2 轮，D-14）', true),
  ('ai_candidate_ttl_hours', 1,
   '{"ttl_hours":72}'::jsonb,
   'AI 候选单未确认自动过期回收时限（72 小时，D-15）', true)
ON CONFLICT DO NOTHING;

CREATE TEMP TABLE tomori_seed_regions (
    min_profile text, region_code text, name text, parent_code text, level int, description text
) ON COMMIT DROP;
INSERT INTO tomori_seed_regions VALUES
    ('base', 'ZZ-HQ-01', '郑州市城市照明运维中心', NULL, 1, '市级总管辖区'),
    ('base', 'ZZ-JS-01', '金水区主干道路段', 'ZZ-HQ-01', 2, '金水区核心照明维护区域'),
    ('base', 'ZZ-ZD-01', '郑东新区维护片区', 'ZZ-HQ-01', 2, '郑东新区公共照明维护区域'),
    ('rich', 'ZZ-GX-01', '高新区维护片区', 'ZZ-HQ-01', 2, '科学大道及高新产业园主支路公共照明片区'),
    ('rich', 'ZZ-EQ-01', '二七区维护片区', 'ZZ-HQ-01', 2, '大学路及商圈主次干道公共照明维护片区');

DELETE FROM tomori_seed_regions USING tomori_seed_config c
WHERE (min_profile = 'rich' AND c.profile <> 'rich') OR (min_profile = 'basic' AND c.profile = 'base');

CREATE TEMP TABLE tomori_seed_accounts (
    min_profile text, username text, full_name text, role_code text, skills text[], capacity int, employee_no text
) ON COMMIT DROP;
INSERT INTO tomori_seed_accounts VALUES
    ('base', 'admin', '系统运维管理员', 'ADMIN', ARRAY[]::text[], 3, 'EMP-0001'),
    ('base', 'inspector1', '巡查员李明', 'INSPECTOR', ARRAY[]::text[], 3, 'EMP-0002'),
    ('base', 'tech1', '维修员张伟', 'TECHNICIAN', ARRAY['LAMP_OUT', 'FIXTURE_DAMAGED', 'ELECTRIC_HAZARD']::text[], 3, 'EMP-0003'),
    ('base', 'tech2', '维修员王强', 'TECHNICIAN', ARRAY['OCCLUDED', 'FLICKERING', 'LAMP_OUT']::text[], 3, 'EMP-0004'),
    ('basic', 'inspector2', '巡查员赵敏', 'INSPECTOR', ARRAY[]::text[], 3, NULL),
    ('rich', 'inspector3', '巡查员孙涛', 'INSPECTOR', ARRAY[]::text[], 3, NULL),
    ('rich', 'tech3', '维修员刘洋', 'TECHNICIAN', ARRAY['LAMP_OUT', 'FIXTURE_DAMAGED', 'ELECTRIC_HAZARD', 'OCCLUDED']::text[], 4, NULL);

DELETE FROM tomori_seed_accounts USING tomori_seed_config c
WHERE (min_profile = 'rich' AND c.profile <> 'rich') OR (min_profile = 'basic' AND c.profile = 'base');

CREATE TEMP TABLE tomori_seed_scopes (
    min_profile text, username text, region_code text, scope_type text, remark text
) ON COMMIT DROP;
INSERT INTO tomori_seed_scopes VALUES
    ('base', 'inspector1', 'ZZ-JS-01', 'INSPECT', 'Initial demo bootstrap'),
    ('base', 'tech1', 'ZZ-JS-01', 'REPAIR', 'Initial demo bootstrap'),
    ('base', 'tech2', 'ZZ-JS-01', 'REPAIR', 'Initial demo bootstrap'),
    ('base', 'tech2', 'ZZ-ZD-01', 'REPAIR', 'Initial demo bootstrap'),
    ('base', 'admin', 'ZZ-JS-01', 'MANAGE', 'Initial demo bootstrap'),
    ('base', 'admin', 'ZZ-ZD-01', 'MANAGE', 'Initial demo bootstrap'),
    ('basic', 'inspector2', 'ZZ-ZD-01', 'INSPECT', 'Demo acceptance inspect scope'),
    ('rich', 'admin', 'ZZ-GX-01', 'MANAGE', 'Rich demo region manage scope'),
    ('rich', 'admin', 'ZZ-EQ-01', 'MANAGE', 'Rich demo region manage scope'),
    ('rich', 'inspector2', 'ZZ-GX-01', 'INSPECT', 'Rich demo inspect scope'),
    ('rich', 'inspector3', 'ZZ-EQ-01', 'INSPECT', 'Rich demo inspect scope'),
    ('rich', 'inspector3', 'ZZ-JS-01', 'INSPECT', 'Rich demo inspect scope'),
    ('rich', 'tech1', 'ZZ-EQ-01', 'REPAIR', 'Rich demo repair scope'),
    ('rich', 'tech3', 'ZZ-GX-01', 'REPAIR', 'Rich demo repair scope'),
    ('rich', 'tech3', 'ZZ-EQ-01', 'REPAIR', 'Rich demo repair scope'),
    ('rich', 'tech3', 'ZZ-ZD-01', 'REPAIR', 'Rich demo repair scope');

DELETE FROM tomori_seed_scopes USING tomori_seed_config c
WHERE (min_profile = 'rich' AND c.profile <> 'rich') OR (min_profile = 'basic' AND c.profile = 'base');

CREATE TEMP TABLE tomori_seed_points (
    min_profile text, point_code text, region_code text, name text, road_name text, road_level text, longitude numeric, latitude numeric, lamp_count int
) ON COMMIT DROP;
INSERT INTO tomori_seed_points VALUES
    ('base', 'SL-ZZ-JS-0001', 'ZZ-JS-01', '花园路农业路口西北侧第3杆', '花园路', 'MAIN', 113.6812340, 34.7891230, 2),
    ('base', 'SL-ZZ-JS-0002', 'ZZ-JS-01', '中州大道金水立交北侧匝道第1杆', '中州大道', 'EXPRESS', 113.7112340, 34.7791230, 2),
    ('base', 'SL-ZZ-ZD-0001', 'ZZ-ZD-01', '商务内环路如意湖东侧支路第5杆', '商务内环路', 'BRANCH', 113.7312340, 34.7721230, 2),
    ('basic', 'SL-ZZ-JS-0003', 'ZZ-JS-01', '农业路经三路东侧第4杆', '农业路', 'MAIN', 113.6884210, 34.7845120, 2),
    ('basic', 'SL-ZZ-JS-0004', 'ZZ-JS-01', '纬五路东段支路第6杆', '纬五路', 'BRANCH', 113.6941020, 34.7768410, 1),
    ('rich', 'SL-ZZ-ZD-0002', 'ZZ-ZD-01', '金水东路东风南路东侧主路第12杆', '金水东路', 'MAIN', 113.7582100, 34.7704300, 2),
    ('rich', 'SL-ZZ-ZD-0003', 'ZZ-ZD-01', '农业东路如意西路支路第6杆', '农业东路', 'BRANCH', 113.7426500, 34.7831200, 1),
    ('rich', 'SL-ZZ-GX-0001', 'ZZ-GX-01', '科学大道瑞达路东侧快速路第4杆', '科学大道', 'EXPRESS', 113.5512400, 34.8194500, 2),
    ('rich', 'SL-ZZ-GX-0002', 'ZZ-GX-01', '瑞达路高新产业园主路第9杆', '瑞达路', 'MAIN', 113.5638100, 34.8110200, 2),
    ('rich', 'SL-ZZ-GX-0003', 'ZZ-GX-01', '莲花街西段园区支路第11杆', '莲花街', 'BRANCH', 113.5419300, 34.8256100, 1),
    ('rich', 'SL-ZZ-EQ-0001', 'ZZ-EQ-01', '大学南路政通路北侧主路第3杆', '大学南路', 'MAIN', 113.6431200, 34.7248800, 2),
    ('rich', 'SL-ZZ-EQ-0002', 'ZZ-EQ-01', '航海中路商圈支路第7杆', '航海中路', 'BRANCH', 113.6518900, 34.7185400, 2),
    ('basic', 'SL-ZZ-JS-0005', 'ZZ-JS-01', '[演示模拟] 花园路第5杆', '花园路', 'MAIN', 113.681734, 34.789623, 2),
    ('basic', 'SL-ZZ-JS-0006', 'ZZ-JS-01', '[演示模拟] 中州大道第6杆', '中州大道', 'EXPRESS', 113.711734, 34.779623, 2);

DELETE FROM tomori_seed_points USING tomori_seed_config c
WHERE (min_profile = 'rich' AND c.profile <> 'rich') OR (min_profile = 'basic' AND c.profile = 'base');

CREATE TEMP TABLE tomori_seed_assets (
    min_profile text, asset_code text, point_code text, asset_type text, name text, rated_power_w numeric, importance text
) ON COMMIT DROP;
INSERT INTO tomori_seed_assets VALUES
    ('base', 'AST-ZZ-JS-0001-L1', 'SL-ZZ-JS-0001', 'LUMINAIRE', '150W LED 主路灯具', 150.00, 'HIGH'),
    ('base', 'AST-ZZ-JS-0002-C1', 'SL-ZZ-JS-0002', 'CONTROL_BOX', '快速路配电箱 A1', 150.00, 'CRITICAL'),
    ('base', 'AST-ZZ-ZD-0001-L1', 'SL-ZZ-ZD-0001', 'LUMINAIRE', '80W LED 景观支路灯具', 80.00, 'NORMAL'),
    ('basic', 'AST-ZZ-JS-0002-L1', 'SL-ZZ-JS-0002', 'LUMINAIRE', '150W LED 快速路双臂灯具', 150.00, 'HIGH'),
    ('basic', 'AST-ZZ-JS-0003-L1', 'SL-ZZ-JS-0003', 'LUMINAIRE', '150W LED 双头主路灯具', 150.00, 'HIGH'),
    ('basic', 'AST-ZZ-JS-0004-L1', 'SL-ZZ-JS-0004', 'LUMINAIRE', '80W LED 支路灯具', 80.00, 'NORMAL'),
    ('rich', 'AST-ZZ-ZD-0002-P1', 'SL-ZZ-ZD-0002', 'POLE', '10m 热镀锌主路双臂灯杆', 0.00, 'HIGH'),
    ('rich', 'AST-ZZ-ZD-0003-P1', 'SL-ZZ-ZD-0003', 'POLE', '8m 支路锥形照明灯杆', 0.00, 'NORMAL'),
    ('rich', 'AST-ZZ-GX-0001-L1', 'SL-ZZ-GX-0001', 'LUMINAIRE', '200W LED 快速路高杆灯具', 200.00, 'CRITICAL'),
    ('rich', 'AST-ZZ-GX-0002-P1', 'SL-ZZ-GX-0002', 'POLE', '10m 产业园主路灯杆及基座检修门', 0.00, 'HIGH'),
    ('rich', 'AST-ZZ-GX-0003-L1', 'SL-ZZ-GX-0003', 'LUMINAIRE', '100W LED 园区支路灯具', 100.00, 'NORMAL'),
    ('rich', 'AST-ZZ-EQ-0001-P1', 'SL-ZZ-EQ-0001', 'POLE', '10m 商圈主路照明灯杆基座与杆体', 0.00, 'HIGH'),
    ('rich', 'AST-ZZ-EQ-0002-L1', 'SL-ZZ-EQ-0002', 'LUMINAIRE', '120W LED 商圈支路双头灯具', 120.00, 'NORMAL'),
    ('basic', 'AST-ZZ-JS-0005-L1', 'SL-ZZ-JS-0005', 'LUMINAIRE', '[演示模拟] 150W LED 双臂灯具', 150, 'HIGH'),
    ('basic', 'AST-ZZ-JS-0006-L1', 'SL-ZZ-JS-0006', 'LUMINAIRE', '[演示模拟] 150W LED 双臂灯具', 150, 'HIGH');

DELETE FROM tomori_seed_assets USING tomori_seed_config c
WHERE (min_profile = 'rich' AND c.profile <> 'rich') OR (min_profile = 'basic' AND c.profile = 'base');

CREATE TEMP TABLE tomori_seed_tickets (
    min_profile text, ticket_no text, region_code text, point_code text, asset_code text, fault_type text, report_source text, reporter text, title text, description text, status text, hours_ago int, priority text, safety_flag boolean, cancelled int, cancel_reason text
) ON COMMIT DROP;
INSERT INTO tomori_seed_tickets VALUES
    ('basic', 'FT-DEMO-0001', 'ZZ-JS-01', 'SL-ZZ-JS-0001', 'AST-ZZ-JS-0001-L1', 'LAMP_OUT', 'MANUAL_INSPECT', 'inspector1', '[演示] 花园路夜间单杆疑似灭灯待派单', '[演示数据] 点位与图片的关联为模拟，使用远端测试集样例 unlit-02.jpg（未经模型推理）：夜间灯具未见发光且画面清晰度较低，已由巡查员人工建单，待管理员派单并现场核查供电与光源状态。', 'PENDING_DISPATCH', 2, 'P2', false, NULL, NULL),
    ('basic', 'FT-DEMO-0002', 'ZZ-JS-01', 'SL-ZZ-JS-0003', 'AST-ZZ-JS-0003-L1', 'FIXTURE_DAMAGED', 'MANUAL_INSPECT', 'inspector1', '[演示] 农业路双头灯具外壳锈蚀损伤待接单', '[演示数据] 点位与图片的关联为模拟，使用远端测试集样例 damaged-01.jpg（未经模型推理）：日间照片可见双头灯具外壳边缘明显锈蚀损伤，仅凭照片无法判定电气绝缘安全，须维修员到场执行电气安全检查后处置；派工记录为本地演示模拟流程。', 'DISPATCHED', 4, 'P2', false, NULL, NULL),
    ('basic', 'FT-DEMO-0003', 'ZZ-JS-01', 'SL-ZZ-JS-0002', 'AST-ZZ-JS-0002-L1', 'LAMP_OUT', 'MANUAL_INSPECT', 'inspector1', '[演示] 中州大道双臂杆右侧疑似单侧灭灯维修中', '[演示数据] 点位与图片的关联为模拟，使用远端测试集样例 lit-02.jpg（原始数据集同时标注亮灯与灭灯目标，未经模型推理）：画面左侧灯具正常亮灯（仅作正常照明参照，非故障），右侧臂灯看似未亮且画面较模糊，已按本地演示模拟流程派单并由维修员接单到场核查。', 'IN_REPAIR', 6, 'P1', false, NULL, NULL),
    ('basic', 'FT-DEMO-0004', 'ZZ-JS-01', 'SL-ZZ-JS-0004', 'AST-ZZ-JS-0004-L1', 'FIXTURE_DAMAGED', 'MANUAL_INSPECT', 'inspector1', '[演示] 纬五路支路灯壳紧固件修复待验收', '[演示模拟] 用于演示完整派工、电气安全检查、耗材登记与巡查员待验收流转；无同杆维修前后实拍照片。', 'PENDING_ACCEPTANCE', 10, 'P3', false, NULL, NULL),
    ('basic', 'FT-DEMO-0005', 'ZZ-ZD-01', 'SL-ZZ-ZD-0001', 'AST-ZZ-ZD-0001-L1', 'LAMP_OUT', 'MANUAL_ADMIN', 'admin', '[演示] 商务内环路支路光源更换已闭环', '[演示模拟] 郑东新区已闭环演示工单，包含模拟的派工、维修、耗材与验收闭环记录；无同杆维修前后实拍照片。', 'CLOSED', 18, 'P3', false, NULL, NULL),
    ('rich', 'FT-DEMO-0006', 'ZZ-GX-01', 'SL-ZZ-GX-0001', 'AST-ZZ-GX-0001-L1', 'LAMP_OUT', 'MANUAL_INSPECT', 'inspector2', '[演示] 科学大道多灯路段局部疑似未亮临期SLA待派', '[演示数据] 临期 SLA（剩余约 6 小时）与多图证据演示，点位关联均为模拟（未经模型推理）：图 1 street-01.jpg 为夜间多灯路段远景与局部遮挡人工核验样例；图 2 lit-01.jpg 为夜间多灯正常亮灯参照样例（正常照明参照，不得标为故障）。', 'PENDING_DISPATCH', 42, 'P1', false, NULL, NULL),
    ('rich', 'FT-DEMO-0007', 'ZZ-EQ-01', 'SL-ZZ-EQ-0001', 'AST-ZZ-EQ-0001-P1', 'FIXTURE_DAMAGED', 'MANUAL_INSPECT', 'inspector3', '[演示] 大学南路灯杆基座外层破损与漆层剥落返修待派', '[演示数据] 多图杆体缺陷与验收驳回演示，点位与流程均为模拟（未经模型推理）：damaged-02.jpg 为日间杆基外层破损近景（不含灯头），damaged-03.jpg 为日间杆体表面漆层剥落近景（不代表电气故障）；首轮修复后巡查员驳回进入第 1 轮返修待派。', 'REWORK_PENDING_DISPATCH', 26, 'P2', false, NULL, NULL),
    ('rich', 'FT-DEMO-0008', 'ZZ-ZD-01', 'SL-ZZ-ZD-0002', 'AST-ZZ-ZD-0002-P1', 'FIXTURE_DAMAGED', 'MANUAL_INSPECT', 'inspector2', '[演示] 金水东路灯杆杆体大面积锈蚀超返修阈值人工复核', '[演示数据] 超返修阈值（3 轮验收驳回 > 2 轮上限）强制人工复核演示，点位与流程均为模拟（未经模型推理）：使用日间杆体大面积锈蚀样例 damaged-06.jpg（画面标牌仅属原数据集采集环境，不代表本系统真实资产）。', 'MANUAL_REVIEW', 38, 'P2', false, NULL, NULL),
    ('rich', 'FT-DEMO-0009', 'ZZ-GX-01', 'SL-ZZ-GX-0002', 'AST-ZZ-GX-0002-P1', 'ELECTRIC_HAZARD', 'MANUAL_INSPECT', 'inspector2', '[演示] 瑞达路杆基外层破损伴电气隐患逾期SLA维修中', '[演示数据] 逾期 48 小时法定 SLA 与 P1 特急电气隐患演示，点位、时序与 SLA 状态均为模拟（未经模型推理）：使用日间杆基外层破损近景样例 damaged-02.jpg（不含灯头），照片仅作外观演示参照，绝不替代现场断电验电与绝缘检测。', 'IN_REPAIR', 60, 'P1', true, NULL, NULL),
    ('rich', 'FT-DEMO-0010', 'ZZ-EQ-01', 'SL-ZZ-EQ-0002', 'AST-ZZ-EQ-0002-L1', 'LAMP_OUT', 'MANUAL_INSPECT', 'inspector3', '[演示] 航海中路支路灭灯经返修复验通过已闭环', '[演示数据] 完整返修后复验闭环与多图（巡检照 + 模拟验收参照照）演示，点位与流程均为模拟（未经模型推理）：巡检照 unlit-02.jpg 为夜间未见发光模糊样例；验收参照照 lit-01.jpg 为正常亮灯参照，非同杆实拍，不得标为故障。', 'CLOSED', 34, 'P3', false, NULL, NULL),
    ('rich', 'FT-DEMO-0011', 'ZZ-ZD-01', 'SL-ZZ-ZD-0003', 'AST-ZZ-ZD-0003-P1', 'OCCLUDED', 'MANUAL_INSPECT', 'inspector2', '[演示] 农业东路远景遮挡误报已撤销', '[演示数据] 巡查员现场核验撤销工单演示，点位关联为模拟（未经模型推理）：使用远景多灯局部遮挡样例 street-01.jpg，经现场人工核验非照明设施故障后撤销。', 'CANCELLED', 14, 'P3', false, 12, '[演示模拟] 现场复核确认为树影与视角遮挡，非设施故障，撤销。'),
    ('rich', 'FT-DEMO-0012', 'ZZ-GX-01', 'SL-ZZ-GX-0003', 'AST-ZZ-GX-0003-L1', 'LAMP_OUT', 'MANUAL_INSPECT', 'inspector2', '[演示] 莲花街园区支路夜间局部疑似灭灯待接单', '[演示数据] 高新区维修员待接单演示工单，点位与流程均为模拟（未经模型推理）：使用夜间多灯局部疑似未亮远景样例 street-01.jpg，已由管理员指派 tech3 到场核查。', 'DISPATCHED', 8, 'P3', false, NULL, NULL),
    ('basic', 'FT-2026-0001', 'ZZ-JS-01', 'SL-ZZ-JS-0005', 'AST-ZZ-JS-0005-L1', 'LAMP_OUT', 'MANUAL_INSPECT', 'inspector1', '花园路杆位灭灯（夜间整排不亮）', '[演示模拟] 巡查员夜巡发现该杆位双灯全灭，怀疑灯头烧损。', 'PENDING_DISPATCH', 2, 'P2', false, NULL, NULL),
    ('basic', 'FT-2026-0002', 'ZZ-JS-01', 'SL-ZZ-JS-0006', 'AST-ZZ-JS-0006-L1', 'LAMP_OUT', 'AI_CANDIDATE', 'inspector1', '[演示模拟] 中州大道疑似灭灯候选', '教学用模拟候选，未经模型推理。图片、检测框及置信度用于演示，待巡查员现场确认。', 'AI_CANDIDATE_PENDING', 2, NULL, false, NULL, NULL);

DELETE FROM tomori_seed_tickets USING tomori_seed_config c
WHERE (min_profile = 'rich' AND c.profile <> 'rich') OR (min_profile = 'basic' AND c.profile = 'base');

CREATE TEMP TABLE tomori_seed_rounds (
    ticket_no text, round_no int, technician text, dispatched int, accepted int, completed int, remark text, safety_note text, root_cause text, summary text, decision text, inspected int, inspector text, comment text, material_code text, material_name text, quantity numeric, unit text, unit_price numeric
) ON COMMIT DROP;
INSERT INTO tomori_seed_rounds VALUES
    ('FT-DEMO-0002', 1, 'tech1', 0, NULL, NULL, '[演示模拟] 按金水区灯具破损技能匹配指派维修员 tech1 到场复核处置', NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL),
    ('FT-DEMO-0003', 1, 'tech2', 5, 4, NULL, '[演示模拟] 快速路双臂杆单侧疑似灭灯特急工单指派维修员 tech2', NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL),
    ('FT-DEMO-0004', 1, 'tech1', 9, 8, 5, '[演示模拟] 支路灯具外观紧固维护派工', '[演示模拟] 现场断电挂牌、验电为零、绝缘与接地复核合格并规范佩戴护具。', '[演示模拟] 灯壳防松螺栓老化松动', '[演示模拟] 更换灯壳紧固件并重新密封，待巡查员验收。', NULL, NULL, NULL, NULL, 'MAT-DEMO-BOLT-01', '[演示] 不锈钢防松紧固件套装', 1.00, 'SET', 18.50),
    ('FT-DEMO-0005', 1, 'tech2', 17, 16, 13, '[演示模拟] 郑东新区支路灭灯维护派工', '[演示模拟] 现场已执行断电、验电、绝缘与接地检查并全程穿戴绝缘护具。', '[演示模拟] LED 驱动电源失效', '[演示模拟] 更换同规格 80W LED 驱动模块并通电复测亮灯正常。', 'APPROVED', 11, 'inspector2', '[演示模拟] 验收通过并归档，无同杆实拍图。', 'MAT-DEMO-DRV-80W', '[演示] 80W LED 防水驱动电源', 1.00, 'PCS', 95.00),
    ('FT-DEMO-0007', 1, 'tech3', 25, 24, 20, '[演示模拟] 二七区主路灯杆基座及表面漆层防腐修复派工', '[演示模拟] 已执行断电确认、验电为零、接地复核与现场围挡防护。', '[演示模拟] 杆基外层受潮磕碰破损伴随杆体表层漆面风化剥落', '[演示模拟] 清理杆基涂层并涂漆，完成表观修复提交复验。', 'REJECTED', 16, 'inspector3', '[演示模拟] 现场复核发现杆基边缘密封压条仍有起皮且补漆覆盖不均，驳回进入返修。', 'MAT-DEMO-COAT-01', '[演示] 户外金属防腐氟碳漆', 2.50, 'KG', 42.00),
    ('FT-DEMO-0008', 1, 'tech2', 37, 36, 33, '[演示模拟] 首轮派工处置杆体大面积锈蚀', '[演示模拟] 第 1 轮维修前已完成断电、验电为零与绝缘接地核查。', '[演示模拟] 杆体焊缝与表面防腐镀层大面积老化锈蚀', '[演示模拟] 第 1 轮除锈打磨并补涂防锈底漆后提交验收。', 'REJECTED', 31, 'inspector2', '[演示模拟] 第 1 轮验收不合格：焊缝凹槽残锈未清净，退回返修。', 'MAT-DEMO-RUST-01', '[演示] 环氧富锌防锈底漆', 1.50, 'KG', 36.00),
    ('FT-DEMO-0008', 2, 'tech3', 30, 29, 26, '[演示模拟] 第 1 轮返修改派 tech3 深度除锈复涂', '[演示模拟] 第 2 轮维修前已完成断电、验电为零、绝缘与接地安全复核。', '[演示模拟] 杆体锈蚀渗透至夹层，表层补漆附着力不足', '[演示模拟] 第 2 轮机械抛光除锈并加涂两道防腐面漆，申请复验。', 'REJECTED', 24, 'inspector2', '[演示模拟] 第 2 轮验收不合格：检修门框仍有鼓包剥落，退回返修。', 'MAT-DEMO-COAT-02', '[演示] 金属重防腐面漆', 2.00, 'KG', 48.00),
    ('FT-DEMO-0008', 3, 'tech2', 23, 22, 19, '[演示模拟] 第 2 轮返修再次派工检修门框与杆体接口', '[演示模拟] 第 3 轮维修前已完成断电挂牌、验电为零及护具穿戴核验。', '[演示模拟] 杆体局部腐蚀穿孔疑需评估整杆更换', '[演示模拟] 第 3 轮完成检修门框加固与临时防腐封堵，提交验收。', 'REJECTED', 17, 'inspector2', '[演示模拟] 第 3 轮复验不合格，需评估整杆更新，超阈值转人工复核。', 'MAT-DEMO-SEAL-01', '[演示] 户外耐候密封胶条', 3.00, 'M', 12.00),
    ('FT-DEMO-0009', 1, 'tech3', 58, 56, NULL, '[演示模拟] P1 电气隐患工单指派持电工资质维修员 tech3 紧急排查', NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL),
    ('FT-DEMO-0010', 1, 'tech1', 33, 32, 29, '[演示模拟] 首轮派工排查航海中路支路灭灯', '[演示模拟] 首轮作业已完成断电、验电为零、绝缘与接地检查及护具穿戴。', '[演示模拟] 端子接线氧化虚接导致间歇熄灭', '[演示模拟] 重新紧固灯杆接线盒端子并通电测试后提交验收。', 'REJECTED', 27, 'inspector3', '[演示模拟] 夜间巡查复测仍有频闪熄灭，驳回并要求更换驱动电源。', 'MAT-DEMO-TERM-01', '[演示] 防水压线端子套装', 2.00, 'SET', 15.00),
    ('FT-DEMO-0010', 2, 'tech3', 25, 24, 20, '[演示模拟] 返修派工 tech3 更换 120W 恒流驱动电源', '[演示模拟] 返修已完成断电挂牌、验电、绝缘接地复核与护具检查。', '[演示模拟] 恒流驱动电源电容鼓包导致带载保护', '[演示模拟] 更换 120W 防水恒流驱动模块并持续通电监测 30 分钟稳定。', 'APPROVED', 18, 'inspector3', '[演示模拟] 复验通过（lit-01.jpg 为亮灯参照，非同杆实拍）。', 'MAT-DEMO-DRV-120W', '[演示] 120W LED 恒流防水驱动电源', 1.00, 'PCS', 118.00),
    ('FT-DEMO-0012', 1, 'tech3', 0, NULL, NULL, '[演示模拟] 高新区支路夜间疑似灭灯指派 tech3 接单核查', NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL);

CREATE TEMP TABLE tomori_seed_evidences (
    ticket_no text, filename text, evidence_type text, uploader text
) ON COMMIT DROP;
INSERT INTO tomori_seed_evidences VALUES
    ('FT-DEMO-0001', 'unlit-02.jpg', 'INSPECTION_PHOTO', 'inspector1'),
    ('FT-DEMO-0002', 'damaged-01.jpg', 'INSPECTION_PHOTO', 'inspector1'),
    ('FT-DEMO-0003', 'lit-02.jpg', 'INSPECTION_PHOTO', 'inspector1'),
    ('FT-DEMO-0006', 'street-01.jpg', 'INSPECTION_PHOTO', 'inspector2'),
    ('FT-DEMO-0006', 'lit-01.jpg', 'INSPECTION_PHOTO', 'inspector2'),
    ('FT-DEMO-0007', 'damaged-02.jpg', 'INSPECTION_PHOTO', 'inspector3'),
    ('FT-DEMO-0007', 'damaged-03.jpg', 'INSPECTION_PHOTO', 'inspector3'),
    ('FT-DEMO-0008', 'damaged-06.jpg', 'INSPECTION_PHOTO', 'inspector2'),
    ('FT-DEMO-0009', 'damaged-02.jpg', 'INSPECTION_PHOTO', 'inspector2'),
    ('FT-DEMO-0010', 'unlit-02.jpg', 'INSPECTION_PHOTO', 'inspector3'),
    ('FT-DEMO-0010', 'lit-01.jpg', 'ACCEPTANCE_PHOTO', 'inspector3'),
    ('FT-DEMO-0011', 'street-01.jpg', 'INSPECTION_PHOTO', 'inspector2'),
    ('FT-DEMO-0012', 'street-01.jpg', 'INSPECTION_PHOTO', 'inspector2'),
    ('FT-2026-0001', 'unlit-02.jpg', 'INSPECTION_PHOTO', 'inspector1'),
    ('FT-2026-0002', 'unlit-02.jpg', 'INSPECTION_PHOTO', 'inspector1');

CREATE TEMP TABLE tomori_seed_media (
    filename text PRIMARY KEY, sha256 text UNIQUE, width int, height int, file_size bigint
) ON COMMIT DROP;
INSERT INTO tomori_seed_media VALUES
    ('damaged-01.jpg', 'ad59144f0a83fec986ee69e3325b28a30ef0b92a3b4e8ac11cf92ac5842a0303', 416, 416, 14857),
    ('damaged-02.jpg', 'ed492eb6041817720697246be75c6d7de082ff9bd7de3012fc4bd6e1da85c6f8', 416, 416, 31280),
    ('damaged-03.jpg', '7998f54cf5092375b204ee3a1bab6b85b86e414cbdd459d92b9c931be8bd336a', 416, 416, 33362),
    ('damaged-06.jpg', 'f5285996e9b373ae4034231d388aa575a4031e49e51dfe31e2b0795ecdfe2b87', 416, 416, 29156),
    ('lit-01.jpg', '38f69d335073d2ed8bf781fc119f947a240c78df961b4de804368d9d33d4f63d', 1280, 720, 137117),
    ('lit-02.jpg', '0957df2cd6b094c2701ffc3c3a4deca8756187b21dbad0d6fa2d5ee373beb7b6', 640, 640, 21475),
    ('street-01.jpg', '045d59d664756fda81a46d39201ed80f09439b731182da4e7e4dd3245ba31d63', 1280, 720, 154213),
    ('unlit-02.jpg', 'd4817810026f6e2d257c9915c7509d4e814153f8299ef8101bdb4a8ca739aadd', 640, 640, 18666);

DELETE FROM tomori_seed_media m WHERE NOT EXISTS (
    SELECT 1 FROM tomori_seed_evidences e JOIN tomori_seed_tickets t USING (ticket_no)
    WHERE e.filename = m.filename
);

CREATE TEMP TABLE tomori_seed_inserted (kind text, id bigint, natural_key text, PRIMARY KEY (kind, id)) ON COMMIT DROP;
CREATE TEMP TABLE tomori_seed_counts (kind text PRIMARY KEY, created bigint NOT NULL) ON COMMIT DROP;

-- 锁序与应用写授权的顺序一致。新实体在提交前对其他事务不可见。
DO $$
DECLARE
    k record;
BEGIN
    PERFORM a.id FROM accounts a JOIN tomori_seed_accounts w USING (username)
        ORDER BY a.id FOR UPDATE OF a;
    PERFORM r.id FROM maintenance_regions r JOIN tomori_seed_regions w USING (region_code)
        ORDER BY r.id FOR UPDATE OF r;
    FOR k IN SELECT a.id AS aid, r.id AS rid, w.scope_type
        FROM tomori_seed_scopes w JOIN accounts a USING (username)
        JOIN maintenance_regions r USING (region_code) ORDER BY aid, rid, w.scope_type
    LOOP
        PERFORM pg_advisory_xact_lock(hashtextextended(format('tomori:scope:%s:%s:%s', k.aid, k.rid, k.scope_type), 0));
    END LOOP;
END $$;

WITH added AS (
    INSERT INTO accounts (username, password_hash, full_name, skills, max_active_dispatch, employee_no)
    SELECT username, coalesce(nullif(current_setting('tomori.seed_' || lower(role_code) || '_hash', true), ''),
        '$argon2id$v=19$m=65536,t=3,p=4$WsAWhV9WlmcDwKE39xkjjw$FrBQfBM4tFlP6+J99izFIiAf8RsfpLRg69YMNr2iosM'),
        full_name, skills, capacity, employee_no FROM tomori_seed_accounts
    ON CONFLICT (username) DO NOTHING RETURNING id, username
) INSERT INTO tomori_seed_inserted SELECT 'ACCOUNT', id, username FROM added;

WITH added AS (
    INSERT INTO maintenance_regions (region_code, name, level, description)
    SELECT region_code, name, level, description FROM tomori_seed_regions WHERE parent_code IS NULL
    ON CONFLICT (region_code) DO NOTHING RETURNING id, region_code
) INSERT INTO tomori_seed_inserted SELECT 'MAINTENANCE_REGION', id, region_code FROM added;
WITH added AS (
    INSERT INTO maintenance_regions (region_code, name, parent_region_id, level, description)
    SELECT w.region_code, w.name, parent.id, w.level, w.description FROM tomori_seed_regions w
    JOIN maintenance_regions parent ON parent.region_code = w.parent_code
    ON CONFLICT (region_code) DO NOTHING RETURNING id, region_code
) INSERT INTO tomori_seed_inserted SELECT 'MAINTENANCE_REGION', id, region_code FROM added;

INSERT INTO account_roles (account_id, role_id)
SELECT i.id, r.id FROM tomori_seed_inserted i JOIN tomori_seed_accounts w ON w.username = i.natural_key
JOIN roles r ON r.code = w.role_code WHERE i.kind = 'ACCOUNT';

WITH added AS (
    INSERT INTO scope_authorizations (account_id, region_id, scope_type, granted_by_account_id, valid_from, remark)
    SELECT a.id, r.id, w.scope_type, (SELECT id FROM accounts WHERE username = 'admin'),
        c.seed_now - interval '30 days', w.remark
    FROM tomori_seed_scopes w JOIN accounts a USING (username) JOIN maintenance_regions r USING (region_code)
    CROSS JOIN tomori_seed_config c
    WHERE EXISTS (SELECT 1 FROM tomori_seed_inserted i WHERE (i.kind, i.id) IN (('ACCOUNT', a.id), ('MAINTENANCE_REGION', r.id)))
    RETURNING id
) INSERT INTO tomori_seed_counts SELECT 'scopes', count(*) FROM added;

WITH added AS (
    INSERT INTO lighting_points (point_code, region_id, name, road_name, road_level, longitude, latitude, lamp_count, pole_number)
    SELECT w.point_code, r.id, w.name, w.road_name, w.road_level, w.longitude, w.latitude, w.lamp_count, w.point_code
    FROM tomori_seed_points w JOIN maintenance_regions r USING (region_code)
    ON CONFLICT (point_code) DO NOTHING RETURNING id, point_code
) INSERT INTO tomori_seed_inserted SELECT 'LIGHTING_POINT', id, point_code FROM added;
WITH added AS (
    INSERT INTO facility_assets (asset_code, lighting_point_id, asset_type, name, rated_power_w, importance)
    SELECT w.asset_code, p.id, w.asset_type, w.name, w.rated_power_w, w.importance
    FROM tomori_seed_assets w JOIN lighting_points p USING (point_code)
    ON CONFLICT (asset_code) DO NOTHING RETURNING id, asset_code
) INSERT INTO tomori_seed_inserted SELECT 'FACILITY_ASSET', id, asset_code FROM added;

-- 当轮只写新票据的历史；重放允许用户修改标题、推进状态或添加现场记录。
CREATE TEMP TABLE tomori_seed_new_tickets (id bigint PRIMARY KEY, ticket_no text UNIQUE) ON COMMIT DROP;
WITH spec AS (
    SELECT w.*, p.id AS pid, r.id AS rid, a.id AS aid, u.id AS uid, p.road_level, a.importance,
        c.seed_now, c.seed_now - make_interval(hours => w.hours_ago) AS ts,
        (SELECT max(inspected) FROM tomori_seed_rounds d WHERE d.ticket_no = w.ticket_no AND d.decision = 'APPROVED') AS closed_hours,
        (SELECT count(*) FROM tomori_seed_rounds d WHERE d.ticket_no = w.ticket_no AND d.decision = 'REJECTED') AS rejected,
        (SELECT min(coalesce(inspected, completed, accepted, dispatched)) FROM tomori_seed_rounds d WHERE d.ticket_no=w.ticket_no) AS last_hours
    FROM tomori_seed_tickets w JOIN lighting_points p USING (point_code) JOIN maintenance_regions r USING (region_code)
    JOIN facility_assets a USING (asset_code) JOIN accounts u ON u.username = w.reporter CROSS JOIN tomori_seed_config c
), added AS (
    INSERT INTO fault_tickets (ticket_no, region_id, lighting_point_id, facility_asset_id, report_source, fault_type,
        title, description, status, priority, grading_score, grading_snapshot_json, reporter_account_id, confirmed_by_inspector,
        confirmed_by_inspector_id, confirmed_at, repair_deadline_at, ai_suggestion_json, ai_max_confidence, is_sla_overdue,
        overdue_stage, overdue_marked_at, rework_count, manual_review_reason, cancel_reason, cancelled_by_account_id,
        cancelled_at, closed_at, created_at, updated_at)
    SELECT ticket_no, rid, pid, aid, report_source, fault_type, title, description, status, priority,
        CASE WHEN ticket_no = 'FT-2026-0001' THEN 65 END,
        CASE WHEN priority IS NOT NULL THEN jsonb_build_object('rule_code','grading_rules','rule_version',1,'priority',priority,
            'matched_rule_id', CASE priority WHEN 'P1' THEN 'R1_SAFETY_OR_EXPRESS_CRITICAL' WHEN 'P2' THEN 'R2_EXPRESS_OR_MAIN_CORE_OR_CRITICAL_ASSET' ELSE 'R3_BRANCH_OR_MAIN_MINOR' END,
            'emergency_action_required', safety_flag, 'inputs', jsonb_build_object('fault_type',fault_type,'road_level',road_level,
            'asset_importance',importance,'safety_flag',safety_flag)) END,
        uid, priority IS NOT NULL, CASE WHEN priority IS NOT NULL THEN uid END, CASE WHEN priority IS NOT NULL THEN ts END,
        CASE WHEN priority IS NOT NULL THEN ts + interval '48 hours' END,
        CASE WHEN report_source = 'AI_CANDIDATE' THEN '{"simulation":true,"primary_fault_type":"LAMP_OUT","max_fused_confidence":0.6,"requires_inspector_confirmation":true,"detected_classes":["streetlight_off"]}'::jsonb END,
        CASE WHEN report_source = 'AI_CANDIDATE' THEN 0.6 END, ticket_no = 'FT-DEMO-0009',
        CASE WHEN ticket_no = 'FT-DEMO-0009' THEN 'REPAIR' END, CASE WHEN ticket_no = 'FT-DEMO-0009' THEN seed_now END,
        rejected, CASE WHEN status = 'MANUAL_REVIEW' THEN 'rework_threshold_exceeded' END, cancel_reason,
        CASE WHEN cancelled IS NOT NULL THEN uid END, seed_now - make_interval(hours => cancelled),
        seed_now - make_interval(hours => closed_hours), ts, seed_now - make_interval(hours =>
            CASE WHEN ticket_no = 'FT-DEMO-0009' THEN 0 ELSE coalesce(cancelled,last_hours,hours_ago) END)
    FROM spec WHERE NOT EXISTS (SELECT 1 FROM fault_tickets t WHERE t.ticket_no = spec.ticket_no)
        AND NOT EXISTS (SELECT 1 FROM fault_tickets occupied WHERE occupied.lighting_point_id = spec.pid
            AND occupied.fault_type = spec.fault_type AND occupied.status NOT IN ('CLOSED', 'CANCELLED'))
    ON CONFLICT (ticket_no) DO NOTHING RETURNING id, ticket_no
) INSERT INTO tomori_seed_new_tickets SELECT id, ticket_no FROM added;
INSERT INTO tomori_seed_inserted SELECT 'FAULT_TICKET', id, ticket_no FROM tomori_seed_new_tickets;

INSERT INTO audit_logs (request_id, action, resource_type, resource_id, method, path, response_status, business_snapshot_json)
SELECT gen_random_uuid(), 'DEMO_SEED_ENTITY_CREATED', kind, id, 'POST', '/internal/demo-seed', 201,
    jsonb_build_object('version', 1, 'natural_key', natural_key) FROM tomori_seed_inserted;

DO $$
DECLARE problem text;
BEGIN
    WITH wanted(kind, id, natural_key, valid) AS (
        SELECT 'ACCOUNT', a.id, a.username, a.status = 'ACTIVE' AND EXISTS (
            SELECT 1 FROM account_roles ar JOIN roles role ON role.id = ar.role_id
            WHERE ar.account_id = a.id AND role.code = w.role_code)
        FROM tomori_seed_accounts w JOIN accounts a USING (username)
        UNION ALL SELECT 'MAINTENANCE_REGION', r.id, r.region_code, r.is_active AND r.parent_region_id IS NOT DISTINCT FROM parent.id
        FROM tomori_seed_regions w JOIN maintenance_regions r USING (region_code) LEFT JOIN maintenance_regions parent ON parent.region_code=w.parent_code
        UNION ALL SELECT 'LIGHTING_POINT', p.id, p.point_code, p.region_id = r.id
        FROM tomori_seed_points w JOIN lighting_points p USING (point_code) JOIN maintenance_regions r USING (region_code)
        UNION ALL SELECT 'FACILITY_ASSET', a.id, a.asset_code, a.lighting_point_id = p.id
        FROM tomori_seed_assets w JOIN facility_assets a USING (asset_code) JOIN lighting_points p USING (point_code)
        UNION ALL SELECT 'FAULT_TICKET', t.id, t.ticket_no,
            (t.region_id, t.lighting_point_id, t.facility_asset_id, t.reporter_account_id) IS NOT DISTINCT FROM (r.id, p.id, a.id, u.id)
        FROM tomori_seed_tickets w JOIN fault_tickets t USING (ticket_no) JOIN maintenance_regions r ON r.region_code = w.region_code
        JOIN lighting_points p ON p.point_code = w.point_code JOIN facility_assets a ON a.asset_code = w.asset_code JOIN accounts u ON u.username = w.reporter
    ) SELECT natural_key INTO problem FROM wanted w WHERE NOT valid OR NOT EXISTS (
        SELECT 1 FROM audit_logs log WHERE log.action = 'DEMO_SEED_ENTITY_CREATED' AND log.resource_type = w.kind AND log.resource_id = w.id
        AND log.method = 'POST' AND log.path = '/internal/demo-seed' AND log.business_snapshot_json = jsonb_build_object('version',1,'natural_key',w.natural_key)
    ) LIMIT 1;
    IF FOUND THEN RAISE EXCEPTION '演示实体来源无法确认或所属关系已变更: %', problem; END IF;

    SELECT concat_ws('/', username, region_code, w.scope_type) INTO problem
    FROM tomori_seed_scopes w JOIN accounts a USING (username) JOIN maintenance_regions r USING (region_code)
    CROSS JOIN tomori_seed_config c WHERE NOT EXISTS (
        SELECT 1 FROM scope_authorizations s WHERE (s.account_id,s.region_id,s.scope_type)=(a.id,r.id,w.scope_type)
        AND s.is_active AND s.valid_from <= least(c.seed_now,clock_timestamp())
        AND (s.valid_to IS NULL OR s.valid_to > greatest(c.seed_now,clock_timestamp()))
    ) LIMIT 1;
    IF FOUND THEN RAISE EXCEPTION '演示授权缺失、已撤销或不在有效期: %', problem; END IF;
END $$;

WITH spec AS (
    SELECT t.id AS ticket_id, t.report_source, e.evidence_type, a.id AS uploader_id, m.*,
        'demo/' || m.sha256 || '.jpg' AS storage_path,
        CASE WHEN t.report_source = 'AI_CANDIDATE' THEN gen_random_uuid() END AS analysis_id,
        coalesce(CASE WHEN e.evidence_type = 'ACCEPTANCE_PHOTO' THEN t.closed_at END, t.created_at) AS photographed_at
    FROM tomori_seed_new_tickets n JOIN fault_tickets t ON t.id = n.id
    JOIN tomori_seed_evidences e ON e.ticket_no = n.ticket_no JOIN tomori_seed_media m USING (filename)
    JOIN accounts a ON a.username = e.uploader
), added AS (
    INSERT INTO fault_evidences (ticket_id, analysis_id, evidence_type, media_mime, storage_path, file_size_bytes,
        sha256, image_width, image_height, ai_result_json, ai_is_baseline_mode, uploaded_by_account_id, captured_at, created_at)
    SELECT ticket_id, analysis_id, evidence_type, 'image/jpeg', storage_path, file_size, sha256, width, height,
        CASE WHEN analysis_id IS NOT NULL THEN jsonb_build_object(
            'analysis_id', analysis_id, 'inference_mode', 'baseline_pretrained_opencv', 'ai_is_baseline_mode', true,
            'model_version', 'demo-simulation', 'image_width', width, 'image_height', height,
            'original_image_url', storage_path, 'primary_fault_type_suggestion', 'LAMP_OUT', 'max_fused_confidence', 0.6,
            'requires_inspector_confirmation', true, 'replaces_electrical_safety_check', false,
            'disclaimer', '演示模拟：未运行模型，检测框和置信度仅用于界面演示，须巡查员现场确认。',
            'image_quality', '{"quality_grade":"warn","laplacian_var":0,"brightness_mean_v":0,"overexposed_ratio":0,"underexposed_ratio":0,"scene_lighting":"night","warnings":["演示模拟，未测量图片质量"]}'::jsonb,
            'candidates', jsonb_build_array(jsonb_build_object(
                'candidate_id', analysis_id::text || ':1', 'raw_class', 'streetlight_off', 'candidate_fault_type', 'LAMP_OUT',
                'visual_signal_state', 'LAMP_OUT', 'is_fault_candidate', true,
                'bbox_norm', jsonb_build_array(0.25,0.25,0.5,0.5), 'bbox_px', jsonb_build_array(width/4,height/4,width/2,height/2),
                'yolo_confidence', 0.6, 'fused_confidence', 0.6, 'suggested_severity_hint', 'P2',
                'opencv_roi_metrics', '{"roi_v_mean":0,"roi_v_p95":0,"bg_ring_v_median":0,"luminance_contrast":0,"green_foliage_ratio":0,"edge_density":0,"fusion_status":"baseline_heuristic"}'::jsonb,
                'diagnostic_summary', '演示模拟候选，待巡查员核验。', 'requires_inspector_confirmation', true,
                'replaces_electrical_safety_check', false))) END,
        analysis_id IS NOT NULL, uploader_id, photographed_at, photographed_at
    FROM spec RETURNING id
) INSERT INTO tomori_seed_counts SELECT 'evidences', count(*) FROM added;

DO $$
DECLARE
    w record;
    seed_time timestamptz := (SELECT seed_now FROM tomori_seed_config);
    admin_id bigint := (SELECT id FROM accounts WHERE username = 'admin');
    tech_id bigint;
    inspector_id bigint;
    repair_scope scope_authorizations%ROWTYPE;
    manage_scope scope_authorizations%ROWTYPE;
    dispatch_id bigint;
    repair_id bigint;
    acceptance_id bigint;
    active_rework_id bigint;
    previous_ticket_id bigint;
    dispatch_time timestamptz;
    accepted_time timestamptz;
    finish_time timestamptz;
    inspected_time timestamptz;
    deadline timestamptz;
    history_floor timestamptz;
    serial_prefix text;
    serial_no bigint;
    exceeds_limit boolean;
BEGIN
    FOR w IN SELECT d.*, t.id AS ticket_id, t.region_id, t.created_at, t.repair_deadline_at
        FROM tomori_seed_rounds d JOIN tomori_seed_new_tickets n USING (ticket_no)
        JOIN fault_tickets t ON t.id = n.id ORDER BY d.ticket_no, d.round_no
    LOOP
        IF previous_ticket_id IS DISTINCT FROM w.ticket_id THEN
            active_rework_id := NULL;
            history_floor := w.created_at;
            previous_ticket_id := w.ticket_id;
        END IF;
        SELECT id INTO STRICT tech_id FROM accounts WHERE username = w.technician;
        SELECT * INTO STRICT repair_scope FROM scope_authorizations s
            WHERE s.account_id = tech_id AND s.region_id = w.region_id AND s.scope_type = 'REPAIR' AND s.is_active;
        SELECT * INTO STRICT manage_scope FROM scope_authorizations s
            WHERE s.account_id = admin_id AND s.region_id = w.region_id AND s.scope_type = 'MANAGE' AND s.is_active;
        dispatch_time := greatest(history_floor, repair_scope.valid_from, manage_scope.valid_from,
            seed_time - make_interval(hours => w.dispatched));
        deadline := CASE WHEN w.repair_deadline_at > dispatch_time THEN w.repair_deadline_at ELSE dispatch_time + interval '48 hours' END;
        accepted_time := CASE WHEN w.accepted IS NOT NULL THEN least(deadline,
            greatest(dispatch_time, seed_time - make_interval(hours => w.accepted))) END;
        IF dispatch_time > seed_time OR dispatch_time >= manage_scope.valid_to
            OR coalesce(accepted_time, dispatch_time) >= repair_scope.valid_to THEN
            RAISE EXCEPTION '演示派工时刻超出授权窗口: %', w.ticket_no;
        END IF;
        INSERT INTO dispatch_records (ticket_id, rework_order_id, region_id, technician_account_id,
            scope_authorization_id, dispatched_by_account_id, dispatch_mode, status, candidate_snapshot_json,
            dispatched_at, accept_deadline_at, accepted_at, created_at)
        VALUES (w.ticket_id, active_rework_id, w.region_id, tech_id, repair_scope.id, admin_id, 'MANUAL',
            CASE WHEN accepted_time IS NULL THEN 'PENDING_ACCEPT' ELSE 'ACCEPTED' END,
            jsonb_build_object('remark', w.remark), dispatch_time, deadline, accepted_time, dispatch_time)
        RETURNING id INTO dispatch_id;
        IF w.completed IS NULL THEN CONTINUE; END IF;

        finish_time := greatest(accepted_time, seed_time - make_interval(hours => w.completed));
        INSERT INTO repair_processes (dispatch_record_id, ticket_id, technician_account_id, arrived_at,
            electrical_safety_checked, safety_checklist_json, safety_note, root_cause, repair_summary,
            repair_started_at, repair_finished_at, created_at, updated_at)
        VALUES (dispatch_id, w.ticket_id, tech_id, least(accepted_time + interval '30 minutes', finish_time), true,
            '{"power_isolated":true,"voltage_verified_zero":true,"insulation_intact":true,"grounding_connected":true,"ppe_worn":true}',
            w.safety_note, w.root_cause, w.summary, least(accepted_time + interval '1 hour', finish_time),
            finish_time, finish_time, finish_time) RETURNING id INTO repair_id;
        INSERT INTO material_usages (repair_process_id, ticket_id, material_code, material_name, quantity, unit, unit_price, created_at)
        VALUES (repair_id, w.ticket_id, w.material_code, w.material_name, w.quantity, w.unit, w.unit_price, finish_time);
        UPDATE dispatch_records SET status = 'COMPLETED', completed_at = finish_time, completed_repair_id = repair_id WHERE id = dispatch_id;
        IF w.decision IS NULL THEN CONTINUE; END IF;

        inspected_time := greatest(finish_time, seed_time - make_interval(hours => w.inspected));
        SELECT id INTO STRICT inspector_id FROM accounts WHERE username = w.inspector;
        IF NOT EXISTS (SELECT 1 FROM scope_authorizations s WHERE s.account_id = inspector_id
            AND s.region_id = w.region_id AND s.scope_type = 'INSPECT' AND s.is_active
            AND s.valid_from <= inspected_time AND (s.valid_to IS NULL OR s.valid_to > inspected_time)) THEN
            RAISE EXCEPTION '演示验收时刻超出授权窗口: %', w.ticket_no;
        END IF;

        -- 先落验收记录，再创建返修并回填双向引用，满足两边即时外键与 CHECK。
        INSERT INTO acceptance_records (ticket_id, repair_process_id, inspector_account_id, decision, comment, accepted_at, created_at)
        VALUES (w.ticket_id, repair_id, inspector_id, 'APPROVED', w.comment, inspected_time, inspected_time) RETURNING id INTO acceptance_id;
        IF active_rework_id IS NOT NULL THEN
            UPDATE rework_orders SET status = CASE w.decision WHEN 'APPROVED' THEN 'PASSED' ELSE 'CANCELLED' END,
                closed_at = inspected_time, updated_at = inspected_time WHERE id = active_rework_id;
        END IF;
        IF w.decision = 'REJECTED' THEN
            exceeds_limit := w.round_no > 2;
            serial_prefix := 'RW-' || to_char(inspected_time AT TIME ZONE 'Asia/Shanghai', 'YYYYMMDD') || '-';
            PERFORM pg_advisory_xact_lock(hashtextextended('rework_no:' || substring(serial_prefix from 4 for 8), 0));
            SELECT coalesce(max(substring(rework_no from 13)::bigint), 0) + 1 INTO serial_no
                FROM rework_orders WHERE rework_no LIKE serial_prefix || '%' AND substring(rework_no from 13) ~ '^[0-9]{1,4}$';
            INSERT INTO rework_orders (rework_no, ticket_id, source_acceptance_id, round_no, region_id,
                status, reject_reason, requires_manual_review, created_at, updated_at)
            VALUES (serial_prefix || CASE WHEN serial_no <= 9999 THEN lpad(serial_no::text, 4, '0')
                ELSE upper(left(replace(gen_random_uuid()::text, '-', ''), 8)) END,
                w.ticket_id, acceptance_id, w.round_no, w.region_id,
                CASE WHEN exceeds_limit THEN 'IN_MANUAL_REVIEW' ELSE 'PENDING_DISPATCH' END,
                w.comment, exceeds_limit, inspected_time, inspected_time) RETURNING id INTO active_rework_id;
            UPDATE acceptance_records SET decision = 'REJECTED', rework_order_id = active_rework_id WHERE id = acceptance_id;
            history_floor := inspected_time;
        END IF;
    END LOOP;
END $$;

INSERT INTO tomori_seed_counts (kind, created)
SELECT c.kind, count(i.id) FROM (VALUES ('accounts','ACCOUNT'), ('regions','MAINTENANCE_REGION'),
    ('points','LIGHTING_POINT'), ('assets','FACILITY_ASSET'), ('tickets','FAULT_TICKET')) AS c(kind, entity_type)
LEFT JOIN tomori_seed_inserted i ON i.kind = c.entity_type GROUP BY c.kind
UNION ALL SELECT 'dispatches', count(*) FROM dispatch_records d JOIN tomori_seed_new_tickets n ON n.id = d.ticket_id
UNION ALL SELECT 'repairs', count(*) FROM repair_processes r JOIN tomori_seed_new_tickets n ON n.id = r.ticket_id
UNION ALL SELECT 'acceptances', count(*) FROM acceptance_records a JOIN tomori_seed_new_tickets n ON n.id = a.ticket_id
UNION ALL SELECT 'reworks', count(*) FROM rework_orders r JOIN tomori_seed_new_tickets n ON n.id = r.ticket_id;

WITH tickets AS (
    SELECT t.*, CASE t.report_source WHEN 'MANUAL_ADMIN' THEN 'ADMIN' ELSE 'INSPECTOR' END AS reporter_role,
        CASE t.report_source WHEN 'AI_CANDIDATE' THEN 'AI_CANDIDATE_PENDING' ELSE 'PENDING_DISPATCH' END AS initial_status
    FROM fault_tickets t JOIN tomori_seed_new_tickets n ON n.id = t.id
), dispatches AS (
    SELECT d.*, CASE WHEN d.rework_order_id IS NULL THEN 'PENDING_DISPATCH' ELSE 'REWORK_PENDING_DISPATCH' END AS initial_status,
        jsonb_strip_nulls(jsonb_build_object('dispatch_id', d.id, 'rework_order_id', d.rework_order_id)) AS snapshot
    FROM dispatch_records d JOIN tickets t ON t.id = d.ticket_id
), reviews AS (
    SELECT a.*, d.technician_account_id, d.rework_order_id AS repaired_rework, r.rework_no, r.round_no, r.requires_manual_review,
        CASE WHEN a.decision = 'APPROVED' THEN 'CLOSED' WHEN r.requires_manual_review THEN 'MANUAL_REVIEW'
            ELSE 'REWORK_PENDING_DISPATCH' END AS next_status
    FROM dispatches d JOIN acceptance_records a ON a.repair_process_id = d.completed_repair_id
    LEFT JOIN rework_orders r ON r.id = a.rework_order_id
), events(ticket_id, at, actor_id, actor_role, action, resource_type, resource_id, prior_status, next_status,
          snapshot, dispatch_id, tech_id, event_order) AS (
    SELECT t.id, t.created_at, t.reporter_account_id, t.reporter_role,
        CASE t.report_source WHEN 'AI_CANDIDATE' THEN 'AI_CANDIDATE_GENERATED' ELSE 'TICKET_CREATED' END,
        'FAULT_TICKET', t.id, NULL, t.initial_status, jsonb_build_object('to_status',t.initial_status,'priority',t.priority),
        NULL::bigint, NULL::bigint, 0
    FROM tickets t
    UNION ALL
    SELECT t.id, t.created_at, t.reporter_account_id, t.reporter_role, 'TICKET_GRADED', 'FAULT_TICKET', t.id,
        NULL, NULL, t.grading_snapshot_json, NULL, NULL, 1
    FROM tickets t WHERE t.grading_snapshot_json IS NOT NULL
    UNION ALL
    SELECT d.ticket_id, e.at, e.actor_id, e.actor_role, e.action, 'FAULT_TICKET', d.ticket_id,
        e.prior_status, e.next_status, d.snapshot || e.snapshot,
        CASE WHEN e.action = 'TICKET_DISPATCHED' THEN d.id END, d.technician_account_id, e.event_order
    FROM dispatches d CROSS JOIN LATERAL (VALUES
        (d.dispatched_at, d.dispatched_by_account_id, 'ADMIN', 'TICKET_DISPATCHED', d.initial_status, 'DISPATCHED',
            jsonb_build_object('technician_account_id', d.technician_account_id, 'scope_authorization_id', d.scope_authorization_id,
                'dispatch_mode', d.dispatch_mode), 2),
        (d.accepted_at, d.technician_account_id, 'TECHNICIAN', 'DISPATCH_ACCEPTED', 'DISPATCHED', 'IN_REPAIR', '{}'::jsonb, 3),
        (d.completed_at, d.technician_account_id, 'TECHNICIAN', 'REPAIR_COMPLETED', 'IN_REPAIR', 'PENDING_ACCEPTANCE',
            jsonb_build_object('repair_process_id', d.completed_repair_id, 'material_count',
                (SELECT count(*) FROM material_usages m WHERE m.repair_process_id = d.completed_repair_id)), 4)
    ) e(at, actor_id, actor_role, action, prior_status, next_status, snapshot, event_order) WHERE e.at IS NOT NULL
    UNION ALL
    SELECT a.ticket_id, a.accepted_at, a.inspector_account_id, 'INSPECTOR', e.action, e.resource_type, e.resource_id,
        e.prior_status, e.next_status, e.snapshot, NULL, a.technician_account_id, e.event_order
    FROM reviews a CROSS JOIN LATERAL (VALUES
        ('ACCEPTANCE_APPROVED', 'FAULT_TICKET', a.ticket_id, 'PENDING_ACCEPTANCE', 'CLOSED',
            jsonb_strip_nulls(jsonb_build_object('acceptance_id',a.id,'repair_process_id',a.repair_process_id,'decision',a.decision,
                'rework_order_id',a.repaired_rework,'evidence_ids',(SELECT jsonb_agg(f.id ORDER BY f.id) FROM fault_evidences f
                    WHERE f.ticket_id=a.ticket_id AND f.evidence_type='ACCEPTANCE_PHOTO'))), 5, a.decision = 'APPROVED'),
        ('ACCEPTANCE_REJECTED', 'FAULT_TICKET', a.ticket_id, 'PENDING_ACCEPTANCE', a.next_status,
            jsonb_build_object('acceptance_id',a.id,'repair_process_id',a.repair_process_id,'decision',a.decision,
                'rework_order_id',a.rework_order_id,'rework_no',a.rework_no,'round_no',a.round_no,'max_rework_rounds',2,
                'exceed_threshold',a.requires_manual_review), 5, a.decision = 'REJECTED'),
        ('REWORK_CREATED', 'REWORK', a.rework_order_id, NULL, NULL,
            jsonb_build_object('rework_no',a.rework_no,'round_no',a.round_no,'requires_manual_review',a.requires_manual_review,
                'source_acceptance_id',a.id,'status',CASE WHEN a.requires_manual_review THEN 'IN_MANUAL_REVIEW' ELSE 'PENDING_DISPATCH' END),
            6, a.decision = 'REJECTED'),
        ('REWORK_MANUAL_REVIEW_REQUIRED', 'FAULT_TICKET', a.ticket_id, NULL, NULL,
            jsonb_build_object('rework_order_id',a.rework_order_id,'rework_no',a.rework_no,'round_no',a.round_no,
                'max_rework_rounds',2,'manual_review_reason','rework_threshold_exceeded'),
            7, a.decision = 'REJECTED' AND a.requires_manual_review)
    ) e(action, resource_type, resource_id, prior_status, next_status, snapshot, event_order, enabled) WHERE e.enabled
    UNION ALL
    SELECT t.id, t.cancelled_at, t.cancelled_by_account_id, t.reporter_role, 'TICKET_CANCELLED', 'FAULT_TICKET', t.id,
        'PENDING_DISPATCH', 'CANCELLED', '{}'::jsonb, NULL, NULL, 8
    FROM tickets t WHERE t.status = 'CANCELLED'
    UNION ALL
    SELECT t.id, t.overdue_marked_at, NULL, NULL, 'SLA_TIMEOUT_MARKED', 'FAULT_TICKET', t.id, NULL, NULL,
        jsonb_build_object('ticket_no',t.ticket_no,'status',t.status,'priority',t.priority,'overdue_stage',t.overdue_stage,
            'repair_deadline_at',t.repair_deadline_at), d.id, d.technician_account_id, 9
    FROM tickets t JOIN dispatches d ON d.ticket_id = t.id AND d.status = 'ACCEPTED' WHERE t.is_sla_overdue
), audited AS (
    INSERT INTO audit_logs (request_id, actor_account_id, actor_username, actor_role_code, action, resource_type,
        resource_id, ticket_id, method, path, response_status, business_snapshot_json, created_at)
    SELECT gen_random_uuid(), e.actor_id, a.username, e.actor_role, e.action, e.resource_type, e.resource_id, e.ticket_id,
        'POST', CASE e.action WHEN 'SLA_TIMEOUT_MARKED' THEN '/api/v1/sla/scan' ELSE '/internal' END, 200,
        e.snapshot || CASE WHEN e.prior_status IS NOT NULL THEN jsonb_build_object('from_status',e.prior_status,'to_status',e.next_status)
            ELSE '{}'::jsonb END, e.at
    FROM events e LEFT JOIN accounts a ON a.id = e.actor_id ORDER BY e.at, e.ticket_id, e.event_order
), notices AS (
    SELECT e.*, t.ticket_no, t.title, t.region_id, t.reporter_account_id, t.overdue_stage, n.event_type, n.audience
    FROM events e JOIN tickets t ON t.id = e.ticket_id CROSS JOIN LATERAL (VALUES
        ('TICKET_CONFIRMED', 'ADMINS', e.action = 'TICKET_CREATED'),
        ('AI_CANDIDATE_CREATED', 'REPORTER', e.action = 'AI_CANDIDATE_GENERATED'),
        ('TICKET_DISPATCHED', 'TECH', e.action = 'TICKET_DISPATCHED'),
        ('DISPATCH_ACCEPTED', 'ADMINS_REPORTER', e.action = 'DISPATCH_ACCEPTED'),
        ('REPAIR_COMPLETED', 'INSPECTORS_REPORTER', e.action = 'REPAIR_COMPLETED'),
        ('ACCEPTANCE_APPROVED', 'TECH', e.action = 'ACCEPTANCE_APPROVED'),
        ('TICKET_CLOSED', 'TECH_REPORTER', e.action = 'ACCEPTANCE_APPROVED'),
        ('ACCEPTANCE_REJECTED', 'ADMINS_TECH', e.action = 'ACCEPTANCE_REJECTED'),
        ('REWORK_CREATED', 'ADMINS_TECH', e.action = 'ACCEPTANCE_REJECTED'),
        ('REWORK_MANUAL_REVIEW_REQUIRED', 'ALL_ADMINS', e.action = 'REWORK_MANUAL_REVIEW_REQUIRED'),
        ('TICKET_CANCELLED', 'ADMINS', e.action = 'TICKET_CANCELLED'),
        ('REPAIR_SLA_TIMEOUT', 'ADMINS_TECH', e.action = 'SLA_TIMEOUT_MARKED')
    ) n(event_type, audience, enabled) WHERE n.enabled
)
INSERT INTO notification_tasks (recipient_account_id, event_type, title, body, payload_json,
    related_ticket_id, related_dispatch_id, created_at, updated_at)
SELECT recipients.id, n.event_type, left(format('工单 %s：%s', n.ticket_no, n.title), 128),
    CASE WHEN n.action = 'SLA_TIMEOUT_MARKED' THEN format('工单 %s 已超过维修期限，请及时处理。', n.ticket_no)
         WHEN n.next_status IS NOT NULL THEN format('工单 %s 当前状态为 %s。', n.ticket_no, n.next_status)
         ELSE format('工单 %s 返修轮次超过阈值，请人工复核。', n.ticket_no) END,
    jsonb_build_object('ticket_id',n.ticket_id,'deep_link','/tickets/' || n.ticket_id)
        || CASE WHEN n.action = 'SLA_TIMEOUT_MARKED' THEN jsonb_build_object('overdue_stage',n.overdue_stage)
                WHEN n.prior_status IS NOT NULL THEN jsonb_build_object('from_status',n.prior_status,'to_status',n.next_status)
                ELSE '{}'::jsonb END,
    n.ticket_id, n.dispatch_id, n.at, n.at
FROM notices n CROSS JOIN LATERAL (
    SELECT id FROM accounts WHERE username = 'admin' AND (n.audience LIKE 'ADMINS%' OR n.audience = 'ALL_ADMINS')
    UNION SELECT n.reporter_account_id WHERE n.audience LIKE '%REPORTER'
    UNION SELECT n.tech_id WHERE n.tech_id IS NOT NULL AND n.audience IN ('TECH','TECH_REPORTER','ADMINS_TECH')
    UNION SELECT a.id FROM scope_authorizations s JOIN accounts a ON a.id = s.account_id
        JOIN account_roles ar ON ar.account_id = a.id JOIN roles r ON r.id = ar.role_id AND r.code = 'INSPECTOR'
        WHERE n.audience = 'INSPECTORS_REPORTER' AND s.region_id = n.region_id AND s.scope_type = 'INSPECT'
        AND a.status = 'ACTIVE' AND s.is_active AND s.valid_from <= n.at AND (s.valid_to IS NULL OR s.valid_to > n.at)
) recipients ORDER BY n.at, n.ticket_id, n.event_order, n.event_type, recipients.id;
