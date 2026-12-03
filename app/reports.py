"""制表（整册核查清单）服务：快照取数、流式生成、成品落盘。

新清单的工作内存边界（需求约束）：
- 不把整册依据读进内存，也不在内存里拼整份清单；
- 制表开始时打开一个**只读、query_only 的长事务连接**，借 SQLite WAL 的
  MVCC 冻结“开始制表”时刻的数据库快照——制表期间其他人提交的更正，
  互证对、待补证项与全册统计全都看不到，一律按制表开始时已入库的依据计算；
- 逐张照片取数（SELECT DISTINCT 照片号 + 每照片一次带索引的查询），
  内存里同时只有：一张照片的依据、它的计算结果，以及 csv 写入器等固定缓冲；
- 待补证项必须排在所有互证对之后，又不能在内存里积攒：互证对随算随写主临时文件，
  待补证行随算随写另一个临时文件，最后用定长缓冲把待补证文件拼到主文件尾部
  （CSV 排序规则：依据对在前、待补证在后），全程不随册数增长内存；
- 成品先写临时文件再原子改名落盘到 REPORTS_DIR（与数据库同在挂载卷），
  服务重启后仍可按制表编号下载。

生成或写盘报错时，reports 表对应记录置为 failed 并写明原因，不留半成品。
旧库中带 snapshot_json/csv_text 的历史清单按原内容预览和下载（见 parse_legacy_csv）。
"""

from __future__ import annotations

import csv
import io
import os
import shutil
import sqlite3
import tempfile
from pathlib import Path

from .analysis import analyze_photo, pair_checklist_dict, pending_checklist_dict
from .csv_format import CHECKLIST_HEADERS
from .db import connect, snapshot_connection
from .graph import natural_key
from .importer import now_iso

PREVIEW_LIMIT = 100


# ---- 新版流式制表 -----------------------------------------------------------

def _distinct_photos(reader: sqlite3.Connection) -> list[str]:
    rows = reader.execute("SELECT DISTINCT photo_no FROM basis").fetchall()
    # 自然排序与分析引擎的 natural_key 一致（ZP-2 排在 ZP-10 前）
    return sorted((row[0] for row in rows), key=natural_key)


def _photo_basis(reader: sqlite3.Connection, photo: str) -> list[dict]:
    return [
        dict(row)
        for row in reader.execute(
            """
            SELECT photo_no, basis_no, year_start, year_end, refs_json
            FROM basis
            WHERE photo_no = ?
            """,
            (photo,),
        )
    ]


def _mark_failed(db_path: str, report_id: int, exc: BaseException) -> None:
    """用独立短连接把制表记录标为失败（避免干扰调用方连接的事务状态）。"""
    conn = connect(db_path)
    try:
        conn.execute(
            "UPDATE reports SET status = 'failed', finished_at = ?, message = ? WHERE id = ?",
            (now_iso(), f"制表生成或写入失败：{exc}"[:1000], report_id),
        )
        conn.commit()
    finally:
        conn.close()


