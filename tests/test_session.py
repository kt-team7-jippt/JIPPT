import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from streamlit.testing.v1 import AppTest

class SessionTests(unittest.TestCase):
    def test_session_only(self):
        source = Path(__file__).resolve().parents[1] / "06_ui/notice_pipeline_app.py"
        keys = ["zpt_myhome","zpt_gemini","zpt_colab","zpt_token"]
        def start():
            a = AppTest.from_file(str(source),default_timeout=45).run()
            self.assertFalse(a.exception)
            self.assertTrue(all(not a.text_input(key=k).value for k in keys))
            return a
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ,NOTICE_DATA_DIR=tmp,
                JIPPT_TEST="1",GEMINI_API_KEY="",MYHOME_API_KEY="",COLAB_API_URL="",COLAB_BEARER_TOKEN="",COLAB_INDEX_URL="test_env",RAG_INDEX_TOKEN="test_env"):
            a=start()
            for k in keys:
                a.text_input(key=k).set_value("session_example_91234")
            a.run()
            self.assertTrue(all(a.text_input(key=k).value for k in keys))
            start()
            a.button(key="clear_connection").click().run()
            self.assertFalse(a.exception)
            self.assertTrue(all(not a.text_input(key=k).value for k in keys))
            for p in Path(tmp).rglob("*"):
                if p.is_file():
                    self.assertNotIn(b"session_example_91234",p.read_bytes())

    def test_env_reload(self):
        # Easy는 매번 화면 실행 시 사용자 설정을 다시 읽는다.
        import local_settings
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, TEAM2_USE_DOTENV="1"):
            path = Path(folder)/".env"
            with patch.object(local_settings, "DOTENV", path):
                from unittest.mock import MagicMock
                st = MagicMock()
                for value in ("initial", "changed"):
                    path.write_text("MYHOME_API_KEY="+value, encoding="utf8")
                    self.assertEqual(local_settings.private_settings(st)["MYHOME_API_KEY"], value)
