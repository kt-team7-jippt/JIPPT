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
                ZPT_LITE="1",GEMINI_API_KEY="test_env",MYHOME_API_KEY="test_env",COLAB_INDEX_URL="test_env",RAG_INDEX_TOKEN="test_env"):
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
