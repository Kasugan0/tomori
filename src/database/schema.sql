-- ============================================================================
-- Tomori (#141 公共照明故障工单系统) — 数据库建表脚本（schema.sql）
-- ----------------------------------------------------------------------------
-- 结构对应 `migrations/` 至 0012（当前 head：
-- 0012_evidence_cleanup_indexes）；可通过
-- `psql -f src/database/schema.sql` 重建结构。
-- 不含 `alembic_version` 版本台账，由 Alembic 自管。
--
-- 规模（脚本文本静态计数）：19 表 / 80 CHECK / 42 FOREIGN KEY / 17 UNIQUE 约束 +
-- 47 INDEX（含 6 partial UNIQUE INDEX）/ 17 SEQUENCE。
--
-- 当前 Compose 内置数据库镜像基于 postgres:17.12-bookworm；本注释不表示导出来源。
-- 使用：psql -h 127.0.0.1 -p 25432 -U tomori -d <new_db> -f src/database/schema.sql
-- ============================================================================

--
-- PostgreSQL database dump
--


-- Dumped from database version 17.12 (Debian 17.12-1.pgdg12+1)
-- Dumped by pg_dump version 17.12 (Debian 17.12-1.pgdg12+1)

SET statement_timeout = 0;
SET lock_timeout = 0;
SET idle_in_transaction_session_timeout = 0;
SET transaction_timeout = 0;
SET client_encoding = 'UTF8';
SET standard_conforming_strings = on;
SELECT pg_catalog.set_config('search_path', '', false);
SET check_function_bodies = false;
SET xmloption = content;
SET client_min_messages = warning;
SET row_security = off;

SET default_tablespace = '';

SET default_table_access_method = heap;

-- 按逻辑拆分为 < 60 KB 的分片；使用相对路径 \ir 加载（顶层不启用 \restrict）。
\ir schema/01_tables.sql
\ir schema/02_defaults_and_constraints.sql
\ir schema/03_indexes_and_fks.sql
