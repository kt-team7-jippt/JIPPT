# 이 파일의 테스트는 start.py test로 실행합니다.
"""외부 서비스 호출 없이 동작을 확인하는 자동 검사입니다."""
import hashlib
import json
import sqlite3
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch
from notice_pipeline import (
    audit_totals,
    build_chroma,
    chunk_text,
    fetch_myhome_api,
    group_notices,
    mapped_document_ids,
    _pipeline_run_lock,
    preflight_colab_index,
    preflight_local_index,
    route_question,
    run_pipeline,
    search_chroma_by_notice,
    structured_page_text,
    unpack_api_payload,
    validate_api_rows,
    write_report,
)
from notice_registry import NoticeRegistry
from notice_offers import build_source_refs, canonicalization_fingerprint

# 검사용 PDF 생성
def mock_pdf(label="one", pages=1):
    return b"%PDF-1.7\nMOCK=" + label.encode() + b"\nPAGECOUNT=" + str(pages).encode() + b"\n%%EOF"
class FakePdfDocument:

    # 테스트 객체의 초기 상태 설정
    def __init__(self, stream):
        raw = bytes(stream or b"")
        marker = b"PAGECOUNT="
        self.page_count = int(raw.split(marker, 1)[1].splitlines()[0]) if marker in raw else 1

    # 자원 종료 동작 재현
    def close(self):
        pass
class FakeChromaCollection:

    # 테스트 객체의 초기 상태 설정
    def __init__(self):
        self.rows = {}

    # 시험용 색인에 기록 추가 또는 갱신
    def upsert(self, ids, documents, metadatas, embeddings):
        for chunk_id, document, metadata, embedding in zip(ids, documents, metadatas, embeddings):
            self.rows[chunk_id] = {
                "document": document,
                "metadata": dict(metadata),
                "embedding": embedding,
            }

    # 요청한 테스트 데이터 반환
    def get(self, where, include):
        key, value = next(iter(where.items()))
        found = [
            (chunk_id, row)
            for chunk_id, row in self.rows.items()
            if row["metadata"].get(key) == value
        ]
        result = {"ids": [x[0] for x in found], "metadatas": [x[1]["metadata"] for x in found]}
        if "documents" in include:
            result["documents"] = [x[1]["document"] for x in found]
        return result

    # 시험용 기록 변경
    def update(self, ids, metadatas):
        for chunk_id, metadata in zip(ids, metadatas):
            self.rows[chunk_id]["metadata"] = dict(metadata)

    # 시험용 기록 삭제
    def delete(self, ids=None, where=None):
        if ids is None:
            ids = [
                chunk_id
                for chunk_id, row in self.rows.items()
                if all(row["metadata"].get(key) == value for key, value in where.items())
            ]
        for chunk_id in ids:
            self.rows.pop(chunk_id, None)
class FakeEmbeddingVectors(list):

    # 벡터를 목록으로 변환
    def tolist(self):
        return list(self)
class FakeEmbeddingModel:

    # 테스트 객체의 초기 상태 설정
    def __init__(self, fail=False):
        self.fail = fail
        self.calls = 0

    # 시험용 임베딩 생성
    def encode(self, texts, **kwargs):
        self.calls += 1
        if self.fail:
            raise RuntimeError("mock embedding failure")
        return FakeEmbeddingVectors([[float(len(text))] for text in texts])
class NoticeSearchCollection:

    # 테스트 객체의 초기 상태 설정
    def __init__(self):
        self.results = {"D1": [("chunk-P1", 0.5)], "D2": [("chunk-P2", 1.6)], "D5": []}
        self.indexed = {"D1", "D2", "D5"}
        self.queries = []

    # 검색 응답 재현
    def query(self, query_embeddings, n_results, where, include):
        self.queries.append((query_embeddings, n_results, where))
        doc_ids = where["document_id"]["$in"]
        rows = []
        for did in doc_ids:
            rows.extend(self.results.get(did, []))
        rows = rows[:n_results]
        return {
            "documents": [[text for text, _ in rows]],
            "metadatas": [
                [
                    {"document_id": did, "page_number": 1, "chunk_index": 0}
                    for did in doc_ids
                    for text, distance in self.results.get(did, [])
                    if (text, distance) in rows
                ]
            ],
            "distances": [[distance for _, distance in rows]],
        }

    # 요청한 테스트 데이터 반환
    def get(self, where, limit, include):
        doc_ids = where["document_id"]["$in"]
        present = [did for did in doc_ids if did in self.indexed]
        return {"ids": [f"{did}:chunk" for did in present[:limit]]}
class NoticeSearchClient:

    # 테스트 객체의 초기 상태 설정
    def __init__(self, collection):
        self.collection = collection

    # 시험 컬렉션 반환
    def get_collection(self, name):
        return self.collection

# 문서 처리 모듈 대체 객체 구성
def fake_fitz_module():
    return types.ModuleType("fitz")

# 파싱된 페이지 예시 생성
def make_page(page_number=1, text="모집공고 본문", elements=None, has_text=True):
    return {
        "page_number": page_number,
        "text": text,
        "has_text": has_text,
        "elements": elements or [],
        "page_notes": [],
    }

# 첨부파일 정보 생성
def attachment(url, data, source_page, **extra):
    return {
        "url": url,
        "file_url": url,
        "file_name": extra.pop("file_name", "모집안내.pdf"),
        "label": extra.pop("label", "모집 안내 PDF"),
        "candidate_role": extra.pop("candidate_role", "main_notice"),
        "revision_type": extra.pop("revision_type", "ordinary"),
        "source_page": source_page,
        "source_type": extra.pop("source_type", "original"),
        "_content": data,
        **extra,
    }
class PreflightMockTests(unittest.TestCase):

    # 로컬 저장과 임베딩 사전 점검 검증
    def test_local_preflight_checks_writable_chroma_and_embedding_without_gemini(self):
        collection = FakeChromaCollection()
        client = types.SimpleNamespace(get_or_create_collection=lambda _name: collection)
        chroma = types.ModuleType("chromadb")
        chroma.PersistentClient = lambda **_kwargs: client
        embedding = FakeEmbeddingModel()
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            "sys.modules", {"chromadb": chroma}
        ), patch("notice_pipeline._torch_cuda_available", return_value=False), patch(
            "notice_pipeline._get_embedding_model", return_value=embedding
        ):
            result = preflight_local_index(str(Path(tmp) / "chroma"))
        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["device"], "cpu")
        self.assertEqual(embedding.calls, 1)

    # Colab 인증과 GPU·세션 일치 검증
    def test_colab_preflight_checks_service_token_gpu_model_and_same_runtime(self):
        from unittest.mock import Mock
        health = Mock(status_code=200)
        health.json.return_value = {
            "protocol": "scoped-v2",
            "service": "notice-index-colab-l4",
            "runtime_id": "runtime-1",
            "gpu_name": "Tesla L4",
        }
        health.raise_for_status.return_value = None
        warmup = Mock(status_code=200)
        warmup.json.return_value = {
            "status": "ready",
            "device": "cuda",
            "embedding_model": "jhgan/ko-sroberta-multitask",
            "runtime_id": "runtime-1",
            "gpu_name": "Tesla L4",
        }
        warmup.raise_for_status.return_value = None
        with patch("requests.get", return_value=health), patch(
            "requests.post", return_value=warmup
        ) as post:
            result = preflight_colab_index("https://colab.example.test/", "secret-token")
        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["gpu_name"], "Tesla L4")
        self.assertEqual(post.call_args.kwargs["headers"]["Authorization"], "Bearer secret-token")

    # 보안 연결 형식 검사 검증
    def test_colab_preflight_rejects_non_https_without_network_call(self):
        with patch("requests.get") as get:
            with self.assertRaisesRegex(ValueError, "https://"):
                preflight_colab_index("http://colab.example.test", "secret-token")
        get.assert_not_called()