def start_report(write_conn: sqlite3.Connection, reports_dir: str | Path) -> dict:
    """创建并完成一份制表记录。

    成功返回 {"id", "status": "ready", ...统计}；
    任何生成/写盘异常都被捕获并落 failed 记录，返回 {"id", "status": "failed", ...}，
    不向调用方抛异常（由路由决定跳转/提示）。
    """
    db_path = write_conn.execute("PRAGMA database_list").fetchone()["file"]
    if not db_path:
        raise RuntimeError("无法确定数据库文件路径，不能创建只读快照连接")
    reports_dir = Path(reports_dir)
    reports_dir.mkdir(parents=True, exist_ok=True)

    started = now_iso()
    cursor = write_conn.execute(
        """
        INSERT INTO reports
            (created_at, started_at, finished_at, status, snapshot_json, csv_text,
             csv_path, photo_count, basis_count, pair_count, pending_photo_count,
             record_count, message)
        VALUES (?, ?, NULL, 'running', NULL, '', '', 0, 0, 0, 0, 0, '')
        """,
        (started, started),
    )
    write_conn.commit()
    report_id = int(cursor.lastrowid)

    final_name = f"report-{report_id}.csv"
    final_path = reports_dir / final_name
    tmp_path: Path | None = None
    pending_tmp_path: Path | None = None
    reader: sqlite3.Connection | None = None

    try:
        # 1) 先开只读快照连接并显式开启事务：本事务内看到的就是“开始制表”时刻的依据
        reader = snapshot_connection(db_path)
        reader.execute("BEGIN")

        photos = _distinct_photos(reader)
        total_basis = reader.execute("SELECT COUNT(*) FROM basis").fetchone()[0]

        # 2) 成品先写临时文件（同目录，保证后续 os.replace 是原子改名）。
        #    待补证必须排在所有互证对之后，又不能在内存里积攒待补证清单，
        #    因此互证对写主临时文件、待补证行随算随写另一个临时文件（定长缓冲），
        #    最后用固定长度缓冲把待补证文件拼到主文件尾部——全程不随册数增长内存。
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".report-{report_id}-", suffix=".tmp", dir=str(reports_dir)
        )
        tmp_path = Path(tmp_name)
        pending_fd, pending_tmp_name = tempfile.mkstemp(
            prefix=f".report-{report_id}-pending-", suffix=".tmp", dir=str(reports_dir)
        )
        pending_tmp_path = Path(pending_tmp_name)
        stats = {
            "photo_count": len(photos),
            "basis_count": int(total_basis),
            "pair_count": 0,
            "pending_count": 0,
            "record_count": 0,
        }

        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle, \
             os.fdopen(pending_fd, "w", encoding="utf-8", newline="") as pending_handle:
            writer = csv.writer(handle, lineterminator="\r\n")
            pending_writer = csv.writer(pending_handle, lineterminator="\r\n")
            # UTF-8 BOM 直接写入成品文件，Excel 打开中文不乱码（编码规则与旧版一致）
            handle.write("﻿")
            writer.writerow(CHECKLIST_HEADERS)

            # 3) 逐张照片取数、计算：互证对随算随写主文件，待补证随算随写旁路文件；
            #    内存同时只有当前这一张照片的依据、计算结果和固定写入缓冲。
            for photo in photos:
                basis_rows = _photo_basis(reader, photo)
                result = analyze_photo(basis_rows)
                for pair in result["pairs"]:
                    writer.writerow(
                        [pair_checklist_dict(pair)[h] for h in CHECKLIST_HEADERS]
                    )
                stats["pair_count"] += len(result["pairs"])
                stats["record_count"] += len(result["pairs"])
                if result["pending"] is not None:
                    pending_writer.writerow(
                        [pending_checklist_dict(result["pending"])[h] for h in CHECKLIST_HEADERS]
                    )
                    stats["pending_count"] += 1
                    stats["record_count"] += 1

            handle.flush()
            pending_handle.flush()
            os.fsync(handle.fileno())
            os.fsync(pending_handle.fileno())

        # 4) 定长缓冲拼接：待补证临时文件 → 主临时文件尾部（不读入整份内容）
        with open(pending_tmp_path, "rb") as src, open(tmp_path, "ab") as dst:
            shutil.copyfileobj(src, dst, length=1024 * 1024)
        pending_tmp_path.unlink()
        pending_tmp_path = None

        # 取数阶段结束，释放快照事务（更正从此刻起对新连接可见，但成品已定型）
        reader.execute("COMMIT")
        reader.close()
        reader = None

        # 5) 原子落盘 + 回写成品位置与统计
        os.replace(tmp_path, final_path)
        tmp_path = None
        try:
            os.chmod(final_path, 0o644)  # mkstemp 默认 0600，放开为常规可读
        except OSError:
            pass
        write_conn.execute(
            """
            UPDATE reports
               SET finished_at = ?, status = 'ready', csv_path = ?,
                   photo_count = ?, basis_count = ?, pair_count = ?,
                   pending_photo_count = ?, record_count = ?
             WHERE id = ?
            """,
            (
                now_iso(),
                final_name,
                stats["photo_count"],
                stats["basis_count"],
                stats["pair_count"],
                stats["pending_count"],
                stats["record_count"],
                report_id,
            ),
        )
        write_conn.commit()
        return {"id": report_id, "status": "ready", **stats}

    except BaseException as exc:  # 生成/写盘失败：标明失败、清理半成品
        if reader is not None:
            try:
                reader.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            reader.close()
        if tmp_path is not None:
            try:
                tmp_path.unlink()
            except OSError:
                pass
        if pending_tmp_path is not None:
            try:
                pending_tmp_path.unlink()
            except OSError:
                pass
        _mark_failed(db_path, report_id, exc)
        return {
            "id": report_id,
            "status": "failed",
            "error": str(exc),
            "photo_count": 0,
            "basis_count": 0,
            "pair_count": 0,
            "pending_count": 0,
            "record_count": 0,
        }


# ---- 读取 -------------------------------------------------------------------

def list_reports(conn: sqlite3.Connection, limit: int = 50) -> list[sqlite3.Row]:
    return conn.execute(
        """
        SELECT id, created_at, started_at, finished_at, status,
               photo_count, basis_count, pair_count, pending_photo_count,
               record_count, csv_path, message
        FROM reports ORDER BY id DESC LIMIT ?
        """,
        (limit,),
    ).fetchall()


def get_report(conn: sqlite3.Connection, report_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM reports WHERE id = ?", (report_id,)).fetchone()


def report_csv_path(report: sqlite3.Row, reports_dir: str | Path) -> Path | None:
    """新版成品文件路径；旧版（csv_path 为空）返回 None。"""
    name = report["csv_path"]
    if not name:
        return None
    return Path(reports_dir) / name


def parse_legacy_csv(report: sqlite3.Row) -> list[dict[str, str]]:
    """解析旧版报表内嵌的 csv_text（按原内容，不重新计算）。"""
    text = report["csv_text"] or ""
    if not text:
        return []
    if text and text[0] == "﻿":
        text = text[1:]
    reader = csv.DictReader(io.StringIO(text))
    return [dict(row) for row in reader]


def preview_records(report: sqlite3.Row, reports_dir: str | Path) -> tuple[list[dict[str, str]], bool]:
    """返回预览记录（至多前 100 条）与是否还有更多行。

    新版从成品文件流式读取前 101 行；旧版解析内嵌 csv_text。
    """
    path = report_csv_path(report, reports_dir)
    if path is None:
        records = parse_legacy_csv(report)
        return records[:PREVIEW_LIMIT], len(records) > PREVIEW_LIMIT

    records: list[dict[str, str]] = []
    # utf-8-sig：成品文件带 BOM 时自动剥掉，不污染首个列名
    with open(path, "r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        for row in reader:
            records.append(dict(row))
            if len(records) > PREVIEW_LIMIT:
                break
    has_more = len(records) > PREVIEW_LIMIT
    return records[:PREVIEW_LIMIT], has_more
