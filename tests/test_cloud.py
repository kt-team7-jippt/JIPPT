from pathlib import Path
import os, tempfile, unittest, json, time
from unittest.mock import patch
import requests
from fastapi import FastAPI
from fastapi.testclient import TestClient
from streamlit.testing.v1 import AppTest
from drive_storage import DriveStorage
from notice_cloud import install
from notice_pipeline_colab_l4 import require_token
from colab_client import RemoteRegistry
from myhome_api import read_page, normalized_key, MyHomeError
from test_integrated import seed
from test_drive_collection import BASE, html
import pymupdf


class CloudTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.project = Path(tmp.name)
        self.token = "personal-session-" + "x" * 28
        self.url = "https://personal.example.test"
        self.db = DriveStorage(self.project, self.project)
        self.addCleanup(self.db.temp.cleanup)
        app = FastAPI()
        self.cloud = install(app, require_token, self.db)
        self.api = TestClient(app)
        self.addCleanup(self.api.close)

        def post(url, headers, json, **kwargs):
            self.assertTrue(url.startswith(self.url + "/v1/drive/"))
            return self.api.post(url[len(self.url) :], json=json, headers=headers)

        for m in [
            patch.dict(
                os.environ,
                RAG_INDEX_TOKEN=self.token,
                ZPT_CLOUD="1",
                ZPT_LITE="1",
                NOTICE_DATA_DIR=str(self.project / "forbidden"),
            ),
            patch("requests.post", side_effect=post),
        ]:
            m.start()
            self.addCleanup(m.stop)
        self.reg = RemoteRegistry(self.url, self.token)

    def test_error_and_secret(self):
        self.assertEqual(normalized_key("ab%2B%2F%3D"), "ab+/=")
        for code in (400, 401, 403, 429, 503):
            res = requests.Response()
            res.status_code = code
            res.url = "https://test/?serviceKey=secret"
            with patch("requests.Session.get", return_value=res):
                with self.assertRaises(MyHomeError) as cm:
                    read_page(requests.Session(), dict(pageNo=1))
                self.assertIn(str(code), str(cm.exception))
                self.assertNotIn("secret", str(cm.exception))
        with self.assertRaises(RuntimeError):
            RemoteRegistry(self.url, "a" * 32).list_runs()

    def test_restore_and_conflict(self):
        other = DriveStorage(self.project, self.project)
        self.addCleanup(other.temp.cleanup)
        self.db.registry.start_run("fixture")
        self.db.registry.finish_run("fixture", "complete", {})
        self.reg.call("backup")
        with self.assertRaises(RuntimeError):
            other.backup()
        restored = DriveStorage(self.project, self.project)
        self.addCleanup(restored.temp.cleanup)
        self.assertEqual(restored.registry.latest_run_id(), "fixture")

    def test_pipeline(self):
        with pymupdf.open() as doc:
            doc.new_page().insert_text((40, 40), "Test PDF")
            data = doc.tobytes()

        def get(url, **kw):
            r = requests.Response()
            r.status_code = 200
            r.url = url
            r._content_consumed = True
            r._content = html() if url == BASE + "1" else data
            return r

        with patch("requests.Session.get", side_effect=get), patch(
            "notice_pipeline.index_remote_colab", return_value=1
        ):
            report, stats = self.reg.update(
                {"payload": [dict(pblancId="1", url=BASE + "1")]}, lambda e: None
            )
        self.assertEqual(report["totals"]["unique_pdf_sha256"], 1)
        self.assertTrue(self.db.saved.exists())
        self.assertTrue(list(self.db.root.rglob("*.pdf")))
        self.assertTrue(self.reg.audit(report["run_id"]))
        self.assertEqual(self.reg.latest_run_id(), report["run_id"])
        self.assertFalse((self.project / "forbidden").exists())

    def test_web(self):
        appfile = Path(__file__).resolve().parents[1] / "06_ui/notice_pipeline_app.py"
        a = AppTest.from_file(str(appfile), default_timeout=40).run()
        self.assertFalse(a.exception)
        a.text_input(key="zpt_colab").set_value(self.url)
        a.text_input(key="zpt_token").set_value(self.token)
        a.run()
        a.button(key="link_colab").click().run()
        self.assertTrue(any("Drive 연결 완료" in w.value for w in a.success), list(a.error))
        self.assertFalse(a.exception)
        seed(str(self.db.db.parent))
        a.run()
        self.assertFalse(a.exception)
        self.assertTrue(a.selectbox(key="saved_run_selection").value)
        self.assertFalse((self.project / "forbidden").exists())
        a.button(key="clear_connection").click().run()
        self.assertFalse(a.text_input(key="zpt_token").value)

    def test_stop_and_resume(self):
        import threading
        from types import SimpleNamespace
        from unittest.mock import Mock
        started, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        with pymupdf.open() as doc:
            for i in range(1, 13):
                doc.new_page().insert_text((40, 40), "Page %s" % i)
            data = doc.tobytes()

        def get(url, **kw):
            r = requests.Response()
            r.status_code, r.url, r._content_consumed = 200, url, True
            r._content = html() if url == BASE + "1" else data
            return r

        def generate(**kw):
            started.set()
            release.wait(15)
            return SimpleNamespace(text='{"elements": []}', usage_metadata=None)

        def wait():
            for i in range(200):
                status = self.reg.call("status")
                if status["status"] != "running":
                    return status
                time.sleep(.05)
            self.fail("작업 대기 시간 초과")

        client = Mock()
        client.models.generate_content.side_effect = generate
        with patch("requests.Session.get", side_effect=get), patch(
            "notice_pipeline.index_remote_colab", return_value=1
        ), patch("notice_pipeline.create_gemini_client", return_value=client), patch(
            "notice_cloud.fetch_myhome_api", side_effect=AssertionError("예상하지 않은 조회 요청")
        ):
            job = self.reg.call("start", {"payload": [dict(pblancId="1", url=BASE+"1")],
                                          "gemini_api_key":"mock"})
            self.assertTrue(started.wait(8), self.reg.call("status"))
            with self.assertRaises(RuntimeError):
                self.reg.call("stop", {"id":"old"})
            self.reg.call("stop",job)
            self.reg.call("stop",job)
            release.set()
            status = wait()
            self.assertEqual(status["status"], "stopped", status)
            self.assertFalse(status["backup_error"])
            self.assertEqual(client.models.generate_content.call_count, 1)
            restored = DriveStorage(self.project,self.project)
            self.addCleanup(restored.temp.cleanup)
            interrupted = restored.registry.list_runs()[0]
            self.assertEqual(interrupted["status"],"interrupted")
            self.cloud.store = restored
            self.reg.call("start", {"resume_id":interrupted["run_id"],"gemini_api_key":"mock"})
            status = wait()
            self.assertEqual(status["status"], "done", status)
            self.assertEqual(client.models.generate_content.call_count, 12)
            self.assertEqual(status["summary"]["gemini_page_service"]["reused"],1)

    def test_running_ui(self):
        import threading
        release = threading.Event()
        self.addCleanup(release.set)
        seed(str(self.db.db.parent))
        def fetch(*a,**kw):
            release.wait(20)
            return [{"pblancId":"1"}],{"reported_total":1}
        with patch("notice_cloud.fetch_myhome_api",side_effect=fetch):
            a = AppTest.from_file(str(Path(__file__).resolve().parents[1]/"06_ui/notice_pipeline_app.py"), default_timeout=30).run()
            a.text_input(key="zpt_colab").set_value(self.url)
            a.text_input(key="zpt_token").set_value(self.token)
            a.run()
            job = self.reg.call("start",{})
            a.button(key="link_colab").click().run()
            self.assertFalse(a.exception)
            self.assertEqual([t.label for t in a.tabs][:3],["공고 검색 및 AI 질문","문서 수집 및 업데이트","데이터 관리"])
            self.assertFalse(a.text_input(key="notice_question").disabled)
            a.button(key="stop_"+job["id"]).click().run()
            self.assertTrue(self.cloud.signal.is_set())
            release.set()
            for i in range(100):
                if self.cloud.state["status"]!="running": break
                time.sleep(.05)
            a.run()
            self.assertFalse(a.exception)
            self.assertTrue(any("중지 및 Drive 백업 완료" in w.value for w in a.success))

    def test_page_budget_resume(self):
        from collection_control import resumable
        row = {"fetched_rows":2,"status":"review_required","summary":{"pdf_page_requests":{"deferred":4}}}
        self.assertTrue(resumable(row))
        row["summary"] = {}
        self.assertFalse(resumable(row))

    def test_start_from_empty_web(self):
        import threading
        release = threading.Event()
        self.addCleanup(release.set)
        def fetch(*a,**kw):
            release.wait(20)
            return [{"pblancId":"1"}],{"reported_total":1}
        with patch("notice_cloud.fetch_myhome_api",side_effect=fetch), patch("notice_pipeline.preflight_colab_index"):
            a = AppTest.from_file(str(Path(__file__).resolve().parents[1]/"06_ui/notice_pipeline_app.py"),default_timeout=30).run()
            for k,v in [("zpt_colab",self.url),("zpt_token",self.token),("zpt_myhome","mock"),("zpt_gemini","mock")]:
                a.text_input(key=k).set_value(v)
            a.run()
            a.button(key="link_colab").click().run()
            self.assertFalse(any("새로 읽을 최대" in b.label for b in a.number_input))
            self.assertFalse(any("새 Gemini PDF 요청 수 제한" in b.label for b in a.checkbox))
            self.assertTrue(next(b for b in a.button if b.label.startswith("전체 페이지")).disabled)
            a.checkbox(key="allow_paid").check().run()
            with patch.object(self.cloud,"call",wraps=self.cloud.call) as calls:
                next(b for b in a.button if b.label.startswith("전체 페이지")).click().run()
                opts = next(c.args[1] for c in calls.call_args_list if c.args[0]=="start")
                self.assertIsNone(opts.get("max_new_pdf_pages"))
            self.assertFalse(a.exception)
            self.assertEqual(self.cloud.state["status"],"running", list(a.error))
            self.assertTrue(any(b.label=="수집 중지 및 저장" for b in a.button))
            self.reg.call("stop", {"id":self.cloud.state["id"]})
            release.set()
            for i in range(100):
                if self.cloud.state["status"]!="running": break
                time.sleep(.05)
            self.assertEqual(self.cloud.state["status"],"stopped")
