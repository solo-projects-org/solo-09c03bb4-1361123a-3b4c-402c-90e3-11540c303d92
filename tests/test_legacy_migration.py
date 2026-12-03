"""旧版数据库（reports 表带 snapshot_json/csv_text、无 csv_path）迁移测试。"""

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from app import create_app
from app.db import init_db

OLD_SCHEMA = """
CREATE TABLE basis (
    photo_no TEXT NOT NULL, basis_no TEXT NOT NULL,
    year_start INTEGER NOT NULL, year_end INTEGER NOT NULL,
    refs_json TEXT NOT NULL DEFAULT '[]', refs_raw TEXT NOT NULL DEFAULT '',
    source_batch_id INTEGER, updated_at TEXT NOT NULL,
    PRIMARY KEY (photo_no, basis_no)
) WITHOUT ROWID;
CREATE TABLE batches (
    id INTEGER PRIMARY KEY AUTOINCREMENT, filename TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'upload',
    row_count INTEGER NOT NULL DEFAULT 0, inserted INTEGER NOT NULL DEFAULT 0,
    replaced INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL,
    message TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL
);
CREATE TABLE reports (
    id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL, started_at TEXT NOT NULL,
    finished_at TEXT, status TEXT NOT NULL, snapshot_json TEXT NOT NULL,
    csv_text TEXT NOT NULL DEFAULT '',
    photo_count INTEGER NOT NULL DEFAULT 0, basis_count INTEGER NOT NULL DEFAULT 0,
    pair_count INTEGER NOT NULL DEFAULT 0, pending_photo_count INTEGER NOT NULL DEFAULT 0,
    message TEXT NOT NULL DEFAULT ''
);
"""


class LegacyMigrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.tmp.name) / "legacy.db")
        self.reports_dir = str(Path(self.tmp.name) / "reports")
        conn = sqlite3.connect(self.db_path)
        conn.executescript(OLD_SCHEMA)
        self.legacy_rows = [
            {"photo_no": "P1", "basis_no": "A", "year_start": 1900, "year_end": 1910, "refs": []},
            {"photo_no": "P1", "basis_no": "B", "year_start": 1905, "year_end": 1915, "refs": []},
        ]
        self.legacy_csv = (
            "照片号,核查状态,依据号A,依据号B,重合起始年,重合结束年,重合年份区间,"
            "追溯原件号A,追溯原件号B,追溯路径A,追溯路径B,说明\r\n"
            "P1,需补查原件,A,B,1905,1910,1905-1910,A,B,A,B,说明文字\r\n"
        )
        conn.execute(
            """
            INSERT INTO reports (created_at, started_at, finished_at, status, snapshot_json,
                                 csv_text, photo_count, basis_count, pair_count,
                                 pending_photo_count, message)
            VALUES (?, ?, ?, 'ready', ?, ?, 1, 2, 1, 0, '')
            """,
            (
                "2026-01-01 00:00:00+0800",
                "2026-01-01 00:00:00+0800",
                "2026-01-01 00:00:01+0800",
                json.dumps(self.legacy_rows, ensure_ascii=False),
                self.legacy_csv,
            ),
        )
        conn.execute(
            "INSERT INTO basis (photo_no, basis_no, year_start, year_end, refs_json, updated_at) "
            "VALUES ('P1','A',1900,1910,'[]','t')"
        )
        conn.commit()
        conn.close()

    def tearDown(self):
        self.tmp.cleanup()

    def test_schema_migrates_and_legacy_report_survives(self):
        init_db(self.db_path)  # 旧库升级，不应报错或丢数据
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        cols = {r[1] for r in conn.execute("PRAGMA table_info(reports)").fetchall()}
        self.assertIn("csv_path", cols)
        self.assertIn("record_count", cols)
        report = conn.execute("SELECT * FROM reports WHERE id=1").fetchone()
        self.assertEqual(report["status"], "ready")
        self.assertEqual(report["csv_path"], "")
        self.assertEqual(report["pair_count"], 1)
        self.assertEqual(report["csv_text"], self.legacy_csv)
        # 旧的 NOT NULL snapshot_json 在新表放宽为可空，旧值仍在
        self.assertIsNotNone(report["snapshot_json"])
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM basis").fetchone()[0], 1
        )
        conn.close()

    def test_app_opens_legacy_db_and_serves_original_content(self):
        app = create_app(
            {"DB_PATH": self.db_path, "REPORTS_DIR": self.reports_dir, "TESTING": True}
        )
        client = app.test_client()
        detail = client.get("/reports/1")
        self.assertEqual(detail.status_code, 200)
        page = detail.get_data(as_text=True)
        self.assertIn("P1", page)
        self.assertIn("改版前", page)

        resp = client.get("/reports/1/download")
        self.assertEqual(resp.status_code, 200)
        # 下载内容即旧 csv_text（下载层补 BOM），不重新计算
        self.assertEqual(resp.data.decode("utf-8-sig"), self.legacy_csv)
        self.assertTrue(resp.data.startswith(b"\xef\xbb\xbf"))
        resp.close()

        # 迁移后新制表走新版落盘流程
        resp = client.post("/tabulate", data={}, follow_redirects=False)
        self.assertEqual(resp.status_code, 302)
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        new_report = conn.execute("SELECT * FROM reports WHERE id=2").fetchone()
        self.assertEqual(new_report["status"], "ready")
        self.assertEqual(new_report["csv_path"], "report-2.csv")
        self.assertIsNone(new_report["snapshot_json"])
        conn.close()
        product = Path(self.reports_dir) / "report-2.csv"
        self.assertTrue(product.is_file())


if __name__ == "__main__":
    unittest.main()
