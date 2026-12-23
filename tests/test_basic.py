"""실제 앱 진입과 월세 판정 및 PDF 오류 안내를 검사한다."""
import unittest
from unittest.mock import patch
from pathlib import Path
import os
from streamlit.testing.v1 import AppTest
from filter_debug import explain_link

class BasicTests(unittest.TestCase):
    def test_site_without_credentials(self):
        with patch.dict(os.environ, TEAM2_USE_DOTENV="0"):
            app = AppTest.from_file(str(Path(__file__).resolve().parents[1]/"06_ui/notice_pipeline_app.py"),default_timeout=30).run()
            self.assertFalse(app.exception)
            self.assertIn("전국 공공임대 공고 지도",app.title[0].value)
            self.assertTrue(app.button(key="link_colab").disabled)
            self.assertTrue(next(x for x in app.text_input if x.label=="질문").disabled)

    def test_rent_filter(self):
        from test_notice_field_search import row, document, option, fact
        from notice_field_search import build_pdf_search_offers, evaluate_search_offer
        doc = document([option(f"{n}형",fact("housing_type",f"{n}형"),fact("monthly_rent",str(n),"만원")) for n in (20,40)])
        offers = build_pdf_search_offers([row("r1",houseTyNm="20형")],[doc],"s","run")
        for rent,count in [(30,1),(10,0),(40,2)]:
            results=[evaluate_search_offer(o,{"max_monthly_rent_manwon":rent})[0] for o in offers]
            self.assertEqual(results.count("match"),count)

    def test_pdf_not_received(self):
        page = {"report": {"download_checks": [{"error": "TimeoutError"}]}}
        reason, _ = explain_link({"pages":[page], "downloads":[], "links":[], "correction":False})
        self.assertIn("시간 초과", reason)

    def test_pdf_needs_review(self):
        link = {"current_status":"review", "link_status":"confirmed"}
        reason, _ = explain_link({"pages":[], "downloads":[], "links":[link], "correction":True})
        self.assertIn("현재본 검토", reason)
