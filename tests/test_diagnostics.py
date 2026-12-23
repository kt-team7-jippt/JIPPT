"""팀 디버거의 실제 서비스 연결 없이 실행하는 회귀 검사."""
from contextlib import redirect_stdout
from io import StringIO
import os
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from diagnostics import Snapshot, execute, summary
from team_settings import settings, seed_session


class DebugTests(unittest.TestCase):
    def test_env_priority_and_clear(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {}, clear=True):
            file = Path(folder)/".env"
            file.write_text("GEMINI_API_KEY=example\nMYHOME_API_KEY=test",encoding="utf8")
            os.environ["MYHOME_API_KEY"]="override"
            state = {}
            seed_session(state,settings(file))
            self.assertEqual(state["zpt_myhome"],"override")
            self.assertEqual(state["zpt_gemini"],"example")
            state["zpt_myhome"]=""
            seed_session(state,settings(file))
            self.assertEqual(state["zpt_myhome"],"")

    def test_database_is_read_only(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/"copy.db"
            source = Snapshot(path)
            with self.assertRaises(sqlite3.OperationalError):
                source.connect()
            self.assertFalse(path.exists())
            sqlite3.connect(path).close()
            with source.connect() as db, self.assertRaises(sqlite3.OperationalError):
                db.execute("create table x(a)")

    def test_route(self):
        for q,route in [("제출서류","rag"),("공고 목록","structured")]:
            stream = StringIO()
            with redirect_stdout(stream):
                execute(10, SimpleNamespace(question=q,region=None))
            self.assertIn(route,stream.getvalue())

    def test_counts(self):
        self.assertEqual(summary([dict(validation={"api_only_review":True}),
                                  dict(validation={},status="needs_review")]),
                         {"API 연결 미확인":1,"needs_review":1})

    def test_remote_debug(self):
        cfg=dict(COLAB_API_URL="https://example.test",COLAB_BEARER_TOKEN="x"*32)
        opt=SimpleNamespace(pid="1",question="신청서류",run="run")
        hit={"metadata":{"document_id":"d","page_number":1},"text":"서류"}
        result=[dict(pblanc_id="1",display_name="공고",status="ok",hits=[hit])]
        with patch("diagnostics.settings",return_value=cfg), patch("colab_client.RemoteRegistry") as remote, \
             patch("notice_pipeline.search_remote_colab_by_notice",return_value=result), \
             patch("notice_pipeline.answer_remote_colab",return_value={"answer":"ok"}) as answer, redirect_stdout(StringIO()):
            reg=remote.return_value
            reg.canonical_offers_for_run.return_value=[dict(pblanc_ids=["1"],offer_id="a")]
            reg.current_documents_by_notice_for_offers.return_value=[dict(pblanc_id="1")]
            reg.document_for_id.return_value={"file_name":"sample.pdf"}
            for n in (9,12,13):
                execute(n,opt)
            answer.assert_called_once()
