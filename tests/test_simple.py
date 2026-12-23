"""간소화 과정에서 중요한 설정, 진단, 노트북 일치 여부를 검사한다."""
import ast
import base64
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from error_location import error_location
from team_settings import settings
from test_notice_field_search import row, document, fact, option
from notice_field_search import build_pdf_search_offers

ROOT = Path(__file__).resolve().parents[1]

class SimpleTests(unittest.TestCase):
    # 주소만 바꿨을 때 이전 주소의 비밀 토큰을 보내지 않는다.
    def test_pair(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ,{},clear=True):
            file = Path(folder)/"fake.env"
            file.write_text("COLAB_INDEX_URL=https://a.example\nRAG_INDEX_TOKEN=Bearer fixture",encoding="utf8")
            self.assertEqual(settings(file)["COLAB_BEARER_TOKEN"],"fixture")
            os.environ["COLAB_API_URL"]="https://b.example"
            self.assertEqual(settings(file)["COLAB_BEARER_TOKEN"],"")

    # 오류 본문은 위치 안내에 포함하지 않는다.
    def test_error(self):
        try:
            raise ValueError("secret123")
        except ValueError as exc:
            self.assertNotIn("secret123",error_location(exc))
            self.assertIn("ValueError",error_location(exc))

    # 디버그 6번의 연결 사유를 수집해도 실제 공급조건은 동일해야 한다.
    def test_notes(self):
        rows=[row("r1",houseTyNm="36형")]
        docs=[document([option("26형",fact("housing_type","26형"))])]
        args=(rows,docs,"s","r")
        notes={}
        self.assertEqual(build_pdf_search_offers(*args),build_pdf_search_offers(*args,link_notes=notes))
        self.assertIn("r1",notes)

    # 내장된 모든 보조 모듈을 디스크 원본과 대조한다.
    def test_bundle(self):
        nb=json.loads((ROOT/"05_qwen_colab/main.ipynb").read_text(encoding="utf8"))
        encoded=next(line for cell in nb["cells"] for line in cell["source"] if line.startswith("HELPERS_BASE64 = "))
        helpers=ast.literal_eval(encoded.split(" = ",1)[1])
        for name in ("pdf_io.py","parse_checks.py","error_location.py","notice_cloud.py"):
            self.assertIn(name,helpers)
        for name,data in helpers.items():
            self.assertEqual(base64.b64decode(data),next(ROOT.glob("0?_*"+"/"+name)).read_bytes(),name)