class PipelineMockTests(unittest.TestCase):

    # 통합 공급조건 응답 생성
    @staticmethod
    def canonical_response(
        api_key, model, api_rows, pdf_documents, page_evidence=None, usage_callback=None
    ):
        refs = build_source_refs(api_rows, pdf_documents)
        options = []
        for doc in pdf_documents:
            for page in doc.get("pages", []):
                for element in page.get("elements", []):
                    for option in element.get("options", []):
                        option_id = str(option.get("option_id") or "")
                        option_ref = f"pdf_option:{option_id}"
                        fact_refs = [
                            (ref, data)
                            for ref, data in refs.items()
                            if ref.startswith("pdf_fact:") and data.get("option_id") == option_id
                        ]
                        options.append((option, option_id, option_ref, fact_refs))
        proposals = []
        if api_rows and options:
            source_rows = api_rows
            for option_index, (option, option_id, option_ref, fact_refs) in enumerate(options):
                row = source_rows[0]
                api_ref = f"api:{row['row_id']}"
                source_refs = [api_ref, option_ref] + [ref for ref, _ in fact_refs]
                fields = []
                for api_field in (
                    "brtcNm",
                    "signguNm",
                    "houseTyNm",
                    "beginDe",
                    "endDe",
                    "rentGtn",
                    "mtRntchrg",
                ):
                    api_value = row.get("row", {}).get(api_field)
                    if api_value is None or str(api_value).strip() == "":
                        continue
                    fields.append(
                        {
                            "field_name": api_field,
                            "raw_value": str(api_value),
                            "unit": None,
                            "condition": None,
                            "applicability_scope": (
                                "notice_level"
                                if api_field in {"brtcNm", "signguNm", "beginDe", "endDe"}
                                else "option_specific"
                            ),
                            "source_type": "api",
                            "source_api_row_id": row["row_id"],
                            "api_field_name": api_field,
                            "source_ref_ids": [api_ref],
                            "evidence_quote": str(api_value),
                            "comparison_status": "refines",
                            "confidence": "explicit",
                        }
                    )
                for ref, data in fact_refs:
                    value = data.get("evidence_text", "").split()
                    # 저장된 페이지 자료에서 예시 값을 가져옵니다.
                    found = None
                    for page in next(
                        d for d in pdf_documents if d.get("sha256") == data.get("sha256")
                    ).get("pages", []):
                        for element in page.get("elements", []):
                            for opt in element.get("options", []):
                                if str(opt.get("option_id") or "") == option_id:
                                    for fact in opt.get("facts", []):
                                        if (
                                            fact.get("field_name")
                                            and fact.get("value")
                                            and str(fact.get("value"))
                                            in data.get("evidence_text", "")
                                        ):
                                            found = fact
                                            break
                    if not found:
                        continue
                    quote = str(found.get("value"))
                    fields.append(
                        {
                            "field_name": found.get("field_name", "deposit"),
                            "raw_value": quote,
                            "unit": found.get("unit"),
                            "condition": found.get("condition"),
                            "applicability_scope": "option_specific",
                            "source_type": "pdf",
                            "source_api_row_id": None,
                            "api_field_name": None,
                            "source_ref_ids": [ref, option_ref],
                            "evidence_quote": quote,
                            "comparison_status": "refines",
                            "confidence": "explicit",
                        }
                    )
                proposals.append(
                    {
                        "proposal_key": f"opt-{option_id}",
                        "operation": (
                            "split"
                            if len(options) > 1
                            else "merge" if len(source_rows) > 1 else "keep"
                        ),
                        "decision_confidence": "high",
                        "display_name": str(
                            row.get("row", {}).get("pblancNm") or option.get("label")
                        ),
                        "applicability_scope": "option_specific",
                        "option_label": option.get("label"),
                        "source_api_row_ids": [x["row_id"] for x in source_rows],
                        "source_ref_ids": source_refs,
                        "fields": fields,
                        "reason": "mock direct source citations",
                    }
                )
        return {"offers": proposals, "uncertainty": []}

    # 전체 건수가 없는 자료의 완료 판정 방지 검증
    def test_uploaded_json_without_total_count_is_not_assumed_complete(self):
        rows, total = unpack_api_payload(
            {"response": {"body": {"items": {"item": [{"pblancId": "P1"}]}}}}
        )
        self.assertEqual([row["pblancId"] for row in rows], ["P1"])
        self.assertIsNone(total)
        self.assertIsNone(unpack_api_payload([{"pblancId": "P1"}])[1])

    # 각 테스트의 독립 실행 환경 준비
    def setUp(self):
        self.fit_module = fake_fitz_module()
        self.fit_module.open = lambda stream=None, filetype=None: FakePdfDocument(stream)
        self.page = [make_page()]
        self.base_patches = [
            patch.dict("sys.modules", {"fitz": self.fit_module}),
            patch(
                "notice_pipeline.parse_pdf_pages",
                side_effect=lambda data: self.page(data) if callable(self.page) else self.page,
            ),
            patch("notice_pipeline.build_chroma", return_value=1),
        ]

    # 시험 환경에서 수집 절차 실행
    def run_pipeline(self, *args, **kwargs):
        from contextlib import ExitStack
        # 기존 회귀 테스트에서는 이전 공급조건 정리 방식을 사용합니다.
        kwargs.setdefault("use_pdf_led_search", False)
        with ExitStack() as stack:
            for item in self.base_patches:
                stack.enter_context(item)
            return run_pipeline(*args, **kwargs)

    # 동시 쓰기 차단 검증
    def test_one_data_folder_rejects_overlapping_pipeline_writers(self):
        with tempfile.TemporaryDirectory() as tmp:
            with _pipeline_run_lock(tmp):
                with self.assertRaisesRegex(RuntimeError, "다른 수집 실행이 진행 중"):
                    with _pipeline_run_lock(tmp):
                        pass

    # 이전 실행 중단 표시 검증
    def test_new_run_marks_abandoned_started_run_as_interrupted(self):
        with tempfile.TemporaryDirectory() as tmp:
            registry = NoticeRegistry(Path(tmp) / "notice_registry.sqlite3")
            registry.start_run("stale", {}, None, 0)
            registry.start_run("next", {}, None, 0)
            statuses = {item["run_id"]: item["status"] for item in registry.list_runs()}
        self.assertEqual(statuses["stale"], "interrupted")
        self.assertEqual(statuses["next"], "started")

    # DB 갱신 시 이력 보존 검증
    def test_additive_sqlite_upgrade_keeps_existing_run_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "old_registry.sqlite3"
            con = sqlite3.connect(db_path)
            con.execute("""CREATE TABLE api_run (
                run_id TEXT PRIMARY KEY, created_at TEXT NOT NULL,
                request_params_json TEXT NOT NULL DEFAULT '{}',
                reported_total INTEGER, fetched_rows INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'started', summary_json TEXT NOT NULL DEFAULT '{}'
            )""")
            con.execute(
                "INSERT INTO api_run VALUES(?,?,?,?,?,?,?)",
                ("old-run", "2026-01-01T00:00:00+00:00", "{}", 10, 10, "complete", "{}"),
            )
            con.commit()
            con.close()
            registry = NoticeRegistry(db_path)
            runs = registry.list_runs()
            with registry.connect() as upgraded:
                added = upgraded.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='api_snapshot_delta'"
                ).fetchone()
        self.assertEqual(runs[0]["run_id"], "old-run")
        self.assertTrue(added)

    # 실행별 보고서 보존 검증
    def test_each_run_keeps_its_own_audit_report_while_latest_shortcut_updates(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_report(
                root,
                {
                    "run_id": "run-one",
                    "api_rows": [{"pblancId": "P1", "rentGtn": 100}],
                    "mappings": [],
                },
            )
            write_report(
                root,
                {
                    "run_id": "run-two",
                    "api_rows": [{"pblancId": "P1", "rentGtn": 150}],
                    "mappings": [],
                },
            )
            first = json.loads(
                (root / "audit_runs" / "audit_report_run-one.json").read_text(encoding="utf-8")
            )
            latest = json.loads((root / "audit_report.json").read_text(encoding="utf-8"))
        self.assertEqual(first["api_rows"][0]["rentGtn"], 100)
        self.assertEqual(latest["run_id"], "run-two")

    # 진행 이벤트와 처리 결과 일치 검증
    def test_pipeline_emits_live_progress_stages_without_changing_result(self):
        url = "https://example.test/progress"
        events = []

        # 브라우저 조사 결과 모의 생성
        def inspect(target):
            return {
                "attachments": [attachment("https://files.test/progress.pdf", mock_pdf(), target)]
            }
        with tempfile.TemporaryDirectory() as tmp:
            report = self.run_pipeline(
                [{"pblancId": "P1", "url": url}],
                tmp,
                browser_inspector=inspect,
                progress_callback=events.append,
            )
            saved = NoticeRegistry(Path(tmp) / "notice_registry.sqlite3").list_runs()[0]["summary"]
        stages = {event["stage"] for event in events}
        self.assertTrue(
            {
                "register",
                "urls",
                "pages",
                "downloads",
                "parsing",
                "metadata",
                "indexing",
                "complete",
            }.issubset(stages)
        )
        self.assertIn(events[-1]["status"], {"complete", "review_required"})
        self.assertEqual(events[-1]["run_id"], report["run_id"])
        self.assertEqual(report["totals"]["chroma_location"], "windows_local")
        self.assertEqual(report["totals"]["chroma_status"], "ready")
        self.assertEqual(saved["chroma_location"], "windows_local")
        self.assertEqual(saved["chroma_status"], "ready")

    # 원격 색인 위치 저장 검증
    def test_colab_index_location_is_recorded_for_later_search_routing(self):
        url = "https://example.test/colab-index-location"
        self.base_patches[2] = patch("notice_pipeline.index_remote_colab", return_value=0)
        with tempfile.TemporaryDirectory() as tmp:
            report = self.run_pipeline(
                [{"pblancId": "P1", "url": url}],
                tmp,
                browser_inspector=lambda target: {
                    "attachments": [
                        attachment("https://files.test/location.pdf", mock_pdf("location"), target)
                    ]
                },
                colab_index_url="https://colab.example.test",
                colab_index_token="token",
            )
            saved = NoticeRegistry(Path(tmp) / "notice_registry.sqlite3").list_runs()[0]["summary"]
        self.assertEqual(report["totals"]["chroma_location"], "colab_l4")
        self.assertEqual(report["totals"]["chroma_status"], "ready")
        self.assertEqual(saved["chroma_location"], "colab_l4")

    # 임베딩 실패 시 기존 색인 보존 검증
    def test_chroma_replacement_is_staged_and_old_index_survives_embedding_failure(self):
        from contextlib import ExitStack
        collection = FakeChromaCollection()
        chroma_module = types.ModuleType("chromadb")
        chroma_module.PersistentClient = lambda **kwargs: types.SimpleNamespace(
            get_or_create_collection=lambda _name: collection
        )
        first = [{"document_id": "sha256:abc", "pages": [make_page(text="기존 공고 내용")]}]
        second = [{"document_id": "sha256:abc", "pages": [make_page(text="새 정정 공고 내용")]}]
        with ExitStack() as stack:
            stack.enter_context(patch.dict("sys.modules", {"chromadb": chroma_module}))
            stack.enter_context(patch("notice_pipeline._torch_cuda_available", return_value=False))
            stack.enter_context(
                patch("notice_pipeline._get_embedding_model", return_value=FakeEmbeddingModel())
            )
            self.assertEqual(build_chroma(first, "unused"), 1)
            first_rows = {
                key: value
                for key, value in collection.rows.items()
                if value["metadata"].get("document_id") == "sha256:abc"
            }
            self.assertEqual(len(first_rows), 1)
            first_id = next(iter(first_rows))
            stack.enter_context(
                patch(
                    "notice_pipeline._get_embedding_model",
                    return_value=FakeEmbeddingModel(fail=True),
                )
            )
            with self.assertRaisesRegex(RuntimeError, "mock embedding failure"):
                build_chroma(second, "unused")
            with patch("notice_pipeline._get_embedding_model", return_value=FakeEmbeddingModel()):
                self.assertGreater(build_chroma(second, "unused"), 0)
        current = [
            row
            for row in collection.rows.values()
            if row["metadata"].get("document_id") == "sha256:abc"
        ]
        self.assertEqual(len(current), 1)
        self.assertNotEqual(current[0]["document"], first_rows[first_id]["document"])
        self.assertFalse(
            any(
                str(row["metadata"].get("document_id", "")).startswith("__staging__")
                for row in current
            )
        )

    # 동일 청크 재사용 검증
    def test_identical_existing_chroma_chunks_skip_reembedding(self):
        from contextlib import ExitStack
        collection = FakeChromaCollection()
        model = FakeEmbeddingModel()
        chroma_module = types.ModuleType("chromadb")
        chroma_module.PersistentClient = lambda **kwargs: types.SimpleNamespace(
            get_or_create_collection=lambda _name: collection
        )
        pages = [
            {"document_id": "sha256:cached", "pages": [make_page(text="이미 저장된 PDF 청크")]}
        ]
        with ExitStack() as stack:
            stack.enter_context(patch.dict("sys.modules", {"chromadb": chroma_module}))
            stack.enter_context(patch("notice_pipeline._torch_cuda_available", return_value=False))
            stack.enter_context(patch("notice_pipeline._get_embedding_model", return_value=model))
            self.assertEqual(build_chroma(pages, "unused"), 1)
            self.assertEqual(model.calls, 1)
            # 청크가 정확히 같다면 모델 정보가 없는 이전 색인도 다시 계산하지 않고 사용합니다.
            for row in collection.rows.values():
                row["metadata"].pop("embedding_model", None)
            self.assertEqual(build_chroma(pages, "unused"), 0)
            self.assertEqual(model.calls, 1, "unchanged chunks must not be embedded again")
            self.assertTrue(
                all(
                    row["metadata"].get("embedding_model") == "jhgan/ko-sroberta-multitask"
                    for row in collection.rows.values()
                )
            )

    # 원격 색인 재사용 검증
    def test_remote_colab_reuses_exact_index_without_uploading_chunks(self):
        from unittest.mock import Mock
        from notice_pipeline import index_remote_colab
        response = Mock(status_code=200)
        response.json.return_value = {"matches": True}
        response.raise_for_status.return_value = None
        pages = [
            {"document_id": "sha256:remote", "pages": [make_page(text="Colab에 이미 저장된 문장")]}
        ]
        with patch("requests.post", return_value=response) as post:
            indexed = index_remote_colab(pages, "https://colab.test", "token")
        self.assertEqual(indexed, 0)
        self.assertEqual(post.call_count, 1)
        self.assertTrue(post.call_args.args[0].endswith("/v1/documents/check"))

    # 짧은 문장의 반복 분할 방지 검증
    def test_short_text_is_not_repeated_as_many_overlap_chunks(self):
        self.assertEqual(chunk_text("짧은 페이지 원문"), ["짧은 페이지 원문"])

    # 중복 행과 키 변형 보존 검증
    def test_repeated_rows_and_composite_key_variants_are_all_saved(self):
        rows = [
            {"pblancId": "P1", "houseSn": 0, "rentGtn": 100},
            {"pblancId": "P1", "houseSn": 0, "rentGtn": 100},
            {"pblancId": "P1", "houseSn": 0, "rentGtn": 250},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            report = self.run_pipeline(rows, tmp, browser_inspector=lambda _url: {})
            registry = NoticeRegistry(Path(tmp) / "notice_registry.sqlite3")
            saved = registry.rows_for_run(report["run_id"])
        self.assertEqual(len(saved), 3)
        self.assertEqual([x["row"]["rentGtn"] for x in saved], [100, 100, 250])
        self.assertEqual([x["composite_variant_count"] for x in saved], [2, 2, 2])
        self.assertEqual(report["totals"]["api_rows"], 3)

    # ID 누락 기록 검증
    def test_missing_id_is_reported_without_being_discarded_from_source_rows(self):
        rows = [{"pblancId": "P1"}, {"houseSn": 0}]
        with tempfile.TemporaryDirectory() as tmp:
            report = self.run_pipeline(rows, tmp, browser_inspector=lambda _url: {})
            saved = NoticeRegistry(Path(tmp) / "notice_registry.sqlite3").rows_for_run(
                report["run_id"]
            )
        self.assertEqual(len(saved), 2)
        self.assertEqual(saved[1]["row_status"], "missing_pblanc_id")
        self.assertEqual(report["api_validation"]["issues"][0]["issue"], "missing_pblancId")

    # 공유 URL 중복 조사 방지 검증
    def test_same_url_with_multiple_notice_ids_is_inspected_once_and_requires_evidence(self):
        url = "https://example.test/shared"
        calls = []

        # 브라우저 조사 결과 모의 생성
        def inspect(target):
            calls.append(target)
            return {
                "input_url": target,
                "summary": {"attachment_candidates": 1},
                "inspected_pages": [{"url": target, "page_text": "통합 모집공고 본문"}],
                "attachments": [attachment("https://files.test/shared.pdf", mock_pdf(), target)],
            }
        rows = [{"pblancId": "P1", "url": url}, {"pblancId": "P2", "url": url}]
        indexed = []

        # 색인에 전달되는 자료 기록
        def capture_index(pages_to_index, _path, progress_callback=None):
            indexed.extend(pages_to_index)
            return len(pages_to_index)
        self.base_patches[2] = patch("notice_pipeline.build_chroma", side_effect=capture_index)
        with tempfile.TemporaryDirectory() as tmp:
            report = self.run_pipeline(rows, tmp, browser_inspector=inspect)
            registry = NoticeRegistry(Path(tmp) / "notice_registry.sqlite3")
            ids1 = registry.current_document_ids(report["run_id"], ["P1"])
            ids2 = registry.current_document_ids(report["run_id"], ["P2"])
            inspections = registry.inspections_for_run(report["run_id"])
        self.assertEqual(calls, [url])
        self.assertEqual(report["totals"]["unique_page_urls_inspected"], 1)
        self.assertEqual(len(report["documents"]), 1)
        self.assertEqual({m["link_status"] for m in report["mappings"]}, {"shared_source"})
        self.assertEqual({m["pblancId"] for m in report["mappings"]}, {"P1", "P2"})
        self.assertEqual(ids1, ids2)
        self.assertEqual(len(indexed), 1)
        self.assertEqual(inspections[0]["report"]["summary"]["attachment_candidates"], 1)
        self.assertTrue(any(x["entity_type"] == "shared_pdf_scope" for x in report["issues"]))

    # 인용과 ID에 따른 다중 연결 검증
    def test_shared_url_can_map_multiple_ids_only_with_exact_quote_and_ids(self):
        url = "https://example.test/shared"
        quote = "P1과 P2의 모집공고 내용"

        # 브라우저 조사 결과 모의 생성
        def inspect(target):
            return {
                "input_url": target,
                "inspected_pages": [{"url": target, "page_text": quote}],
                "attachments": [
                    attachment(
                        "https://files.test/shared.pdf",
                        mock_pdf(),
                        target,
                        applicable_pblanc_ids=["P1", "P2"],
                        mapping_evidence=quote,
                    )
                ],
            }
        with tempfile.TemporaryDirectory() as tmp:
            report = self.run_pipeline(
                [{"pblancId": "P1", "url": url}, {"pblancId": "P2", "url": url}],
                tmp,
                browser_inspector=inspect,
            )
        self.assertEqual({m["pblancId"] for m in report["mappings"]}, {"P1", "P2"})
        self.assertEqual(len(report["documents"]), 1)

    # 공유 주소의 PDF 분리 검증
    def test_shared_url_with_separately_identified_pdfs_keeps_documents_separate(self):
        url = "https://example.test/separate-notices"
        quote = "P1 주택 안내 / P2 주택 안내"

        # 브라우저 조사 결과 모의 생성
        def inspect(target):
            return {
                "input_url": target,
                "inspected_pages": [{"url": target, "page_text": quote}],
                "attachments": [
                    attachment(
                        "https://files.test/p1.pdf",
                        mock_pdf("p1"),
                        target,
                        file_name="P1 주택 공고.pdf",
                        applicable_pblanc_ids=["P1"],
                        mapping_evidence="P1 주택 안내",
                    ),
                    attachment(
                        "https://files.test/p2.pdf",
                        mock_pdf("p2"),
                        target,
                        file_name="P2 주택 공고.pdf",
                        applicable_pblanc_ids=["P2"],
                        mapping_evidence="P2 주택 안내",
                    ),
                ],
            }
        with tempfile.TemporaryDirectory() as tmp:
            report = self.run_pipeline(
                [{"pblancId": "P1", "url": url}, {"pblancId": "P2", "url": url}],
                tmp,
                browser_inspector=inspect,
            )
            registry = NoticeRegistry(Path(tmp) / "notice_registry.sqlite3")
            p1 = registry.current_document_ids(report["run_id"], ["P1"])
            p2 = registry.current_document_ids(report["run_id"], ["P2"])
        self.assertEqual(len(report["documents"]), 2)
        self.assertNotEqual(p1, p2)
        self.assertEqual(
            {m["pblancId"]: m["link_status"] for m in report["mappings"]},
            {"P1": "confirmed", "P2": "confirmed"},
        )

    # 한 페이지의 여러 PDF 보존 검증
    def test_one_url_with_multiple_pdfs_keeps_each_distinct_sha(self):
        url = "https://example.test/multiple"

        # 브라우저 조사 결과 모의 생성
        def inspect(target):
            return {
                "input_url": target,
                "attachments": [
                    attachment(
                        "https://files.test/a.pdf", mock_pdf("a"), target, file_name="주 공고.pdf"
                    ),
                    attachment(
                        "https://files.test/b.pdf", mock_pdf("b"), target, file_name="별도 공고.pdf"
                    ),
                ],
            }
        with tempfile.TemporaryDirectory() as tmp:
            report = self.run_pipeline(
                [{"pblancId": "P1", "url": url}], tmp, browser_inspector=inspect
            )
        self.assertEqual(len(report["documents"]), 2)
        self.assertEqual(
            {m["sha256"] for m in report["mappings"]},
            {hashlib.sha256(mock_pdf("a")).hexdigest(), hashlib.sha256(mock_pdf("b")).hexdigest()},
        )

    # 동일 파일 한 번 파싱 및 출처 보존 검증
    def test_identical_pdf_from_different_urls_is_saved_and_parsed_once_but_both_sources_remain(
        self,
    ):
        pdf = mock_pdf("same")
        pages = [make_page()]
        calls = []

        # 브라우저 조사 결과 모의 생성
        def inspect(url):
            calls.append(url)
            return {
                "input_url": url,
                "attachments": [attachment("https://files.test/notice.pdf", pdf, url)],
            }
        indexed = []

        # 색인에 전달되는 자료 기록
        def capture_index(pages_to_index, _path, progress_callback=None):
            indexed.extend(pages_to_index)
            return len(pages_to_index)
        self.base_patches[2] = patch("notice_pipeline.build_chroma", side_effect=capture_index)
        with tempfile.TemporaryDirectory() as tmp:
            report = self.run_pipeline(
                [
                    {"pblancId": "P1", "url": "https://example.test/a"},
                    {"pblancId": "P2", "url": "https://example.test/b"},
                ],
                tmp,
                browser_inspector=inspect,
            )
            pdf_paths = list((Path(tmp) / "pdfs").rglob("*.pdf"))
            db = sqlite3.connect(Path(tmp) / "notice_registry.sqlite3")
            downloads = db.execute(
                "select count(*) from download_observation where status='valid_pdf'"
            ).fetchone()[0]
            db.close()
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(report["documents"]), 1)
        self.assertEqual(len(pdf_paths), 1)
        self.assertEqual(downloads, 2)
        self.assertEqual({m["pblancId"] for m in report["mappings"]}, {"P1", "P2"})
        self.assertEqual(len(indexed), 1)
        self.assertEqual(indexed[0]["document_id"], "sha256:" + hashlib.sha256(pdf).hexdigest())

    # 정정본과 과거 원본 구분 검증
    def test_correction_pdf_is_current_and_prior_pdf_is_historical(self):
        root = "https://example.test/root"
        correction = "https://example.test/revision"
        pages = {
            root: {
                "input_url": root,
                "correction_links": [{"url": correction, "label": "변경 자료"}],
                "attachments": [
                    attachment(
                        "https://files.test/old.pdf",
                        mock_pdf("old"),
                        root,
                        file_name="모집공고.pdf",
                    )
                ],
            },
            correction: {
                "input_url": correction,
                "attachments": [
                    attachment(
                        "https://files.test/new.pdf",
                        mock_pdf("new"),
                        correction,
                        file_name="변경된 모집공고.pdf",
                    )
                ],
            },
        }
        with tempfile.TemporaryDirectory() as tmp:
            report = self.run_pipeline(
                [{"pblancId": "P1", "url": root}], tmp, browser_inspector=lambda url: pages[url]
            )
            active = [m for m in report["mappings"] if m["current_status"] == "current"]
            historical = [m for m in report["mappings"] if m["current_status"] == "historical"]
            registry = NoticeRegistry(Path(tmp) / "notice_registry.sqlite3")
            current_ids = registry.current_document_ids(report["run_id"], ["P1"])
        self.assertEqual(len(active), 1)
        self.assertEqual(active[0]["sha256"], hashlib.sha256(mock_pdf("new")).hexdigest())
        self.assertEqual(len(historical), 1)
        self.assertEqual(current_ids, [active[0]["document_id"]])
        self.assertEqual(report["correction_relations"][0]["revision_scope"], "full")

    # 연속 정정에서 최신본만 색인 검증
    def test_later_correction_chain_keeps_old_data_and_indexes_only_latest_pdf(self):
        root = "https://example.test/root"
        correction1 = "https://example.test/revision-1"
        correction2 = "https://example.test/revision-2"
        base_pdf = mock_pdf("base")
        correction1_pdf = mock_pdf("correction-1")
        correction2_pdf = mock_pdf("correction-2")

        # 파싱 결과 생성
        def parsed(data):
            value = "100" if b"base" in data else "200" if b"correction-1" in data else "300"
            elements = [
                {
                    "element_id": "deposit-row",
                    "type": "table",
                    "title": "임대조건",
                    "facts": [
                        {
                            "field_name": "deposit",
                            "value": value,
                            "unit": "만원",
                            "condition": "전체",
                            "subject": "전체 공고",
                            "confidence_status": "high",
                        }
                    ],
                    "options": [],
                }
            ]
            return [make_page(text=f"보증금 {value}만원", elements=elements)]
        self.page = parsed
        indexed = []

        # 색인에 전달되는 자료 기록
        def capture_index(pages_to_index, _path, progress_callback=None):
            indexed.append([item["document_id"] for item in pages_to_index])
            return sum(len(item.get("pages", [])) for item in pages_to_index)
        self.base_patches[2] = patch("notice_pipeline.build_chroma", side_effect=capture_index)

        # 원공고 예시 생성
        def original_page(_url):
            return {
                "input_url": root,
                "attachments": [
                    attachment(
                        "https://files.test/base.pdf", base_pdf, root, file_name="모집공고.pdf"
                    )
                ],
            }

        # 변경된 페이지 자료 생성
        def updated_pages(url):
            if url == root:
                return {
                    "input_url": root,
                    "correction_links": [
                        {"source_page": root, "url": correction1, "label": "변경 안내"}
                    ],
                    "attachments": [
                        attachment(
                            "https://files.test/base.pdf", base_pdf, root, file_name="모집공고.pdf"
                        )
                    ],
                }
            if url == correction1:
                return {
                    "input_url": correction1,
                    "correction_links": [
                        {"source_page": correction1, "url": correction2, "label": "추가 안내"}
                    ],
                    "attachments": [
                        attachment(
                            "https://files.test/revision-1.pdf",
                            correction1_pdf,
                            correction1,
                            file_name="모집공고(정정1).pdf",
                        )
                    ],
                }
            return {
                "input_url": correction2,
                "attachments": [
                    attachment(
                        "https://files.test/revision-2.pdf",
                        correction2_pdf,
                        correction2,
                        file_name="모집공고(정정2).pdf",
                    )
                ],
            }
        rows_before = [{"pblancId": "P1", "pblancNm": "공고", "url": root, "rentGtn": 100}]
        rows_after = [{"pblancId": "P1", "pblancNm": "공고", "url": root, "rentGtn": 120}]
        with tempfile.TemporaryDirectory() as tmp:
            first = self.run_pipeline(rows_before, tmp, browser_inspector=original_page)
            second = self.run_pipeline(rows_after, tmp, browser_inspector=updated_pages)
            registry = NoticeRegistry(Path(tmp) / "notice_registry.sqlite3")
            first_current = registry.current_document_ids(first["run_id"], ["P1"])
            second_current = registry.current_document_ids(second["run_id"], ["P1"])
            first_rows = registry.rows_for_run(first["run_id"])
            second_rows = registry.rows_for_run(second["run_id"])
            comparisons = registry.revision_comparisons_for_run(second["run_id"])
            with registry.connect() as con:
                policies = {
                    row[0]: row[1]
                    for row in con.execute(
                        "select correction_url,current_policy from correction_relation where run_id=?",
                        (second["run_id"],),
                    )
                }
        base_id = "sha256:" + hashlib.sha256(base_pdf).hexdigest()
        correction1_id = "sha256:" + hashlib.sha256(correction1_pdf).hexdigest()
        correction2_id = "sha256:" + hashlib.sha256(correction2_pdf).hexdigest()
        self.assertEqual(first_current, [base_id])
        self.assertEqual(second_current, [correction2_id])
        self.assertEqual(indexed[0], [base_id])
        self.assertEqual(indexed[1], [correction2_id])
        self.assertEqual([row["row"]["rentGtn"] for row in first_rows], [100])
        self.assertEqual([row["row"]["rentGtn"] for row in second_rows], [120])
        statuses = {item["sha256"]: item["current_status"] for item in second["mappings"]}
        self.assertEqual(statuses[hashlib.sha256(base_pdf).hexdigest()], "historical")
        self.assertEqual(statuses[hashlib.sha256(correction1_pdf).hexdigest()], "historical")
        self.assertEqual(statuses[hashlib.sha256(correction2_pdf).hexdigest()], "current")
        self.assertEqual(policies[correction1], "superseded_by_newer_correction")
        self.assertEqual(policies[correction2], "latest_correction_current")
        self.assertTrue(
            any(
                x["previous_sha256"] == hashlib.sha256(correction1_pdf).hexdigest()
                and x["correction_sha256"] == hashlib.sha256(correction2_pdf).hexdigest()
                for x in comparisons
            )
        )

    # 최신 PDF 누락 시 구버전 대체 방지 검증
    def test_latest_correction_without_a_valid_pdf_does_not_fall_back_to_an_older_pdf(self):
        root = "https://example.test/no-latest-pdf-root"
        correction1 = "https://example.test/no-latest-pdf-1"
        correction2 = "https://example.test/no-latest-pdf-2"
        base_pdf = mock_pdf("no-latest-base")
        correction1_pdf = mock_pdf("no-latest-correction-1")
        indexed = []
        self.base_patches[2] = patch(
            "notice_pipeline.build_chroma",
            side_effect=lambda pages, _path, progress_callback=None: indexed.extend(
                item["document_id"] for item in pages
            )
            or len(pages),
        )

        # 브라우저 조사 결과 모의 생성
        def inspect(url):
            if url == root:
                return {
                    "input_url": root,
                    "correction_links": [
                        {"source_page": root, "url": correction1, "label": "정정 안내"}
                    ],
                    "attachments": [
                        attachment("https://files.test/no-latest-base.pdf", base_pdf, root)
                    ],
                }
            if url == correction1:
                return {
                    "input_url": correction1,
                    "correction_links": [
                        {"source_page": correction1, "url": correction2, "label": "추가 정정 안내"}
                    ],
                    "attachments": [
                        attachment(
                            "https://files.test/no-latest-correction.pdf",
                            correction1_pdf,
                            correction1,
                            source_type="correction",
                            file_name="모집공고(정정).pdf",
                        )
                    ],
                }
            return {"input_url": correction2, "attachments": []}
        with tempfile.TemporaryDirectory() as tmp:
            report = self.run_pipeline(
                [{"pblancId": "P1", "url": root}], tmp, browser_inspector=inspect
            )
            current = NoticeRegistry(Path(tmp) / "notice_registry.sqlite3").current_document_ids(
                report["run_id"], ["P1"]
            )
        self.assertEqual(current, [])
        self.assertEqual(indexed, [])
        self.assertTrue(any(issue["entity_type"] == "correction_pdf" for issue in report["issues"]))
        self.assertEqual({item["current_status"] for item in report["mappings"]}, {"historical"})

    # 병렬 정정본의 임의 선택 방지 검증
    def test_parallel_latest_correction_branches_are_not_guessed(self):
        root = "https://example.test/branch-root"
        left = "https://example.test/branch-left"
        right = "https://example.test/branch-right"

        # 브라우저 조사 결과 모의 생성
        def inspect(url):
            if url == root:
                return {
                    "input_url": root,
                    "correction_links": [
                        {"source_page": root, "url": left, "label": "변경안 A"},
                        {"source_page": root, "url": right, "label": "변경안 B"},
                    ],
                    "attachments": [
                        attachment(
                            "https://files.test/branch-base.pdf", mock_pdf("branch-base"), root
                        )
                    ],
                }
            label = "left" if url == left else "right"
            return {
                "input_url": url,
                "attachments": [
                    attachment(
                        f"https://files.test/{label}.pdf",
                        mock_pdf(label),
                        url,
                        file_name=f"공고문({label}).pdf",
                    )
                ],
            }
        indexed = []
        self.base_patches[2] = patch(
            "notice_pipeline.build_chroma",
            side_effect=lambda pages, _path, progress_callback=None: indexed.extend(
                item["document_id"] for item in pages
            )
            or len(pages),
        )
        with tempfile.TemporaryDirectory() as tmp:
            report = self.run_pipeline(
                [{"pblancId": "P1", "url": root}], tmp, browser_inspector=inspect
            )
            current = NoticeRegistry(Path(tmp) / "notice_registry.sqlite3").current_document_ids(
                report["run_id"], ["P1"]
            )
        decision = report["correction_chain_decisions"][0]
        self.assertEqual(decision["status"], "needs_review")
        self.assertIn("P1", report["correction_review_required"])
        self.assertEqual(current, [])
        self.assertEqual(indexed, [])
        self.assertTrue(all(item["current_status"] == "review" for item in report["mappings"]))

    # 내용이 같은 정정본 우선 검증
    def test_identical_original_and_correction_bytes_keep_correction_as_current(self):
        root = "https://example.test/root"
        correction = "https://example.test/revision"
        shared_pdf = mock_pdf("identical")
        pages = {
            root: {
                "input_url": root,
                "correction_links": [{"url": correction, "label": "관련 변경 페이지"}],
                "attachments": [attachment("https://files.test/notice.pdf", shared_pdf, root)],
            },
            correction: {
                "input_url": correction,
                "attachments": [
                    attachment(
                        "https://files.test/notice.pdf",
                        shared_pdf,
                        correction,
                        source_type="correction",
                        revision_type="full_correction",
                    )
                ],
            },
        }
        with tempfile.TemporaryDirectory() as tmp:
            report = self.run_pipeline(
                [{"pblancId": "P1", "url": root}], tmp, browser_inspector=lambda url: pages[url]
            )
            current = NoticeRegistry(Path(tmp) / "notice_registry.sqlite3").current_document_ids(
                report["run_id"], ["P1"]
            )
        self.assertEqual(len(report["documents"]), 1)
        self.assertEqual(len(current), 1)
        self.assertEqual(len(report["mappings"]), 1)
        self.assertEqual(report["mappings"][0]["role"], "correction_notice")
        self.assertEqual(len(report["mappings"][0]["source_observations"]), 2)

    # 정정 검토 실패 시 잠정 표시 검증
    def test_failed_correction_check_marks_original_provisional(self):
        url = "https://example.test/review-needed"

        # 브라우저 조사 결과 모의 생성
        def inspect(target):
            return {
                "input_url": target,
                "correction_check_status": "unconfirmed",
                "attachments": [attachment("https://files.test/base.pdf", mock_pdf(), target)],
            }
        with tempfile.TemporaryDirectory() as tmp:
            report = self.run_pipeline(
                [{"pblancId": "P1", "url": url}], tmp, browser_inspector=inspect
            )
            current = NoticeRegistry(Path(tmp) / "notice_registry.sqlite3").current_document_ids(
                report["run_id"], ["P1"]
            )
        self.assertEqual(current, [])
        self.assertEqual(report["mappings"][0]["current_status"], "provisional")
        self.assertIn("P1", report["correction_review_required"])

    # 중첩 페이지 중복 호출 방지 검증
    def test_nested_correction_page_is_not_opened_twice(self):
        root = "https://example.test/root"
        correction = "https://example.test/revision"
        calls = []

        # 브라우저 조사 결과 모의 생성
        def inspect(url):
            calls.append(url)
            return {
                "input_url": root,
                "correction_links": [{"url": correction, "label": "변경 자료"}],
                "inspected_pages": [
                    {"url": root, "source_type": "original", "page_text": "모집"},
                    {"url": correction, "source_type": "correction", "page_text": "정정 모집"},
                ],
                "attachments": [
                    attachment(
                        "https://files.test/revised.pdf",
                        mock_pdf("new"),
                        correction,
                        file_name="모집공고(정정).pdf",
                        source_type="correction",
                    )
                ],
            }
        with tempfile.TemporaryDirectory() as tmp:
            report = self.run_pipeline(
                [{"pblancId": "P1", "url": root}], tmp, browser_inspector=inspect
            )
        self.assertEqual(calls, [root])
        self.assertEqual(report["totals"]["pages_including_corrections_inspected"], 2)
        self.assertEqual(
            len([m for m in report["mappings"] if m["current_status"] == "current"]), 1
        )

    # 공유 정정 링크별 원공고 보존 검증
    def test_shared_correction_url_keeps_each_source_notice_relation(self):
        root1 = "https://example.test/root-1"
        root2 = "https://example.test/root-2"
        correction = "https://example.test/shared-revision"
        quote = "P1과 P2 두 공고를 함께 정정합니다"
        calls = []

        # 브라우저 조사 결과 모의 생성
        def inspect(url):
            calls.append(url)
            if url in {root1, root2}:
                return {
                    "input_url": url,
                    "correction_links": [
                        {"source_page": url, "url": correction, "label": "변경 안내"}
                    ],
                }
            return {
                "input_url": url,
                "page_text": quote,
                "attachments": [
                    attachment(
                        "https://files.test/shared-revision.pdf",
                        mock_pdf("shared-revision"),
                        correction,
                        source_type="correction",
                        applicable_pblanc_ids=["P1", "P2"],
                        mapping_evidence=quote,
                    )
                ],
            }
        with tempfile.TemporaryDirectory() as tmp:
            report = self.run_pipeline(
                [{"pblancId": "P1", "url": root1}, {"pblancId": "P2", "url": root2}],
                tmp,
                browser_inspector=inspect,
            )
        self.assertEqual(calls.count(correction), 1)
        self.assertEqual(
            {tuple(item["pblanc_ids"]) for item in report["correction_relations"]},
            {("P1",), ("P2",)},
        )
        self.assertEqual({item["pblancId"] for item in report["mappings"]}, {"P1", "P2"})

    # 정정 전후 필드 비교 검증
    def test_correction_pdf_field_changes_are_compared_and_saved(self):
        root = "https://example.test/root"
        correction = "https://example.test/revision"
        old_pdf = mock_pdf("old")
        new_pdf = mock_pdf("new")

        # 파싱 결과 생성
        def parsed(data):
            value = "100" if b"old" in data else "250"
            elements = [
                {
                    "element_id": "deposit-row",
                    "type": "table",
                    "title": "임대조건",
                    "facts": [
                        {
                            "field_name": "deposit",
                            "value": value,
                            "unit": "만원",
                            "condition": "전체",
                            "subject": "전체 공고",
                            "confidence_status": "high",
                        }
                    ],
                    "options": [],
                }
            ]
            return [make_page(elements=elements)]
        self.page = parsed
        pages = {
            root: {
                "input_url": root,
                "correction_links": [{"url": correction, "label": "정정공고"}],
                "attachments": [
                    attachment(
                        "https://files.test/old.pdf", old_pdf, root, file_name="모집공고.pdf"
                    )
                ],
            },
            correction: {
                "input_url": correction,
                "attachments": [
                    attachment(
                        "https://files.test/new.pdf",
                        new_pdf,
                        correction,
                        file_name="모집공고(정정).pdf",
                    )
                ],
            },
        }
        with tempfile.TemporaryDirectory() as tmp:
            report = self.run_pipeline(
                [{"pblancId": "P1", "url": root, "rentGtn": 100}],
                tmp,
                browser_inspector=lambda url: pages[url],
            )
            registry = NoticeRegistry(Path(tmp) / "notice_registry.sqlite3")
            saved = registry.revision_comparisons_for_run(report["run_id"])
        changed = [x for x in saved if x["comparison_status"] == "changed_candidate"]
        self.assertEqual(len(changed), 1)
        self.assertEqual(changed[0]["field_name"], "deposit")
        self.assertEqual(changed[0]["previous_values"][0]["raw_value"], "100")
        self.assertEqual(changed[0]["correction_values"][0]["raw_value"], "250")

    # 이전 공고 ID 연결 검증
    def test_api_before_pblanc_id_compares_new_notice_with_previous_run(self):
        old_url = "https://example.test/old"
        new_url = "https://example.test/new"

        # 파싱 결과 생성
        def parsed(data):
            value = "100" if b"old" in data else "300"
            elements = [
                {
                    "element_id": "deposit-row",
                    "type": "table",
                    "title": "임대조건",
                    "facts": [
                        {
                            "field_name": "deposit",
                            "value": value,
                            "unit": "만원",
                            "condition": "전체",
                            "subject": "전체 공고",
                            "confidence_status": "high",
                        }
                    ],
                    "options": [],
                }
            ]
            return [make_page(elements=elements)]
        self.page = parsed
        old_rows = [{"pblancId": "OLD", "url": old_url, "pblancNm": "공고", "sttusNm": "접수중"}]
        new_rows = [
            {
                "pblancId": "NEW",
                "beforePblancId": "OLD",
                "url": new_url,
                "pblancNm": "공고 정정",
                "sttusNm": "정정공고",
            }
        ]
        with tempfile.TemporaryDirectory() as tmp:
            self.run_pipeline(
                old_rows,
                tmp,
                browser_inspector=lambda url: {
                    "input_url": url,
                    "attachments": [
                        attachment(
                            "https://files.test/old.pdf",
                            mock_pdf("old"),
                            url,
                            file_name="모집공고.pdf",
                        )
                    ],
                },
                expected_api_rows=1,
            )
            report = self.run_pipeline(
                new_rows,
                tmp,
                browser_inspector=lambda url: {
                    "input_url": url,
                    "attachments": [
                        attachment(
                            "https://files.test/new.pdf",
                            mock_pdf("new"),
                            url,
                            file_name="모집공고(정정).pdf",
                        )
                    ],
                },
                expected_api_rows=1,
            )
            registry = NoticeRegistry(Path(tmp) / "notice_registry.sqlite3")
            lifecycle = {
                x["pblanc_id"]: x["lifecycle_status"]
                for x in registry.list_lifecycle(include_archived=True)
            }
        changed = [
            x for x in report["revision_comparisons"] if x.get("status") == "changed_candidate"
        ]
        self.assertEqual(len(changed), 1)
        self.assertEqual(changed[0]["pblancId"], "NEW")
        self.assertEqual(lifecycle["OLD"], "superseded_by_correction")

    # 주택 단위 연결이 없는 문서 정보 저장 검증
    def test_pdf_options_global_facts_and_api_comparison_are_saved_without_houseSn_mapping(self):
        url = "https://example.test/choices"
        elements = [
            {
                "element_id": "tbl-1",
                "type": "table",
                "title": "임대조건",
                "facts": [
                    {
                        "field_name": "monthly_rent",
                        "value": "12",
                        "unit": "만원",
                        "condition": "청년",
                        "subject": "청년",
                        "confidence_status": "high",
                    }
                ],
                "options": [
                    {
                        "label": "A형",
                        "applicability_text": "A형 신청자",
                        "facts": [
                            {
                                "field_name": "deposit",
                                "value": "800",
                                "unit": "만원",
                                "condition": "A형",
                                "subject": "A형",
                                "confidence_status": "high",
                            }
                        ],
                    },
                    {
                        "label": "B형",
                        "applicability_text": "B형 신청자",
                        "facts": [
                            {
                                "field_name": "deposit",
                                "value": "1,200",
                                "unit": "만원",
                                "condition": "B형",
                                "subject": "B형",
                                "confidence_status": "high",
                            }
                        ],
                    },
                ],
            }
        ]
        self.page = [make_page(elements=elements)]

        # 브라우저 조사 결과 모의 생성
        def inspect(target):
            return {
                "input_url": target,
                "attachments": [attachment("https://files.test/choices.pdf", mock_pdf(), target)],
            }
        with tempfile.TemporaryDirectory() as tmp:
            report = self.run_pipeline(
                [{"pblancId": "P1", "url": url, "houseSn": 0, "rentGtn": 800, "mtRntchrg": 120}],
                tmp,
                browser_inspector=inspect,
            )
            db = sqlite3.connect(Path(tmp) / "notice_registry.sqlite3")
            options = db.execute("select count(*) from pdf_option").fetchone()[0]
            facts = db.execute("select count(*) from pdf_fact").fetchone()[0]
            statuses = [x[0] for x in db.execute("select status from reconciliation")]
            option_labels = [
                x[0] for x in db.execute("select label from pdf_option order by label")
            ]
            db.close()
        self.assertEqual(options, 2)
        self.assertGreaterEqual(facts, 3)
        self.assertTrue(statuses and set(statuses) == {"unconfirmed"})
        self.assertEqual(option_labels, ["A형", "B형"])

    # 새 추출 결과로 오래된 값 교체 검증
    def test_new_complete_gemini_parse_replaces_stale_pdf_facts(self):
        url = "https://example.test/reparse"
        pdf = mock_pdf("same-sha")

        # 지정한 항목을 포함하는 페이지 구성
        def page_with(value):
            return [
                make_page(
                    elements=[
                        {
                            "element_id": "deposit",
                            "type": "paragraph",
                            "title": "조건",
                            "facts": [
                                {
                                    "field_name": "deposit",
                                    "value": value,
                                    "unit": "만원",
                                    "condition": None,
                                    "subject": None,
                                    "confidence_status": "explicit",
                                }
                            ],
                            "options": [],
                        }
                    ]
                )
            ]

        # 브라우저 조사 결과 모의 생성
        def inspect(target):
            return {"attachments": [attachment("https://files.test/same.pdf", pdf, target)]}
        with tempfile.TemporaryDirectory() as tmp:
            with patch(
                "notice_pipeline.parse_pdf_with_gemini", return_value=(page_with("100"), [])
            ):
                first = self.run_pipeline(
                    [{"pblancId": "P1", "url": url}],
                    tmp,
                    browser_inspector=inspect,
                    gemini_api_key="mock-key",
                    gemini_model="model-old",
                )
            with patch(
                "notice_pipeline.parse_pdf_with_gemini", return_value=(page_with("250"), [])
            ):
                self.run_pipeline(
                    [{"pblancId": "P1", "url": url}],
                    tmp,
                    browser_inspector=inspect,
                    gemini_api_key="mock-key",
                    gemini_model="model-new",
                )
            facts = NoticeRegistry(Path(tmp) / "notice_registry.sqlite3").facts_for_sha(
                first["documents"][0]["sha256"]
            )
        self.assertEqual([item["raw_value"] for item in facts], ["250"])

    # HTML 응답의 PDF 오인 방지 검증
    def test_html_response_is_a_download_failure_not_a_fake_pdf(self):
        url = "https://example.test/html"

        # 브라우저 조사 결과 모의 생성
        def inspect(target):
            return {
                "attachments": [
                    {
                        "url": "https://files.test/notice.pdf",
                        "file_name": "공고.pdf",
                        "candidate_role": "main_notice",
                        "source_page": target,
                    }
                ]
            }
        with tempfile.TemporaryDirectory() as tmp, patch(
            "notice_pipeline.fetch_pdf_bytes",
            return_value=(
                b"",
                {
                    "verification": "failed",
                    "error": "response_not_pdf",
                    "content_type": "text/html; charset=UTF-8",
                    "http_status": 200,
                },
            ),
        ):
            report = self.run_pipeline(
                [{"pblancId": "P1", "url": url}], tmp, browser_inspector=inspect
            )
        self.assertEqual(report["download_failures"][0]["error"], "response_not_pdf")
        self.assertEqual(report["documents"], [])

    # 누락 페이지 색인 차단 검증
    def test_missing_parsed_page_blocks_entire_document_from_chroma(self):
        url = "https://example.test/two-pages"

        # 브라우저 조사 결과 모의 생성
        def inspect(target):
            return {
                "attachments": [
                    attachment("https://files.test/two.pdf", mock_pdf("two", 2), target)
                ]
            }
        with tempfile.TemporaryDirectory() as tmp, patch(
            "notice_pipeline.parse_pdf_with_gemini",
            return_value=(
                [make_page(1)],
                [{"page": 2, "status": "failed", "error": "mock page failure"}],
            ),
        ) as parser, patch("notice_pipeline.build_chroma") as build:
            report = self.run_pipeline(
                [{"pblancId": "P1", "url": url}],
                tmp,
                browser_inspector=inspect,
                gemini_api_key="mock-key",
            )
        parser.assert_called_once()
        build.assert_not_called()
        check = next(iter(report["page_count_checks"].values()))
        self.assertEqual(check["missing_pages"], [2])
        self.assertFalse(check["index_eligible"])

    # 빈 추출 시 기존 색인 보호 검증
    def test_empty_extraction_does_not_replace_a_previous_chroma_document(self):
        url = "https://example.test/empty-extraction"
        self.page = [make_page(text="", elements=[])]

        # 브라우저 조사 결과 모의 생성
        def inspect(target):
            return {"attachments": [attachment("https://files.test/empty.pdf", mock_pdf(), target)]}
        with tempfile.TemporaryDirectory() as tmp, patch(
            "notice_pipeline.build_chroma"
        ) as build, patch("notice_pipeline.parse_pdf_with_gemini", return_value=(self.page, [])):
            report = self.run_pipeline(
                [{"pblancId": "P1", "url": url}],
                tmp,
                browser_inspector=inspect,
                gemini_api_key="mock-key",
            )
        build.assert_not_called()
        check = next(iter(report["page_count_checks"].values()))
        self.assertFalse(check["has_retrieval_text"])
        self.assertFalse(check["index_eligible"])

    # 중복·범위 초과 페이지 거부 검증
    def test_duplicate_or_out_of_range_parsed_page_blocks_indexing(self):
        url = "https://example.test/bad-page-map"
        self.page = [make_page(1), make_page(1), make_page(3)]

        # 브라우저 조사 결과 모의 생성
        def inspect(target):
            return {
                "attachments": [
                    attachment("https://files.test/two-pages.pdf", mock_pdf("two", 2), target)
                ]
            }
        with tempfile.TemporaryDirectory() as tmp, patch(
            "notice_pipeline.build_chroma"
        ) as build, patch("notice_pipeline.parse_pdf_with_gemini", return_value=(self.page, [])):
            report = self.run_pipeline(
                [{"pblancId": "P1", "url": url}],
                tmp,
                browser_inspector=inspect,
                gemini_api_key="mock-key",
            )
        build.assert_not_called()
        check = next(iter(report["page_count_checks"].values()))
        self.assertEqual(check["duplicate_pages"], [1])
        self.assertEqual(check["invalid_page_numbers"], [3])
        self.assertFalse(check["index_eligible"])

    # 드라이브의 동일 PDF 재사용 검증
    def test_unchanged_pdf_is_reused_from_drive_without_download_or_reparse(self):
        url = "https://example.test/cache"
        pdf = mock_pdf("cache")

        # 첫 번째 페이지 검사 재현
        def first_inspect(target):
            return {"attachments": [attachment("https://files.test/cache.pdf", pdf, target)]}

        # 두 번째 페이지 검사 재현
        def second_inspect(target):
            return {
                "attachments": [
                    {
                        "url": "https://files.test/cache.pdf",
                        "file_name": "모집안내.pdf",
                        "candidate_role": "main_notice",
                        "revision_type": "ordinary",
                        "source_page": target,
                        "source_type": "original",
                    }
                ]
            }
        with tempfile.TemporaryDirectory() as tmp:
            first = self.run_pipeline(
                [{"pblancId": "P1", "url": url}], tmp, browser_inspector=first_inspect
            )
            with patch(
                "notice_pipeline.fetch_pdf_bytes",
                side_effect=AssertionError("cached file must not be downloaded"),
            ), patch(
                "notice_pipeline.parse_pdf_pages",
                side_effect=AssertionError("cached PDF must not be reparsed"),
            ):
                second = self.run_pipeline(
                    [{"pblancId": "P1", "url": url}],
                    tmp,
                    browser_inspector=second_inspect,
                    force_refresh_attachments=False,
                )
            pdf_count = len(list((Path(tmp) / "pdfs").rglob("*.pdf")))
        self.assertEqual(second["totals"]["cached_pdf_reuses"], 1)
        self.assertTrue(
            second["page_count_checks"][first["documents"][0]["document_id"]]["parsed_from_cache"]
        )
        self.assertEqual(pdf_count, 1)

    # 같은 주소에서 파일 교체 감지 검증
    def test_force_refresh_detects_a_regular_pdf_replaced_at_the_same_url(self):
        import inspect
        self.assertFalse(
            inspect.signature(run_pipeline).parameters["force_refresh_attachments"].default
        )
        url = "https://example.test/force-refresh"
        old_pdf = mock_pdf("old-at-same-url")
        new_pdf = mock_pdf("new-at-same-url")

        # 첫 번째 페이지 검사 재현
        def first_inspect(target):
            return {
                "attachments": [
                    attachment("https://files.test/unchanged-name.pdf", old_pdf, target)
                ]
            }

        # 다음 실행의 변경된 페이지 반환
        def next_inspect(target):
            return {
                "attachments": [
                    {
                        "url": "https://files.test/unchanged-name.pdf",
                        "file_url": "https://files.test/unchanged-name.pdf",
                        "file_name": "모집안내.pdf",
                        "candidate_role": "main_notice",
                        "revision_type": "ordinary",
                        "source_page": target,
                        "source_type": "original",
                    }
                ]
            }
        with tempfile.TemporaryDirectory() as tmp:
            self.run_pipeline(
                [{"pblancId": "P1", "url": url}], tmp, browser_inspector=first_inspect
            )
            with patch(
                "notice_pipeline.fetch_pdf_bytes",
                return_value=(new_pdf, {"verification": "valid_pdf", "download_method": "mock"}),
            ) as fetch:
                second = self.run_pipeline(
                    [{"pblancId": "P1", "url": url}],
                    tmp,
                    browser_inspector=next_inspect,
                    force_refresh_attachments=True,
                )
        fetch.assert_called_once()
        self.assertTrue(second["force_refresh_attachments"])
        self.assertEqual(second["documents"][0]["sha256"], hashlib.sha256(new_pdf).hexdigest())
        self.assertNotEqual(second["documents"][0]["sha256"], hashlib.sha256(old_pdf).hexdigest())

    # 새 다운로드 우선 검증
    def test_fresh_download_is_never_replaced_by_old_cache(self):
        url = "https://example.test/fresh-bytes"
        old_pdf = mock_pdf("old")
        new_pdf = mock_pdf("new")

        # 첫 번째 페이지 검사 재현
        def first_inspect(target):
            return {"attachments": [attachment("https://files.test/same.pdf", old_pdf, target)]}

        # 다음 실행의 변경된 페이지 반환
        def next_inspect(target):
            return {"attachments": [attachment("https://files.test/same.pdf", new_pdf, target)]}
        with tempfile.TemporaryDirectory() as tmp:
            self.run_pipeline(
                [{"pblancId": "P1", "url": url}], tmp, browser_inspector=first_inspect
            )
            second = self.run_pipeline(
                [{"pblancId": "P1", "url": url}], tmp, browser_inspector=next_inspect
            )
        self.assertEqual(second["documents"][0]["sha256"], hashlib.sha256(new_pdf).hexdigest())

    # 손상된 캐시 복구 검증
    def test_corrupt_cached_pdf_is_redownloaded_and_repaired(self):
        url = "https://example.test/corrupt-cache"
        pdf = mock_pdf("good")

        # 첫 번째 페이지 검사 재현
        def first_inspect(target):
            return {"attachments": [attachment("https://files.test/corrupt.pdf", pdf, target)]}

        # 두 번째 페이지 검사 재현
        def second_inspect(target):
            return {
                "attachments": [
                    {
                        "url": "https://files.test/corrupt.pdf",
                        "file_url": "https://files.test/corrupt.pdf",
                        "file_name": "모집안내.pdf",
                        "candidate_role": "main_notice",
                        "revision_type": "ordinary",
                        "source_page": target,
                        "source_type": "original",
                    }
                ]
            }
        with tempfile.TemporaryDirectory() as tmp:
            first = self.run_pipeline(
                [{"pblancId": "P1", "url": url}], tmp, browser_inspector=first_inspect
            )
            path = Path(first["documents"][0]["file_path"])
            path.write_bytes(b"partial interrupted file")
            with patch(
                "notice_pipeline.fetch_pdf_bytes",
                return_value=(pdf, {"verification": "valid_pdf", "download_method": "mock"}),
            ):
                second = self.run_pipeline(
                    [{"pblancId": "P1", "url": url}], tmp, browser_inspector=second_inspect
                )
            repaired = Path(second["documents"][0]["file_path"]).read_bytes()
        self.assertEqual(repaired, pdf)
        self.assertEqual(second["documents"][0]["sha256"], hashlib.sha256(pdf).hexdigest())

    # 정정 파일 재확인 검증
    def test_correction_pdf_is_rechecked_even_when_a_previous_correction_url_was_seen(self):
        root = "https://example.test/root"
        correction = "https://example.test/revision"

        # 검사 결과를 만드는 함수 준비
        def make_inspector(label):

            # 브라우저 조사 결과 모의 생성
            def inspect(url):
                if url == root:
                    return {
                        "correction_links": [{"url": correction, "label": "정정 자료"}],
                        "attachments": [
                            attachment("https://files.test/base.pdf", mock_pdf("base"), root)
                        ],
                    }
                return {
                    "attachments": [
                        attachment(
                            "https://files.test/revision.pdf",
                            mock_pdf(label),
                            correction,
                            source_type="correction",
                            file_name=(
                                "정정본 (1차).pdf" if label == "rev1" else "정정본 (수정).pdf"
                            ),
                        )
                    ]
                }
            return inspect
        with tempfile.TemporaryDirectory() as tmp:
            first = self.run_pipeline(
                [{"pblancId": "P1", "url": root}], tmp, browser_inspector=make_inspector("rev1")
            )
            second = self.run_pipeline(
                [{"pblancId": "P1", "url": root}], tmp, browser_inspector=make_inspector("rev2")
            )
            pdf_count = len(list((Path(tmp) / "pdfs").rglob("*.pdf")))
        current = next(m for m in second["mappings"] if m["current_status"] == "current")
        self.assertNotEqual(current["sha256"], hashlib.sha256(mock_pdf("rev1")).hexdigest())
        self.assertGreaterEqual(pdf_count, 3)

    # 만료·누락 공고 이력 보존 검증
    def test_expired_and_missing_from_latest_snapshot_stays_in_same_database(self):
        expired = {
            "pblancId": "OLD",
            "pblancNm": "옛 공고",
            "beginDe": "20000101",
            "endDe": "20000131",
        }
        with tempfile.TemporaryDirectory() as tmp:
            first = self.run_pipeline(
                [expired],
                tmp,
                browser_inspector=lambda _url: {},
                api_request_params={"scope": "all"},
                expected_api_rows=1,
            )
            second = self.run_pipeline(
                [],
                tmp,
                browser_inspector=lambda _url: {},
                api_request_params={"scope": "all"},
                expected_api_rows=0,
            )
            registry = NoticeRegistry(Path(tmp) / "notice_registry.sqlite3")
            lifecycle = registry.list_lifecycle(include_archived=True)
            previous = registry.rows_for_run(first["run_id"])
        self.assertEqual(len(previous), 1)
        self.assertEqual(lifecycle[0]["pblanc_id"], "OLD")
        self.assertEqual(lifecycle[0]["lifecycle_status"], "expired")
        self.assertEqual(second["snapshot_delta"]["notice_ids_missing_from_this_snapshot"], ["OLD"])
        self.assertTrue(
            second["snapshot_delta"]["historical_data_retained_in_same_sqlite_database"]
        )

    # 일부 수집에서 누락 판정 방지 검증
    def test_partial_snapshot_does_not_mark_unseen_notices_missing(self):
        active = {
            "pblancId": "ACTIVE",
            "pblancNm": "진행 공고",
            "beginDe": "20990101",
            "endDe": "20990131",
        }
        with tempfile.TemporaryDirectory() as tmp:
            self.run_pipeline(
                [active],
                tmp,
                browser_inspector=lambda _url: {},
                api_request_params={"scope": "all"},
                expected_api_rows=1,
            )
            second = self.run_pipeline(
                [],
                tmp,
                browser_inspector=lambda _url: {},
                api_request_params={"scope": "all"},
                expected_api_rows=1,
            )
            lifecycle = NoticeRegistry(Path(tmp) / "notice_registry.sqlite3").list_lifecycle(
                include_archived=True
            )
        self.assertFalse(second["snapshot_delta"]["snapshot_complete"])
        self.assertEqual(second["snapshot_delta"]["notice_ids_missing_from_this_snapshot"], [])
        self.assertEqual(lifecycle[0]["lifecycle_status"], "active")

    # 전국 변경 이력 비교 검증
    def test_nationwide_api_delta_compares_to_prior_national_run_and_local_history(self):
        old_rows = [
            {"pblancId": "P1", "houseSn": 0, "rentGtn": 100},
            {"pblancId": "P2", "houseSn": 0, "rentGtn": 200},
        ]
        new_rows = [
            {"pblancId": "P1", "houseSn": 0, "rentGtn": 150},
            {"pblancId": "P3", "houseSn": 0, "rentGtn": 300},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            first = self.run_pipeline(
                old_rows, tmp, browser_inspector=lambda _url: {}, expected_api_rows=2
            )
            second = self.run_pipeline(
                new_rows, tmp, browser_inspector=lambda _url: {}, expected_api_rows=2
            )
            registry = NoticeRegistry(Path(tmp) / "notice_registry.sqlite3")
            stored = registry.api_snapshot_delta_for_run(second["run_id"])
            first_rows = registry.rows_for_run(first["run_id"])
            second_rows = registry.rows_for_run(second["run_id"])
        comparison = stored["comparison"]
        baseline = comparison
        local = baseline["prior_local_history"]
        self.assertEqual(len(first_rows), 2)
        self.assertEqual(len(second_rows), 2)
        self.assertTrue(stored["snapshot_complete"])
        self.assertEqual(stored["previous_run_id"], first["run_id"])
        self.assertEqual(baseline["pblanc_ids_absent_from_complete_snapshot"], ["P2"])
        self.assertEqual(
            baseline["composite_key_change_candidates"][0]["pairing_status"],
            "candidate_unconfirmed",
        )
        self.assertEqual(local["historically_observed_pblanc_ids_not_in_current_snapshot"], ["P2"])
        self.assertEqual(local["historical_composite_change_candidates"][0]["pblanc_id"], "P1")
        self.assertEqual(len(second_rows), 2, "previous raw API rows are retained per run")

    # 지역 조회와 불완전한 실행 제외 검증
    def test_scope_baseline_skips_interleaved_region_and_incomplete_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            registry = NoticeRegistry(Path(tmp) / "notice_registry.sqlite3")
            registry.start_run("national-1", {}, 2, 2)
            registry.finish_run("national-1", "complete", {})
            registry.save_api_snapshot_delta("national-1", None, False, True, {})
            registry.start_run("uploaded-fixture", {"source": "uploaded_json"}, 1, 1)
            registry.finish_run("uploaded-fixture", "review_required", {})
            registry.save_api_snapshot_delta("uploaded-fixture", None, False, False, {})
            registry.start_run("seoul-only", {"brtcCode": "11"}, 1, 1)
            registry.finish_run("seoul-only", "complete", {})
            registry.save_api_snapshot_delta("seoul-only", None, False, True, {})
            registry.start_run("national-partial", {}, 3, 2)
            registry.finish_run("national-partial", "review_required", {})
            registry.save_api_snapshot_delta("national-partial", "national-1", True, False, {})
            registry.start_run("national-failed", {}, 3, 0)
            registry.finish_run("national-failed", "failed", {})
            baseline = registry.latest_run_id_for_scope({})
        self.assertEqual(baseline, "national-1")

    # 여러 공급 행의 모집 상태 판정 검증
    def test_shared_pblanc_lifecycle_uses_all_house_rows_conservatively(self):
        rows = [
            {"pblancId": "P1", "beginDe": "20200101", "endDe": "20200131"},
            {"pblancId": "P1", "beginDe": "20200101"},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            self.run_pipeline(rows, tmp, browser_inspector=lambda _url: {}, expected_api_rows=2)
            lifecycle = NoticeRegistry(Path(tmp) / "notice_registry.sqlite3").list_lifecycle(
                include_archived=True
            )[0]
        self.assertEqual(lifecycle["lifecycle_status"], "unknown_period")

    # 사용 토큰과 예상 비용 기록 검증
    def test_gemini_usage_tokens_and_standard_cost_estimate_are_saved(self):
        url = "https://example.test/usage"
        usage = {
            "total_input_tokens": 100,
            "total_cached_tokens": 20,
            "total_tool_use_tokens": 5,
            "total_output_tokens": 10,
            "total_thought_tokens": 2,
            "total_tokens": 117,
        }
        event = {
            "model": "gemini-3.1-flash-lite",
            "operation": "computer_use_test",
            "request_id": "req-1",
            "usage": usage,
            "recorded_at": "2026-01-01T00:00:00Z",
        }

        # 브라우저 조사 결과 모의 생성
        def inspect(
            target,
            api_key,
            model,
            api_notice_context=None,
            known_attachments=None,
            progress_callback=None,
            usage_callback=None,
            previous_inspection=None,
        ):
            usage_callback(event)
            return {"input_url": target, "gemini_usage": [event]}
        with tempfile.TemporaryDirectory() as tmp:
            with patch("notice_browser.inspect_and_download_notice_pdfs", side_effect=inspect):
                report = self.run_pipeline(
                    [{"pblancId": "P1", "url": url}], tmp, gemini_api_key="mock-key"
                )
            saved = NoticeRegistry(Path(tmp) / "notice_registry.sqlite3").gemini_usage_for_run(
                report["run_id"]
            )
        self.assertEqual(len(saved), 1)
        self.assertEqual(
            len(report["gemini_usage"]),
            1,
            "live callback and final retry must count one provider response",
        )
        self.assertEqual(saved[0]["input_tokens"], 100)
        self.assertEqual(saved[0]["output_tokens"], 10)
        self.assertAlmostEqual(saved[0]["estimated_cost_usd"], 39.75 / 1_000_000)
        self.assertEqual(report["gemini_usage_summary"]["reported_total_tokens"], 117)

    # API 단계 포함 경과 시간 검증
    def test_run_elapsed_time_includes_api_stage_and_is_persisted(self):
        with tempfile.TemporaryDirectory() as tmp:
            report = self.run_pipeline(
                [],
                tmp,
                browser_inspector=lambda _url: {},
                expected_api_rows=0,
                api_snapshot_complete=True,
                pre_pipeline_elapsed_seconds=7.5,
                pre_pipeline_stage_durations={"api": 6.0},
            )
            saved = NoticeRegistry(Path(tmp) / "notice_registry.sqlite3").list_runs()[0]
        self.assertGreaterEqual(report["timing"]["elapsed_seconds"], 7.5)
        self.assertGreaterEqual(report["timing"]["stage_durations_seconds"]["api"], 6.0)
        self.assertEqual(saved["summary"]["stage_durations_seconds"]["api"], 6.0)
        self.assertEqual(saved["summary"]["elapsed_seconds"], report["totals"]["elapsed_seconds"])

    # 근거 없는 행 연결 방지 검증
    def test_pdf_facts_for_all_api_comparable_fields_are_saved_without_forced_row_match(self):
        url = "https://example.test/facts"
        quote = "P1 모집안내 서울특별시 접수 시작 2026-01-01"
        elements = [
            {
                "element_id": "facts-1",
                "type": "paragraph",
                "title": "모집 정보",
                "facts": [
                    {
                        "field_name": "region",
                        "value": "서울특별시",
                        "unit": None,
                        "condition": None,
                        "subject": None,
                        "confidence_status": "explicit",
                    },
                    {
                        "field_name": "application_start",
                        "value": "2026-01-01",
                        "unit": None,
                        "condition": None,
                        "subject": None,
                        "confidence_status": "explicit",
                    },
                    {
                        "field_name": "application_end",
                        "value": "2026-02-01",
                        "unit": None,
                        "condition": None,
                        "subject": None,
                        "confidence_status": "explicit",
                    },
                    {
                        "field_name": "deposit",
                        "value": "300만원",
                        "unit": "만원",
                        "condition": None,
                        "subject": None,
                        "confidence_status": "explicit",
                    },
                    {
                        "field_name": "income_requirement",
                        "value": "도시근로자 월평균소득 100% 이하",
                        "unit": None,
                        "condition": "신청자 유형별",
                        "subject": "청년",
                        "confidence_status": "explicit",
                    },
                ],
                "options": [],
            }
        ]
        self.page = [make_page(text=quote, elements=elements)]
        row = {
            "pblancId": "P1",
            "url": url,
            "brtcNm": "서울특별시",
            "beginDe": "20260101",
            "endDe": "20260131",
            "rentGtn": 300,
        }

        # 브라우저 조사 결과 모의 생성
        def inspect(target):
            return {
                "input_url": target,
                "inspected_pages": [{"url": target, "page_text": quote}],
                "attachments": [
                    attachment(
                        "https://files.test/facts.pdf",
                        mock_pdf(),
                        target,
                        applicable_pblanc_ids=["P1"],
                        mapping_evidence=quote,
                    )
                ],
            }
        with tempfile.TemporaryDirectory() as tmp:
            report = self.run_pipeline([row], tmp, browser_inspector=inspect)
            registry = NoticeRegistry(Path(tmp) / "notice_registry.sqlite3")
            facts = registry.facts_for_sha(report["documents"][0]["sha256"])
            comparisons = registry.reconciliations_for_run(report["run_id"])
        self.assertEqual(
            {x["field_name"] for x in facts},
            {"region", "application_start", "application_end", "deposit", "income_requirement"},
        )
        self.assertEqual(
            {x["field_name"] for x in comparisons}, {"brtcNm", "beginDe", "endDe", "rentGtn"}
        )
        self.assertEqual(
            {x["field_name"]: x["status"] for x in comparisons},
            {"brtcNm": "match", "beginDe": "match", "endDe": "mismatch", "rentGtn": "unconfirmed"},
        )

    # PDF 선택지의 독립 검색 검증
    def test_pdf_option_metadata_is_filterable_without_claiming_an_api_row_match(self):
        url = "https://example.test/pdf-filter"
        self.page = [
            make_page(
                elements=[
                    {
                        "element_id": "table-1",
                        "type": "table",
                        "title": "임대 조건",
                        "facts": [],
                        "options": [
                            {
                                "option_id": "option-youth",
                                "label": "청년형",
                                "applicability_text": "청년 신청자",
                                "facts": [
                                    {
                                        "field_name": "deposit",
                                        "value": "300만원",
                                        "unit": "만원",
                                        "condition": "청년형",
                                        "subject": "청년",
                                        "confidence_status": "explicit",
                                    },
                                    {
                                        "field_name": "region",
                                        "value": "서울특별시",
                                        "unit": None,
                                        "condition": "청년형",
                                        "subject": "청년",
                                        "confidence_status": "explicit",
                                    },
                                    {
                                        "field_name": "housing_type",
                                        "value": "청년",
                                        "unit": None,
                                        "condition": "청년형",
                                        "subject": "청년",
                                        "confidence_status": "explicit",
                                    },
                                ],
                            }
                        ],
                    }
                ]
            )
        ]
        row = {
            "pblancId": "P1",
            "pblancNm": "서울 청년주택",
            "url": url,
            "brtcNm": "서울특별시",
            "signguNm": "종로구",
            "houseTyNm": "청년",
            "rentGtn": 300,
        }

        # 브라우저 조사 결과 모의 생성
        def inspect(target):
            return {
                "input_url": target,
                "attachments": [
                    attachment(
                        "https://files.test/filter.pdf",
                        mock_pdf(),
                        target,
                        applicable_pblanc_ids=["P1"],
                        mapping_evidence="P1",
                    )
                ],
            }
        with tempfile.TemporaryDirectory() as tmp:
            report = self.run_pipeline([row], tmp, browser_inspector=inspect)
            registry = NoticeRegistry(Path(tmp) / "notice_registry.sqlite3")
            matched = registry.filter_metadata_candidates(
                report["run_id"],
                {
                    "brtcNm": "서울",
                    "houseTyNm": "청년",
                    "min_deposit_manwon": 250,
                    "max_deposit_manwon": 350,
                    "api_amount_unit": "원",
                },
                source_mode="pdf",
            )
            review = registry.metadata_review_rows_for_run(report["run_id"])
            with registry.connect() as con:
                stored_count = con.execute(
                    "SELECT COUNT(*) FROM metadata_candidate WHERE run_id=?", (report["run_id"],)
                ).fetchone()[0]
        self.assertEqual(len(matched), 1)
        self.assertGreater(stored_count, 0)
        self.assertEqual(matched[0]["source_type"], "pdf_option")
        self.assertIsNone(matched[0]["row_id"])
        self.assertEqual(matched[0]["mapping_status"], "option_level_unmapped")
        self.assertEqual(matched[0]["metadata"]["rentGtn"][0]["value"], "300만원")
        self.assertEqual(matched[0]["metadata"]["rentGtn"][0]["source_page"], 1)
        deposit_review = next(x for x in review if x["field_name"] == "rentGtn")
        self.assertEqual(deposit_review["api_values"][0]["value"], 300)
        self.assertEqual(deposit_review["pdf_value"], "300만원")
        self.assertEqual(deposit_review["comparison_status"], "unconfirmed")
        self.assertEqual(deposit_review["source_page"], 1)

    # 통합 공급조건과 최신 문서 연결 검증
    def test_url_family_canonical_offer_is_saved_and_linked_to_current_pdf(self):
        url = "https://example.test/option-crosswalk"
        page = make_page(
            elements=[
                {
                    "element_id": "options",
                    "type": "table",
                    "title": "주택 선택지",
                    "facts": [],
                    "options": [
                        {
                            "option_id": "option-a",
                            "label": "강남구 역세권 청년주택",
                            "applicability_text": "강남구 역세권 청년주택",
                            "facts": [
                                {
                                    "field_name": "deposit",
                                    "value": "500만원",
                                    "unit": "만원",
                                    "condition": None,
                                    "subject": "강남구 역세권 청년주택",
                                    "confidence_status": "explicit",
                                }
                            ],
                        }
                    ],
                }
            ]
        )
        row = {
            "pblancId": "P1",
            "pblancNm": "강남구 역세권 청년주택",
            "url": url,
            "hsmpNm": "강남구 역세권 청년주택",
            "brtcNm": "서울특별시",
            "rentGtn": 500,
        }

        # 브라우저 조사 결과 모의 생성
        def inspect(target):
            return {
                "input_url": target,
                "attachments": [
                    attachment(
                        "https://files.test/crosswalk.pdf",
                        mock_pdf(),
                        target,
                        applicable_pblanc_ids=["P1"],
                        mapping_evidence="P1",
                    )
                ],
            }
        with tempfile.TemporaryDirectory() as tmp:
            with patch("notice_pipeline.parse_pdf_with_gemini", return_value=([page], [])), patch(
                "notice_pipeline.call_gemini_canonicalizer", side_effect=self.canonical_response
            ):
                report = self.run_pipeline(
                    [row], tmp, browser_inspector=inspect, gemini_api_key="mock-key"
                )
            registry = NoticeRegistry(Path(tmp) / "notice_registry.sqlite3")
            offers = registry.canonical_offers_for_run(report["run_id"], include_review=True)
            searchable = registry.filter_canonical_offers(
                report["run_id"], {"max_deposit_manwon": 600, "api_amount_unit": "만원"}
            )
            with registry.connect() as con:
                raw_count = con.execute(
                    "SELECT COUNT(*) FROM api_row WHERE run_id=?", (report["run_id"],)
                ).fetchone()[0]
        self.assertEqual(raw_count, 1)
        self.assertEqual(len(offers), 1)
        self.assertTrue(offers[0]["search_eligible"])
        self.assertEqual(len(searchable), 1)
        self.assertEqual(len(searchable[0]["documents"]), 1)

    # 한 행에서 복수 주택 분리 검증
    def test_one_api_row_splits_into_two_pdf_offers_used_by_metadata_filter(self):
        url = "https://example.test/split-options"
        options = [
            {
                "option_id": "option-300",
                "label": "보증금 300만원",
                "applicability_text": "A형 선택지",
                "facts": [
                    {
                        "field_name": "deposit",
                        "value": "300만원",
                        "unit": "만원",
                        "condition": None,
                        "subject": "A형",
                        "confidence_status": "explicit",
                    }
                ],
            },
            {
                "option_id": "option-500",
                "label": "보증금 500만원",
                "applicability_text": "B형 선택지",
                "facts": [
                    {
                        "field_name": "deposit",
                        "value": "500만원",
                        "unit": "만원",
                        "condition": None,
                        "subject": "B형",
                        "confidence_status": "explicit",
                    }
                ],
            },
        ]
        page = make_page(
            elements=[
                {
                    "element_id": "offer-table",
                    "type": "table",
                    "title": "주택 선택지",
                    "facts": [],
                    "options": options,
                }
            ]
        )
        row = {"pblancId": "P-SPLIT", "pblancNm": "선택지 분리 공고", "url": url, "rentGtn": 300}
        row.update(
            {
                "brtcNm": "서울특별시",
                "signguNm": "강남구",
                "beginDe": "20250101",
                "endDe": "20250131",
            }
        )

        # 브라우저 조사 결과 모의 생성
        def inspect(target):
            return {
                "input_url": target,
                "attachments": [
                    attachment(
                        "https://files.test/split.pdf",
                        mock_pdf("split"),
                        target,
                        applicable_pblanc_ids=["P-SPLIT"],
                    )
                ],
            }
        with tempfile.TemporaryDirectory() as tmp:
            with patch("notice_pipeline.parse_pdf_with_gemini", return_value=([page], [])), patch(
                "notice_pipeline.call_gemini_canonicalizer", side_effect=self.canonical_response
            ):
                report = self.run_pipeline(
                    [row], tmp, browser_inspector=inspect, gemini_api_key="mock-key"
                )
            registry = NoticeRegistry(Path(tmp) / "notice_registry.sqlite3")
            offers = registry.canonical_offers_for_run(report["run_id"], include_review=False)
            region_only = registry.filter_canonical_offers(
                report["run_id"], {"brtcNm": "서울특별시"}
            )
            no_optional_filter = registry.filter_canonical_offers(
                report["run_id"], {"brtcNm": "서울특별시"}
            )
            low = registry.filter_canonical_offers(report["run_id"], {"max_deposit_manwon": 350})
            high = registry.filter_canonical_offers(report["run_id"], {"min_deposit_manwon": 400})
            date_only = registry.filter_canonical_offers(
                report["run_id"],
                {"brtcNm": "서울특별시", "date_start": "2025-01-10", "date_end": "2025-01-20"},
            )
            raw = registry.rows_for_run(report["run_id"])
        self.assertEqual(len(raw), 1)
        self.assertEqual(len(offers), 2)
        self.assertEqual(len(region_only), 2)
        self.assertEqual(
            len(no_optional_filter),
            2,
            "with only the required province, all valid offers in that province remain visible",
        )
        self.assertEqual(len(low), 1)
        self.assertEqual(len(high), 1)
        self.assertEqual(
            len(date_only), 2, "date is optional and can be used without a price limit"
        )
        self.assertEqual(low[0]["option_label"], "보증금 300만원")
        self.assertEqual(high[0]["option_label"], "보증금 500만원")

    # 중복 공급정보 통합과 원본 보존 검증
    def test_duplicate_api_rows_merge_into_one_offer_but_raw_rows_remain(self):
        url = "https://example.test/merged-rows"
        page = make_page(
            elements=[
                {
                    "element_id": "offer-table",
                    "type": "table",
                    "title": "공고 조건",
                    "facts": [],
                    "options": [
                        {
                            "option_id": "option-one",
                            "label": "동일 조건",
                            "applicability_text": "공고 조건",
                            "facts": [
                                {
                                    "field_name": "deposit",
                                    "value": "400만원",
                                    "unit": "만원",
                                    "condition": None,
                                    "subject": "동일 조건",
                                    "confidence_status": "explicit",
                                }
                            ],
                        }
                    ],
                }
            ]
        )
        row = {
            "pblancId": "P-MERGE",
            "houseSn": 0,
            "pblancNm": "중복 API 공고",
            "url": url,
            "rentGtn": 400,
        }

        # 브라우저 조사 결과 모의 생성
        def inspect(target):
            return {
                "input_url": target,
                "attachments": [
                    attachment(
                        "https://files.test/merge.pdf",
                        mock_pdf("merge"),
                        target,
                        applicable_pblanc_ids=["P-MERGE"],
                    )
                ],
            }
        with tempfile.TemporaryDirectory() as tmp:
            with patch("notice_pipeline.parse_pdf_with_gemini", return_value=([page], [])), patch(
                "notice_pipeline.call_gemini_canonicalizer", side_effect=self.canonical_response
            ):
                report = self.run_pipeline(
                    [row, dict(row)], tmp, browser_inspector=inspect, gemini_api_key="mock-key"
                )
            registry = NoticeRegistry(Path(tmp) / "notice_registry.sqlite3")
            offers = registry.canonical_offers_for_run(report["run_id"], include_review=True)
            rows = registry.rows_for_run(report["run_id"])
            sources = offers[0]["sources"]
        self.assertEqual(len(rows), 2)
        self.assertEqual(len(offers), 1)
        self.assertEqual(offers[0]["operation"], "merge")
        self.assertEqual(len([x for x in sources if x.get("row_id")]), 2)

    # 분석 결과 재사용과 행 ID 재연결 검증
    def test_second_identical_run_reuses_canonicalization_and_rebinds_run_row_ids(self):
        from unittest.mock import Mock
        url = "https://example.test/repeat-cache"
        page = make_page(
            elements=[
                {
                    "element_id": "offer-table",
                    "type": "table",
                    "title": "조건",
                    "facts": [],
                    "options": [
                        {
                            "option_id": "option-cache",
                            "label": "500만원",
                            "applicability_text": "선택지",
                            "facts": [
                                {
                                    "field_name": "deposit",
                                    "value": "500만원",
                                    "unit": "만원",
                                    "condition": None,
                                    "subject": "선택지",
                                    "confidence_status": "explicit",
                                }
                            ],
                        }
                    ],
                }
            ]
        )
        row = {"pblancId": "P-CACHE", "pblancNm": "캐시 재사용", "url": url, "rentGtn": 500}

        # 브라우저 조사 결과 모의 생성
        def inspect(target):
            return {
                "input_url": target,
                "attachments": [
                    attachment(
                        "https://files.test/cache.pdf",
                        mock_pdf("cache"),
                        target,
                        applicable_pblanc_ids=["P-CACHE"],
                    )
                ],
            }
        with tempfile.TemporaryDirectory() as tmp:
            canonicalizer = Mock(side_effect=self.canonical_response)
            with patch("notice_pipeline.parse_pdf_with_gemini", return_value=([page], [])), patch(
                "notice_pipeline.call_gemini_canonicalizer", new=canonicalizer
            ):
                first = self.run_pipeline(
                    [row], tmp, browser_inspector=inspect, gemini_api_key="mock-key"
                )
                second = self.run_pipeline(
                    [row], tmp, browser_inspector=inspect, gemini_api_key="mock-key"
                )
            registry = NoticeRegistry(Path(tmp) / "notice_registry.sqlite3")
            offers = registry.canonical_offers_for_run(second["run_id"], include_review=True)
        self.assertEqual(canonicalizer.call_count, 1)
        self.assertGreaterEqual(second["canonical_offers"]["cache_hits"], 1)
        self.assertTrue(offers[0]["search_eligible"])
        self.assertNotIn(first["run_id"], offers[0]["offer_id"])

    # 이력에 독립적인 입력 지문 검증
    def test_current_input_fingerprint_is_independent_of_sqlite_run_history(self):
        rows = [
            {
                "row_id": "current-row",
                "row_index": 0,
                "pblanc_id": "P1",
                "row": {"pblancId": "P1", "rentGtn": 150},
            }
        ]
        docs = [
            {
                "sha256": "new-pdf-hash",
                "pblanc_ids": ["P1"],
                "complete": True,
                "pages": [make_page(elements=[])],
            }
        ]
        self.assertEqual(
            canonicalization_fingerprint(rows, docs, [], "mock-model"),
            canonicalization_fingerprint(rows, docs, [], "mock-model"),
        )

    # 과거 자료의 SQLite 비교 검증
    def test_updated_national_run_keeps_history_out_of_gemini_and_compares_in_sqlite(self):
        root = "https://example.test/historical-context"
        correction = "https://example.test/historical-context-correction"
        old_pdf = mock_pdf("history-old")
        new_pdf = mock_pdf("history-new")
        calls = []

        # 파싱 결과 생성
        def parsed(data):
            value = "100만원" if b"history-old" in data else "150만원"
            return [
                make_page(
                    elements=[
                        {
                            "element_id": "deposit",
                            "type": "text",
                            "title": "보증금",
                            "content": f"보증금 {value}",
                            "facts": [
                                {
                                    "field_name": "deposit",
                                    "value": value,
                                    "unit": "만원",
                                    "condition": None,
                                    "subject": "공고 전체",
                                    "confidence_status": "explicit",
                                }
                            ],
                            "options": [],
                        }
                    ]
                )
            ]
        self.page = parsed
        old_row = {"pblancId": "P-HISTORY", "url": root, "pblancNm": "이전 공고", "rentGtn": 100}
        new_row = {"pblancId": "P-HISTORY", "url": root, "pblancNm": "수정 공고", "rentGtn": 150}

        # 첫 번째 페이지 검사 재현
        def first_inspect(url):
            return {
                "input_url": url,
                "attachments": [
                    attachment(
                        "https://files.test/history-old.pdf", old_pdf, url, file_name="모집공고.pdf"
                    )
                ],
            }

        # 두 번째 페이지 검사 재현
        def second_inspect(url):
            if url == root:
                return {
                    "input_url": url,
                    "correction_links": [
                        {"source_page": root, "url": correction, "label": "정정 내용"}
                    ],
                    "attachments": [
                        attachment(
                            "https://files.test/history-old.pdf",
                            old_pdf,
                            url,
                            file_name="모집공고.pdf",
                        )
                    ],
                }
            return {
                "input_url": url,
                "attachments": [
                    attachment(
                        "https://files.test/history-new.pdf",
                        new_pdf,
                        url,
                        source_type="correction",
                        file_name="모집공고(정정).pdf",
                    )
                ],
            }

        # 전달된 요청 내용 기록
        def capture(
            api_key, model, api_rows, pdf_documents, page_evidence=None, usage_callback=None
        ):
            calls.append(
                {
                    "api_rows": api_rows,
                    "pdf_documents": pdf_documents,
                    "page_evidence": page_evidence,
                }
            )
            return self.canonical_response(
                api_key, model, api_rows, pdf_documents, page_evidence, usage_callback
            )
        with tempfile.TemporaryDirectory() as tmp:
            with patch(
                "notice_pipeline.parse_pdf_with_gemini",
                side_effect=lambda data, *args, **kwargs: (parsed(data), []),
            ), patch("notice_pipeline.call_gemini_canonicalizer", side_effect=capture):
                first = self.run_pipeline(
                    [old_row],
                    tmp,
                    browser_inspector=first_inspect,
                    gemini_api_key="mock-key",
                    expected_api_rows=1,
                    api_snapshot_complete=True,
                )
                second = self.run_pipeline(
                    [new_row],
                    tmp,
                    browser_inspector=second_inspect,
                    gemini_api_key="mock-key",
                    expected_api_rows=1,
                    api_snapshot_complete=True,
                )
            registry = NoticeRegistry(Path(tmp) / "notice_registry.sqlite3")
            second_rows = registry.rows_for_run(second["run_id"])
            current_documents = registry.current_document_ids(second["run_id"], ["P-HISTORY"])
            derived_delta = registry.compare_canonical_offer_runs(first["run_id"], second["run_id"])
        old_sha = hashlib.sha256(old_pdf).hexdigest()
        new_sha = hashlib.sha256(new_pdf).hexdigest()
        self.assertEqual(len(calls), 2)
        self.assertEqual([r["row"].get("rentGtn") for r in second_rows], [150])
        self.assertNotIn("historical_context", calls[-1])
        self.assertEqual([r["row"].get("rentGtn") for r in calls[-1]["api_rows"]], [150])
        self.assertEqual({d["sha256"] for d in calls[-1]["pdf_documents"]}, {new_sha})
        self.assertEqual(current_documents, ["sha256:" + new_sha])
        self.assertTrue(second["gemini_input_policy"]["uses_only_current_run_inputs"])
        self.assertEqual(second["gemini_input_policy"]["previous_run_api_rows_included"], 0)
        self.assertGreater(derived_delta["previous_offer_count"], 0)
        self.assertGreater(derived_delta["current_offer_count"], 0)
        self.assertTrue(derived_delta["previous_only_candidates"])
        self.assertTrue(derived_delta["current_only_candidates"])
        self.assertTrue(
            any(
                old_sha in item["document_sha256s"]
                for item in derived_delta["previous_only_candidates"]
            )
        )
        self.assertTrue(
            any(
                new_sha in item["document_sha256s"]
                for item in derived_delta["current_only_candidates"]
            )
        )

    # 실시간과 최종 사용량 중복 방지 검증
    def test_gemini_usage_is_idempotent_for_live_and_final_browser_events(self):
        with tempfile.TemporaryDirectory() as tmp:
            registry = NoticeRegistry(Path(tmp) / "notice_registry.sqlite3")
            registry.start_run("usage-run", {}, 1, 1)
            base = {
                "model": "gemini-3.5-flash-lite",
                "operation": "computer_use_page_inspection",
                "request_id": "interaction-123",
                "input_tokens": 100,
                "output_tokens": 20,
                "total_tokens": 120,
                "recorded_at": "2026-01-01T00:00:00Z",
            }
            first = registry.save_gemini_usage("usage-run", base)
            repeated = registry.save_gemini_usage(
                "usage-run", {**base, "recorded_at": "2026-01-01T00:00:01Z"}
            )
            saved = registry.gemini_usage_for_run("usage-run")
        self.assertEqual(first, repeated)
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0]["input_tokens"], 100)

    # 부분 자료의 전국 기준 교체 방지 검증
    def test_partial_uploaded_run_cannot_replace_last_nationwide_pdf_baseline(self):
        url = "https://example.test/national-baseline"
        pdf = mock_pdf("national-baseline")
        with tempfile.TemporaryDirectory() as tmp:
            self.run_pipeline(
                [{"pblancId": "P-BASE", "url": url}],
                tmp,
                browser_inspector=lambda target: {
                    "input_url": target,
                    "attachments": [
                        attachment("https://files.test/national-baseline.pdf", pdf, target)
                    ],
                },
                expected_api_rows=1,
                api_snapshot_complete=True,
            )
            self.run_pipeline(
                [{"pblancId": "P-BASE", "url": url, "rentGtn": 999}],
                tmp,
                browser_inspector=lambda _target: {"attachments": []},
                api_request_params={"source": "uploaded_json"},
                expected_api_rows=1,
                api_snapshot_complete=False,
            )
            baseline = NoticeRegistry(
                Path(tmp) / "notice_registry.sqlite3"
            ).latest_current_mappings_for_notices(["P-BASE"])
        self.assertEqual([item["sha256"] for item in baseline], [hashlib.sha256(pdf).hexdigest()])

    # 미연결 근거 검토 검증
    def test_unmatched_gemini_row_and_pdf_references_are_saved_for_review_only(self):
        from notice_offers import validate_canonical_proposals
        api_rows = [
            {
                "row_id": "real-row",
                "row_index": 0,
                "pblanc_id": "P1",
                "row": {"pblancId": "P1", "rentGtn": 300},
            }
        ]
        docs = [{"sha256": "abc", "pages": [{"page_number": 1, "elements": []}]}]
        response = {
            "offers": [
                {
                    "proposal_key": "hallucinated",
                    "operation": "keep",
                    "decision_confidence": "high",
                    "display_name": "잘못된 참조",
                    "applicability_scope": "notice_wide",
                    "option_label": None,
                    "source_api_row_ids": ["fake-row"],
                    "source_ref_ids": ["pdf_fact:made-up"],
                    "fields": [
                        {
                            "field_name": "rentGtn",
                            "raw_value": "300",
                            "unit": None,
                            "condition": None,
                            "applicability_scope": "notice_wide",
                            "source_type": "api",
                            "source_api_row_id": "fake-row",
                            "api_field_name": "rentGtn",
                            "source_ref_ids": ["api:fake-row"],
                            "evidence_quote": "300",
                            "comparison_status": "match",
                            "confidence": "explicit",
                        }
                    ],
                    "reason": "bad mock",
                }
            ],
            "uncertainty": [],
        }
        offers, issues = validate_canonical_proposals(
            response, api_rows, docs, "scope", "run", "mock"
        )
        self.assertEqual(offers[0]["status"], "unresolved")
        self.assertFalse(offers[0]["search_eligible"])
        self.assertTrue(issues)

    # 필터용 필드와 원본 분리 검증
    def test_canonical_offer_keeps_only_ui_filter_fields_and_preserves_full_source_rows(self):
        from notice_offers import build_source_refs, validate_canonical_proposals
        row = {
            "pblancId": "P-FILTER",
            "pblancNm": "조건 예시",
            "rentGtn": 300,
            "customApiValue": "원본 보존 대상",
        }
        api_rows = [{"row_id": "row-1", "row_index": 0, "pblanc_id": "P-FILTER", "row": row}]
        docs = [
            {
                "sha256": "doc-hash",
                "pages": [
                    {
                        "page_number": 1,
                        "elements": [
                            {
                                "element_id": "facts",
                                "facts": [
                                    {
                                        "field_name": "deposit",
                                        "value": "300만원",
                                        "unit": "만원",
                                        "condition": None,
                                        "subject": None,
                                    },
                                    {
                                        "field_name": "income_requirement",
                                        "value": "월평균소득 100% 이하",
                                        "unit": None,
                                        "condition": "청년 유형",
                                        "subject": "신청 자격",
                                    },
                                ],
                                "options": [],
                            }
                        ],
                    }
                ],
            }
        ]
        refs = build_source_refs(api_rows, docs)
        deposit_ref = next(
            key
            for key, value in refs.items()
            if key.startswith("pdf_fact:") and value.get("filter_key") == "rentGtn"
        )
        income_ref = next(
            key
            for key, value in refs.items()
            if key.startswith("pdf_fact:") and value.get("filter_key") is None
        )
        response = {
            "offers": [
                {
                    "proposal_key": "ui-filter-only",
                    "operation": "keep",
                    "decision_confidence": "high",
                    "display_name": "조건 예시",
                    "applicability_scope": "notice_wide",
                    "option_label": None,
                    "source_api_row_ids": ["row-1"],
                    "source_ref_ids": ["api:row-1", deposit_ref, income_ref],
                    "fields": [
                        {
                            "field_name": "rentGtn",
                            "raw_value": "300만원",
                            "unit": "만원",
                            "condition": None,
                            "applicability_scope": "notice_wide",
                            "source_type": "pdf",
                            "source_api_row_id": None,
                            "api_field_name": None,
                            "source_ref_ids": [deposit_ref],
                            "evidence_quote": "300만원",
                            "comparison_status": "refines",
                            "confidence": "explicit",
                        },
                        {
                            "field_name": "income_requirement",
                            "raw_value": "월평균소득 100% 이하",
                            "unit": None,
                            "condition": "청년 유형",
                            "applicability_scope": "notice_wide",
                            "source_type": "pdf",
                            "source_api_row_id": None,
                            "api_field_name": None,
                            "source_ref_ids": [income_ref],
                            "evidence_quote": "월평균소득 100% 이하",
                            "comparison_status": "pdf_only",
                            "confidence": "explicit",
                        },
                    ],
                    "reason": "mock",
                }
            ],
            "uncertainty": [],
        }
        offers, issues = validate_canonical_proposals(
            response, api_rows, docs, "scope", "run", "mock"
        )
        self.assertEqual(issues, [])
        self.assertTrue(offers[0]["search_eligible"])
        self.assertEqual({field["field_name"] for field in offers[0]["fields"]}, {"rentGtn"})
        self.assertEqual(offers[0]["validation_json"]["ignored_non_filter_field_count"], 1)
        self.assertEqual(len(offers[0]["proposal_json"]["fields"]), 1)
        semantic_page_text = "\n".join(structured_page_text(docs[0]["pages"][0]))
        self.assertIn("월평균소득 100% 이하", semantic_page_text)
        with tempfile.TemporaryDirectory() as tmp:
            registry = NoticeRegistry(Path(tmp) / "projection.sqlite3")
            registry.start_run("run")
            actual_row_id = registry.save_api_rows("run", [row])[0]
            for source in offers[0]["sources"]:
                if source.get("row_id") == "row-1":
                    source["row_id"] = actual_row_id
                    source["source_ref_id"] = f"api:{actual_row_id}"
                    source["source_json"] = {"proposed_row_id": actual_row_id}
            offers[0]["proposal_json"]["source_api_row_ids"] = [actual_row_id]
            offers[0]["proposal_json"]["source_ref_ids"] = [f"api:{actual_row_id}", deposit_ref]
            registry.save_canonical_offers("run", offers)
            with registry.connect() as con:
                con.execute(
                    """INSERT INTO canonical_offer_field
                    (run_id,offer_id,field_index,field_name,filter_key,raw_value,applicability_scope,
                     source_type,comparison_status,confidence,validation_status,field_json)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        "run",
                        offers[0]["offer_id"],
                        99,
                        "income_requirement",
                        None,
                        "월평균소득 100% 이하",
                        "notice_wide",
                        "pdf",
                        "pdf_only",
                        "explicit",
                        "verified",
                        "{}",
                    ),
                )
            stored = registry.canonical_offers_for_run("run", include_review=True)[0]
            with registry.connect() as con:
                physical_field_count = con.execute(
                    "SELECT COUNT(*) FROM canonical_offer_field WHERE run_id='run'"
                ).fetchone()[0]
            raw = registry.rows_for_run("run")[0]["row"]
        self.assertEqual(len(stored["fields"]), 1)
        self.assertEqual(stored["fields"][0]["filter_key"], "rentGtn")
        self.assertEqual(len(stored["proposal"]["fields"]), 1)
        self.assertEqual(physical_field_count, 2)
        self.assertEqual(raw["customApiValue"], "원본 보존 대상")

    # 중복 인용의 고유 연결 방지 검증
    def test_api_pdf_crosswalk_never_confirms_duplicate_rows_from_ambiguous_quote(self):
        from notice_pipeline import reconcile_api_rows_with_pdf_options
        class FakeResponse:
            text = '{"matches":[{"api_row_index":0,"option_id":"o1","status":"confirmed","matched_api_fields":["houseTyNm"],"evidence_quote":"청년","reason":"같아 보임"}],"uncertainty":"중복 행"}'
            usage_metadata = None
            response_id = "mock"
        fake_genai = types.ModuleType("google.genai")
        fake_genai.Client = lambda **kwargs: types.SimpleNamespace(
            models=types.SimpleNamespace(generate_content=lambda **kwargs: FakeResponse())
        )
        fake_types = types.SimpleNamespace(
            GenerateContentConfig=lambda **kwargs: kwargs,
            HttpOptions=lambda **kwargs: kwargs,
            HttpRetryOptions=lambda **kwargs: kwargs,
        )
        fake_google = types.ModuleType("google")
        fake_google.genai = fake_genai
        with patch.dict(
            "sys.modules",
            {"google": fake_google, "google.genai": fake_genai, "google.genai.types": fake_types},
        ):
            result = reconcile_api_rows_with_pdf_options(
                [
                    {
                        "row_index": 0,
                        "row_id": "r1",
                        "row": {"pblancId": "P1", "houseTyNm": "청년", "houseSn": 0},
                    },
                    {
                        "row_index": 1,
                        "row_id": "r2",
                        "row": {"pblancId": "P1", "houseTyNm": "청년", "houseSn": 1},
                    },
                ],
                [
                    {
                        "option_id": "o1",
                        "source_page": 1,
                        "label": "청년",
                        "applicability_text": "청년",
                        "facts": [],
                    }
                ],
                "mock-key",
                "mock-model",
            )
        self.assertEqual(result["matches"][0]["status"], "candidate")
        self.assertEqual(result["matches"][0]["validation"]["same_evidence_api_rows"], 1)

    # 단가 미설정 시 비용 표시 생략 검증
    def test_gemini_cost_is_not_reported_when_rate_is_unset(self):
        url = "https://example.test/unknown-rate"

        # 브라우저 조사 결과 모의 생성
        def inspect(target):
            return {
                "input_url": target,
                "gemini_usage": [
                    {
                        "model": "custom-model",
                        "operation": "test",
                        "usage": {
                            "total_input_tokens": 10,
                            "total_output_tokens": 5,
                            "total_tokens": 15,
                        },
                    }
                ],
            }
        with tempfile.TemporaryDirectory() as tmp:
            report = self.run_pipeline(
                [{"pblancId": "P1", "url": url}],
                tmp,
                browser_inspector=inspect,
                gemini_price_config={"custom-model": {"input": 0, "cached": 0, "output": 0}},
            )
        self.assertEqual(report["gemini_usage"][0]["estimated_cost_usd"], None)

    # 같은 API 행의 조건 충족 검증
    def test_filter_criteria_apply_to_the_same_api_row(self):
        rows = [
            {
                "pblancId": "P1",
                "brtcNm": "서울특별시",
                "signguNm": "종로구",
                "houseTyNm": "아파트",
                "rentGtn": 100,
                "mtRntchrg": 10,
            },
            {
                "pblancId": "P1",
                "brtcNm": "부산광역시",
                "signguNm": "해운대구",
                "houseTyNm": "다가구",
                "rentGtn": 500,
                "mtRntchrg": 5,
            },
        ]
        with tempfile.TemporaryDirectory() as tmp:
            report = self.run_pipeline(rows, tmp, browser_inspector=lambda _url: {})
            matched = NoticeRegistry(Path(tmp) / "notice_registry.sqlite3").filter_rows(
                report["run_id"], {"brtcNm": "서울", "houseTyNm": "다가구", "max_deposit": 200}
            )
        self.assertEqual(matched, [])

    # 서로 다른 행의 조건 혼합 방지 검증
    def test_metadata_ui_filter_does_not_mix_fields_from_different_api_rows(self):
        rows = [
            {
                "pblancId": "P1",
                "brtcNm": "서울특별시",
                "houseTyNm": "아파트",
                "rentGtn": 100,
                "mtRntchrg": 10,
            },
            {
                "pblancId": "P1",
                "brtcNm": "부산광역시",
                "houseTyNm": "다가구",
                "rentGtn": 500,
                "mtRntchrg": 5,
            },
        ]
        with tempfile.TemporaryDirectory() as tmp:
            report = self.run_pipeline(rows, tmp, browser_inspector=lambda _url: {})
            registry = NoticeRegistry(Path(tmp) / "notice_registry.sqlite3")
            matched = registry.filter_metadata_candidates(
                report["run_id"],
                {
                    "brtcNm": "서울",
                    "houseTyNm": "다가구",
                    "max_deposit_manwon": 200,
                    "api_amount_unit": "원",
                },
                source_mode="api",
            )
        self.assertEqual(matched, [])

    # API와 PDF 질문 분류 검증
    def test_question_router_separates_api_columns_from_pdf_questions(self):
        self.assertEqual(route_question("보증금이 가장 낮은 공고는?"), "structured")
        self.assertEqual(route_question("신청자의 소득 기준과 예외 조건은?"), "rag")

    # 공고별 거리 제한 및 실패 상태 검증
    def test_per_notice_search_applies_configurable_distance_and_keeps_failure_states(self):
        collection = NoticeSearchCollection()
        client = NoticeSearchClient(collection)
        module = types.ModuleType("chromadb")
        module.PersistentClient = lambda path: client
        model = FakeEmbeddingModel()
        scopes = [
            {"pblanc_id": "P1", "document_ids": ["D1"]},
            {"pblanc_id": "P2", "document_ids": ["D2"]},
            {"pblanc_id": "P3", "document_ids": []},
            {"pblanc_id": "P4", "document_ids": ["D4"]},
            {"pblanc_id": "P5", "document_ids": ["D5"]},
        ]
        with patch.dict("sys.modules", {"chromadb": module}), patch(
            "notice_pipeline._torch_cuda_available", return_value=False
        ), patch("notice_pipeline._get_embedding_model", return_value=model):
            results = search_chroma_by_notice(
                "신청 소득 기준", "unused", scopes, top_k_per_notice=2, max_distance=0.8
            )
        by_id = {item["pblanc_id"]: item for item in results}
        self.assertEqual(
            [item["status"] for item in results],
            [
                "candidate_chunks_found",
                "no_match_over_threshold",
                "no_current_pdf_mapping",
                "no_chunks_indexed",
                "no_candidate_chunks",
            ],
        )
        self.assertEqual(by_id["P2"]["best_distance"], 1.6)
        self.assertEqual(by_id["P2"]["max_distance"], 0.8)
        self.assertEqual(by_id["P2"]["hits"], [])
        self.assertEqual(by_id["P1"]["hits"][0]["text"], "chunk-P1")
        self.assertEqual(model.calls, 1, "같은 질문은 공고 수와 관계없이 한 번만 임베딩합니다")
        self.assertEqual(len(collection.queries), 4, "PDF 없는 공고는 Chroma 질의를 생략합니다")

    # 거리 제한 비활성화와 범위 검증 검증
    def test_per_notice_search_threshold_disabled_keeps_candidate_and_validates_range(self):
        collection = NoticeSearchCollection()
        client = NoticeSearchClient(collection)
        module = types.ModuleType("chromadb")
        module.PersistentClient = lambda path: client
        with patch.dict("sys.modules", {"chromadb": module}), patch(
            "notice_pipeline._torch_cuda_available", return_value=False
        ), patch("notice_pipeline._get_embedding_model", return_value=FakeEmbeddingModel()):
            result = search_chroma_by_notice(
                "질문", "unused", [{"pblanc_id": "P2", "document_ids": ["D2"]}], max_distance=None
            )[0]
            with self.assertRaises(ValueError):
                search_chroma_by_notice("질문", "unused", [], max_distance=4.1)
        self.assertEqual(result["status"], "candidate_chunks_found")
        self.assertIsNone(result["max_distance"])
        self.assertEqual(result["distance_rule"], "threshold_disabled")

    # 표의 열 제목과 셀 보존 검증
    def test_table_structure_text_keeps_header_paths_and_cells(self):
        text = structured_page_text(
            {
                "page_number": 4,
                "elements": [
                    {
                        "type": "table",
                        "title": "임대조건",
                        "column_paths": ["보증금 > 청년", "월임대료"],
                        "rows": [{"row_label": "A형", "cells": ["1,000만원", "12만원"]}],
                    }
                ],
            }
        )
        self.assertIn("보증금 > 청년: 1,000만원 | 월임대료: 12만원", text[0])

    # 페이지 조회 시 중복 행 보존 검증
    def test_api_pagination_keeps_repeated_rows_and_live_total(self):
        class Response:

            # 테스트 객체의 초기 상태 설정
            def __init__(self, page):
                self.page = page

            # HTTP 응답 상태 확인 모의 실행
            def raise_for_status(self):
                pass

            # 모의 JSON 응답 반환
            def json(self):
                items = (
                    [{"pblancId": "P1", "houseSn": 0}, {"pblancId": "P1", "houseSn": 0}]
                    if self.page == 1
                    else [{"pblancId": "P2", "houseSn": 1}]
                )
                return {
                    "response": {
                        "header": {"resultCode": "00"},
                        "body": {"items": {"item": items, "totalCount": 3}},
                    }
                }
        class Session:

            # 테스트 객체의 초기 상태 설정
            def __init__(self):
                self.pages = []

            # 요청한 테스트 데이터 반환
            def get(self, url, params, timeout):
                self.pages.append(params["pageNo"])
                return Response(params["pageNo"])
        session = Session()
        rows, stats = fetch_myhome_api("dummy", session=session)
        self.assertEqual(len(rows), 3)
        self.assertEqual(stats["reported_total"], 3)
        self.assertEqual(session.pages, [1, 2])
        self.assertTrue(stats["matches"])

    # 반복 페이지의 완료 오인 방지 검증
    def test_repeated_api_page_is_not_mistaken_for_a_complete_snapshot(self):
        class Response:

            # HTTP 응답 상태 확인 모의 실행
            def raise_for_status(self):
                pass

            # 모의 JSON 응답 반환
            def json(self):
                return {
                    "response": {
                        "header": {"resultCode": "00"},
                        "body": {
                            "items": {"item": [{"pblancId": "P1", "houseSn": 0}], "totalCount": 2}
                        },
                    }
                }
        class Session:

            # 테스트 객체의 초기 상태 설정
            def __init__(self):
                self.pages = []

            # 요청한 테스트 데이터 반환
            def get(self, url, params, timeout):
                self.pages.append(params["pageNo"])
                return Response()
        session = Session()
        rows, stats = fetch_myhome_api("dummy", session=session)
        self.assertEqual(len(rows), 2, "the received records are retained for audit")
        self.assertEqual(session.pages, [1, 2])
        self.assertFalse(stats["snapshot_complete"])
        self.assertIn("repeated_page_payload_before_reported_total", stats["snapshot_issues"])

    # 서버 원본 응답 해석 검증
    def test_raw_fastapi_shape_unpacks(self):
        rows, total = unpack_api_payload(
            {
                "response": {
                    "body": {
                        "rsdtRcritNtcList_body": {
                            "items": {"item": {"pblancId": "P1"}, "totalCount": "1"}
                        }
                    }
                }
            }
        )
        self.assertEqual(rows, [{"pblancId": "P1"}])
        self.assertEqual(total, 1)

    # 미연결 공고의 감사 기록 검증
    def test_audit_detects_unmapped_notice_without_deleting_any_source_rows(self):
        rows = [{"pblancId": "P1", "houseSn": 0}, {"pblancId": "P1", "houseSn": 0}]
        totals = audit_totals(rows, group_notices(rows), [], [], expected_api_rows=2)
        self.assertIn("notice_without_document_mapping", totals["checks"])
        self.assertEqual(validate_api_rows(rows)["valid_rows"], 2)

    # 추가 검토에 불필요한 페이지 제외 검증
    def test_optional_targeted_review_does_not_send_unrelated_pages(self):
        url = "https://example.test/targeted"
        pdf = mock_pdf("targeted", pages=2)
        fact = {
            "field_name": "deposit",
            "value": "1000",
            "unit": "만원",
            "condition": None,
            "subject": None,
            "confidence_status": "explicit",
        }
        self.page = [
            make_page(1, elements=[{"element_id": "e1", "type": "table", "facts": [fact]}]),
            make_page(
                2, elements=[{"element_id": "e2", "type": "paragraph", "content": "제출 서류"}]
            ),
        ]
        rows = [{"pblancId": "P1", "pblancNm": "공고", "url": url}]
        with tempfile.TemporaryDirectory() as tmp, patch(
            "notice_pipeline.parse_pdf_with_gemini", return_value=(self.page, [])
        ), patch(
            "notice_pipeline.call_gemini_canonicalizer",
            return_value={"offers": [], "uncertainty": []},
        ) as model:
            self.run_pipeline(
                rows,
                tmp,
                use_pdf_led_search=True,
                allow_targeted_reconciliation=True,
                gemini_api_key="mock",
                browser_inspector=lambda _: {
                    "input_url": url,
                    "attachments": [attachment("https://files.test/a.pdf", pdf, url)],
                },
            )
            self.assertEqual(model.call_count, 1)
            sent_docs = model.call_args.args[3]
            self.assertEqual([p["page_number"] for p in sent_docs[0]["pages"]], [1])
            self.assertTrue(sent_docs[0]["context_limited"])

    # 별도 모델 없는 PDF 검색 후보 저장 검증
    def test_pdf_led_projection_persists_without_metadata_model(self):
        from notice_field_search import evaluate_search_offer
        url = "https://example.test/pdf-led"
        pdf = mock_pdf("pdf-led")

        # 예시 근거 항목 작성
        def fact(key, value, unit=None):
            return {
                "field_name": key,
                "value": value,
                "unit": unit,
                "condition": None,
                "subject": None,
                "confidence_status": "explicit",
            }
        self.page = [
            make_page(
                elements=[
                    {
                        "element_id": "e1",
                        "type": "table",
                        "options": [
                            {
                                "label": "26형",
                                "facts": [
                                    fact("housing_type", "26형"),
                                    fact("deposit", "1000", "만원"),
                                ],
                            },
                            {
                                "label": "36형",
                                "facts": [
                                    fact("housing_type", "36형"),
                                    fact("deposit", "2000", "만원"),
                                ],
                            },
                        ],
                    }
                ]
            )
        ]
        rows = [
            {
                "pblancId": "P1",
                "pblancNm": "공고",
                "url": url,
                "brtcNm": "인천광역시",
                "houseTyNm": "26형",
            }
        ]
        with tempfile.TemporaryDirectory() as tmp, patch(
            "notice_pipeline.call_gemini_canonicalizer",
            side_effect=AssertionError("unexpected paid reconciliation"),
        ):
            report = self.run_pipeline(
                rows,
                tmp,
                use_pdf_led_search=True,
                browser_inspector=lambda _: {
                    "input_url": url,
                    "attachments": [attachment("https://files.test/a.pdf", pdf, url)],
                },
            )
            registry = NoticeRegistry(Path(tmp) / "notice_registry.sqlite3")
            offers = registry.canonical_offers_for_run(report["run_id"], include_review=False)
            self.assertEqual(len(offers), 2)
            self.assertEqual(
                len(
                    registry.filter_canonical_offers(
                        report["run_id"], {"brtcNm": "인천광역시", "max_deposit_manwon": 1500}
                    )
                ),
                1,
            )
            self.assertEqual(
                sum(
                    evaluate_search_offer(
                        o, {"brtcNm": "인천광역시", "max_monthly_rent_manwon": 20}
                    )[0]
                    == "possible"
                    for o in offers
                ),
                2,
            )
            self.assertEqual(len(registry.rows_for_run(report["run_id"])), 1)

    # 네트워크 없는 복원 검증
    def test_recovery_reuses_saved_pdf_and_parse_without_network(self):
        url = "https://example.test/recover"
        pdf = mock_pdf("recovery")
        facts = [
            {
                "field_name": "region",
                "value": "인천광역시",
                "unit": None,
                "condition": None,
                "subject": None,
                "confidence_status": "explicit",
            },
            {
                "field_name": "application_start",
                "value": "2026-12-01",
                "unit": None,
                "condition": None,
                "subject": None,
                "confidence_status": "explicit",
            },
        ]
        self.page = [
            make_page(
                elements=[
                    {
                        "element_id": "e1",
                        "type": "paragraph",
                        "content": "인천광역시 2026-12-01",
                        "facts": facts,
                        "options": [],
                    }
                ]
            )
        ]
        rows = [
            {
                "pblancId": "P1",
                "pblancNm": "테스트 모집공고",
                "url": url,
                "brtcNm": "인천광역시",
                "beginDe": "20261201",
            }
        ]
        with tempfile.TemporaryDirectory() as tmp:
            first = self.run_pipeline(
                rows,
                tmp,
                browser_inspector=lambda _: {
                    "input_url": url,
                    "correction_check_status": "unconfirmed",
                    "attachments": [attachment("https://files.test/recover.pdf", pdf, url)],
                },
            )
            with patch(
                "notice_pipeline.fetch_pdf_bytes", side_effect=AssertionError("network")
            ), patch(
                "notice_pipeline.parse_pdf_with_gemini", side_effect=AssertionError("paid parse")
            ), patch(
                "notice_pipeline.call_gemini_canonicalizer",
                side_effect=AssertionError("paid reconcile"),
            ):
                restored = self.run_pipeline(
                    rows,
                    tmp,
                    recovery_run_id=first["run_id"],
                    api_request_params={"source": "saved_snapshot"},
                )
            self.assertEqual(restored["gemini_usage"], [])
            self.assertEqual(restored["chroma"]["status"], "not_attempted_recovery")
            self.assertTrue(
                restored["page_count_checks"]["sha256:" + hashlib.sha256(pdf).hexdigest()][
                    "parsed_from_cache"
                ]
            )
            self.assertEqual(restored["canonical_offers"]["ready_for_filter"], 1)
            registry = NoticeRegistry(Path(tmp) / "notice_registry.sqlite3")
            offers = registry.filter_canonical_offers(restored["run_id"], {"brtcNm": "인천광역시"})
            self.assertEqual(len(offers), 1)
            self.assertTrue(offers[0]["validation"]["correction_check_uncertain"])
            self.assertEqual(offers[0]["documents"][0]["relation_status"], "provisional")
            self.assertEqual(len(registry.rows_for_run(first["run_id"])), 1)

    # 같은 페이지의 복수 정정본 검토 검증
    def test_multiple_revision_files_on_one_page_require_review(self):
        url = "https://example.test/revisions"

        # 브라우저 조사 결과 모의 생성
        def inspect(_):
            return {
                "input_url": url,
                "attachments": [
                    attachment(
                        "https://files.test/a.pdf",
                        mock_pdf("a"),
                        url,
                        file_name="모집공고(정정1).pdf",
                    ),
                    attachment(
                        "https://files.test/b.pdf",
                        mock_pdf("b"),
                        url,
                        file_name="모집공고(정정2).pdf",
                    ),
                ],
            }
        with tempfile.TemporaryDirectory() as tmp:
            report = self.run_pipeline(
                [{"pblancId": "P1", "url": url}], tmp, browser_inspector=inspect
            )
        self.assertIn("P1", report["correction_review_required"])
        self.assertTrue(all(m["current_status"] == "review" for m in report["mappings"]))
if __name__ == "__main__":
    unittest.main()
