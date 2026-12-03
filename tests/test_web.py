"""HTTP 层与制表（快照、流式生成、落盘成品）语义测试（Flask test client）。"""

import io
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app import create_app
from app.csv_format import CHECKLIST_HEADERS

SAMPLES = Path(__file__).resolve().parent.parent / "samples"


class WebFlowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.tmp.name) / "web.db")
        self.reports_dir = str(Path(self.tmp.name) / "reports")
        self.app = create_app(
            {"DB_PATH": self.db_path, "REPORTS_DIR": self.reports_dir, "TESTING": True}
        )
        self.client = self.app.test_client()
        self._responses = []
        # 测试中统一关闭响应（send_file 的文件句柄），避免 ResourceWarning
        self._orig_open = self.client.open

        def tracked_open(*args, **kwargs):
            resp = self._orig_open(*args, **kwargs)
            self._responses.append(resp)
            return resp

        self.client.open = tracked_open

    def tearDown(self):
        for resp in self._responses:
            try:
                resp.close()
            except Exception:
                pass
        self.tmp.cleanup()

    def _upload_file(self, name: str):
        data = (SAMPLES / name).read_bytes()
        return self.client.post(
            "/api/upload",
            data={"file": (io.BytesIO(data), name)},
            content_type="multipart/form-data",
        )

    def _report_row(self, report_id: int) -> sqlite3.Row:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            return conn.execute("SELECT * FROM reports WHERE id=?", (report_id,)).fetchone()
        finally:
            conn.close()

    def test_health_and_index(self):
        resp = self.client.get("/healthz")
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.get_json()["ok"])
        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("老照片依据核查台", resp.get_data(as_text=True))

    def test_api_upload_sample_and_state(self):
        resp = self._upload_file("sample_basis.csv")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        payload = resp.get_json()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["summary"]["inserted"], 18)
        totals = payload["state"]["totals"]
        self.assertEqual(
            totals,
            {"photo_count": 5, "basis_count": 18, "pair_count": 11, "pending_count": 3},
        )

        state = self.client.get("/api/state").get_json()
        self.assertEqual(state["totals"]["pair_count"], 11)

    def test_instant_export_route_removed(self):
        # 下载入口只提供按制表编号的完整清单，不再有即时拼装清单
        self._upload_file("sample_basis.csv")
        resp = self.client.get("/export.csv")
        self.assertEqual(resp.status_code, 404)

    def test_bad_batch_api_returns_400_and_keeps_data(self):
        self._upload_file("sample_basis.csv")
        resp = self._upload_file("bad_missing_ref.csv")
        self.assertEqual(resp.status_code, 400)
        errors = resp.get_json()["errors"]
        self.assertTrue(any("缺失引用" in e for e in errors))
        state = self.client.get("/api/state").get_json()
        self.assertEqual(state["totals"]["basis_count"], 18)

        # 循环坏批走网页表单：302 重定向回首页并带错误闪存
        resp = self.client.post(
            "/upload",
            data={"file": (io.BytesIO((SAMPLES / "bad_cycle.csv").read_bytes()), "bad_cycle.csv")},
            content_type="multipart/form-data",
            follow_redirects=False,
        )
        self.assertEqual(resp.status_code, 302)
        state = self.client.get("/api/state").get_json()
        self.assertEqual(state["totals"]["basis_count"], 18)

    def test_paste_csv_text_upload(self):
        csv_text = (
            "照片号,依据号,起始年,结束年,引用依据号\n"
            "T1,A,1900,1910,\n"
            "T1,B,1905,1915,\n"
        )
        resp = self.client.post("/api/upload", json={"csv": csv_text})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        self.assertEqual(resp.get_json()["state"]["totals"]["pair_count"], 1)

    def test_tabulate_streaming_matches_legacy_engine_and_persists(self):
        self._upload_file("sample_basis.csv")

        resp = self.client.post("/tabulate", data={}, follow_redirects=False)
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/reports/1", resp.headers["Location"])

        row = self._report_row(1)
        self.assertEqual(row["status"], "ready")
        self.assertIsNone(row["snapshot_json"], "新制表不再把全量依据塞进数据库")
        self.assertEqual(row["csv_path"], "report-1.csv")
        self.assertEqual(row["pair_count"], 11)
        self.assertEqual(row["pending_photo_count"], 3)
        self.assertEqual(row["record_count"], 14)  # 11 依据对 + 3 待补证

        # 成品落盘且带 BOM
        product = Path(self.reports_dir) / "report-1.csv"
        self.assertTrue(product.is_file())
        raw = product.read_bytes()
        self.assertTrue(raw.startswith(b"\xef\xbb\xbf"), "成品 CSV 应带 UTF-8 BOM")

        # 下载内容与旧整册引擎逐字节一致（列、编码、排序规则照旧）
        from app.analysis import build_checklist_csv
        from app.csv_format import parse_basis_csv

        sample_rows = [
            {
                "photo_no": r.photo_no,
                "basis_no": r.basis_no,
                "year_start": r.year_start,
                "year_end": r.year_end,
                "refs": r.refs,
            }
            for r in parse_basis_csv((SAMPLES / "sample_basis.csv").read_bytes())
        ]
        legacy_csv, legacy_stats = build_checklist_csv(sample_rows)
        downloaded = self.client.get("/reports/1/download")
        self.assertEqual(downloaded.status_code, 200)
        self.assertEqual(downloaded.data.decode("utf-8-sig"), legacy_csv)
        self.assertIn("attachment", downloaded.headers["Content-Disposition"])
        self.assertEqual(
            (row["pair_count"], row["pending_photo_count"]),
            (legacy_stats["pair_count"], legacy_stats["pending_count"]),
        )
        # 依据对在待补证之前
        text = downloaded.data.decode("utf-8-sig").replace("\r\n", "\n")
        body_lines = text.splitlines()[1:]
        first_pending = next(i for i, ln in enumerate(body_lines) if ",待补证," in ln)
        self.assertTrue(all(",需补查原件," in ln for ln in body_lines[:first_pending]))
        self.assertTrue(all(",待补证," in ln for ln in body_lines[first_pending:]))

    def test_snapshot_ignores_corrections_committed_during_tabulation(self):
        self._upload_file("sample_basis.csv")

        # 在“制表开始”与“逐张取数”之间插入一次并发更正：
        # 快照只读事务应看不到它，成品保持制表开始时的 11 对、不含 D9。
        real_analyze_photo = __import__("app.reports", fromlist=["analyze_photo"]).analyze_photo
        seen = {"count": 0}

        def slow_analyze(rows):
            result = real_analyze_photo(rows)
            seen["count"] += 1
            if seen["count"] == 1:
                # 模拟制表期间其他人提交更正（走另一条连接）
                resp = self._upload_file("sample_second_batch.csv")
                assert resp.status_code == 200
            return result

        with mock.patch("app.reports.analyze_photo", side_effect=slow_analyze):
            resp = self.client.post("/tabulate", data={}, follow_redirects=False)
        self.assertEqual(resp.status_code, 302)

        row = self._report_row(1)
        self.assertEqual(row["status"], "ready")
        self.assertEqual(row["pair_count"], 11)
        self.assertEqual(row["pending_photo_count"], 3)
        report_csv = self.client.get("/reports/1/download").data.decode("utf-8-sig")
        self.assertNotIn("D9", report_csv)
        self.assertIn("ZP-004", report_csv)

        # 制表后再次制表：新清单包含更正后的依据（13 对、含 D9）
        resp = self.client.post("/tabulate", data={"download": "1"})
        self.assertEqual(resp.status_code, 200)
        new_csv = resp.data.decode("utf-8-sig")
        self.assertIn("D9", new_csv)
        self.assertIn("D1,D9,2000,2008,2000-2008,D1,D9", new_csv.replace("\r\n", "\n"))
        self.assertEqual(self._report_row(2)["pair_count"], 13)

        # 旧清单成品文件内容始终不变
        old_again = self.client.get("/reports/1/download").data.decode("utf-8-sig")
        self.assertEqual(old_again, report_csv)

        records_page = self.client.get("/reports").get_data(as_text=True)
        self.assertIn("11", records_page)
        self.assertIn("13", records_page)

    def test_report_product_survives_app_restart(self):
        self._upload_file("sample_basis.csv")
        self.client.post("/tabulate", data={})
        product = Path(self.reports_dir) / "report-1.csv"
        self.assertTrue(product.is_file())

        # 用同一 DB/成品目录重新创建应用，等价于服务重启
        app2 = create_app(
            {"DB_PATH": self.db_path, "REPORTS_DIR": self.reports_dir, "TESTING": True}
        )
        client2 = app2.test_client()
        resp = client2.get("/reports/1/download")
        self._responses.append(resp)
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.data.startswith(b"\xef\xbb\xbf"))
        detail = client2.get("/reports/1")
        self._responses.append(detail)
        self.assertEqual(detail.status_code, 200)
        self.assertIn("整册核查清单 #1", detail.get_data(as_text=True))

    def test_preview_limited_to_100_records(self):
        # 造 120 张单依据照片 → 每张 1 条待补证行，共 120 条记录
        lines = ["照片号,依据号,起始年,结束年,引用依据号"]
        for i in range(120):
            lines.append(f"PH-{i:03d},B{i},1900,1901,")
        resp = self.client.post("/api/upload", json={"csv": "\n".join(lines)})
        self.assertEqual(resp.status_code, 200)
        self.client.post("/tabulate", data={})

        detail = self.client.get("/reports/1").get_data(as_text=True)
        # 表头 + 100 条预览；PH-100 起被截断
        self.assertIn("PH-000", detail)
        self.assertIn("PH-099", detail)
        self.assertNotIn("PH-100", detail)
        self.assertIn("前 100 条", detail)

        # 完整下载仍是全部 120 条
        full = self.client.get("/reports/1/download").data.decode("utf-8-sig")
        self.assertIn("PH-100", full)
        self.assertIn("PH-119", full)
        self.assertEqual(len(full.strip().splitlines()), 121)  # 表头 + 120

    def test_tabulate_failure_is_marked_and_offers_no_download(self):
        self._upload_file("sample_basis.csv")
        # 模拟成品写盘失败：os.replace 抛错
        with mock.patch("app.reports.os.replace", side_effect=OSError("模拟磁盘故障")):
            resp = self.client.post("/tabulate", data={}, follow_redirects=False)
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/reports/1", resp.headers["Location"])

        row = self._report_row(1)
        self.assertEqual(row["status"], "failed")
        self.assertIn("模拟磁盘故障", row["message"])
        self.assertEqual(row["csv_path"], "")
        # 没有半成品残留
        leftovers = list(Path(self.reports_dir).glob("*.tmp")) + list(
            Path(self.reports_dir).glob(".report-*")
        )
        self.assertEqual(leftovers, [])

        # 失败记录不提供下载，详情页展示失败原因
        self.assertEqual(self.client.get("/reports/1/download").status_code, 404)
        detail = self.client.get("/reports/1").get_data(as_text=True)
        self.assertIn("制表失败", detail)
        self.assertIn("模拟磁盘故障", detail)

        # 依据未受影响，修正后可重新制表成功
        resp = self.client.post("/tabulate", data={})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(self._report_row(2)["status"], "ready")
        self.assertEqual(self.client.get("/reports/2/download").status_code, 200)

    def test_legacy_report_still_previews_and_downloads(self):
        self._upload_file("sample_basis.csv")
        # 手工插入一条“旧库”制表记录（snapshot_json + csv_text，无 csv_path）
        from app.analysis import build_checklist_csv
        from app.csv_format import parse_basis_csv

        sample_rows = [
            {
                "photo_no": r.photo_no,
                "basis_no": r.basis_no,
                "year_start": r.year_start,
                "year_end": r.year_end,
                "refs": r.refs,
            }
            for r in parse_basis_csv((SAMPLES / "sample_basis.csv").read_bytes())
        ]
        legacy_csv, stats = build_checklist_csv(sample_rows)
        import json

        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute(
            """
            INSERT INTO reports (created_at, started_at, finished_at, status,
                                 snapshot_json, csv_text, csv_path,
                                 photo_count, basis_count, pair_count,
                                 pending_photo_count, record_count, message)
            VALUES (?, ?, ?, 'ready', ?, ?, '', ?, ?, ?, ?, 0, '')
            """,
            (
                "2026-01-01 00:00:00+0800",
                "2026-01-01 00:00:00+0800",
                "2026-01-01 00:00:01+0800",
                json.dumps(sample_rows, ensure_ascii=False),
                legacy_csv,
                stats["photo_count"],
                stats["basis_count"],
                stats["pair_count"],
                stats["pending_count"],
            ),
        )
        conn.commit()
        conn.close()

        # 详情页按原内容预览
        detail = self.client.get("/reports/1").get_data(as_text=True)
        self.assertIn("ZP-001", detail)
        self.assertIn("待补证", detail)
        self.assertIn("改版前", detail)
        # 下载按原 csv_text 内容（下载层再补 BOM）
        downloaded = self.client.get("/reports/1/download")
        self.assertEqual(downloaded.status_code, 200)
        self.assertEqual(downloaded.data.decode("utf-8-sig"), legacy_csv)

    def test_sample_file_download_and_seed_route(self):
        resp = self.client.get("/sample-files/sample_basis.csv")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("照片号", resp.data.decode("utf-8-sig"))
        resp.close()

        resp = self.client.get("/sample-files/../../etc/passwd")
        self.assertIn(resp.status_code, (404, 308))  # 路由白名单/规范化拦截
        resp.close()
        resp = self.client.get("/sample-files/nope.csv")
        self.assertEqual(resp.status_code, 404)
        resp.close()

        # 一键载入样例（网页表单路由）
        resp = self.client.post("/seed-sample/sample_basis.csv", follow_redirects=False)
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(self.client.get("/api/state").get_json()["totals"]["basis_count"], 18)

    def test_reset_clears_data(self):
        self._upload_file("sample_basis.csv")
        self.client.post("/tabulate", data={})
        resp = self.client.post("/reset", follow_redirects=False)
        self.assertEqual(resp.status_code, 302)
        totals = self.client.get("/api/state").get_json()["totals"]
        self.assertEqual(totals, {"photo_count": 0, "basis_count": 0, "pair_count": 0, "pending_count": 0})

    def test_upload_without_content_400(self):
        resp = self.client.post("/api/upload", data={})
        self.assertEqual(resp.status_code, 400)


if __name__ == "__main__":
    unittest.main()
