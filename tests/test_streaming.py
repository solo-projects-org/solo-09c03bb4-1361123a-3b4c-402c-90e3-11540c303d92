"""流式制表的工作内存边界测试：取数/计算只以单张照片为限。

用“照片数很多、每张依据很少”的大册验证：
- 制表结果与旧整册引擎完全一致（列、排序、统计、CSV 字节）；
- 逐张照片处理，分析函数任何一次调用拿到的依据都只属于同一张照片；
- 待补证项在全部互证对之后；
- 数据库里不存全量快照（snapshot_json 为 NULL），成品只落盘成文件。
"""

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app import create_app
from app.analysis import build_checklist_csv


def _big_album_csv(photo_count: int, basis_per_photo: int) -> str:
    """构造大册：每张照片 basis_per_photo 条互不引用（互为原件）的依据。

    年份设计为相邻依据区间相交 → 每张产生 C(n,2) 个互证对，无待补证；
    另加一张单依据照片产生 1 条待补证，验证“待补证在互证对之后”。
    """
    lines = ["照片号,依据号,起始年,结束年,引用依据号"]
    for p in range(photo_count):
        for b in range(basis_per_photo):
            # 所有依据都取同一宽区间，保证两两相交且原件互不重叠
            lines.append(f"PH-{p:05d},B{b:02d},1900,1950,")
    lines.append("PH-SOLO,ONLY,1900,1901,")  # 单依据 → 待补证
    return "\n".join(lines)


class StreamingMemoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.tmp.name) / "web.db")
        self.reports_dir = str(Path(self.tmp.name) / "reports")
        self.app = create_app(
            {"DB_PATH": self.db_path, "REPORTS_DIR": self.reports_dir, "TESTING": True}
        )
        self.client = self.app.test_client()
        self._responses = []
        original_open = self.client.open

        def tracked(*args, **kwargs):
            resp = original_open(*args, **kwargs)
            self._responses.append(resp)
            return resp

        self.client.open = tracked

    def tearDown(self):
        for resp in self._responses:
            resp.close()
        self.tmp.cleanup()

    def test_large_album_streams_per_photo_and_matches_legacy(self):
        photo_count = 300
        basis_per_photo = 6
        csv_text = _big_album_csv(photo_count, basis_per_photo)
        resp = self.client.post("/api/upload", json={"csv": csv_text})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))

        # 监视 analyze_photo：每次调用只能看到单张照片的依据
        seen_photo_sizes: list[int] = []
        seen_distinct_photos: set[str] = set()
        import app.reports as reports_mod

        real_analyze = reports_mod.analyze_photo

        def checking_analyze(rows):
            photos = {r["photo_no"] for r in rows}
            self.assertEqual(len(photos), 1, "一次计算只能处理一张照片的依据")
            seen_photo_sizes.append(len(rows))
            seen_distinct_photos.update(photos)
            return real_analyze(rows)

        with mock.patch("app.reports.analyze_photo", side_effect=checking_analyze):
            resp = self.client.post("/tabulate", data={}, follow_redirects=False)
        self.assertEqual(resp.status_code, 302)

        # 每张照片都被独立处理一次，单次工作集不超过该照片的依据条数（+固定缓冲）
        self.assertEqual(len(seen_photo_sizes), photo_count + 1)  # 300 张 + 1 张待补证
        self.assertLessEqual(max(seen_photo_sizes), basis_per_photo)
        self.assertEqual(len(seen_distinct_photos), photo_count + 1)

        import sqlite3

        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        report = conn.execute("SELECT * FROM reports WHERE id=1").fetchone()
        conn.close()

        expected_pairs = photo_count * (basis_per_photo * (basis_per_photo - 1) // 2)
        self.assertEqual(report["status"], "ready")
        self.assertIsNone(report["snapshot_json"])
        self.assertEqual(report["photo_count"], photo_count + 1)
        self.assertEqual(report["basis_count"], photo_count * basis_per_photo + 1)
        self.assertEqual(report["pair_count"], expected_pairs)
        self.assertEqual(report["pending_photo_count"], 1)
        self.assertEqual(report["record_count"], expected_pairs + 1)

        # 成品与旧整册引擎逐字节一致
        downloaded = self.client.get("/reports/1/download")
        self.assertEqual(downloaded.status_code, 200)
        product_text = downloaded.data.decode("utf-8-sig")

        from app.csv_format import parse_basis_csv

        raw_rows = parse_basis_csv(csv_text.encode())
        rows = [
            {
                "photo_no": r.photo_no,
                "basis_no": r.basis_no,
                "year_start": r.year_start,
                "year_end": r.year_end,
                "refs": r.refs,
            }
            for r in raw_rows
        ]
        legacy_csv, legacy_stats = build_checklist_csv(rows)
        self.assertEqual(product_text, legacy_csv)
        self.assertEqual(
            (legacy_stats["pair_count"], legacy_stats["pending_count"]),
            (expected_pairs, 1),
        )

        # 排序：最后一条才是待补证，其前全部是互证对
        body = product_text.replace("\r\n", "\n").splitlines()[1:]
        self.assertTrue(all(",需补查原件," in ln for ln in body[:-1]))
        self.assertIn(",待补证,", body[-1])
        self.assertIn("PH-SOLO", body[-1])

        # 成品文件在磁盘上，且数据库不存 CSV 全文
        product = Path(self.reports_dir) / report["csv_path"]
        self.assertTrue(product.is_file())
        self.assertEqual(report["csv_text"], "")


if __name__ == "__main__":
    unittest.main()
