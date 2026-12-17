# 이 파일의 테스트는 start.py test로 실행합니다.
"""외부 서비스 호출 없이 동작을 확인하는 자동 검사입니다."""
from __future__ import annotations
import ast
import hashlib
import json
import unittest
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent / "05_qwen_colab"

# 노트북 코드 셀 읽기
def notebook_code(path: Path) -> list[tuple[int, str]]:
    notebook = json.loads(path.read_text(encoding="utf-8"))
    return [
        (index, "".join(cell.get("source", [])))
        for index, cell in enumerate(notebook.get("cells", []))
        if cell.get("cell_type") == "code"
    ]
class ColabNotebookFlowTests(unittest.TestCase):

    # 노트북 셀 문법 검증
    def test_all_python_cells_are_syntactically_valid(self):
        for notebook_name in ("main.ipynb", "single_url_pdf_test.ipynb"):
            for index, source in notebook_code(ROOT / notebook_name):
                lines = source.splitlines()
                if lines and lines[0].lstrip().startswith("%%"):
                    continue
                code = "\n".join(line for line in lines if not line.lstrip().startswith(("%", "!")))
                if code.strip():
                    compile(
                        code,
                        f"{notebook_name}:cell-{index}",
                        "exec",
                        flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT,
                    )

    # 서버 실행 환경 공유와 상태 확인 검증
    def test_main_notebook_loads_server_in_shared_namespace_and_checks_runtime(self):
        cells = notebook_code(ROOT / "main.ipynb")
        all_code = "\n".join(source for _, source in cells)
        notebook = json.loads((ROOT / "main.ipynb").read_text(encoding="utf-8"))
        markdown = "\n".join(
            "".join(cell.get("source", []))
            for cell in notebook.get("cells", [])
            if cell.get("cell_type") == "markdown"
        )
        service = (ROOT / "notice_pipeline_colab_l4.py").read_text(encoding="utf-8")
        self.assertIn("%run -i /content/project/notice_pipeline_colab_l4.py", all_code)
        self.assertIn("COLAB_RUNTIME_ID", all_code)
        self.assertIn("COLAB_RUNTIME_CONFIG_READY", all_code)
        self.assertIn("모두 실행(Run All)", markdown)
        self.assertNotIn("Secrets", markdown)
        self.assertIn("저장된 Gemini 페이지 판단을 재사용합니다", markdown)
        self.assertIn("ETag/최종 수정 시각", markdown)
        self.assertNotIn("동일 일반 첨부는 재다운로드/재파싱을 건너뛰며", markdown)
        self.assertIn("remote_runtime_id != expected_runtime_id", all_code)
        self.assertIn("remote_gpu_name != gpu_name", all_code)
        self.assertIn("expected_embedding_model", all_code)
        self.assertIn("RUNTIME_ID", service)
        self.assertIn("gpu_name", service)
        self.assertIn("/v1/documents/check", service)
        self.assertIn("def check_document_index", service)
        self.assertIn("# 코랩 드라이브 인증 셀", all_code)
        self.assertIn("drive.mount('/content/drive')", all_code)
        self.assertIn("Colab service connection settings are missing", all_code)
        self.assertNotIn("widgets.Password", all_code)
        self.assertNotIn("Colab Secrets 창", all_code)
        self.assertIn("# 내장 서비스 코드 시작", all_code)
        import base64
        embedded = next(source for _, source in cells if "SERVICE_SOURCE_BASE64 =" in source)
        encoded = embedded.split('SERVICE_SOURCE_BASE64 = "', 1)[1].split(
            '"  # 내장 서비스 코드 끝', 1
        )[0]
        self.assertEqual(
            base64.b64decode(encoded), (ROOT / "notice_pipeline_colab_l4.py").read_bytes()
        )
        pipeline = (ROOT.parent / "02_parsing_pipeline/notice_pipeline.py").read_text(encoding="utf-8")
        self.assertIn("_chunk_set_fingerprint(chunks)", pipeline)
        self.assertIn("Colab 기존 Chroma 청크 재사용", pipeline)
        self.assertNotIn("ngrok.set_auth_token", all_code)

    # 비동기 환경 밖에서 브라우저 실행 검증
    def test_single_url_notebook_runs_sync_playwright_outside_notebook_loop(self):
        all_code = "\n".join(
            source for _, source in notebook_code(ROOT / "single_url_pdf_test.ipynb")
        )
        self.assertIn("asyncio.to_thread", all_code)
        self.assertIn("progress_events", all_code)
        self.assertIn("report = await run_browser_inspection()", all_code)

    # 전국 수집과 최근 완료 데이터 선택 검증
    def test_ui_ingests_nationwide_and_defaults_to_last_complete_national_snapshot(self):
        app = (ROOT.parent / "06_ui/notice_pipeline_app.py").read_text(encoding="utf-8")
        # 배치와 줄바꿈에 관계없이 같은 코드 조각을 확인합니다.
        import re

        # 검사용 공백 정리
        def compact(source):
            return re.sub(r"\s+", "", source).replace(",)", ")")
        app = compact(app)

        # 필수 코드 포함 여부 검사
        def verify(fragment):
            self.assertIn(compact(fragment), app)
        verify("latest_national_run_id=registry.latest_run_id_for_scope({})")
        verify('st.session_state["saved_run_selection"]=report["run_id"]')
        verify("request_params={}")
        verify("저장된 전국 데이터를 필터링")
        self.assertNotIn(compact('st.radio("이번 API 조회 범위"'), app)
        verify('selected_chroma_backend=str(selected_run_summary.get("chroma_location") or "")')
        verify("선택한 데이터 시점의 Chroma는 Colab Drive에 있습니다")
        verify("PC의 빈 색인으로 자동 전환하지 않았습니다")
        verify('audit_report_{selected_run_id}.json')
        verify('이번 Gemini 요청에 포함한 이전 실행 API 행')
        verify('SQLite 정리 결과: 직전 전국본과 이번 실행 비교')
        verify('pre_pipeline_elapsed_seconds=max(0.0,time.monotonic()-workflow_started)')
        verify('전체 경과 {_format_elapsed(elapsed)}')
        verify('from concurrent.futures import ThreadPoolExecutor')
        verify('progress_queue.get(timeout=0.5)')
        verify('"heartbeat":True')
        verify('이 실행의 소요 시간')
        verify('이전 실행에는 API 원본은 있지만 현재 방식의 정리 행')
        verify('stage=="gemini_usage"')
        verify('st.session_state["saved_run_selection"]=active_run_id[0]')
        verify(
            'value=False,help="C 방식은 원격 PDF를 받아 해시를 대조합니다.'
        )
        self.assertNotIn(compact('이번 실행에서 Gemini가 이전 실행과 비교한 자료'), app)
        verify("preflight_colab_index(colab_url,colab_token)")
        verify('preflight_local_index(str(root/"chroma"))')
        workflow = app[app.index("defdo_update_workflow():") : app.index("initial_event=")]
        self.assertLess(workflow.index("preflight_colab_index"), workflow.index("fetch_myhome_api"))
        verify("저장 위치에는 이전 실행 기록이 없습니다")

    # 로컬·원격 색인 지문 일치 검증
    def test_local_and_colab_index_fingerprints_match(self):
        from notice_pipeline import EMBEDDING_MODEL_ID, _chunk_set_fingerprint
        service = (ROOT / "notice_pipeline_colab_l4.py").read_text(encoding="utf-8")
        server = ast.parse(service)
        helper = next(
            node
            for node in server.body
            if isinstance(node, ast.FunctionDef) and node.name == "_indexed_fingerprint"
        )
        namespace = {"hashlib": hashlib, "json": json, "EMBEDDING_MODEL_ID": EMBEDDING_MODEL_ID}
        isolated = ast.Module(body=[helper], type_ignores=[])
        exec(
            compile(isolated, "notice_pipeline_colab_l4.py:_indexed_fingerprint", "exec"), namespace
        )
        chunks = [
            {
                "id": "doc:1:0",
                "text": "표 제목 열 A: 값 1",
                "metadata": {
                    "page_number": 1,
                    "chunk_index": 0,
                    "embedding_model": EMBEDDING_MODEL_ID,
                },
            },
            {
                "id": "doc:2:0",
                "text": "신청 절차 첫째",
                "metadata": {
                    "page_number": 2,
                    "chunk_index": 0,
                    "embedding_model": EMBEDDING_MODEL_ID,
                },
            },
        ]
        expected = _chunk_set_fingerprint(chunks)
        self.assertEqual(
            namespace["_indexed_fingerprint"](
                [x["text"] for x in chunks], [x["metadata"] for x in chunks]
            ),
            expected,
        )
        self.assertEqual(
            namespace["_indexed_fingerprint"](
                [x["text"] for x in reversed(chunks)], [x["metadata"] for x in reversed(chunks)]
            ),
            expected,
        )
        legacy_metadata = [
            {k: v for k, v in x["metadata"].items() if k != "embedding_model"} for x in chunks
        ]
        self.assertEqual(
            namespace["_indexed_fingerprint"]([x["text"] for x in chunks], legacy_metadata),
            expected,
            "the previous kit used the same fixed model before it tagged chunks",
        )
        self.assertIn('collection.update(ids=list(existing.get("ids")or[])', "".join(service.split()))
        self.assertIsNone(
            namespace["_indexed_fingerprint"](
                [x["text"] for x in chunks], [chunks[0]["metadata"], chunks[0]["metadata"]]
            )
        )

    # Qwen의 공고별 근거 부족 안내 검증
    def test_qwen_prompt_explains_threshold_and_per_notice_unknowns(self):
        service_path = ROOT / "notice_pipeline_colab_l4.py"
        source = service_path.read_text(encoding="utf-8")
        tree = ast.parse(source)
        prompt = None
        for node in tree.body:
            if isinstance(node, ast.Assign) and any(
                isinstance(target, ast.Name) and target.id == "QWEN_SYSTEM_PROMPT"
                for target in node.targets
            ):
                prompt = ast.literal_eval(node.value)
                break
        self.assertIsNotNone(prompt, "Qwen system prompt must be a named, reviewable constant")
        for required in (
            "정답 확률",
            "threshold_disabled",
            "no_match_over_threshold",
            "no_chunks_indexed",
            "no_current_pdf_mapping",
            "no_candidate_chunks",
            "index_unavailable",
            "search_failed",
            "전체 순위/유일한 승자",
            "소득 상한",
            "현장 접수만 허용",
            "PDF 쪽수",
        ):
            self.assertIn(required, prompt)
        answer_node = next(
            node
            for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "answer"
        )
        answer_source = ast.get_source_segment(source, answer_node)
        self.assertIn("build_qwen_messages", answer_source)
        self.assertIn("max_distance", answer_source)
        self.assertIn("char_limit", answer_source)
        self.assertIn("context_trimmed", answer_source)
        prompt_builder = next(
            node
            for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name == "build_qwen_messages"
        )
        builder_source = ast.get_source_segment(source, prompt_builder)
        self.assertIn("QWEN_SYSTEM_PROMPT", builder_source)
        self.assertIn("json.dumps", builder_source)
        search_node = next(
            node
            for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name == "search_by_notice"
        )
        search_source = ast.get_source_segment(source, search_node)
        for required in (
            "candidate_chunks_found",
            "no_match_over_threshold",
            "no_chunks_indexed",
            "no_current_pdf_mapping",
            "no_candidate_chunks",
            "max_distance",
        ):
            self.assertIn(required, search_source)
if __name__ == "__main__":
    unittest.main()
