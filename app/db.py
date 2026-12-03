"""SQLite 连接与表结构。

所有写入都在调用方的事务中完成；导入批次是“整批校验通过后才写库”，
因此被退回的批次不会改动任何依据数据。

数据库固定运行在 WAL 模式：制表时的只读长事务可以冻结一份 MVCC 快照，
其他人（其他线程/进程）在制表期间提交的更正不会影响本次制表的取数。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from flask import g, current_app

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS basis (
    photo_no        TEXT NOT NULL,
    basis_no        TEXT NOT NULL,
    year_start      INTEGER NOT NULL,
    year_end        INTEGER NOT NULL,
    refs_json       TEXT NOT NULL DEFAULT '[]',
    refs_raw        TEXT NOT NULL DEFAULT '',
    source_batch_id INTEGER,
    updated_at      TEXT NOT NULL,
    PRIMARY KEY (photo_no, basis_no)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS batches (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    filename      TEXT NOT NULL,
    kind          TEXT NOT NULL DEFAULT 'upload',
    row_count     INTEGER NOT NULL DEFAULT 0,
    inserted      INTEGER NOT NULL DEFAULT 0,
    replaced      INTEGER NOT NULL DEFAULT 0,
    status        TEXT NOT NULL,              -- accepted / rejected
    message       TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL
);

-- 新版制表：成品 CSV 落盘到 REPORTS_DIR（csv_path 存文件名），
-- snapshot_json 不再写入（NULL），取数由制表开始时的只读快照连接逐张照片完成。
-- 旧库记录保留 snapshot_json/csv_text，按原内容预览和下载。
CREATE TABLE IF NOT EXISTS reports (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at           TEXT NOT NULL,      -- 点击“开始制表”的时刻
    started_at           TEXT NOT NULL,
    finished_at          TEXT,
    status               TEXT NOT NULL,      -- running / ready / failed
    snapshot_json        TEXT,               -- 旧版全量依据快照（新版为 NULL）
    csv_text             TEXT NOT NULL DEFAULT '',   -- 旧版成品文本（新版为空）
    csv_path             TEXT NOT NULL DEFAULT '',   -- 新版成品 CSV 文件名（REPORTS_DIR 下）
    photo_count          INTEGER NOT NULL DEFAULT 0,
    basis_count          INTEGER NOT NULL DEFAULT 0,
    pair_count           INTEGER NOT NULL DEFAULT 0,
    pending_photo_count  INTEGER NOT NULL DEFAULT 0,
    record_count         INTEGER NOT NULL DEFAULT 0, -- 清单数据行数（依据对+待补证）
    message              TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_basis_photo ON basis(photo_no);
CREATE INDEX IF NOT EXISTS idx_batches_created ON batches(created_at);
CREATE INDEX IF NOT EXISTS idx_reports_created ON reports(created_at);
"""

# 旧版 reports 表 → 新版结构（旧数据完整保留，仅放宽 snapshot_json、补新列）
_REPORTS_MIGRATION_SQL = """
CREATE TABLE reports_new (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at           TEXT NOT NULL,
    started_at           TEXT NOT NULL,
    finished_at          TEXT,
    status               TEXT NOT NULL,
    snapshot_json        TEXT,
    csv_text             TEXT NOT NULL DEFAULT '',
    csv_path             TEXT NOT NULL DEFAULT '',
    photo_count          INTEGER NOT NULL DEFAULT 0,
    basis_count          INTEGER NOT NULL DEFAULT 0,
    pair_count           INTEGER NOT NULL DEFAULT 0,
    pending_photo_count  INTEGER NOT NULL DEFAULT 0,
    record_count         INTEGER NOT NULL DEFAULT 0,
    message              TEXT NOT NULL DEFAULT ''
);
INSERT INTO reports_new
    (id, created_at, started_at, finished_at, status, snapshot_json, csv_text,
     csv_path, photo_count, basis_count, pair_count, pending_photo_count, message)
SELECT id, created_at, started_at, finished_at, status, snapshot_json, csv_text,
       '', photo_count, basis_count, pair_count, pending_photo_count, message
FROM reports;
DROP TABLE reports;
ALTER TABLE reports_new RENAME TO reports;
CREATE INDEX IF NOT EXISTS idx_reports_created ON reports(created_at);
"""


def _apply_pragmas(conn: sqlite3.Connection) -> None:
    # WAL 是只读快照事务与并发写入共存的前提；mode 会持久化在数据库文件上
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=15000")
    conn.execute("PRAGMA foreign_keys=ON")


def _migrate_reports(conn: sqlite3.Connection) -> None:
    columns = {row[1] for row in conn.execute("PRAGMA table_info(reports)").fetchall()}
    if columns and "csv_path" not in columns:
        conn.executescript(_REPORTS_MIGRATION_SQL)


def connect(db_path: str) -> sqlite3.Connection:
    """供 CLI / 脚本使用的原生连接。"""
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=15)
    conn.row_factory = sqlite3.Row
    _apply_pragmas(conn)
    return conn


def init_db(db_path: str) -> None:
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = connect(db_path)
    try:
        conn.executescript(SCHEMA_SQL)
        _migrate_reports(conn)
        conn.commit()
    finally:
        conn.close()


def get_db() -> sqlite3.Connection:
    """Flask 请求级连接。"""
    if "db" not in g:
        conn = sqlite3.connect(current_app.config["DB_PATH"], timeout=15)
        conn.row_factory = sqlite3.Row
        _apply_pragmas(conn)
        g.db = conn
    return g.db


def snapshot_connection(db_path: str) -> sqlite3.Connection:
    """制表专用只读连接：query_only + 显式事务，冻结制表开始时刻的 MVCC 快照。

    连接 isolation_level=None（autocommit 模式），由调用方显式
    BEGIN/COMMIT，保证跨多条 SELECT 始终读到同一个数据库快照；
    制表期间其他连接提交的更正对本连接不可见。
    """
    conn = sqlite3.connect(db_path, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.isolation_level = None
    return conn


def close_db(exc=None) -> None:
    db = g.pop("db", None)
    if db is not None:
        db.close()
