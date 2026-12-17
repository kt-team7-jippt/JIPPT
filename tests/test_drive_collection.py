"""LH HTML 구조를 재현합니다. 외부 요청과 유료 호출이 없습니다."""

import hashlib
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from contextlib import closing
import requests
import pymupdf
from drive_store import drive_root, setup_data, DB
from notice_browser import inspect_and_download_notice_pdfs
from notice_pipeline import run_pipeline

BASE = "https://apply.lh.or.kr/lhapply/apply/wt/wrtanc/selectWrtancInfo.do?panId="


def html(own="1", current="1", kind="01", root="1", links=""):
    latest = "02" if own != current else kind
    return f"""<script>var panId = '{own}';var currPanId = '{current}';
    var panKdCd = '{kind}';var currPanKdCd = '{latest}';var sOtxtPanId = '{root}';</script>
    <a href="javascript:GoCrc('curr');" id="btn_goGrc1" style="display:none;">정정공고 바로가기</a>
    <a href="javascript:fileDownLoad('10');">[정정공고]모집공고.hwpx</a>
    <a href="javascript:fileDownLoad('11');">국민임대 모집공고문.pdf</a>
    <a href="#popImgZoom">보기</a>{links}""".encode()


class DriveCollection(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.root = Path(td.name)
        self.pages = {BASE + "1": html()}
        self.ids = []
        with pymupdf.open() as doc:
            doc.new_page().insert_text((40, 40), "Test PDF")
            self.pdf = doc.tobytes()

        def get(url, **kw):
            r = requests.Response()
            r.status_code = 200
            r.url = url
            r._content_consumed = True
            if url.endswith("/lhapply/lhFile.do"):
                self.ids.append(kw["params"]["fileid"])
                r._content = self.pdf
                r.url += "?fileid=" + self.ids[-1]
            else:
                r._content = self.pages[url]
            return r

        mock = patch("requests.Session.get", side_effect=get)
        mock.start()
        self.addCleanup(mock.stop)

    def collect(self):
        return inspect_and_download_notice_pdfs(BASE + "1", "", direct_only=True)

    def test_multiple_pdf_and_duplicates(self):
        self.pages[BASE + "1"] = html(
            links="""<a href="javascript:fileDownLoad('11');">국민임대 모집공고문.pdf</a>
        <a href="javascript:fileDownLoad('12');">행복주택 모집공고문.pdf</a>
        <a href="javascript:fileDownLoad('13');">신청서.pdf</a>"""
        )
        self.assertEqual(self.collect()["summary"]["valid_pdfs"], 2)
        self.assertEqual(self.ids, ["11", "12"])

    def test_not_a_pdf(self):
        self.pdf = b"<html>error</html>"
        with self.assertRaisesRegex(RuntimeError, "response_not_pdf"):
            self.collect()

    def test_latest(self):
        self.pages = {BASE + "1": html(current="2"), BASE + "2": html("2", "2", "02")}
        result = self.collect()
        self.assertEqual(result["attachments"][0]["source_page"], BASE + "2")
        self.assertEqual(result["attachments"][0]["source_type"], "correction")
        self.assertEqual(self.ids, ["11"])

    def test_wrong_root(self):
        self.pages = {BASE + "1": html(current="2"), BASE + "2": html("2", "2", "02", "3")}
        with self.assertRaisesRegex(RuntimeError, "unverified_revision_family"):
            self.collect()
        self.assertFalse(self.ids)

    def test_cancel(self):
        self.pages[BASE + "1"] = html(kind="03")
        with self.assertRaisesRegex(RuntimeError, "cancelled"):
            self.collect()
        self.assertFalse(self.ids)

    def test_pipeline_and_migration(self):
        old = self.root / "old"
        with patch("notice_pipeline.build_chroma", return_value=0):
            for _ in range(2):
                report = run_pipeline(
                    [{"pblancId": "1", "url": BASE + "1"}], str(old), use_pdf_led_search=False
                )
                self.assertEqual(report["inspections"][0]["collection_method"], "C")
                self.assertEqual(report["mappings"][0]["current_status"], "current")
        self.assertTrue(report["inspections"][0]["attachments"][0]["cache_reused"])
        drive = self.root / "내 드라이브"
        drive.mkdir()
        dest = setup_data(drive_root(drive), old)
        self.assertTrue((old / DB).exists())
        with closing(sqlite3.connect(dest / DB)) as db:
            path = Path(db.execute("select file_path from document").fetchone()[0])
            self.assertTrue(path.is_relative_to(dest))
            self.assertEqual(path.read_bytes(), self.pdf)
        with self.assertRaises(RuntimeError):
            setup_data(drive, old)

    def test_drive_not_connected(self):
        with self.assertRaises(RuntimeError):
            drive_root(self.root / "missing")
