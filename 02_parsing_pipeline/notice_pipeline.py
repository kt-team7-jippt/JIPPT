"""마이홈 조회부터 PDF 파싱, 색인과 보고서 작성까지 연결합니다."""
from __future__ import annotations
# 기존 호출자가 사용하던 함수명은 이 모듈에서도 계속 제공합니다.
from revision_checks import (
    _canonical_page_url,
    _compare_revision_facts,
    _resolve_correction_chains,
    _mapping_targets,
)
from notice_chunks import (
    EMBEDDING_MODEL_ID,
    structured_page_text,
    chunk_text,
    _pages_to_index_chunks,
)
from pdf_prompts import (
    PAGE_SCHEMA,
    API_PDF_MATCH_SCHEMA,
    API_PDF_MATCH_SYSTEM_PROMPT,
    GEMINI_SYSTEM_PROMPT,
)
from myhome_api import (
    API_URL,
    validate_api_rows,
    unpack_api_payload,
    fetch_myhome_api,
    group_notices,
    _valid_http_url,
    api_urls,
    api_direct_files,
)
import copy, hashlib, json, os, re, time, uuid
from contextlib import contextmanager, closing
from contextvars import ContextVar
from functools import lru_cache, wraps
from pathlib import Path
from typing import Callable
from urllib.parse import unquote, urlparse
from notice_registry import NoticeRegistry, valid_structured_page
from notice_retrieval import (
    CHUNK_VERSION,
    allowed_hit,
    chunk_fingerprint,
    publish_generation,
    retrieve_notice,
    verify_token_budget,
)
from notice_gemini_runtime import create_gemini_client, record_service_failure
from notice_offers import (
    build_source_refs,
    call_gemini_canonicalizer,
    canonicalization_fingerprint,
    deterministic_canonical_proposal,
    fallback_api_offer,
    fallback_pdf_offers,
    remap_cached_response,
    validate_canonical_proposals,
)
GEMINI_STANDARD_USD_PER_MILLION = {
    "gemini-3.1-flash-lite": {"input": 0.25, "cached": 0.025, "output": 1.50},
    "gemini-3.5-flash-lite": {"input": 0.30, "cached": 0.03, "output": 2.50},
}
API_FACT_ALIASES = {
    "notice_name": "pblancNm",
    "institution": "suplyInsttNm",
    "status": "sttusNm",
    "housing_type": "houseTyNm",
    "supply_type": "suplyTyNm",
    "complex_name": "hsmpNm",
    "region": "brtcNm",
    "district": "signguNm",
    "address": "fullAdres",
    "road_address": "rnCodeNm",
    "legal_dong": "refrnLegaldongNm",
    "pnu": "pnu",
    "heating_method": "heatMthdNm",
    "total_households": "totHshldCo",
    "household_count": "totHshldCo",
    "supply_count": "sumSuplyCo",
    "supplied_house_count": "suplyHoCo",
    "recruitment_date": "rcritPblancDe",
    "announcement_date": "rcritPblancDe",
    "winner_announcement_date": "przwnerPresnatnDe",
    "inquiry_contact": "refrnc",
    "contact": "refrnc",
    "deposit": "rentGtn",
    "minimum_deposit": "rentGtn",
    "security_deposit": "rentGtn",
    "rentGtn": "rentGtn",
    "contract_payment": "enty",
    "interim_payment": "prtpay",
    "balance_payment": "surlus",
    "monthly_rent": "mtRntchrg",
    "monthly_rental_fee": "mtRntchrg",
    "mtRntchrg": "mtRntchrg",
    "application_start": "beginDe",
    "application_end": "endDe",
}
_active_run = ContextVar("active_notice_run", default=None)

# 같은 폴더에 대한 동시 쓰기 방지
@contextmanager
def _pipeline_run_lock(output_dir: str):
    root = Path(output_dir).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    lock_path = root / ".notice_pipeline.lock"
    # 윈도우 파일 잠금은 같은 바이트에서 풀어야 하므로 열 때 기존 값을 덮어쓰지 않습니다.
    stream = lock_path.open("a+b", buffering=0)
    acquired = False
    try:
        stream.seek(0, os.SEEK_END)
        if stream.tell() == 0:
            stream.write(b"0")
            stream.flush()
        stream.seek(0)
        if os.name == "nt":
            import msvcrt
            try:
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise RuntimeError(
                    "같은 데이터 폴더에서 다른 수집 실행이 진행 중입니다. 먼저 끝날 때까지 기다려 주세요."
                ) from exc
        else:
            import fcntl
            try:
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise RuntimeError(
                    "같은 데이터 폴더에서 다른 수집 실행이 진행 중입니다. 먼저 끝날 때까지 기다려 주세요."
                ) from exc
        acquired = True
        yield
    finally:
        try:
            if acquired:
                stream.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
        finally:
            stream.close()

# 실행 함수에 데이터 폴더 잠금 적용
def _serialize_pipeline_runs(function):

    # 잠금을 보유한 동안 갱신 실행
    @wraps(function)
    def guarded(rows, *args, **kwargs):
        output_dir = kwargs.get("output_dir")
        if output_dir is None:
            if not args:
                raise TypeError("run_pipeline() needs an output_dir")
            output_dir = args[0]
        if kwargs.get("registry_path"):
            output_dir=Path(kwargs["registry_path"]).parent
        with _pipeline_run_lock(str(output_dir)):
            token = _active_run.set(None)
            try:
                return function(rows, *args, **kwargs)
            except BaseException as exc:
                active = _active_run.get()
                if active:
                    registry, run_id = active
                    try:
                        status = "failed" if isinstance(exc, Exception) else "interrupted"
                        registry.finish_run(run_id, status, {"error_type": type(exc).__name__})
                    except Exception:
                        # 저장 실패가 최초 오류를 가리지 않게 하고 다음 실행에서 중단 기록을 정리합니다.
                        pass
                raise
            finally:
                _active_run.reset(token)
    return guarded
RECONCILABLE_TEXT_FIELDS = {"brtcNm", "signguNm", "houseTyNm", "suplyTyNm", "heatMthdNm"}
RECONCILABLE_DATE_FIELDS = {"rcritPblancDe", "przwnerPresnatnDe", "beginDe", "endDe"}

# 직접 주소로 PDF 다운로드
def fetch_pdf_bytes(url: str, session=None) -> tuple[bytes, dict]:
    import requests
    s = session or requests.Session()
    try:
        parsed = urlparse(url)
        if parsed.scheme not in ("https", "http") or not parsed.hostname:
            raise ValueError("invalid_http_url")
        r = s.get(
            url, timeout=(15, 60), headers={"User-Agent": "Mozilla/5.0 public-rental-research"}
        )
        r.raise_for_status()
        data = r.content
        content_type = str(r.headers.get("Content-Type", ""))
        if not data.startswith(b"%PDF-"):
            preview = data[:160].decode("utf-8", errors="replace").replace("\n", " ")
            return b"", {
                "verification": "failed",
                "error": "response_not_pdf",
                "http_status": r.status_code,
                "content_type": content_type,
                "final_url": r.url,
                "body_preview": preview,
            }
        import fitz
        with closing(fitz.open(stream=data, filetype="pdf")) as doc:
            if doc.page_count < 1:
                raise ValueError("zero_page_pdf")
            pages = doc.page_count
        digest = hashlib.sha256(data).hexdigest()
        return data, {
            "sha256": digest,
            "page_count": pages,
            "verification": "valid_pdf",
            "byte_size": len(data),
            "content_type": content_type,
            "http_status": r.status_code,
            "final_url": r.url,
        }
    except Exception as exc:
        return b"", {"verification": "failed", "error": f"{type(exc).__name__}: {exc}"}

# PDF의 페이지별 텍스트 추출
def parse_pdf_pages(pdf_bytes: bytes) -> list[dict]:
    import fitz
    with closing(fitz.open(stream=pdf_bytes, filetype="pdf")) as doc:
        pages = []
        for i, page in enumerate(doc):
            text = page.get_text("text")
            pages.append({"page_number": i + 1, "text": text, "has_text": bool(text.strip())})
        return pages

# 응답에서 사용량 항목 조회
def _usage_value(obj, *names):
    for name in names:
        value = obj.get(name) if isinstance(obj, dict) else getattr(obj, name, None)
        if value is not None:
            return value
    return None

# 모델별 사용량 기록 형식 통일
def _usage_snapshot(value) -> dict:
    return {
        "input_tokens": _usage_value(
            value, "input_tokens", "total_input_tokens", "prompt_token_count", "promptTokenCount"
        ),
        "cached_input_tokens": _usage_value(
            value,
            "cached_input_tokens",
            "total_cached_tokens",
            "cached_content_token_count",
            "cachedContentTokenCount",
        ),
        "tool_use_tokens": _usage_value(
            value, "tool_use_tokens", "total_tool_use_tokens", "toolUsePromptTokenCount"
        ),
        "output_tokens": _usage_value(
            value,
            "output_tokens",
            "total_output_tokens",
            "candidates_token_count",
            "candidatesTokenCount",
        ),
        "thought_tokens": _usage_value(
            value,
            "thought_tokens",
            "total_thought_tokens",
            "thoughts_token_count",
            "thoughtsTokenCount",
        ),
        "total_tokens": _usage_value(value, "total_tokens", "total_token_count", "totalTokenCount"),
    }

# 임시 파일 작성 후 완성본으로 교체
def _atomic_write(path: Path, content: bytes) -> None:
    temp = path.with_name("." + uuid.uuid4().hex + ".pending")
    try:
        temp.write_bytes(content)
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)

# 페이지 번호와 파싱 결과의 완전성 검사
def _verified_gemini_pages(raw, page_count):
    valid = {}
    if not isinstance(raw, dict):
        return valid
    for key, page in raw.items():
        try:
            number = int(key)
        except (ValueError, TypeError):
            continue
        if 1 <= number <= page_count and valid_structured_page(page, number):
            valid[number] = page
    return valid

# Gemini로 PDF 페이지 구조화 및 결과 재사용
def parse_pdf_with_gemini(
    pdf_bytes: bytes,
    api_key: str,
    model: str = "gemini-3.1-flash-lite",
    cache_dir: str | Path | None = None,
    usage_callback: Callable[[dict], None] | None = None,
    progress_callback: Callable[[dict], None] | None = None,
    existing_pages: dict[int, dict] | None = None,
    service_state: dict | None = None,
) -> tuple[list[dict], list[dict]]:
    import fitz
    with closing(fitz.open(stream=pdf_bytes, filetype="pdf")) as source:
        page_count = source.page_count
        digest = hashlib.sha256(pdf_bytes).hexdigest()
        fingerprint = _pdf_parser_fingerprint()
        cache_path = None
        cached = {}
        if cache_dir:
            cache_root = Path(cache_dir)
            cache_root.mkdir(parents=True, exist_ok=True)
            cache_path = cache_root / f"{digest}_{model.replace('/','_')}_{fingerprint[:12]}.json"
            try:
                payload = json.loads(cache_path.read_text(encoding="utf-8"))
                if (
                    isinstance(payload, dict)
                    and payload.get("sha256") == digest
                    and payload.get("model") == model
                    and payload.get("fingerprint") == fingerprint
                    and payload.get("page_count") == page_count
                ):
                    cached = _verified_gemini_pages(payload.get("pages"), page_count)
            except (OSError, ValueError, TypeError):
                pass
        cached.update(_verified_gemini_pages(existing_pages, page_count))
        pending = [i for i in range(1, page_count + 1) if i not in cached]

        # 파싱 진행 상황 전달
        def notify(current: int, message: str, page_number: int | None = None) -> None:
            if progress_callback:
                try:
                    progress_callback(
                        {
                            "stage": "parsing",
                            "current": current,
                            "total": page_count,
                            "page_number": page_number,
                            "message": message,
                        }
                    )
                except Exception:
                    pass
        state = service_state if service_state is not None else {}
        state["reused"] = state.get("reused", 0) + len(cached)
        if not pending:
            notify(page_count, "저장된 PDF 페이지 파싱 결과를 모두 재사용합니다")
            return [cached[i] for i in sorted(cached)], []
        deferred = []
        if state.get("limit") is not None:
            allowance = max(0, int(state["limit"]) - state.get("attempts", 0))
            deferred = pending[allowance:]
            pending = pending[:allowance]
            if deferred:
                state["budget_exhausted"] = True
                state["deferred"] = state.get("deferred", 0) + len(deferred)
        failures = [
            {
                "page": n,
                "status": "budget_deferred",
                "error": "이번 실행의 PDF 요청 한도에 도달했습니다.",
            }
            for n in deferred
        ]
        if not pending:
            return [cached[i] for i in sorted(cached)], failures
        if state.get("blocked"):
            return [cached[i] for i in sorted(cached)], failures + [
                {
                    "page": i,
                    "status": "not_attempted_service_unavailable",
                    "error": "이번 실행에서 Gemini 요청을 중단했습니다.",
                }
                for i in pending
            ]
        from google.genai import types
        client = create_gemini_client(api_key)
        try:
            completed = len(cached)
            for i in pending:
                notify(completed, f"Gemini가 PDF {i}/{page_count}쪽을 읽는 중", i)
                try:
                    with closing(fitz.open()) as one:
                        one.insert_pdf(source, from_page=i - 1, to_page=i - 1)
                        part = one.tobytes()
                    state["attempts"] = state.get("attempts", 0) + 1
                    from collection_control import check_stop
                    check_stop()
                    resp = client.models.generate_content(
                        model=model,
                        contents=[
                            types.Part.from_bytes(data=part, mime_type="application/pdf"),
                            f"이 입력은 원본 PDF {i}쪽이다. page_number/source_page를 {i}로 기록하고 시스템 지침에 따라 모든 요소를 추출하라.",
                        ],
                        config=types.GenerateContentConfig(
                            system_instruction=GEMINI_SYSTEM_PROMPT,
                            response_mime_type="application/json",
                            response_schema=PAGE_SCHEMA,
                            temperature=0,
                            max_output_tokens=12000,
                        ),
                    )
                    if usage_callback:
                        usage_obj = _usage_value(resp, "usage_metadata", "usageMetadata")
                        try:
                            usage_callback(
                                {
                                    "model": model,
                                    "operation": "pdf_page_parse",
                                    "request_id": _usage_value(resp, "response_id", "responseId")
                                    or "local-" + uuid.uuid4().hex,
                                    "usage": (
                                        _usage_snapshot(usage_obj)
                                        if usage_obj is not None
                                        else None
                                    ),
                                    "recorded_at": time.strftime(
                                        "%Y-%m-%dT%H:%M:%SZ", time.gmtime()
                                    ),
                                }
                            )
                        except Exception as exc:
                            state.setdefault("usage_log_errors", []).append(type(exc).__name__)
                    payload = json.loads(resp.text or "")
                    if not isinstance(payload, dict) or not isinstance(
                        payload.get("elements"), list
                    ):
                        raise ValueError("PDF 파싱 응답에 elements 배열이 없습니다.")
                    payload["page_number"] = i
                    for el in payload.get("elements", []):
                        el["source_page"] = i
                    if not valid_structured_page(payload, i):
                        raise ValueError("내부 표·선택지의 구조가 올바르지 않습니다.")
                    state["invalid_responses"] = 0
                    cached[i] = payload
                    state["consecutive"] = 0
                    if cache_path:
                        cache_data = {
                            "sha256": digest,
                            "model": model,
                            "fingerprint": fingerprint,
                            "page_count": page_count,
                            "pages": {str(k): v for k, v in cached.items()},
                        }
                        try:
                            _atomic_write(
                                cache_path,
                                json.dumps(cache_data, ensure_ascii=False).encode("utf-8"),
                            )
                        except OSError as exc:
                            # 유료 요청 결과를 보존하고 디스크에 진행 상황을 저장할 수 없으면 후속 처리를 멈춥니다.
                            failures.append(
                                {"page": i, "status": "cache_write_failed", "error": str(exc)}
                            )
                            state.update(blocked=True, last_error_kind="cache_write_failed")
                except Exception as exc:
                    error = f"{type(exc).__name__}: {exc}"
                    failures.append({"page": i, "status": "failed", "error": error})
                    record_service_failure(state, exc)
                    if isinstance(exc, (TypeError, ValueError, AttributeError)):
                        state["invalid_responses"] = state.get("invalid_responses", 0) + 1
                        if state["invalid_responses"] >= 2:
                            state.update(blocked=True, last_error_kind="invalid_response")
                completed += 1
                notify(completed, f"PDF {i}/{page_count}쪽 처리 완료", i)
                if state.get("blocked"):
                    failures.extend(
                        {
                            "page": n,
                            "status": "not_attempted_service_unavailable",
                            "error": "오류로 추가 유료 요청을 중단했습니다.",
                        }
                        for n in pending
                        if n > i
                    )
                    notify(completed, "오류로 추가 요청을 중단했습니다. 완료 페이지는 저장됩니다.")
                    break
                time.sleep(0.25)
        finally:
            try:
                client.close()
            except Exception:
                pass
        return [cached[i] for i in sorted(cached)], failures

# 로컬 Chroma 색인 생성
def build_chroma(
    pages_by_doc: list[dict],
    persist_dir: str,
    collection="public_rental_notices_ko_sroberta",
    progress_callback: Callable[[dict], None] | None = None,
) -> int:
    import chromadb
    client = chromadb.PersistentClient(path=persist_dir)
    col = client.get_or_create_collection(collection)
    rows_by_doc = {
        did: [(chunk["id"], chunk["text"], chunk["metadata"]) for chunk in chunks]
        for did, chunks in _pages_to_index_chunks(pages_by_doc).items()
    }
    total = 0
    all_chunks = sum(len(rows) for rows in rows_by_doc.values())
    completed = 0

    # 색인 진행 상황 전달
    def notify(
        current: int, message: str, document_id: str | None = None, reused_chunks: int = 0
    ) -> None:
        if progress_callback:
            try:
                progress_callback(
                    {
                        "stage": "indexing",
                        "current": current,
                        "total": max(1, all_chunks),
                        "message": message,
                        "document_id": document_id,
                        "reused_chunks": reused_chunks,
                    }
                )
            except Exception:
                pass
    for did, rows in rows_by_doc.items():
        # 모든 청크를 임시 ID로 저장한 뒤 공개해 추출이나 임베딩 실패 시 기존 색인을 보호합니다.
        if not rows:
            continue
        if _indexed_chunks_match(col, did, rows):
            completed += len(rows)
            notify(
                completed,
                f"기존 Chroma 청크 재사용 · 임베딩 생략 · {did}",
                did,
                reused_chunks=len(rows),
            )
            continue
        device = "cuda" if _torch_cuda_available() else "cpu"
        model = _get_embedding_model(device)
        docs = [row[1] for row in rows]
        vectors = []
        for start in range(0, len(docs), 64):
            verify_token_budget(model, docs[start : start + 64])
            batch_vectors = model.encode(
                docs[start : start + 64], normalize_embeddings=True, show_progress_bar=False
            ).tolist()
            vectors.extend(batch_vectors)
            notify(completed + min(start + 64, len(docs)), f"임베딩 계산 중 · {did}", did)
        if len(vectors) != len(rows):
            raise RuntimeError(f"임베딩 결과 수가 청크 수와 다릅니다: {did}")
        generation = uuid.uuid4().hex
        staging_document_id = f"__staging__:{generation}:{did}"
        ids = [f"{row[0]}:g:{generation}" for row in rows]
        staged_metas = [
            {
                **row[2],
                "document_id": staging_document_id,
                "target_document_id": did,
                "index_generation": generation,
            }
            for row in rows
        ]
        for start in range(0, len(ids), 256):
            part = slice(start, start + 256)
            col.upsert(
                ids=ids[part],
                documents=docs[part],
                metadatas=staged_metas[part],
                embeddings=vectors[part],
            )
        fingerprint = chunk_fingerprint(docs, [row[2] for row in rows], EMBEDDING_MODEL_ID)
        if not fingerprint:
            raise ValueError("청크 식별자가 중복되었거나 색인 메타데이터가 잘못되었습니다.")
        publish_generation(
            col,
            did,
            generation,
            len(rows),
            expected_fingerprint=fingerprint,
            model_id=EMBEDDING_MODEL_ID,
        )
        total += len(rows)
        completed += len(rows)
        notify(completed, f"PDF 청크 색인 반영 완료 · {did}", did)
    return total

# CUDA 사용 가능 여부 확인
def _torch_cuda_available() -> bool:
    try:
        import torch
        return bool(torch.cuda.is_available())
    except Exception:
        return False

# 실행 장치에 맞는 임베딩 모델 준비
@lru_cache(maxsize=2)
def _get_embedding_model(device: str):
    from sentence_transformers import SentenceTransformer
    return SentenceTransformer(EMBEDDING_MODEL_ID, device=device)

# 로컬 저장소와 임베딩 실행 조건 점검
def preflight_local_index(persist_dir: str) -> dict:
    import chromadb
    path = Path(persist_dir).expanduser()
    path.mkdir(parents=True, exist_ok=True)
    if not path.is_dir():
        raise NotADirectoryError(f"로컬 Chroma 저장 경로가 폴더가 아닙니다: {path}")
    client = chromadb.PersistentClient(path=str(path))
    client.get_or_create_collection("public_rental_notices_ko_sroberta")
    device = "cuda" if _torch_cuda_available() else "cpu"
    model = _get_embedding_model(device)
    vectors = model.encode(
        ["실행 전 임베딩 연결 점검"], normalize_embeddings=True, show_progress_bar=False
    )
    if vectors is None or len(vectors) != 1 or not len(vectors[0]):
        raise RuntimeError("로컬 임베딩 모델이 예상한 벡터를 만들지 못했습니다.")
    return {
        "status": "ready",
        "device": device,
        "embedding_model": EMBEDDING_MODEL_ID,
        "persist_dir": str(path.resolve()),
    }

# Colab 주소와 세션·모델 상태 점검
def preflight_colab_index(base_url: str, token: str, timeout: int = 300) -> dict:
    import requests
    raw_url = str(base_url or "").strip().rstrip("/")
    raw_token = str(token or "").strip()
    parsed = urlparse(raw_url)
    if parsed.scheme != "https" or not parsed.hostname:
        raise ValueError("Colab 서비스 주소는 https://로 시작하는 올바른 주소여야 합니다.")
    if not raw_token:
        raise ValueError("Colab Bearer 토큰이 비어 있습니다.")
    headers = {"Authorization": f"Bearer {raw_token}"}
    try:
        health_response = requests.get(f"{raw_url}/healthz", timeout=(5, 20))
        health_response.raise_for_status()
        health = health_response.json()
        if health.get("service") != "notice-index-colab-l4":
            raise RuntimeError("Colab 주소에서 예상한 공공임대 색인 서비스가 응답하지 않았습니다.")
        if health.get("protocol") != CHUNK_VERSION:
            raise RuntimeError("Colab 통합 버전이 다릅니다. 이 ZIP의 main.ipynb로 다시 실행하세요.")
        response = requests.post(f"{raw_url}/v1/warmup", headers=headers, timeout=(10, timeout))
        response.raise_for_status()
        result = response.json()
    except requests.RequestException as exc:
        raise RuntimeError(
            f"Gemini 작업 전 Colab 연결을 확인하지 못했습니다: {type(exc).__name__}: {exc}"
        ) from exc
    if result.get("status") != "ready":
        raise RuntimeError(
            f"Colab 임베딩 서비스가 준비 상태가 아닙니다: {result.get('status') or '응답 상태 없음'}"
        )
    if result.get("embedding_model") != EMBEDDING_MODEL_ID:
        raise RuntimeError(
            "Windows 앱과 Colab의 임베딩 모델 버전이 다릅니다. 같은 키트의 main.ipynb와 서비스 파일을 사용하세요."
        )
    if result.get("device") != "cuda":
        raise RuntimeError(
            "Colab 임베딩 서비스가 GPU를 사용하지 않습니다. main.ipynb의 마지막 GPU 확인을 먼저 통과시켜 주세요."
        )
    health_runtime = str(health.get("runtime_id") or "")
    warmup_runtime = str(result.get("runtime_id") or "")
    if not health_runtime or health_runtime != warmup_runtime:
        raise RuntimeError(
            "Colab 연결 중 런타임이 바뀌었습니다. main.ipynb에서 주소와 GPU를 다시 확인하세요."
        )
    gpu_name = str(result.get("gpu_name") or health.get("gpu_name") or "")
    if not any(name in gpu_name.upper() for name in ("L4", "T4")):
        raise RuntimeError(
            f"예상한 L4 또는 T4 GPU를 확인하지 못했습니다: {gpu_name or 'GPU 이름 없음'}"
        )
    return {
        "status": "ready",
        "device": "cuda",
        "embedding_model": EMBEDDING_MODEL_ID,
        "runtime_id": warmup_runtime,
        "gpu_name": gpu_name,
        "service_url": raw_url,
    }

# 기존 색인의 청크와 새 자료 비교
def _indexed_chunks_match(
    col, document_id: str, expected_rows: list[tuple[str, str, dict]]
) -> bool:
    if not expected_rows:
        return False
    try:
        existing = col.get(where={"document_id": document_id}, include=["documents", "metadatas"])
    except Exception:
        return False
    documents = list(existing.get("documents") or [])
    metadatas = list(existing.get("metadatas") or [])
    ids = list(existing.get("ids") or [])
    if (
        len(documents) != len(expected_rows)
        or len(metadatas) != len(expected_rows)
        or len(ids) != len(expected_rows)
    ):
        return False
    expected = chunk_fingerprint(
        [row[1] for row in expected_rows], [row[2] for row in expected_rows], EMBEDDING_MODEL_ID
    )
    if not expected or chunk_fingerprint(documents, metadatas, EMBEDDING_MODEL_ID) != expected:
        return False
    if any((metadata or {}).get("embedding_model") is None for metadata in metadatas):
        col.update(
            ids=ids,
            metadatas=[
                {**(metadata or {}), "embedding_model": EMBEDDING_MODEL_ID}
                for metadata in metadatas
            ],
        )
    return True

# 공고에 연결된 문서 ID 중복 제거
def mapped_document_ids(notice_ids: list[str], mappings: list[dict]) -> list[str]:
    wanted = set(map(str, notice_ids))
    result = []
    seen = set()
    for mapping in mappings:
        did = mapping.get("document_id")
        if str(mapping.get("pblancId")) in wanted and did and did not in seen:
            result.append(did)
            seen.add(did)
    return result

# 지정한 문서 범위에서 벡터 검색
def search_chroma(
    query: str,
    persist_dir: str,
    document_ids: list[str],
    top_k: int = 5,
    collection="public_rental_notices_ko_sroberta",
) -> list[dict]:
    if not document_ids:
        return []
    import chromadb
    client = chromadb.PersistentClient(path=persist_dir)
    try:
        col = client.get_collection(collection)
    except Exception:
        return []
    device = "cuda" if _torch_cuda_available() else "cpu"
    model = _get_embedding_model(device)
    vector = model.encode([query], normalize_embeddings=True, show_progress_bar=False).tolist()
    result = col.query(
        query_embeddings=vector,
        n_results=min(max(1, top_k), 100),
        where={"document_id": {"$in": document_ids}},
        include=["documents", "metadatas", "distances"],
    )
    docs = (result.get("documents") or [[]])[0]
    metas = (result.get("metadatas") or [[]])[0]
    distances = (result.get("distances") or [[]])[0]
    return [
        {"text": d, "metadata": m, "distance": distance}
        for d, m, distance in zip(docs, metas, distances)
    ]

# 공고별 검색 결과와 실패 상태 구분
def search_chroma_by_notice(
    query: str,
    persist_dir: str,
    notice_scopes: list[dict],
    top_k_per_notice: int = 1,
    max_distance: float | None = None,
    collection="public_rental_notices_ko_sroberta",
) -> list[dict]:
    scopes = [
        {
            **item,
            "pblanc_id": str(item.get("pblanc_id") or "").strip(),
            "document_ids": list(
                dict.fromkeys(str(x) for x in item.get("document_ids", []) if str(x))
            ),
        }
        for item in notice_scopes
        if str(item.get("pblanc_id") or "").strip()
    ]
    if max_distance is not None and not 0 <= float(max_distance) <= 4:
        raise ValueError("정규화 임베딩의 기본 L2 거리 임계값은 0~4 범위로 설정하세요.")
    try:
        import chromadb
        client = chromadb.PersistentClient(path=persist_dir)
        col = client.get_collection(collection)
    except Exception:
        return [
            {
                **scope,
                "status": "index_unavailable",
                "best_distance": None,
                "max_distance": float(max_distance) if max_distance is not None else None,
                "distance_rule": (
                    "normalized_embedding_l2_squared; lower_is_closer"
                    if max_distance is not None
                    else "threshold_disabled"
                ),
                "hits": [],
            }
            for scope in scopes
        ]
    usable = [scope for scope in scopes if scope["document_ids"]]
    if usable:
        device = "cuda" if _torch_cuda_available() else "cpu"
        model = _get_embedding_model(device)
        vector = model.encode([query], normalize_embeddings=True, show_progress_bar=False).tolist()
    else:
        vector = None
    return [
        retrieve_notice(col, vector, query, scope, top_k_per_notice, max_distance)
        for scope in scopes
    ]

# 청크 묶음의 동일성 비교용 지문 생성
def _chunk_set_fingerprint(chunks: list[dict]) -> str:
    fingerprint = chunk_fingerprint(
        [x["text"] for x in chunks], [x["metadata"] for x in chunks], EMBEDDING_MODEL_ID
    )
    if not fingerprint:
        raise ValueError("빈 청크 목록이거나 청크 식별자 또는 모델이 일치하지 않습니다.")
    return fingerprint

# Colab 원격 색인 요청
def index_remote_colab(
    pages_by_doc: list[dict],
    base_url: str,
    token: str,
    timeout: int = 180,
    progress_callback: Callable[[dict], None] | None = None,
) -> int:
    import requests
    base = base_url.rstrip("/")
    headers = {"Authorization": f"Bearer {token}"}
    total = 0
    processed = 0
    document_chunks = _pages_to_index_chunks(pages_by_doc)
    expected_total = sum(len(chunks) for chunks in document_chunks.values())

    # 원격 색인 진행 상황 전달
    def notify(
        current: int, message: str, document_id: str | None = None, reused_chunks: int = 0
    ) -> None:
        if progress_callback:
            try:
                progress_callback(
                    {
                        "stage": "indexing",
                        "current": current,
                        "total": max(1, expected_total),
                        "message": message,
                        "document_id": document_id,
                        "reused_chunks": reused_chunks,
                    }
                )
            except Exception:
                pass
    for did, chunks in document_chunks.items():
        if not chunks:
            # 추출 결과가 비어 있으면 기존 원격 색인을 보존합니다.
            continue
        if len(chunks) > 50000:
            raise ValueError(
                f"한 PDF의 청크 수가 Colab API 제한을 넘었습니다: {did} · {len(chunks)}"
            )
        fingerprint = _chunk_set_fingerprint(chunks)
        check = requests.post(
            f"{base}/v1/documents/check",
            headers=headers,
            json={
                "document_id": did,
                "expected_fingerprint": fingerprint,
                "expected_chunk_count": len(chunks),
            },
            timeout=timeout,
        )
        if check.status_code == 404:
            # 검사 기능이 없는 이전 Colab 서버에서는 색인을 다시 만듭니다.
            check_matches = False
        else:
            check.raise_for_status()
            check_matches = bool(check.json().get("matches"))
        if check_matches:
            processed += len(chunks)
            notify(
                processed,
                f"Colab 기존 Chroma 청크 재사용 · 임베딩 생략 · {did}",
                did,
                reused_chunks=len(chunks),
            )
            continue
        generation_id = uuid.uuid4().hex
        starts = list(range(0, len(chunks), 100))
        for batch_no, start in enumerate(starts):
            is_last = batch_no == len(starts) - 1
            response = requests.post(
                f"{base}/v1/documents/index",
                headers=headers,
                json={
                    "document_id": did,
                    "chunks": chunks[start : start + 100],
                    "replace_document": True,
                    "generation_id": generation_id,
                    "expected_chunk_count": len(chunks),
                    "expected_fingerprint": fingerprint,
                    "finalize_document": is_last,
                },
                timeout=timeout,
            )
            response.raise_for_status()
            ack = response.json()
            if (
                ack.get("generation_id") != generation_id
                or ack.get("document_id") != did
                or ack.get("status") != ("committed" if is_last else "staged")
                or ack.get("indexed_chunks") != len(chunks[start : start + 100])
            ):
                raise RuntimeError(f"Colab이 해당 문서의 색인 반영을 확인하지 못했습니다: {did}")
            total += int(ack["indexed_chunks"])
            processed += len(chunks[start : start + 100])
            notify(processed, f"Colab L4 청크 색인 처리 {processed:,}/{expected_total:,}", did)
    return total

# Colab 벡터 검색 요청
def search_remote_colab(
    query: str,
    base_url: str,
    token: str,
    document_ids: list[str],
    top_k: int = 5,
    timeout: int = 60,
) -> list[dict]:
    if not document_ids:
        return []
    import requests
    response = requests.post(
        f"{base_url.rstrip('/')}/v1/search",
        headers={"Authorization": f"Bearer {token}"},
        json={"query": query, "document_ids": document_ids, "top_k": top_k},
        timeout=timeout,
    )
    response.raise_for_status()
    return response.json().get("results", [])

# 여러 공고의 검색을 한 번에 요청
def search_remote_colab_by_notice(
    query: str,
    base_url: str,
    token: str,
    notice_scopes: list[dict],
    top_k_per_notice: int = 1,
    max_distance: float | None = None,
    timeout: int = 120,
) -> list[dict]:
    import requests
    response = requests.post(
        f"{base_url.rstrip('/')}/v1/search/by-notice",
        headers={"Authorization": f"Bearer {token}"},
        json={
            "query": query,
            "notices": [
                {
                    "pblanc_id": x["pblanc_id"],
                    "display_name": x.get("display_name") or x["pblanc_id"],
                    "document_ids": x.get("document_ids", []),
                    "document_rules": x.get("document_rules") or {},
                }
                for x in notice_scopes
            ],
            "top_k_per_notice": top_k_per_notice,
            "max_distance": max_distance,
        },
        timeout=timeout,
    )
    response.raise_for_status()
    if response.json().get("protocol") != CHUNK_VERSION:
        raise RuntimeError("검색 서버 버전이 다릅니다. 통합본의 main.ipynb를 다시 실행하세요.")
    results = response.json().get("results", [])
    if len(results) != len(notice_scopes):
        raise RuntimeError("Colab 검색 결과의 공고 수가 요청과 다릅니다.")
    for scope, result in zip(notice_scopes, results):
        if str(scope["pblanc_id"]) != str(result.get("pblanc_id")):
            raise RuntimeError("Colab 검색 결과의 공고 ID가 요청과 다릅니다.")
        original = result.get("hits") or []
        result["hits"] = [
            hit
            for hit in original
            if allowed_hit(
                hit.get("metadata") or {},
                scope.get("document_ids", []),
                scope.get("document_rules"),
            )
            and (max_distance is None or float(hit["distance"]) <= max_distance)
        ][: min(8, max(1, top_k_per_notice))]
        if original and not result["hits"]:
            result.update(status="no_candidate_chunks", best_distance=None)
    return results

# Colab Qwen에 질문과 근거 전달
def answer_remote_colab(
    question: str,
    base_url: str,
    token: str,
    evidence: list[dict],
    notice_coverage: list[dict] | None = None,
    timeout: int = 240,
) -> dict:
    import requests
    payload = {
        "question": question,
        "evidence": [
            {
                "text": hit.get("text", "")[:12000],
                "document_id": hit.get("metadata", {}).get("document_id"),
                "file_name": hit.get("file_name")
                or hit.get("metadata", {}).get("file_name")
                or "파일명 미확인",
                "page_number": int(hit.get("metadata", {}).get("page_number", 1)),
                "chunk_index": int(hit.get("metadata", {}).get("chunk_index", 0)),
                "pblanc_id": hit.get("pblanc_id"),
                "display_name": hit.get("display_name") or "공고명 미확인",
            }
            for hit in evidence[:12]
            if hit.get("text")
        ],
        "notice_coverage": [
            {
                "pblanc_id": str(x.get("pblanc_id") or ""),
                "display_name": str(x.get("display_name") or "공고명 미확인"),
                "status": str(x.get("status") or "unknown"),
                "best_distance": x.get("best_distance"),
                "max_distance": x.get("max_distance"),
                "distance_rule": str(x.get("distance_rule") or ""),
            }
            for x in (notice_coverage or [])[:12]
        ],
    }
    from notice_citations import verified_answer
    if not payload["evidence"]:
        return verified_answer([], [], payload["notice_coverage"])
    response = requests.post(
        f"{base_url.rstrip('/')}/v1/answer",
        headers={"Authorization": f"Bearer {token}"},
        json=payload,
        timeout=timeout,
    )
    response.raise_for_status()
    result = response.json()
    return {
        **verified_answer(result.get("items"), payload["evidence"], payload["notice_coverage"]),
        "model": result.get("model"),
        "context_trimmed": bool(result.get("context_trimmed")),
    }

# 질문 유형에 맞는 처리 경로 선택
def route_question(question: str) -> str:
    from notice_query import question_route
    return question_route(question)

# 실행별 보고서와 최근 보고서 저장
def write_report(root: Path, report: dict) -> None:
    root.mkdir(parents=True, exist_ok=True)
    audit_dir = root / "audit_runs"
    audit_dir.mkdir(parents=True, exist_ok=True)
    run_report = audit_dir / f"audit_report_{report.get('run_id','unknown')}.json"
    payload = json.dumps(report, ensure_ascii=False, indent=2).encode("utf-8")
    _atomic_write(run_report, payload)
    for name, rows in (
        ("api_rows.jsonl", report.get("api_rows", [])),
        ("document_mapping.jsonl", report.get("mappings", [])),
    ):
        _atomic_write(
            root / name,
            "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows).encode("utf-8"),
        )
    _atomic_write(root / "audit_report.json", payload)

# 수집 건수 및 누락 항목 집계
def audit_totals(
    api_rows: list[dict],
    notices: dict,
    mappings: list[dict],
    documents: list[dict],
    expected_api_rows: int | None = None,
) -> dict:
    issues = []
    if expected_api_rows is not None and expected_api_rows != len(api_rows):
        issues.append("api_row_total_mismatch")
    valid_rows = validate_api_rows(api_rows)["valid_rows"]
    if sum(len(n["rows"]) for n in notices.values()) != valid_rows:
        issues.append("notice_grouping_dropped_valid_rows")
    known = {d["document_id"] for d in documents}
    if any(m.get("document_id") not in known for m in mappings):
        issues.append("mapping_to_missing_document")
    linked = {m.get("pblancId") for m in mappings if m.get("document_id") in known}
    if any(pid not in linked for pid in notices):
        issues.append("notice_without_document_mapping")
    composite_counts = {}
    for row in api_rows:
        if not isinstance(row, dict):
            continue
        key = (str(row.get("pblancId", "")).strip(), str(row.get("houseSn", "")).strip())
        if key[0]:
            composite_counts[key] = composite_counts.get(key, 0) + 1
    repeated_composite_excess = sum(n - 1 for n in composite_counts.values() if n > 1)
    zero_counts = {}
    for field in ("houseSn", "rentGtn", "mtRntchrg", "sumSuplyCo", "totHshldCo"):
        zero_counts[field] = sum(
            1
            for row in api_rows
            if isinstance(row, dict) and str(row.get(field, "")).strip() in {"0", "0.0"}
        )
    observed = {
        "api_rows": len(api_rows),
        "notices": len(notices),
        "repeated_pblancId_houseSn_excess_rows": repeated_composite_excess,
        "zero_counts_by_field": zero_counts,
    }
    return {
        "api_rows": len(api_rows),
        "notices": len(notices),
        "documents": len(documents),
        "mappings": len(mappings),
        "observed_data_profile": observed,
        "checks": issues or ["passed"],
        "status": "review_required" if issues else "passed",
    }

# 안전한 PDF 저장 파일명 생성
def _safe_pdf_name(value: str) -> str:
    name = Path(unquote(str(value or "notice.pdf"))).name
    name = re.sub(r"[^0-9A-Za-z가-힣._() -]+", "_", name).strip(" .") or "notice.pdf"
    if not name.lower().endswith(".pdf"):
        name += ".pdf"
    return name[:156] + ".pdf" if len(name) > 160 else name

# 동일한 PDF 재사용 및 새 파일 등록
def _store_pdf(root, registry, content, file_name, digest, page_count):
    existing = registry.get_document(digest)
    if existing and _file_has_sha256(existing["file_path"], digest):
        return Path(existing["file_path"])
    folder = root / "pdfs" / digest[:2]
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / (digest[:16] + "_" + file_name)
    if len(str(path)) > 245:
        path = folder / (digest[:32] + ".pdf")
    _atomic_write(path, content)
    registry.save_document(
        digest, "sha256:" + digest, str(path), file_name, len(content), page_count, "valid_pdf"
    )
    return path

# 디스크에 보관한 파싱 기록 복원
def _restore_disk_parse_cache(
    root: Path, registry: NoticeRegistry, digest: str, page_count: int
) -> None:
    cache_dir = root / "gemini_cache"
    if not cache_dir.is_dir():
        return
    for path in cache_dir.glob(digest + "_*.json"):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            if (
                not isinstance(payload, dict)
                or payload.get("sha256") != digest
                or payload.get("page_count") != page_count
                or not payload.get("model")
            ):
                continue
            # 오프라인 복원 시 파서 버전을 유지해 서로 다른 결과가 섞이지 않도록 합니다.
            fingerprint = str(payload.get("fingerprint") or "")
            if not re.fullmatch(r"[0-9a-f]{64}", fingerprint):
                continue
            pages = _verified_gemini_pages(payload.get("pages"), page_count)
            model = str(payload["model"])
            already = registry.cached_pages(digest, "gemini_structured_page_v1", model, fingerprint)
            for number, page in pages.items():
                if number in already:
                    continue
                registry.save_parsed_page(
                    digest,
                    number,
                    "gemini_structured_page_v1",
                    model,
                    fingerprint,
                    "parsed",
                    page,
                    None,
                )
        except (OSError, ValueError, TypeError):
            continue

# 파일의 실제 해시와 기록값 비교
def _file_has_sha256(path: str | Path, expected: str) -> bool:
    try:
        digest = hashlib.sha256()
        with Path(path).open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
        return digest.hexdigest() == str(expected)
    except OSError:
        return False

# JSON 저장이 가능한 값으로 변환
def _json_safe(value):
    if isinstance(value, bytes):
        return "<binary omitted>"
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items() if k != "_content"}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    return value

# 파서 버전을 구분할 지문 계산
def _pdf_parser_fingerprint() -> str:
    return hashlib.sha256(
        json.dumps(PAGE_SCHEMA, ensure_ascii=False, sort_keys=True).encode()
        + GEMINI_SYSTEM_PROMPT.encode()
    ).hexdigest()

# API 항목과 문서 근거 비교
def _compare_api_fact(
    api_field: str, api_values: list[dict], fact: dict, option_id: str | None
) -> tuple[str, str]:
    if option_id or fact.get("subject") or fact.get("condition"):
        return "unconfirmed", "PDF fact is option-specific or conditional; no safe API row match"
    if str(fact.get("confidence_status") or "") != "explicit":
        return "unconfirmed", "PDF extraction is not marked explicit"
    values = []
    for item in api_values:
        value = item.get("value")
        if value is not None:
            values.append(str(value).strip())
    distinct = {value for value in values if value != ""}
    if len(distinct) != 1:
        return "unconfirmed", "API rows do not provide one shared non-empty value"
    if api_field not in RECONCILABLE_TEXT_FIELDS | RECONCILABLE_DATE_FIELDS:
        return "unconfirmed", "API/PDF unit or value normalization is not certain for this field"
    api_value = next(iter(distinct))
    pdf_value = str(fact.get("value") or "").strip()
    if api_field in RECONCILABLE_DATE_FIELDS:
        normalize = lambda value: re.sub(r"\D", "", str(value))
    else:
        normalize = lambda value: re.sub(r"\s+", " ", str(value)).strip().casefold()
    if normalize(api_value) == normalize(pdf_value):
        return (
            "match",
            "single API value equals explicit global PDF fact after safe text/date normalization",
        )
    return (
        "mismatch",
        "single API value differs from explicit global PDF fact; review source wording and date scope",
    )

# API 공급 행과 PDF 선택지의 대응 검토
def reconcile_api_rows_with_pdf_options(
    api_rows: list[dict],
    options: list[dict],
    api_key: str,
    model: str,
    usage_callback: Callable[[dict], None] | None = None,
) -> dict:
    if not api_rows or not options:
        return {
            "matches": [],
            "status": "no_rows_or_pdf_options",
            "uncertainty": "비교할 API 행 또는 PDF 선택지가 없습니다.",
        }
    from google.genai import types
    row_payload = []
    for item in api_rows:
        row_payload.append(
            {
                "api_row_index": int(item["row_index"]),
                "row_id": item["row_id"],
                "fields": {
                    key: item["row"].get(key)
                    for key in (
                        "pblancId",
                        "pblancNm",
                        "suplyInsttNm",
                        "houseSn",
                        "houseTyNm",
                        "suplyTyNm",
                        "hsmpNm",
                        "fullAdres",
                        "pnu",
                        "rentGtn",
                        "mtRntchrg",
                        "sumSuplyCo",
                        "beginDe",
                        "endDe",
                    )
                },
            }
        )
    option_payload = []
    option_lookup = {}
    for option in options:
        clean = {
            "option_id": option["option_id"],
            "source_page": option["source_page"],
            "label": option.get("label"),
            "applicability_text": option.get("applicability_text"),
            "facts": [
                {
                    "field_name": f.get("field_name"),
                    "value": f.get("raw_value"),
                    "unit": f.get("unit_text"),
                    "condition": f.get("condition_text"),
                    "subject": f.get("subject"),
                    "confidence_status": f.get("confidence_status"),
                }
                for f in option.get("facts", [])
            ],
        }
        option_payload.append(clean)
        option_lookup[str(option["option_id"])] = clean
    prompt = (
        "Compare API rows to PDF options. Return confirmed only with direct unique evidence; otherwise use candidate/unmatched.\n"
        + json.dumps(
            {"api_rows": row_payload, "pdf_options": option_payload},
            ensure_ascii=False,
            default=str,
        )[:50000]
    )
    client = create_gemini_client(api_key)
    from collection_control import check_stop
    check_stop()
    response = client.models.generate_content(
        model=model,
        contents=[prompt],
        config=types.GenerateContentConfig(
            system_instruction=API_PDF_MATCH_SYSTEM_PROMPT,
            response_mime_type="application/json",
            response_schema=API_PDF_MATCH_SCHEMA,
            temperature=0,
            max_output_tokens=6000,
        ),
    )
    if usage_callback:
        usage_obj = _usage_value(response, "usage_metadata", "usageMetadata")
        usage_callback(
            {
                "model": model,
                "operation": "api_pdf_metadata_reconciliation",
                "request_id": _usage_value(response, "response_id", "responseId"),
                "usage": _usage_snapshot(usage_obj) if usage_obj is not None else None,
                "recorded_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            }
        )
    parsed = json.loads(response.text or "")
    rows_by_index = {int(x["row_index"]): x for x in api_rows}
    output = []
    for raw in parsed.get("matches", []) or []:
        if not isinstance(raw, dict):
            continue
        try:
            row = rows_by_index.get(int(raw.get("api_row_index", -1)))
        except (TypeError, ValueError):
            row = None
        option = option_lookup.get(str(raw.get("option_id") or ""))
        if not row or not option:
            continue
        quote = re.sub(r"\s+", " ", str(raw.get("evidence_quote") or "")).strip().casefold()
        option_text = (
            re.sub(
                r"\s+",
                " ",
                " ".join(
                    [
                        str(option.get("label") or ""),
                        str(option.get("applicability_text") or ""),
                        " ".join(
                            str(f.get("value") or "") + " " + str(f.get("unit") or "")
                            for f in option.get("facts", [])
                        ),
                    ]
                ),
            )
            .strip()
            .casefold()
        )
        quote_is_observed = bool(quote and quote in option_text)
        matched_fields = []
        for field in raw.get("matched_api_fields", []) or []:
            key = str(field)
            value = row["row"].get(key)
            normalized = re.sub(r"\s+", " ", str(value or "")).strip().casefold()
            if key != "houseSn" and normalized and normalized in quote:
                matched_fields.append(key)
        requested = str(raw.get("status") or "candidate")
        # 같은 인용이 여러 행에 맞으면 주택 선택지를 보존하되 특정 API 행과 연결하지 않습니다.
        same_evidence_rows = []
        for other in api_rows:
            if int(other["row_index"]) == int(row["row_index"]):
                continue
            other_row = other["row"]
            same = bool(matched_fields) and all(
                str(other_row.get(field) or "").strip().casefold()
                == str(row["row"].get(field) or "").strip().casefold()
                for field in matched_fields
            )
            if same:
                same_evidence_rows.append(other)
        confirmed = (
            requested == "confirmed"
            and quote_is_observed
            and bool(matched_fields)
            and not same_evidence_rows
        )
        output.append(
            {
                "row_index": int(row["row_index"]),
                "row_id": row["row_id"],
                "option_id": str(option["option_id"]),
                "status": (
                    "confirmed"
                    if confirmed
                    else "candidate" if requested in {"confirmed", "candidate"} else "unmatched"
                ),
                "matched_api_fields": matched_fields,
                "evidence_quote": str(raw.get("evidence_quote") or ""),
                "reason": str(raw.get("reason") or ""),
                "validation": {
                    "quote_observed": quote_is_observed,
                    "api_field_value_quoted": bool(matched_fields),
                    "houseSn_used": False,
                    "same_evidence_api_rows": len(same_evidence_rows),
                },
            }
        )
    return {
        "matches": output,
        "status": "checked",
        "uncertainty": str(parsed.get("uncertainty") or ""),
    }

# 수집·파싱·검증·색인 전체 실행
@_serialize_pipeline_runs
def run_pipeline(
    rows: list[dict],
    output_dir: str,
    browser_inspector: Callable[[str], dict] | None = None,
    gemini_api_key: str | None = None,
    gemini_model="gemini-3.1-flash-lite",
    expected_api_rows: int | None = None,
    colab_index_url: str | None = None,
    colab_index_token: str | None = None,
    api_request_params: dict | None = None,
    browser_model: str | None = None,
    gemini_price_config: dict | None = None,
    progress_callback: Callable[[dict], None] | None = None,
    force_refresh_attachments: bool = False,
    api_snapshot_complete: bool | None = None,
    pre_pipeline_elapsed_seconds: float = 0.0,
    pre_pipeline_stage_durations: dict[str, float] | None = None,
    recovery_run_id: str | None = None,
    recovery_index: bool = False,
    use_gemini_page_fallback: bool = False,
    use_pdf_led_search: bool = True,
    allow_targeted_reconciliation: bool = False,
    max_new_pdf_pages: int | None = None,
    registry_path: str | None = None,
) -> dict:
    pipeline_started = time.monotonic()
    elapsed_offset = max(0.0, float(pre_pipeline_elapsed_seconds or 0.0))
    stage_durations = {
        str(k): max(0.0, float(v)) for k, v in (pre_pipeline_stage_durations or {}).items()
    }
    active_timed_stage = None
    active_stage_started = pipeline_started
    root = Path(output_dir).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    registry = NoticeRegistry(registry_path or root / "notice_registry.sqlite3")
    run_id = uuid.uuid4().hex
    params = dict(api_request_params or {})
    if recovery_run_id:
        params.update(source="saved_snapshot", recovery_of=recovery_run_id)
    geographic_params = {"brtcCode", "brtc_code", "signguCode", "signgu_code", "region", "district"}
    is_nationwide_scope = str(params.get("source") or "") not in {
        "uploaded_json",
        "saved_snapshot",
    } and not any(str(key) in geographic_params for key in params)
    reported_total_matches = expected_api_rows is not None and int(expected_api_rows) == len(rows)
    if api_snapshot_complete is None:
        snapshot_complete = bool(reported_total_matches and is_nationwide_scope)
    else:
        snapshot_complete = bool(
            api_snapshot_complete and reported_total_matches and is_nationwide_scope
        )
    validation = validate_api_rows(rows)
    if validation["issues"]:
        snapshot_complete = False
    prior_run = registry.latest_run_id_for_scope(params) if is_nationwide_scope else None
    same_scope = bool(prior_run)
    prior_counts = registry.hash_counts_for_run(prior_run) if same_scope else {}
    prior_notice_ids = (
        registry.notice_ids_for_run(prior_run) if same_scope and snapshot_complete else set()
    )
    cached_attachments = (
        {} if force_refresh_attachments or recovery_run_id else registry.cached_attachments()
    )
    recovery_inspections = {}
    recovery_mappings = []
    if recovery_run_id:
        with registry.connect() as con:
            if not con.execute(
                "SELECT 1 FROM api_run WHERE run_id=?", (recovery_run_id,)
            ).fetchone():
                raise ValueError("복구할 실행 기록이 없습니다.")
        if rows != [item["row"] for item in registry.rows_for_run(recovery_run_id)]:
            raise ValueError("복구할 실행의 API 원본 행과 입력이 다릅니다.")
        recovery_inspections = {
            _canonical_page_url(x["url"]): x["report"]
            for x in registry.inspections_for_run(recovery_run_id)
            if isinstance(x.get("report"), dict) and x["report"].get("input_url")
        }
        recovery_mappings = registry.mappings_for_run(recovery_run_id)
        mapped = {(str(m["pblanc_id"]), str(m["sha256"])) for m in recovery_mappings}
        for saved in registry.recoverable_downloads_for_run(recovery_run_id):
            identity = (str(saved["pblanc_id"]), str(saved["sha256"]))
            if identity in mapped:
                continue
            evidence = dict(saved.get("attachment_evidence") or {})
            evidence.setdefault("source_page", saved.get("source_page_url") or "")
            evidence.setdefault("file_url", saved.get("file_url") or "")
            # 연결 완료 전의 출처를 보존하고 문서 범위가 정해질 때까지 공유 주소로 유지합니다.
            source = _canonical_page_url(evidence.get("source_page") or "")
            related = {
                str(r.get("pblancId") or "")
                for r in rows
                if isinstance(r, dict)
                and source
                and _canonical_page_url(r.get("url") or "") == source
            }
            recovery_mappings.append(
                {
                    **saved,
                    "role": saved.get("candidate_role") or "unknown",
                    "revision_type": saved.get("revision_type") or "unclear",
                    "link_status": (
                        "confirmed" if related == {str(saved["pblanc_id"])} else "shared_source"
                    ),
                    "evidence": evidence,
                }
            )
            mapped.add(identity)
    registry.start_run(run_id, params, expected_api_rows, len(rows))
    _active_run.set((registry, run_id))

    # 단계별 진행 상황 전달
    def progress(stage: str, message: str, current: int = 0, total: int = 1, **extra) -> None:
        nonlocal active_timed_stage, active_stage_started
        now = time.monotonic()
        if stage != "gemini_usage":
            if stage != active_timed_stage:
                if active_timed_stage is not None:
                    stage_durations[active_timed_stage] = stage_durations.get(
                        active_timed_stage, 0.0
                    ) + max(0.0, now - active_stage_started)
                active_timed_stage = stage
                active_stage_started = now
        stage_elapsed = stage_durations.get(stage, 0.0)
        if stage == active_timed_stage:
            stage_elapsed += max(0.0, now - active_stage_started)
        if progress_callback:
            event = {
                "stage": stage,
                "message": message,
                "current": max(0, int(current)),
                "total": max(1, int(total)),
                "run_id": run_id,
                "elapsed_seconds": elapsed_offset + max(0.0, now - pipeline_started),
                "stage_elapsed_seconds": stage_elapsed,
                **extra,
            }
            try:
                progress_callback(event)
            except Exception:
                pass
    progress("register", "API 원본 행을 SQLite에 보존하고 있습니다.", 0, 1)
    row_ids = registry.save_api_rows(run_id, rows, prior_counts)
    notices = group_notices(validation["rows"])
    api_revision_relations = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        current_id = str(row.get("pblancId") or "").strip()
        previous_id = str(row.get("beforePblancId") or "").strip()
        if current_id and previous_id and current_id != previous_id:
            api_revision_relations.append(
                {
                    "current_pblanc_id": current_id,
                    "predecessor_pblanc_id": previous_id,
                    "status_text": str(row.get("sttusNm") or ""),
                    "source_row": row,
                }
            )
    browser_model = browser_model or os.getenv("GEMINI_COMPUTER_USE_MODEL", "gemini-3.5-flash-lite")
    price_config = dict(GEMINI_STANDARD_USD_PER_MILLION)
    price_config.update(gemini_price_config or {})
    report = {
        "run_id": run_id,
        "previous_run_id": prior_run,
        "recovery_of": recovery_run_id,
        "api_rows": rows,
        "force_refresh_attachments": bool(force_refresh_attachments),
        "api_validation": {k: v for k, v in validation.items() if k != "rows"},
        "notices": [],
        "documents": [],
        "mappings": [],
        "api_revision_relations": api_revision_relations,
        "revision_comparisons": [],
        "page_failures": [],
        "page_count_checks": {},
        "gemini_usage": [],
        "gemini_input_policy": {
            "previous_run_api_rows_included": 0,
            "previous_run_pdf_documents_included": 0,
            "uses_only_current_run_inputs": True,
            "reason": "이전 실행 데이터는 Gemini 입력에 넣지 않습니다. SQLite가 전국 API 스냅샷과 정정 PDF 사실을 현재 실행 자료와 별도로 대조합니다.",
        },
        "inspections": [],
        "issues": [],
        "content_value_reconciliation": {
            "status": "unconfirmed_by_default",
            "reason": "API 행과 PDF 선택지의 관계는 houseSn이나 페이지 위치로 추정하지 않습니다. Gemini가 원문 근거를 찾지 못하면 미확인으로 둡니다.",
        },
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }

    # Gemini 사용량 중복 집계 방지
    def record_gemini_usage(event: dict) -> None:
        model = str(event.get("model") or "unknown")
        raw = event.get("usage")
        counters = (
            _usage_snapshot(raw)
            if raw is not None
            else {
                key: None
                for key in (
                    "input_tokens",
                    "cached_input_tokens",
                    "tool_use_tokens",
                    "output_tokens",
                    "thought_tokens",
                    "total_tokens",
                )
            }
        )
        rates = price_config.get(model) or {}
        input_rate = rates.get("input")
        cached_rate = rates.get("cached")
        output_rate = rates.get("output")
        estimated_cost = None
        cost_basis = "unavailable_token_usage_or_price"
        inp = counters.get("input_tokens")
        out = counters.get("output_tokens")
        cached = max(0, min(int(inp or 0), int(counters.get("cached_input_tokens") or 0)))
        can_price = (
            inp is not None
            and out is not None
            and input_rate is not None
            and output_rate is not None
            and float(input_rate) > 0
            and float(output_rate) > 0
            and (cached == 0 or (cached_rate is not None and float(cached_rate) > 0))
        )
        if can_price:
            tool = max(0, int(counters.get("tool_use_tokens") or 0))
            thought = max(0, int(counters.get("thought_tokens") or 0))
            cached_price = float(cached_rate if cached and cached_rate is not None else input_rate)
            estimated_cost = (
                (int(inp) - cached) * float(input_rate)
                + cached * cached_price
                + tool * float(input_rate)
                + (int(out) + thought) * float(output_rate)
            ) / 1_000_000
            cost_basis = "estimated_standard_paid_list_price; free-tier/contract/tax/non-token charges excluded"
        usage_item = {
            "model": model,
            "operation": event.get("operation", "unknown"),
            "request_id": event.get("request_id"),
            **counters,
            "input_rate_usd_per_million": input_rate,
            "cached_rate_usd_per_million": cached_rate,
            "output_rate_usd_per_million": output_rate,
            "estimated_cost_usd": estimated_cost,
            "cost_basis": cost_basis,
            "raw_usage": raw,
            "recorded_at": event.get("recorded_at")
            or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        usage_item["usage_id"] = registry.save_gemini_usage(run_id, usage_item)
        # 실시간과 최종 보고에서 같은 요청의 토큰과 비용을 한 번만 셉니다.
        prior_index = next(
            (
                i
                for i, item in enumerate(report["gemini_usage"])
                if item.get("usage_id") == usage_item["usage_id"]
            ),
            None,
        )
        if prior_index is None:
            report["gemini_usage"].append(usage_item)
        else:
            report["gemini_usage"][prior_index] = usage_item
        known = [
            x
            for x in report["gemini_usage"]
            if x.get("input_tokens") is not None or x.get("output_tokens") is not None
        ]
        priced = [x for x in report["gemini_usage"] if x.get("estimated_cost_usd") is not None]
        progress(
            "gemini_usage",
            f"Gemini 응답 사용량 기록 · 호출 {len(report['gemini_usage']):,}회",
            len(report["gemini_usage"]),
            max(1, len(report["gemini_usage"])),
            api_calls=len(report["gemini_usage"]),
            input_tokens=sum(int(x.get("input_tokens") or 0) for x in known),
            output_tokens=sum(
                int(x.get("output_tokens") or 0) + int(x.get("thought_tokens") or 0) for x in known
            ),
            estimated_cost_usd=(
                sum(float(x["estimated_cost_usd"]) for x in priced) if priced else None
            ),
            calls_without_usage_metadata=len(report["gemini_usage"]) - len(known),
            calls_with_price=len(priced),
            calls_without_price=len(report["gemini_usage"]) - len(priced),
        )
    # 같은 주소는 한 번만 검사하고 원본 행별 연결은 모두 유지합니다.
    notice_rows = {pid: entry["rows"] for pid, entry in notices.items()}
    page_sources: dict[str, dict] = {}
    direct_candidates = []
    for pid, notice in notices.items():
        for local_index, row in enumerate(notice["rows"]):
            value = row.get("url")
            if not _valid_http_url(value):
                source_indexes = notice.get("source_row_indexes") or []
                source_index = (
                    source_indexes[local_index]
                    if local_index < len(source_indexes)
                    else local_index
                )
                exception = {
                    "type": "api_page_url_missing_or_invalid",
                    "pblanc_id": pid,
                    "api_row_index": source_index,
                    "url_value": value,
                    "message": "이 행의 url을 확인할 수 없어 페이지 조사를 건너뜁니다. pcUrl/mobileUrl로 대체하지 않았습니다.",
                }
                report.setdefault("url_exceptions", []).append(exception)
                report["issues"].append(exception)
                registry.add_issue(
                    run_id, "api_page_url", f"{pid}:{source_index}", exception, severity="warning"
                )
        for url_info in api_urls(notice):
            original = url_info["url"]
            key = _canonical_page_url(original)
            if not key:
                continue
            page_sources.setdefault(key, {"url": original, "pblanc_ids": set(), "source_rows": []})
            page_sources[key]["pblanc_ids"].add(pid)
            page_sources[key]["source_rows"].extend(notice["rows"])
        for direct in api_direct_files(notice):
            direct_candidates.append(
                {
                    "url": direct["url"],
                    "file_url": direct["url"],
                    "file_name": Path(urlparse(direct["url"]).path).name,
                    "label": direct["source"],
                    "candidate_role": "main_notice",
                    "revision_type": "ordinary",
                    "_source_pblanc_ids": [pid],
                    "source_type": "api_file_field",
                    "source_page": None,
                }
            )
    report["url_inventory"] = [
        {
            "url": item["url"],
            "pblanc_ids": sorted(item["pblanc_ids"]),
            "source_row_count": len(item["source_rows"]),
        }
        for item in page_sources.values()
    ]
    progress(
        "urls",
        f"API {len(rows):,}행에서 공고 {len(notices):,}개와 고유 url 페이지 {len(page_sources):,}개를 정리했습니다. 확인 불가 URL {len(report.get('url_exceptions',[])):,}행은 예외로 남겼습니다.",
        0,
        max(1, len(page_sources)),
    )
    # 처음에는 고유 주소를 담고 새 정정 페이지에는 원공고 정보를 연결해 우선 처리합니다.
    queue = [
        {
            "key": key,
            "url": item["url"],
            "kind": "api_page",
            "pblanc_ids": sorted(item["pblanc_ids"]),
            "parent_url": item["url"],
        }
        for key, item in page_sources.items()
    ]
    visited = {}
    origin_for_page = {k: set(v["pblanc_ids"]) for k, v in page_sources.items()}
    correction_seen = set()
    pending_candidates = [] if recovery_run_id else list(direct_candidates)
    queue_limit = 500
    while queue and len(visited) < queue_limit:
        job = queue.pop(0)
        key = job["key"]
        if key in visited:
            continue
        progress(
            "pages",
            f"공고 페이지 조사 {len(visited)+1:,}/{max(1,len(visited)+len(queue)+1):,} · {job['url'][:100]}",
            len(visited),
            max(1, len(visited) + len(queue) + 1),
            url=job["url"],
        )
        try:
            if recovery_run_id:
                inspected = copy.deepcopy(
                    recovery_inspections.get(key)
                    or {
                        "input_url": job["url"],
                        "uncertainty": "저장된 페이지 조사 결과가 없습니다.",
                        "correction_check_status": "unconfirmed",
                    }
                )
                # 저장된 근거만 복원하고 파일은 네트워크 없이 해시를 확인합니다.
                inspected["attachments"] = []
                inspected["supporting_documents"] = []
                inspected["gemini_usage"] = []
            elif browser_inspector:
                inspected = browser_inspector(job["url"])
            else:
                # HTTP/Playwright 수집은 키 없이도 가능하며 유료 보완만 키를 요구합니다.
                if use_gemini_page_fallback and not gemini_api_key:
                    raise ValueError("Gemini 웹 보완을 사용하려면 API 키를 입력하세요.")
                from notice_browser import inspect_and_download_notice_pdfs
                context_rows = []
                for pid in job["pblanc_ids"]:
                    context_rows.extend(notice_rows.get(pid, []))

                # 브라우저 검사 진행 상황 전달
                def browser_progress(event: dict) -> None:
                    total_pages = max(1, len(visited) + len(queue) + 1)
                    progress(
                        "pages",
                        f"{job['url'][:80]} · {event.get('message','브라우저 조사 중')}",
                        len(visited),
                        total_pages,
                        browser_stage=event.get("stage"),
                        browser_current=event.get("current"),
                        browser_total=event.get("total"),
                    )
                previous_inspection = registry.latest_cached_inspection(
                    job["url"], exclude_run_id=run_id
                )
                inspected = inspect_and_download_notice_pdfs(
                    job["url"],
                    gemini_api_key or "",
                    browser_model,
                    api_notice_context=context_rows,
                    known_attachments=cached_attachments,
                    previous_inspection=previous_inspection,
                    progress_callback=browser_progress,
                    usage_callback=record_gemini_usage,
                    **({"use_gemini_page_fallback": True} if use_gemini_page_fallback else {}),
                )
            if not isinstance(inspected, dict):
                inspected = {"uncertainty": "browser_output_not_object"}
            for usage_event in inspected.get("gemini_usage", []) or []:
                if isinstance(usage_event, dict):
                    record_gemini_usage(usage_event)
            safe_inspection = _json_safe(inspected)
            visited[key] = {
                "url": job["url"],
                "kind": job["kind"],
                "pblanc_ids": job["pblanc_ids"],
                "result": safe_inspection,
            }
            registry.save_inspection(
                run_id,
                job["url"],
                safe_inspection,
                "checked_with_uncertainty" if inspected.get("uncertainty") else "checked",
                inspected.get("uncertainty"),
            )
            report["inspections"].append(safe_inspection)
            for page in inspected.get("inspected_pages", []) or []:
                page_url = str(page.get("url") or job["url"])
                page_key = _canonical_page_url(page_url)
                if page_key:
                    origin_for_page.setdefault(page_key, set()).update(job["pblanc_ids"])
                    page_record = _json_safe(page)
                    if inspected.get("page_cache"):
                        page_record["page_cache"] = inspected["page_cache"]
                    registry.save_inspection(
                        run_id,
                        page_url,
                        page_record,
                        "checked_with_uncertainty" if inspected.get("uncertainty") else "checked",
                    )
                    # 이미 브라우저에서 검사한 정정 페이지를 등록해 중복 호출 비용을 줄입니다.
                    if page_key != key and page_key not in visited:
                        nested_kind = (
                            "correction_page"
                            if page.get("source_type") == "correction"
                            else "observed_page"
                        )
                        visited[page_key] = {
                            "url": page_url,
                            "kind": nested_kind,
                            "pblanc_ids": job["pblanc_ids"],
                            "result": {
                                **_json_safe(page),
                                "correction_check_status": inspected.get("correction_check_status"),
                                "parent_inspection_url": job["url"],
                            },
                        }
            attachments = list(inspected.get("attachments", []) or [])
            for supporting in inspected.get("supporting_documents", []) or []:
                if isinstance(supporting, dict):
                    attachments.append(
                        {
                            **supporting,
                            "candidate_role": "supporting",
                            "status": "excluded_supporting_document",
                            "source_page": supporting.get("source_page") or job["url"],
                        }
                    )
            for candidate in attachments:
                if not isinstance(candidate, dict):
                    continue
                item = dict(candidate)
                item.setdefault("source_page", job["url"])
                if job["kind"] == "correction_page":
                    item["source_type"] = "correction"
                else:
                    item.setdefault("source_type", "original")
                item["_default_pblanc_ids"] = list(job["pblanc_ids"])
                pending_candidates.append(item)
            corrections = inspected.get("correction_links", []) or []
            if corrections:
                for correction in corrections:
                    if not isinstance(correction, dict):
                        continue
                    target = str(correction.get("url") or "").strip()
                    target_key = _canonical_page_url(target)
                    if not target_key or target_key == key:
                        continue
                    source_url = str(correction.get("source_page") or job["url"])
                    relation_key = (_canonical_page_url(source_url), target_key)
                    if relation_key in correction_seen:
                        continue
                    correction_seen.add(relation_key)
                    origin_for_page.setdefault(target_key, set()).update(job["pblanc_ids"])
                    relation = {
                        "pblanc_ids": job["pblanc_ids"],
                        "source_url": source_url,
                        "correction_url": target,
                        "revision_type": "full_correction",
                        "revision_scope": "full",
                        "current_policy": "correction_preferred",
                        "evidence": _json_safe(correction),
                    }
                    report.setdefault("correction_relations", []).append(relation)
                    for pid in job["pblanc_ids"]:
                        registry.save_correction_relation(
                            run_id,
                            pid,
                            None,
                            source_url,
                            target,
                            "full_correction",
                            "full",
                            "correction_preferred",
                            _json_safe(correction),
                        )
                    if target_key in visited:
                        visited[target_key]["pblanc_ids"] = sorted(
                            set(visited[target_key].get("pblanc_ids", [])) | set(job["pblanc_ids"])
                        )
                    else:
                        queued = next(
                            (entry for entry in queue if entry["key"] == target_key), None
                        )
                        if queued:
                            queued["pblanc_ids"] = sorted(
                                set(queued.get("pblanc_ids", [])) | set(job["pblanc_ids"])
                            )
                            if queued["kind"] != "api_page":
                                queued["kind"] = "correction_page"
                        else:
                            # 공유 정정 주소에 모든 관련 행을 전달하도록 원본 주소 조사를 먼저 마칩니다.
                            queue.append(
                                {
                                    "key": target_key,
                                    "url": target,
                                    "kind": "correction_page",
                                    "pblanc_ids": job["pblanc_ids"],
                                    "parent_url": job["url"],
                                }
                            )
        except Exception as exc:
            visited[key] = {
                "url": job["url"],
                "kind": job["kind"],
                "pblanc_ids": job["pblanc_ids"],
                "error": f"{type(exc).__name__}: {exc}",
            }
            registry.save_inspection(
                run_id, job["url"], visited[key], "failed_or_unconfirmed", visited[key]["error"]
            )
            issue = {"entity_type": "page", "entity_id": job["url"], "error": visited[key]["error"]}
            report["issues"].append(issue)
            registry.add_issue(run_id, "page", job["url"], issue, severity="error")
        progress(
            "pages",
            f"공고 페이지 조사 완료 {len(visited):,}개",
            len(visited),
            max(1, len(visited) + len(queue)),
        )
    if queue:
        issue = {
            "entity_type": "page_queue",
            "entity_id": run_id,
            "remaining": len(queue),
            "limit": queue_limit,
        }
        report["issues"].append(issue)
        registry.add_issue(run_id, "page_queue", run_id, issue, severity="error")
    report["page_inspection_count"] = len(visited)
    if recovery_run_id:
        for saved in recovery_mappings:
            digest = str(saved.get("sha256") or "")
            if digest and not _file_has_sha256(saved.get("file_path") or "", digest):
                # 이동된 파일은 전체 해시가 일치해야 사용합니다.
                directory = root / "pdfs" / digest[:2]
                for path in directory.glob(digest[:16] + "*.pdf") if directory.is_dir() else []:
                    if _file_has_sha256(path, digest):
                        registry.save_document(
                            digest,
                            saved["document_id"],
                            str(path),
                            saved.get("file_name"),
                            path.stat().st_size,
                            saved["page_count"],
                            "valid_pdf",
                        )
                        saved["file_path"] = str(path)
                        break
            if digest:
                _restore_disk_parse_cache(root, registry, digest, int(saved.get("page_count") or 0))
            file_ok = bool(digest and _file_has_sha256(saved.get("file_path") or "", digest))
            saved_parse = (
                registry.latest_parsed_page_set(digest, int(saved.get("page_count") or 0))
                if digest and not file_ok
                else None
            )
            if not digest or (not file_ok and not saved_parse):
                report["issues"].append(
                    {
                        "entity_type": "recovery_pdf",
                        "sha256": digest,
                        "reason": "PDF 파일과 저장된 파싱 결과를 찾지 못해 복구에서 제외했습니다.",
                    }
                )
                continue
            if not file_ok:
                report["issues"].append(
                    {
                        "entity_type": "recovery_pdf",
                        "sha256": digest,
                        "reason": "원본 PDF 파일은 없으며 SQLite에 남은 파싱 결과만 재사용합니다.",
                    }
                )
            evidence = saved.get("evidence") or {}
            pending_candidates.append(
                {
                    "source_page": evidence.get("source_page") or "",
                    "file_url": evidence.get("file_url") or "",
                    "file_name": saved.get("file_name"),
                    "candidate_role": saved.get("role") or "unknown",
                    "revision_type": saved.get("revision_type") or "ordinary",
                    "source_type": evidence.get("source_type") or "original",
                    "cache_reused": True,
                    "sha256": digest,
                    "_recovery_parsed_only": not file_ok,
                    "_source_pblanc_ids": [saved["pblanc_id"]],
                    "_recovery_link_status": saved.get("link_status") or "unconfirmed",
                }
            )
    # 본 첨부는 모두 기록하고 직접 확인된 PDF 주소에만 일반 HTTP 요청을 사용합니다.
    downloads = []
    seen_candidate_keys = set()
    progress(
        "downloads",
        f"발견한 첨부 후보 {len(pending_candidates):,}개를 PDF인지 확인합니다.",
        0,
        max(1, len(pending_candidates)),
    )
    for candidate_index, candidate in enumerate(pending_candidates, 1):
        progress(
            "downloads",
            f"첨부 후보 {candidate_index:,}/{len(pending_candidates):,} 검사 중",
            candidate_index - 1,
            max(1, len(pending_candidates)),
            file_name=candidate.get("file_name") or candidate.get("label"),
        )
        role = str(candidate.get("candidate_role") or candidate.get("role") or "unknown")
        from notice_browser import is_revision_notice_filename
        if role in {"main_notice", "correction_notice"} and is_revision_notice_filename(
            candidate.get("file_name") or candidate.get("suggested_filename") or ""
        ):
            candidate = {
                **candidate,
                "source_type": "correction",
                "candidate_role": "correction_notice",
                "revision_type": "full_correction",
            }
            role = "correction_notice"
        source_page = str(candidate.get("source_page") or "")
        page_key = _canonical_page_url(source_page) if source_page else ""
        if candidate.get("_source_pblanc_ids"):
            origin_ids = list(dict.fromkeys(map(str, candidate["_source_pblanc_ids"])))
        else:
            origin_ids = sorted(
                origin_for_page.get(page_key, set())
                or set(candidate.get("_default_pblanc_ids", []))
            )
        page_text = ""
        for inspection in report["inspections"]:
            if (
                _canonical_page_url(
                    inspection.get("input_url") or inspection.get("checked_page_url") or ""
                )
                == page_key
            ):
                page_text += (
                    "\n"
                    + str(inspection.get("page_title") or "")
                    + "\n"
                    + str(inspection.get("page_text") or "")
                )
            for page in inspection.get("inspected_pages", []) or []:
                if _canonical_page_url(page.get("url") or "") == page_key:
                    page_text += (
                        "\n"
                        + str(page.get("title") or "")
                        + "\n"
                        + str(page.get("page_text") or "")
                    )
        targets, mapping_reason = _mapping_targets(candidate, origin_ids, page_text)
        link_status = "confirmed"
        if candidate.get("_source_pblanc_ids"):
            targets = list(dict.fromkeys(map(str, candidate["_source_pblanc_ids"])))
            mapping_reason = "confirmed_api_file_field_source"
            if recovery_run_id:
                link_status = candidate.get("_recovery_link_status") or "unconfirmed"
                mapping_reason = "stored_notice_document_mapping"
        elif not targets and len(origin_ids) > 1:
            # 공유 주소와 공고의 연결을 보존하되 PDF의 실제 적용 범위는 검토 대상으로 남깁니다.
            targets = list(origin_ids)
            link_status = "shared_source"
            mapping_reason = "shared_url_source_confirmed_pdf_scope_unconfirmed"
            issue = {
                "entity_type": "shared_pdf_scope",
                "entity_id": str(
                    candidate.get("url")
                    or candidate.get("file_url")
                    or candidate.get("file_name")
                    or candidate.get("label")
                    or "shared-attachment"
                ),
                "pblanc_ids": targets,
                "reason": "페이지 URL은 여러 공고가 공유합니다. 첨부 PDF의 공고별 범위는 원문 근거로 확정하지 못해 공유 출처로 연결했습니다.",
            }
            report["issues"].append(issue)
            registry.add_issue(
                run_id, "shared_pdf_scope", issue["entity_id"], issue, severity="warning"
            )
        file_url = str(
            candidate.get("response_url")
            or candidate.get("file_url")
            or candidate.get("url")
            or candidate.get("selected_href")
            or ""
        )
        file_name = _safe_pdf_name(
            candidate.get("file_name")
            or candidate.get("suggested_filename")
            or candidate.get("label")
            or Path(urlparse(file_url).path).name
        )
        cache_key = str(
            candidate.get("cache_key")
            or hashlib.sha256(
                f"{source_page}|{candidate.get('source_type','original')}|{file_url}|{file_name}|{role}".encode()
            ).hexdigest()
        )
        if (
            not force_refresh_attachments
            and not candidate.get("cache_reused")
            and not candidate.get("_content")
            and (candidate.get("source_type") == "api_file_field" or browser_inspector is not None)
        ):
            cached = cached_attachments.get(cache_key)
            if cached:
                from notice_browser import _cached_pdf_validators_unchanged
            if cached and _cached_pdf_validators_unchanged(cached):
                candidate = {
                    **candidate,
                    "cache_reused": True,
                    "sha256": cached["sha256"],
                    "file_path": cached["file_path"],
                    "page_count": cached["page_count"],
                    "byte_size": cached["byte_size"],
                    "cache_key": cache_key,
                    "download_method": "reused_cached_pdf",
                }
        content = candidate.get("_content")
        candidate_digest = (
            hashlib.sha256(content).hexdigest()
            if isinstance(content, (bytes, bytearray))
            else candidate.get("sha256")
        )
        fingerprint = (
            page_key,
            file_url,
            file_name,
            role,
            tuple(sorted(targets)),
            candidate_digest,
        )
        if fingerprint in seen_candidate_keys:
            continue
        seen_candidate_keys.add(fingerprint)
        evidence = _json_safe(candidate)
        obs_ids = []
        for pid in targets or [None]:
            obs_ids.append(
                registry.save_attachment(
                    run_id,
                    pid,
                    {
                        **candidate,
                        "source_page": source_page,
                        "file_url": file_url,
                        "file_name": file_name,
                    },
                    status=(
                        "excluded_supporting_document"
                        if role == "supporting"
                        else "download_candidate" if targets else "mapping_unconfirmed"
                    ),
                )
            )
        if role == "supporting" or candidate.get("status") == "excluded_supporting_document":
            report.setdefault("excluded_attachments", []).append(
                {"file_name": file_name, "source_page": source_page, "candidate_role": role}
            )
            continue
        cached_hash = str(candidate.get("sha256") or "") if candidate.get("cache_reused") else ""
        cached_doc = registry.get_document(cached_hash) if cached_hash else None
        if cached_doc and (
            _file_has_sha256(cached_doc["file_path"], cached_hash)
            or (recovery_run_id and candidate.get("_recovery_parsed_only"))
        ):
            digest = cached_hash
            file_path = Path(cached_doc["file_path"])
            doc_id = cached_doc["document_id"]
            page_count = int(cached_doc["page_count"])
            byte_size = int(cached_doc["byte_size"])
            download_record = {
                "sha256": digest,
                "document_id": doc_id,
                "file_path": str(file_path),
                "file_name": file_name,
                "source_page": source_page,
                "file_url": file_url,
                "download_method": (
                    "saved_parse_only"
                    if candidate.get("_recovery_parsed_only")
                    else "reused_cached_pdf"
                ),
                "candidate_role": role,
                "revision_type": candidate.get("revision_type", "ordinary"),
                "source_type": candidate.get("source_type", "original"),
                "pblanc_ids": targets,
                "link_status": link_status if targets else "unconfirmed",
                "mapping_reason": mapping_reason,
                "page_count": page_count,
                "byte_size": byte_size,
                "cache_key": candidate.get("cache_key"),
                "reused_cached_pdf": True,
            }
            downloads.append(download_record)
            for pid, obs_id in zip(targets or [None], obs_ids):
                registry.save_download(
                    run_id,
                    pid,
                    obs_id,
                    {
                        **candidate,
                        "source_page": source_page,
                        "file_url": file_url,
                        "file_name": file_name,
                    },
                    (
                        "saved_parse_only"
                        if candidate.get("_recovery_parsed_only")
                        else "reused_cached_pdf"
                    ),
                    digest,
                )
            continue
        if recovery_run_id:
            report["issues"].append(
                {
                    "entity_type": "recovery_pdf",
                    "sha256": cached_hash,
                    "reason": "저장된 PDF 무결성을 확인하지 못해 네트워크 재다운로드 없이 제외했습니다.",
                }
            )
            continue
        content = candidate.get("_content")
        meta = {}
        if isinstance(content, (bytes, bytearray)):
            content = bytes(content)
            meta = {
                "verification": "valid_pdf",
                "sha256": hashlib.sha256(content).hexdigest(),
                "byte_size": len(content),
                "page_count": candidate.get("page_count"),
                "download_method": candidate.get("download_method"),
                "http_status": candidate.get("response_status"),
                "content_type": "application/pdf",
            }
        elif file_url and unquote(urlparse(file_url).path).lower().endswith(".pdf"):
            content, meta = fetch_pdf_bytes(file_url)
        else:
            content = b""
            meta = {
                "verification": "failed",
                "error": "no_playwright_pdf_bytes_or_explicit_pdf_url",
            }
        if content:
            # 파일 서명·페이지 수·해시를 로컬에서 다시 검사합니다.
            try:
                if not content.startswith(b"%PDF-"):
                    raise ValueError("response_not_pdf")
                import fitz
                pdf = fitz.open(stream=content, filetype="pdf")
                page_count = pdf.page_count
                pdf.close()
                if page_count < 1:
                    raise ValueError("zero_page_pdf")
                digest = hashlib.sha256(content).hexdigest()
                meta.update(
                    {
                        "verification": "valid_pdf",
                        "sha256": digest,
                        "page_count": page_count,
                        "byte_size": len(content),
                    }
                )
            except Exception as exc:
                content = b""
                meta = {**meta, "verification": "failed", "error": f"{type(exc).__name__}: {exc}"}
        if not content:
            failure = {
                "file_name": file_name,
                "file_url": file_url,
                "source_page": source_page,
                "pblanc_ids": targets,
                "status": "download_failed",
                "error": meta.get("error", "download_failed"),
                "details": meta,
            }
            report.setdefault("download_failures", []).append(failure)
            if not targets:
                issue = {
                    "entity_type": "attachment_mapping",
                    "entity_id": file_url or file_name,
                    "reason": mapping_reason,
                }
                report["issues"].append(issue)
                registry.add_issue(run_id, "attachment_mapping", file_url or file_name, issue)
            for pid, obs_id in zip(targets or [None], obs_ids):
                registry.save_download(
                    run_id,
                    pid,
                    obs_id,
                    {
                        **candidate,
                        "source_page": source_page,
                        "file_url": file_url,
                        "file_name": file_name,
                    },
                    "failed",
                    error=str(meta.get("error") or "download_failed"),
                )
            continue
        digest = meta["sha256"]
        doc_id = "sha256:" + digest
        file_path = _store_pdf(root, registry, content, file_name, digest, int(meta["page_count"]))
        download_record = {
            "sha256": digest,
            "document_id": doc_id,
            "file_path": str(file_path),
            "file_name": file_name,
            "source_page": source_page,
            "file_url": file_url,
            "download_method": meta.get("download_method"),
            "candidate_role": role,
            "revision_type": candidate.get("revision_type", "ordinary"),
            "source_type": candidate.get("source_type", "original"),
            "pblanc_ids": targets,
            "link_status": link_status if targets else "unconfirmed",
            "mapping_reason": mapping_reason,
            "page_count": int(meta["page_count"]),
            "byte_size": int(meta["byte_size"]),
            "cache_key": candidate.get("cache_key"),
            "reused_cached_pdf": False,
        }
        downloads.append(download_record)
        registry.save_attachment_cache(
            cache_key,
            digest,
            source_page or None,
            file_url or None,
            file_name,
            role,
            str(candidate.get("source_type", "original")),
            int(meta["page_count"]),
            int(meta["byte_size"]),
            run_id,
            evidence,
        )
        for pid, obs_id in zip(targets or [None], obs_ids):
            registry.save_download(
                run_id,
                pid,
                obs_id,
                {
                    **candidate,
                    "source_page": source_page,
                    "file_url": file_url,
                    "file_name": file_name,
                },
                "valid_pdf",
                digest,
            )
        if not targets:
            issue = {
                "entity_type": "attachment_mapping",
                "entity_id": doc_id,
                "reason": mapping_reason,
                "source_url": source_page,
            }
            report["issues"].append(issue)
            registry.add_issue(run_id, "attachment_mapping", doc_id, issue)
    progress(
        "downloads",
        f"PDF 저장/재사용 {len(downloads):,}건 · 고유 파일 {len({x['sha256'] for x in downloads}):,}개",
        max(1, len(pending_candidates)),
        max(1, len(pending_candidates)),
    )
    # 같은 파일은 한 번만 파싱하고 주소별 다운로드 근거는 유지합니다.
    unique_downloads = {d["sha256"]: d for d in downloads}
    correction_pids = set()
    uncertain_correction_pids = set()
    for relation in report.get("correction_relations", []):
        correction_pids.update(relation["pblanc_ids"])
    for entry in visited.values():
        result = entry.get("result") or {}
        if result.get("correction_check_status") == "unconfirmed":
            uncertain_correction_pids.update(entry.get("pblanc_ids", []))
    for download in downloads:
        if download["source_type"] == "correction":
            correction_pids.update(download["pblanc_ids"])
    correction_chain_decisions = _resolve_correction_chains(
        report.get("correction_relations", []), visited
    )
    latest_correction_pages_by_pid = {}
    for pid, decision in correction_chain_decisions.items():
        if decision["status"] == "latest_identified":
            latest_correction_pages_by_pid[pid] = set(decision["latest_page_urls"])
        else:
            uncertain_correction_pids.add(pid)
            issue = {
                "entity_type": "correction_chain",
                "entity_id": pid,
                "reason": "추가 정정 링크의 최신 단계를 하나로 확정할 수 없어 검색을 보류합니다.",
                "details": decision,
            }
            report["issues"].append(issue)
            registry.add_issue(run_id, "correction_chain", pid, issue, severity="error")
    # 페이지 간 관계가 없으면 출처가 한 정정 페이지로 확정될 때만 자동 선택합니다.
    for pid in correction_pids:
        if pid in latest_correction_pages_by_pid or pid in correction_chain_decisions:
            continue
        pages = {
            _canonical_page_url(d.get("source_page") or "")
            for d in downloads
            if pid in d.get("pblanc_ids", []) and d.get("source_type") == "correction"
        }
        pages.discard("")
        if len(pages) == 1:
            latest_correction_pages_by_pid[pid] = pages
            correction_chain_decisions[pid] = {
                "pblancId": pid,
                "status": "single_correction_page",
                "root_urls": [],
                "correction_page_urls": sorted(pages),
                "latest_page_urls": sorted(pages),
                "superseded_correction_page_urls": [],
                "reasons": [],
            }
        elif len(pages) > 1:
            decision = {
                "pblancId": pid,
                "status": "needs_review",
                "root_urls": [],
                "correction_page_urls": sorted(pages),
                "latest_page_urls": [],
                "superseded_correction_page_urls": [],
                "reasons": ["multiple_correction_pages_without_observed_order"],
            }
            correction_chain_decisions[pid] = decision
            uncertain_correction_pids.add(pid)
            issue = {
                "entity_type": "correction_chain",
                "entity_id": pid,
                "reason": "서로 다른 정정 페이지 사이의 순서를 확인하지 못해 검색을 보류합니다.",
                "details": decision,
            }
            report["issues"].append(issue)
            registry.add_issue(run_id, "correction_chain", pid, issue, severity="error")
    for pid in correction_pids:
        revisions = {
            d["sha256"]
            for d in downloads
            if pid in d.get("pblanc_ids", []) and d.get("source_type") == "correction"
        }
        latest_pages = latest_correction_pages_by_pid.get(pid, set())
        latest_revisions = {
            d["sha256"]
            for d in downloads
            if pid in d.get("pblanc_ids", [])
            and d.get("source_type") == "correction"
            and _canonical_page_url(d.get("source_page") or "") in latest_pages
        }
        if len(revisions) > 1 and (not latest_pages or len(latest_revisions) > 1):
            uncertain_correction_pids.add(pid)
            correction_chain_decisions[pid] = {
                "pblancId": pid,
                "status": "needs_review",
                "reasons": ["multiple_revision_files_without_verified_order"],
                "latest_page_urls": [],
            }
    from notice_versions import check_lh_versions
    portal_cancelled = set()
    portal_review = set()
    report["portal_checks"] = {}
    for pid in notices:
        versions = [
            {**snap["lh_version"], "url": _canonical_page_url(snap.get("url") or "")}
            for entry in visited.values()
            if pid in entry.get("pblanc_ids", [])
            for snap in (entry.get("result") or {}).get("inspected_pages", [])
            if snap.get("lh_version")
        ]
        verdict = check_lh_versions(versions, latest_correction_pages_by_pid.get(pid, set()))
        statuses = {re.sub(r"\s+", "", str(r.get("sttusNm") or "")) for r in notice_rows[pid]}
        if statuses and statuses.issubset({"취소", "취소공고", "공고취소"}):
            verdict = "cancelled"
        elif statuses & {"취소", "취소공고", "공고취소"}:
            verdict = "metadata_conflict"
        if verdict == "cancelled":
            portal_cancelled.add(pid)
        elif verdict not in {"no_signal", "ordinary", "consistent"}:
            portal_review.add(pid)
            uncertain_correction_pids.add(pid)
        if verdict != "no_signal":
            report["portal_checks"][pid] = verdict
        if pid in portal_cancelled or pid in portal_review:
            issue = {"entity_type": "portal_version", "entity_id": pid, "reason": verdict}
            report["issues"].append(issue)
            registry.add_issue(run_id, "portal_version", pid, issue, severity="warning")
    report["correction_chain_decisions"] = list(correction_chain_decisions.values())
    for relation in report.get("correction_relations", []):
        target = _canonical_page_url(relation.get("correction_url") or "")
        source = _canonical_page_url(relation.get("source_url") or "")
        for pid in relation.get("pblanc_ids", []) or []:
            decision = correction_chain_decisions.get(str(pid), {})
            if decision.get("status") != "latest_identified":
                policy = "correction_chain_needs_review"
            elif target in set(decision.get("latest_page_urls", [])):
                policy = "latest_correction_current"
            else:
                policy = "superseded_by_newer_correction"
            registry.update_correction_policy(
                run_id,
                str(pid),
                relation.get("source_url") or "",
                relation.get("correction_url") or "",
                policy,
            )
    if uncertain_correction_pids:
        report["correction_review_required"] = sorted(uncertain_correction_pids)
        for pid in sorted(uncertain_correction_pids):
            issue = {
                "entity_type": "correction_check",
                "entity_id": pid,
                "reason": "정정 링크 또는 정정 단계 판별이 끝나지 않아 PDF를 현재 검색본으로 확정하지 않았습니다.",
            }
            report["issues"].append(issue)
            registry.add_issue(run_id, "correction_check", pid, issue, severity="warning")
    pages_by_hash = {}
    indexable_hashes = set()
    gemini_page_service_state = {
        "limit": max_new_pdf_pages,
        "attempts": 0,
        "reused": 0,
        "deferred": 0,
    }
    parser_fingerprint = _pdf_parser_fingerprint()
    parser_name = "gemini_structured_page_v1" if gemini_api_key else "pymupdf_text_v1"
    parser_model = gemini_model if gemini_api_key else "pymupdf"
    for parse_index, (digest, download) in enumerate(unique_downloads.items(), 1):
        progress(
            "parsing",
            f"고유 PDF 구조화 {parse_index:,}/{len(unique_downloads):,} · {download.get('file_name','파일명 미확인')}",
            parse_index - 1,
            max(1, len(unique_downloads)),
            document_id=download.get("document_id"),
        )
        linked_pids = {pid for d in downloads if d["sha256"] == digest for pid in d["pblanc_ids"]}
        if linked_pids and linked_pids.issubset(portal_cancelled):
            report["page_count_checks"][download["document_id"]] = {
                "index_eligible": False,
                "pdf_page_count": download["page_count"],
                "parsed_page_count": 0,
                "skipped_cancelled": True,
            }
            continue
        file_path = Path(download["file_path"])
        page_count = int(download["page_count"])
        doc_id = download["document_id"]
        try:
            data = b"" if recovery_run_id else file_path.read_bytes()
            doc_parser_name, doc_parser_model, doc_parser_fingerprint = (
                parser_name,
                parser_model,
                parser_fingerprint,
            )
            cached = registry.cached_pages(digest, parser_name, parser_model, parser_fingerprint)
            cache_hit = len(cached) == page_count and set(cached) == set(range(1, page_count + 1))
            if recovery_run_id:
                saved_set = registry.latest_parsed_page_set(digest, page_count)
                if saved_set:
                    cached = saved_set["pages"]
                    doc_parser_name = saved_set["parser_name"]
                    doc_parser_model = saved_set["model_name"]
                    doc_parser_fingerprint = saved_set["prompt_fingerprint"]
                    cache_hit = set(cached) == set(range(1, page_count + 1))
            if cache_hit:
                if doc_parser_name == "gemini_structured_page_v1":
                    gemini_page_service_state["reused"] += page_count
                pages = [cached[i] for i in range(1, page_count + 1)]
                failures = []
                progress(
                    "parsing",
                    f"저장된 PDF 파싱 결과 재사용 · Gemini 생략 · {doc_id}",
                    parse_index,
                    max(1, len(unique_downloads)),
                    document_id=doc_id,
                    parsed_from_cache=True,
                )
            elif recovery_run_id:
                pages = [cached[i] for i in sorted(cached)]
                failures = [
                    {
                        "status": "saved_parse_missing",
                        "error": "저장된 전체 페이지 파싱 결과가 없습니다.",
                    }
                ]
            elif gemini_api_key:

                # 문서 분석 진행 상황 전달
                def parse_progress(event: dict) -> None:
                    local_current = max(0, min(int(event.get("current") or 0), page_count))
                    overall_current = ((parse_index - 1) * 1000) + (
                        local_current / max(1, page_count)
                    ) * 1000
                    progress(
                        "parsing",
                        f"{doc_id} · {event.get('message','PDF 페이지 파싱 중')}",
                        int(overall_current),
                        max(1, len(unique_downloads) * 1000),
                        page_number=event.get("page_number"),
                        document_id=doc_id,
                    )
                pages, failures = parse_pdf_with_gemini(
                    data,
                    gemini_api_key,
                    gemini_model,
                    root / "gemini_cache",
                    usage_callback=record_gemini_usage,
                    progress_callback=parse_progress,
                    existing_pages=cached,
                    service_state=gemini_page_service_state,
                )
            else:
                pages = parse_pdf_pages(data)
                failures = []
            report["page_failures"].extend(
                {"document_id": doc_id, **failure} for failure in failures
            )
            parsed_by_number = {}
            duplicate_pages = []
            invalid_page_numbers = []
            for page in pages:
                try:
                    number = int(page.get("page_number", 0))
                except (TypeError, ValueError):
                    number = 0
                if number < 1 or number > page_count:
                    invalid_page_numbers.append(number)
                    continue
                if number in parsed_by_number:
                    duplicate_pages.append(number)
                    continue
                parsed_by_number[number] = page
            missing = sorted(set(range(1, page_count + 1)) - set(parsed_by_number))
            textless = sorted(n for n, p in parsed_by_number.items() if p.get("has_text") is False)
            for number in range(1, page_count + 1):
                page = parsed_by_number.get(number)
                if page is not None and cached.get(number) == page:
                    continue
                registry.save_parsed_page(
                    digest,
                    number,
                    doc_parser_name,
                    doc_parser_model,
                    doc_parser_fingerprint,
                    "parsed" if page else "failed",
                    page,
                    (
                        next((f.get("error") for f in failures if f.get("page") == number), None)
                        if not page
                        else None
                    ),
                )
            complete_page_map = not missing and not duplicate_pages and not invalid_page_numbers
            has_structured_data = any(
                element.get("facts") or element.get("options")
                for page in parsed_by_number.values()
                for element in page.get("elements", []) or []
            )
            if complete_page_map and (
                doc_parser_name == "gemini_structured_page_v1" or has_structured_data
            ):
                # 현재 추출본만 한 번에 교체하고 이전 분석 이력은 비교 대상에서 분리합니다.
                registry.replace_pdf_facts(
                    digest, [parsed_by_number[i] for i in range(1, page_count + 1)]
                )
            has_retrieval_text = any(
                text.strip()
                for page in parsed_by_number.values()
                for text in structured_page_text(page)
            )
            index_eligible = (
                complete_page_map
                and has_retrieval_text
                and (bool(gemini_api_key) or not textless or bool(recovery_run_id and cache_hit))
            )
            report["page_count_checks"][doc_id] = {
                "pdf_page_count": page_count,
                "parsed_page_count": len(parsed_by_number),
                "missing_pages": missing,
                "textless_pages_requiring_visual_parse": textless,
                "duplicate_pages": sorted(set(duplicate_pages)),
                "invalid_page_numbers": invalid_page_numbers,
                "has_retrieval_text": has_retrieval_text,
                "index_eligible": index_eligible,
                "parsed_from_cache": cache_hit,
            }
            if missing:
                failure = {
                    "document_id": doc_id,
                    "status": "index_blocked_missing_pages",
                    "missing_pages": missing,
                }
                report["page_failures"].append(failure)
                registry.add_issue(run_id, "parse_pages", doc_id, failure, severity="error")
            if duplicate_pages or invalid_page_numbers:
                failure = {
                    "document_id": doc_id,
                    "status": "index_blocked_invalid_page_mapping",
                    "duplicate_pages": sorted(set(duplicate_pages)),
                    "invalid_page_numbers": invalid_page_numbers,
                }
                report["page_failures"].append(failure)
                registry.add_issue(run_id, "parse_pages", doc_id, failure, severity="error")
            if not index_eligible and textless:
                failure = {
                    "document_id": doc_id,
                    "status": "index_blocked_textless_pages",
                    "pages": textless,
                }
                report["page_failures"].append(failure)
                registry.add_issue(run_id, "parse_pages", doc_id, failure, severity="warning")
            if not index_eligible and not has_retrieval_text:
                failure = {"document_id": doc_id, "status": "index_blocked_empty_extraction"}
                report["page_failures"].append(failure)
                registry.add_issue(run_id, "parse_pages", doc_id, failure, severity="warning")
            pages_by_hash[digest] = pages
            if index_eligible:
                indexable_hashes.add(digest)
        except Exception as exc:
            missing = list(range(1, page_count + 1))
            report["page_count_checks"][doc_id] = {
                "pdf_page_count": page_count,
                "parsed_page_count": 0,
                "missing_pages": missing,
                "index_eligible": False,
            }
            failure = {
                "document_id": doc_id,
                "status": "parse_failed",
                "error": f"{type(exc).__name__}: {exc}",
            }
            report["page_failures"].append(failure)
            registry.add_issue(run_id, "parse_pdf", doc_id, failure, severity="error")
        progress(
            "parsing",
            f"PDF 파싱 검사 완료 {parse_index:,}/{len(unique_downloads):,}",
            parse_index,
            max(1, len(unique_downloads)),
        )
    report["gemini_page_service"] = {**gemini_page_service_state}
    if gemini_page_service_state.get("blocked"):
        issue = {
            "entity_type": "gemini_page_service",
            "reason": "Gemini 오류로 이번 실행의 추가 PDF 파싱 요청을 중단했습니다.",
            "details": dict(gemini_page_service_state),
        }
        report["issues"].append(issue)
        registry.add_issue(run_id, "gemini_page_service", run_id, issue, severity="warning")
    # 연속된 정정본을 인접 순서대로 비교하고 과거 자료를 보관합니다.
    prior_ids = set(str(row.get("pblancId") or "").strip() for row in rows if isinstance(row, dict))
    prior_ids.update(
        str(item.get("beforePblancId") or "").strip() for item in rows if isinstance(item, dict)
    )
    prior_current_mappings = (
        registry.latest_current_mappings_for_notices(sorted(x for x in prior_ids if x))
        if prior_ids
        else []
    )

    # 정정 파일명 비교 키 생성
    def correction_name_key(name: str) -> str:
        stem = Path(str(name or "")).stem.casefold()
        stem = re.sub(
            r"\([^)]*(?:정정|변경|수정|개정)[^)]*\)|\[[^]]*(?:정정|변경|수정|개정)[^]]*\]", "", stem
        )
        stem = re.sub(r"정정|변경|수정|개정|재공고", "", stem)
        return re.sub(r"[^0-9a-z가-힣]", "", stem)
    compared_revision_pairs = set()

    # 두 문서 묶음의 변경 사항 비교
    def compare_document_sets(
        pid: str, previous_docs: list[dict], new_docs: list[dict], relation_label: str
    ) -> None:
        previous_docs = list(
            {str(x.get("sha256")): x for x in previous_docs if x.get("sha256")}.values()
        )
        new_docs = list({str(x.get("sha256")): x for x in new_docs if x.get("sha256")}.values())
        pairs = []
        used_previous = set()
        used_new = set()
        for new_doc in new_docs:
            key = correction_name_key(new_doc.get("file_name"))
            matches = [
                old
                for old in previous_docs
                if old["sha256"] not in used_previous
                and key
                and key == correction_name_key(old.get("file_name"))
            ]
            if len(matches) == 1:
                pairs.append((matches[0], new_doc))
                used_previous.add(matches[0]["sha256"])
                used_new.add(new_doc["sha256"])
        if len(previous_docs) == 1 and len(new_docs) == 1 and not pairs:
            pairs = [(previous_docs[0], new_docs[0])]
            used_previous.add(previous_docs[0]["sha256"])
            used_new.add(new_docs[0]["sha256"])
        for old_doc, new_doc in pairs:
            identity = (pid, old_doc["sha256"], new_doc["sha256"])
            if identity in compared_revision_pairs:
                continue
            compared_revision_pairs.add(identity)
            report["revision_comparisons"].extend(
                _compare_revision_facts(registry, run_id, pid, old_doc["sha256"], new_doc["sha256"])
            )
        if new_docs and len(used_new) < len(new_docs):
            report["revision_comparisons"].append(
                {
                    "pblancId": pid,
                    "status": "pairing_unconfirmed",
                    "relation": relation_label,
                    "previous_document_candidates": [x.get("sha256") for x in previous_docs],
                    "correction_document_candidates": [x.get("sha256") for x in new_docs],
                    "reason": "파일명·페이지 관계·문서 수로 이전본과 새 PDF를 안전하게 1:1 연결할 수 없습니다.",
                }
            )
    valid_roles = {"main_notice", "correction_notice", "unknown", ""}
    # 공식 페이지 사이의 링크를 버전 순서 판단에 우선 사용합니다.
    for relation in report.get("correction_relations", []):
        source_url = _canonical_page_url(relation.get("source_url") or "")
        target_url = _canonical_page_url(relation.get("correction_url") or "")
        if not source_url or not target_url:
            continue
        for pid_value in relation.get("pblanc_ids", []) or []:
            pid = str(pid_value)
            previous_docs = [
                d
                for d in downloads
                if pid in d.get("pblanc_ids", [])
                and _canonical_page_url(d.get("source_page") or "") == source_url
                and d.get("candidate_role") in valid_roles
            ]
            if not previous_docs:
                previous_docs = [
                    d
                    for d in prior_current_mappings
                    if str(d.get("pblanc_id")) == pid and d.get("current_status") == "current"
                ]
            new_docs = [
                d
                for d in downloads
                if pid in d.get("pblanc_ids", [])
                and _canonical_page_url(d.get("source_page") or "") == target_url
                and d.get("source_type") == "correction"
                and d.get("candidate_role") in valid_roles
            ]
            compare_document_sets(pid, previous_docs, new_docs, f"{source_url} -> {target_url}")
    # 이전 공고 ID로 서로 다른 공식 주소를 연결할 수 있습니다.
    for relation in api_revision_relations:
        current_pid = str(relation["current_pblanc_id"])
        previous_pid = str(relation["predecessor_pblanc_id"])
        current_docs = [
            d
            for d in downloads
            if current_pid in d.get("pblanc_ids", []) and d.get("candidate_role") in valid_roles
        ]
        latest_pages = latest_correction_pages_by_pid.get(current_pid)
        if latest_pages:
            current_docs = [
                d
                for d in current_docs
                if d.get("source_type") == "correction"
                and _canonical_page_url(d.get("source_page") or "") in latest_pages
            ]
        previous_docs = [
            d
            for d in downloads
            if previous_pid in d.get("pblanc_ids", []) and d.get("candidate_role") in valid_roles
        ]
        if not previous_docs:
            previous_docs = [
                d
                for d in prior_current_mappings
                if str(d.get("pblanc_id")) == previous_pid and d.get("current_status") == "current"
            ]
        compare_document_sets(
            current_pid,
            previous_docs,
            current_docs,
            f"API beforePblancId {previous_pid} -> {current_pid}",
        )
    report["revision_comparison_summary"] = {
        status: sum(1 for item in report["revision_comparisons"] if item.get("status") == status)
        for status in (
            "unchanged",
            "changed_candidate",
            "new_in_correction",
            "not_found_in_correction_parse",
            "pairing_unconfirmed",
        )
    }
    # 행과 선택지의 대응을 단정하지 않고 대조 후보만 기록합니다.
    correction_status_terms = ("정정", "변경", "수정")
    confirmed_api_superseded = {
        r["predecessor_pblanc_id"]
        for r in api_revision_relations
        if any(term in r["status_text"] for term in correction_status_terms)
    }
    mapping_by_hash = {}
    for download in downloads:
        for pid in download["pblanc_ids"]:
            rec = {
                "pblancId": pid,
                "document_id": download["document_id"],
                "sha256": download["sha256"],
                "file_url": download["file_url"],
                "source_page": download["source_page"],
                "revision_type": (
                    "full_correction"
                    if download["source_type"] == "correction"
                    else download["revision_type"]
                ),
                "revision_scope": (
                    "full" if download["source_type"] == "correction" else "not_applicable"
                ),
                "candidate_role": download["candidate_role"],
                "link_status": download.get("link_status", "confirmed"),
                "mapping_evidence": download["mapping_reason"],
                "source_type": download["source_type"],
                "current_status": "review",
            }
            mapping_by_hash.setdefault((pid, download["sha256"]), []).append(rec)
    for pid in notices:
        current_docs = [d for d in downloads if pid in d["pblanc_ids"]]
        correction_docs = [d for d in current_docs if d["source_type"] == "correction"]
        valid_notice_docs = [
            d
            for d in current_docs
            if d["candidate_role"] in {"main_notice", "correction_notice", "unknown", ""}
        ]
        for download in valid_notice_docs:
            key = (pid, download["sha256"])
            if key not in mapping_by_hash:
                continue
            mapping = mapping_by_hash[key][-1]
            same_hash_sources = mapping_by_hash[key]
            has_correction_source = any(x["source_type"] == "correction" for x in same_hash_sources)
            role = (
                "correction_notice"
                if has_correction_source
                else "main_notice" if download["candidate_role"] == "main_notice" else "unknown"
            )
            if has_correction_source:
                mapping["revision_type"] = "full_correction"
                mapping["revision_scope"] = "full"
            if pid in confirmed_api_superseded or pid in portal_cancelled:
                status = "historical"
            elif pid in portal_review:
                status = "review"
            elif pid in uncertain_correction_pids:
                # 교체본 하나가 명시되면 경고와 함께 표시하고 여러 정정본의 순서가 모호하면 검토합니다.
                correction_hashes = {d["sha256"] for d in correction_docs}
                chain = correction_chain_decisions.get(pid, {})
                safe_single_revision = (
                    len(correction_hashes) == 1
                    and download["sha256"] in correction_hashes
                    and chain.get("status") in {"single_correction_page", "latest_identified"}
                    and mapping.get("link_status") == "confirmed"
                )
                safe_original = (
                    not correction_docs
                    and pid not in correction_pids
                    and role == "main_notice"
                    and mapping.get("link_status") == "confirmed"
                )
                status = "provisional" if safe_single_revision or safe_original else "review"
            elif correction_pids and pid in correction_pids:
                latest_pages = latest_correction_pages_by_pid.get(pid, set())
                has_latest_correction_source = any(
                    item.get("source_type") == "correction"
                    and _canonical_page_url(item.get("source_page") or "") in latest_pages
                    for item in same_hash_sources
                )
                if has_latest_correction_source:
                    status = "current"
                elif correction_docs:
                    status = "historical"
                else:
                    status = "review"
            else:
                status = "current" if role == "main_notice" else "review"
            mapping.update({"role": role, "current_status": status})
            registry.save_mapping(
                run_id,
                pid,
                download["sha256"],
                role,
                mapping["revision_type"],
                mapping["revision_scope"],
                status,
                mapping.get("link_status", "confirmed"),
                mapping,
            )
            rows_for_pid = notice_rows.get(pid, [])
            for page in pages_by_hash.get(download["sha256"], []):
                for element in page.get("elements", []) or []:
                    fact_sources = [(None, fact, None) for fact in element.get("facts", []) or []]
                    for option in element.get("options", []) or []:
                        fact_sources.extend(
                            (option.get("option_id"), fact, option.get("mapping_evidence"))
                            for fact in option.get("facts", []) or []
                        )
                    for option_id, fact, mapping_evidence in fact_sources:
                        api_field = API_FACT_ALIASES.get(str(fact.get("field_name") or "").strip())
                        if not api_field:
                            continue
                        api_values = [
                            {"row_index": i, "value": r.get(api_field)}
                            for i, r in enumerate(rows_for_pid)
                            if r.get(api_field) is not None
                        ]
                        comparison_status, comparison_reason = _compare_api_fact(
                            api_field, api_values, fact, option_id
                        )
                        registry.save_reconciliation(
                            run_id,
                            None,
                            pid,
                            option_id,
                            download["sha256"],
                            api_field,
                            api_values,
                            fact.get("value"),
                            comparison_status,
                            {
                                "reason": comparison_reason,
                                "source_page": page.get("page_number"),
                                "source_element_id": element.get("element_id"),
                                "mapping_evidence": mapping_evidence,
                                "normalization": "exact text/date only; no currency conversion",
                                "row_to_option_inference": "not_performed",
                            },
                        )
        if correction_pids and pid in correction_pids and pid not in uncertain_correction_pids:
            latest_pages = latest_correction_pages_by_pid.get(pid, set())
            latest_correction_docs = [
                d
                for d in current_docs
                if d.get("source_type") == "correction"
                and _canonical_page_url(d.get("source_page") or "") in latest_pages
                and d.get("candidate_role") in {"main_notice", "correction_notice", "unknown", ""}
            ]
            if not latest_correction_docs:
                issue = {
                    "entity_type": "correction_pdf",
                    "entity_id": pid,
                    "reason": "최신으로 연결된 정정 페이지에서 검증된 공고 PDF를 찾지 못했습니다. 이전 원본/정정본은 이력으로 남기고 현재 검색 대상으로 승격하지 않았습니다.",
                    "latest_correction_pages": sorted(latest_pages),
                }
                report["issues"].append(issue)
                registry.add_issue(run_id, "correction_pdf", pid, issue, severity="error")
    report["mappings"] = []
    for entries in mapping_by_hash.values():
        if not entries:
            continue
        mapping = entries[-1]
        mapping["source_observations"] = [
            {
                key: item.get(key)
                for key in (
                    "source_page",
                    "file_url",
                    "source_type",
                    "candidate_role",
                    "revision_type",
                    "mapping_reason",
                )
            }
            for item in entries
        ]
        report["mappings"].append(mapping)
    from notice_review import apply_reviews
    unavailable = {
        str(issue["entity_id"])
        for issue in report["issues"]
        if issue.get("entity_type") == "correction_pdf"
    }
    cancelled = (
        apply_reviews(
            registry,
            run_id,
            report,
            confirmed_api_superseded | unavailable | portal_review | portal_cancelled,
            correction_pids,
        )
        | portal_cancelled
    )
    # 연결된 공고별로 검색용 행을 만들고 원본과 파싱 이력은 유지합니다.
    report["api_pdf_option_matches"] = []  # 과거 진단 자료와 호환되는 빈 필드
    persisted_rows = registry.rows_for_run(run_id)
    valid_rows = [
        {
            "row_index": item["row_index"],
            "row_id": item["row_id"],
            "pblanc_id": str(item.get("pblanc_id") or ""),
            "row": item["row"],
        }
        for item in persisted_rows
        if item.get("row_status") == "valid" and str(item.get("pblanc_id")) not in cancelled
    ]
    # 과거 진단 형식과의 호환용 빈 필드
    mapping_states = (
        {"current", "provisional", "review"} if use_pdf_led_search else {"current", "provisional"}
    )
    current_mappings = [
        m
        for m in report["mappings"]
        if m.get("current_status") in mapping_states
        and m.get("link_status") in {"confirmed", "shared_source"}
    ]
    parent = {pid: pid for pid in {x["pblanc_id"] for x in valid_rows if x["pblanc_id"]}}

    # 연결된 공고 그룹의 대표 ID 탐색
    def find_pid(pid):
        parent.setdefault(pid, pid)
        while parent[pid] != pid:
            parent[pid] = parent[parent[pid]]
            pid = parent[pid]
        return pid

    # 관련 공고를 한 그룹으로 연결
    def union_pid(left, right):
        if not left or not right:
            return
        a, b = find_pid(str(left)), find_pid(str(right))
        if a != b:
            parent[max(a, b)] = min(a, b)
    for url_item in report.get("url_inventory", []):
        members = [str(x) for x in url_item.get("pblanc_ids", []) if str(x)]
        for other in members[1:]:
            union_pid(members[0], other)
    for relation in report.get("correction_relations", []):
        members = [str(x) for x in relation.get("pblanc_ids", []) if str(x)]
        for other in members[1:]:
            union_pid(members[0], other)
    for relation in api_revision_relations:
        union_pid(relation.get("current_pblanc_id"), relation.get("predecessor_pblanc_id"))
    family_pids = {}
    for pid in list(parent):
        family_pids.setdefault(find_pid(pid), set()).add(pid)
    family_rows = {root_pid: [] for root_pid in family_pids}
    for row in valid_rows:
        family_rows.setdefault(find_pid(row["pblanc_id"]), []).append(row)
    docs_by_family = {root_pid: [] for root_pid in family_pids}
    docs_by_pid = {}
    for mapping in current_mappings:
        pid = str(mapping.get("pblancId") or "")
        digest = str(mapping.get("sha256") or "")
        if not pid or not digest or digest not in pages_by_hash:
            continue
        root_pid = find_pid(pid)
        pages = pages_by_hash.get(digest, [])
        page_check = report["page_count_checks"].get("sha256:" + digest, {})
        # 검토 중인 PDF는 잠정 후보로만 남기고 구버전은 현재 검색에서 제외합니다.
        doc_id = "sha256:" + digest
        page_check = report["page_count_checks"].get(doc_id, {})
        page_count = next(
            (int(d.get("page_count") or 0) for d in downloads if d.get("sha256") == digest), 0
        )
        page_numbers = {
            int(p.get("page_number")) for p in pages if p.get("page_number") is not None
        }
        complete = bool(
            page_count
            and page_numbers == set(range(1, page_count + 1))
            and page_check.get("index_eligible")
        )
        if "allowed_pages" in mapping:
            approved = set(mapping["allowed_pages"])
            pages = [p for p in pages if int(p["page_number"]) in approved]
        source_urls = sorted(
            {
                str(s.get("source_page") or "")
                for s in mapping.get("source_observations", [])
                if s.get("source_page")
            }
        )
        existing = next((d for d in docs_by_family[root_pid] if d["sha256"] == digest), None)
        if existing:
            existing["pblanc_ids"].add(pid)
            existing["source_urls"] = sorted(set(existing["source_urls"]) | set(source_urls))
            existing["complete"] = existing["complete"] and complete
            existing["provisional"] = (
                existing.get("provisional", False) or mapping.get("current_status") != "current"
            )
            existing["shared_source"] = (
                existing.get("shared_source", False)
                or mapping.get("link_status") == "shared_source"
            )
        else:
            docs_by_family.setdefault(root_pid, []).append(
                {
                    "sha256": digest,
                    "document_id": doc_id,
                    "file_name": mapping.get("file_name"),
                    "pages": pages,
                    "source_urls": source_urls,
                    "pblanc_ids": {pid},
                    "complete": complete,
                    "provisional": mapping.get("current_status") != "current",
                }
            )
            docs_by_family[root_pid][-1]["shared_source"] = (
                mapping.get("link_status") == "shared_source"
            )
        docs_by_pid.setdefault(pid, set()).add(digest)
    page_evidence_by_family = {root_pid: [] for root_pid in family_pids}
    for page_key, entry in visited.items():
        entry_pids = set(map(str, entry.get("pblanc_ids", [])))
        roots = {find_pid(pid) for pid in entry_pids if pid in parent}
        result = entry.get("result") or {}
        for root_pid in roots:
            page_evidence_by_family.setdefault(root_pid, []).append(
                {
                    "url": entry.get("url"),
                    "page_kind": entry.get("kind"),
                    "pblanc_ids": sorted(entry_pids & family_pids.get(root_pid, set())),
                    "title": result.get("page_title"),
                    "page_text": str(result.get("page_text") or "")[:12000],
                    "page_text_truncated": len(str(result.get("page_text") or "")) > 12000,
                    "attachments": [
                        {
                            k: x.get(k)
                            for k in (
                                "file_name",
                                "file_url",
                                "url",
                                "label",
                                "context_text",
                                "candidate_role",
                                "revision_type",
                            )
                        }
                        for x in (result.get("attachments") or [])
                        if isinstance(x, dict)
                    ],
                    "correction_links": [
                        {k: x.get(k) for k in ("url", "label", "text", "evidence", "source_page")}
                        for x in (result.get("correction_links") or [])
                        if isinstance(x, dict)
                    ],
                    "uncertainty": result.get("uncertainty"),
                }
            )
    curated = []
    canonical_failures = []
    if use_pdf_led_search:
        from notice_field_search import build_pdf_search_offers, targeted_context
        for root_pid, pid_set in sorted(family_pids.items(), key=lambda x: sorted(x[1])):
            scope_id = (
                "scope:" + hashlib.sha256("|".join(sorted(pid_set)).encode()).hexdigest()[:20]
            )
            scope_rows = family_rows.get(root_pid, [])
            docs = docs_by_family.get(root_pid, [])
            projected = build_pdf_search_offers(scope_rows, docs, scope_id, run_id)
            # 다운로드 기록의 문서 ID로 페이지 검사를 찾습니다.
            if (
                allow_targeted_reconciliation
                and gemini_api_key
                and not gemini_page_service_state.get("budget_exhausted")
                and not gemini_page_service_state.get("blocked")
                and not any(o.get("search_eligible") for o in projected)
            ):
                context = targeted_context(scope_rows, docs)
                if context:
                    selected_rows, selected_docs = context
                    try:
                        fingerprint = canonicalization_fingerprint(
                            selected_rows, selected_docs, [], gemini_model
                        )
                        cached = registry.cached_canonicalization(fingerprint)
                        if cached:
                            response = remap_cached_response(
                                cached["response"], cached["row_map"], selected_rows
                            )
                        else:
                            response = call_gemini_canonicalizer(
                                gemini_api_key,
                                gemini_model,
                                selected_rows,
                                selected_docs,
                                [],
                                usage_callback=record_gemini_usage,
                            )
                            row_map = {
                                str(
                                    r["row_id"]
                                ): f"{r.get('row_index')}:{hashlib.sha256(json.dumps(r.get('row') or {},ensure_ascii=False,sort_keys=True,default=str).encode()).hexdigest()}"
                                for r in selected_rows
                            }
                            registry.save_canonicalization_cache(
                                fingerprint, gemini_model, response, row_map
                            )
                        proposals, issues = validate_canonical_proposals(
                            response, selected_rows, selected_docs, scope_id, run_id, gemini_model
                        )
                        for offer in proposals:
                            pdf_fields = [
                                f
                                for f in offer.get("fields", [])
                                if f.get("source_type") == "pdf"
                                and f.get("validation_status") == "verified"
                                and f.get("confidence") == "explicit"
                            ]
                            region_fields = [
                                f
                                for f in offer.get("fields", [])
                                if f.get("field_name") == "brtcNm"
                                and f.get("validation_status") == "verified"
                            ]
                            if (
                                not offer.get("search_eligible")
                                or not pdf_fields
                                or not region_fields
                            ):
                                continue
                            pids = set(offer.get("pblanc_ids") or [])
                            hashes = {f.get("sha256") for f in pdf_fields if f.get("sha256")}
                            offer["documents"] = [
                                {
                                    "sha256": d["sha256"],
                                    "pblanc_id": pid,
                                    "relation_status": (
                                        "provisional" if d.get("provisional") else "current"
                                    ),
                                }
                                for d in docs
                                if d["sha256"] in hashes
                                for pid in pids & set(d.get("pblanc_ids", []))
                            ]
                            if offer["documents"]:
                                offer["validation_json"]["targeted_model_review"] = True
                                offer["validation_json"]["projection"] = "pdf_led_v1"
                                projected.append(offer)
                        canonical_failures.extend({"scope_id": scope_id, **x} for x in issues)
                    except Exception as exc:
                        canonical_failures.append(
                            {
                                "scope_id": scope_id,
                                "type": "targeted_review_failed",
                                "reason": f"{type(exc).__name__}: {exc}",
                            }
                        )
                else:
                    canonical_failures.append(
                        {
                            "scope_id": scope_id,
                            "type": "targeted_review_skipped",
                            "reason": "연결·페이지 범위·입력 크기를 안전하게 제한할 수 없어 추가 요청을 생략했습니다.",
                        }
                    )
            covered = {
                str(s.get("row_id"))
                for o in projected
                for s in o.get("sources", [])
                if s.get("row_id")
            }
            review_by_raw = {}
            for row in scope_rows:
                if str(row["row_id"]) not in covered:
                    raw_key = json.dumps(
                        row.get("row") or {}, ensure_ascii=False, sort_keys=True, default=str
                    )
                    if raw_key in review_by_raw:
                        review_by_raw[raw_key]["sources"].append(
                            {
                                "source_type": "api_row",
                                "source_ref_id": "api:" + str(row["row_id"]),
                                "row_id": row["row_id"],
                                "validation_status": "verified",
                                "source_json": {"row_index": row.get("row_index")},
                            }
                        )
                        continue
                    review = fallback_api_offer(
                        row,
                        scope_id,
                        run_id,
                        "PDF 선택지와의 연결을 확인하지 못했습니다. API 원본은 검토용으로 보존합니다.",
                    )
                    review["validation_json"].update(projection="pdf_led_v1", api_only_review=True)
                    review_by_raw[raw_key] = review
                    projected.append(review)
            curated.extend(projected)
        progress("metadata", "PDF 근거 기반 검색 행과 필드별 미확인 상태를 정리했습니다.", 1, 1)
    family_items = sorted(family_pids.items(), key=lambda x: sorted(x[1]))
    progress(
        "metadata",
        "이번 실행의 API 원본과 현재 PDF 근거로 SQLite 검색용 행을 정리합니다. 이전 실행 비교는 SQLite에 따로 기록합니다.",
        0,
        max(1, len(family_items)),
    )
    for family_index, (root_pid, pid_set) in enumerate(
        [] if use_pdf_led_search else family_items, 1
    ):
        scope_pids = sorted(pid_set)
        scope_id = "scope:" + hashlib.sha256("|".join(scope_pids).encode()).hexdigest()[:20]
        scope_rows = family_rows.get(root_pid, [])
        all_scope_docs = docs_by_family.get(root_pid, [])
        scope_docs = [d for d in all_scope_docs if d.get("complete")]
        status_reason = None
        response = None
        if not scope_docs:
            status_reason = (
                "현재본으로 검증·파싱된 PDF가 연결되지 않아 API 원본을 검토 대기 상태로 보존합니다."
            )
        elif not scope_rows:
            status_reason = "이 URL 묶음에 연결된 유효 API 원본 행이 없습니다."
        try:
            if status_reason is None:
                fingerprint = canonicalization_fingerprint(
                    scope_rows, scope_docs, page_evidence_by_family.get(root_pid, []), gemini_model
                )
                cached = registry.cached_canonicalization(fingerprint)
                if cached:
                    response = remap_cached_response(
                        cached["response"], cached["row_map"], scope_rows
                    )
                    report.setdefault("canonicalization_cache_hits", 0)
                    report["canonicalization_cache_hits"] += 1
                    progress(
                        "metadata",
                        f"공고 묶음 {family_index}/{len(family_items)} · 저장된 API/PDF 정리 결과 재사용 · Gemini 생략",
                        family_index,
                        max(1, len(family_items)),
                        scope_id=scope_id,
                        cache_hit=True,
                    )
                elif (
                    direct_response := deterministic_canonical_proposal(scope_rows, scope_docs)
                ) is not None:
                    response = direct_response
                    report["deterministic_canonicalizations"] = (
                        report.get("deterministic_canonicalizations", 0) + 1
                    )
                elif not gemini_api_key:
                    status_reason = (
                        "저장된 대조 결과가 없고 자동 대조 근거가 부족해 검토 대기로 남겼습니다."
                    )
                    raise ValueError(status_reason)
                else:
                    progress(
                        "metadata",
                        f"공고 묶음 {family_index}/{len(family_items)} · 현재 API {len(scope_rows)}행/PDF {len(scope_docs)}개를 Gemini에 요청합니다",
                        family_index - 1,
                        max(1, len(family_items)),
                        scope_id=scope_id,
                    )
                    response = call_gemini_canonicalizer(
                        gemini_api_key,
                        gemini_model,
                        scope_rows,
                        scope_docs,
                        page_evidence_by_family.get(root_pid, []),
                        usage_callback=record_gemini_usage,
                    )
                    row_map = {
                        str(
                            r["row_id"]
                        ): f"{r.get('row_index')}:{hashlib.sha256(json.dumps(r.get('row') or {},ensure_ascii=False,sort_keys=True,default=str).encode()).hexdigest()}"
                        for r in scope_rows
                    }
                    registry.save_canonicalization_cache(
                        fingerprint, gemini_model, response, row_map
                    )
                proposals, validation_issues = validate_canonical_proposals(
                    response, scope_rows, scope_docs, scope_id, run_id, gemini_model
                )
                curated.extend(proposals)
                canonical_failures.extend({"scope_id": scope_id, **x} for x in validation_issues)
                # 추가 검토는 선택 사항이며 긴 표를 임의로 자르거나 문서 전체를 전송하지 않습니다.
                covered_rows = {
                    str(x.get("source_api_row_id"))
                    for offer in proposals
                    for x in offer.get("fields", [])
                    if x.get("source_api_row_id")
                }
                covered_rows.update(
                    str(s.get("row_id"))
                    for offer in proposals
                    for s in offer.get("sources", [])
                    if s.get("row_id")
                )
                for row in scope_rows:
                    if str(row["row_id"]) not in covered_rows:
                        curated.append(
                            fallback_api_offer(
                                row,
                                scope_id,
                                run_id,
                                "Gemini 응답에서 이 API 원본 행을 다루지 않아 자동 필터에서 제외했습니다.",
                            )
                        )
                        canonical_failures.append(
                            {
                                "scope_id": scope_id,
                                "type": "uncovered_api_row",
                                "row_id": row["row_id"],
                            }
                        )
                refs = build_source_refs([], scope_docs)
                covered_refs = {
                    str(ref)
                    for offer in proposals
                    for ref in offer.get("proposal_json", {}).get("source_ref_ids", [])
                }
                covered_refs.update(
                    str(ref)
                    for offer in proposals
                    for field in offer.get("fields", [])
                    for ref in field.get("source_ref_ids", [])
                )
                expected_refs = {
                    ref
                    for ref, data in refs.items()
                    if ref.startswith(("pdf_option:", "pdf_fact:"))
                    and (ref.startswith("pdf_option:") or data.get("filter_key"))
                }
                missing_refs = expected_refs - covered_refs
                if missing_refs:
                    for fallback in fallback_pdf_offers(
                        scope_docs,
                        scope_id,
                        run_id,
                        "Gemini 응답에서 이 PDF 추출 근거를 다루지 않아 자동 필터에서 제외했습니다.",
                    ):
                        fallback_refs = {
                            s.get("source_ref_id") for s in fallback.get("sources", [])
                        }
                        if fallback_refs & missing_refs:
                            curated.append(fallback)
                    canonical_failures.extend(
                        {
                            "scope_id": scope_id,
                            "type": "uncovered_pdf_evidence",
                            "source_ref_id": ref,
                        }
                        for ref in sorted(missing_refs)
                    )
            else:
                for row in scope_rows:
                    curated.append(fallback_api_offer(row, scope_id, run_id, status_reason))
                for fallback in fallback_pdf_offers(
                    scope_docs, scope_id, run_id, status_reason or "대조 미완료"
                ):
                    curated.append(fallback)
                canonical_failures.append(
                    {"scope_id": scope_id, "type": "scope_not_reconciled", "reason": status_reason}
                )
        except Exception as exc:
            reason = f"{type(exc).__name__}: {exc}"
            canonical_failures.append(
                {
                    "scope_id": scope_id,
                    "type": (
                        "canonicalization_unresolved"
                        if not gemini_api_key
                        else "gemini_canonicalization_failed"
                    ),
                    "reason": reason,
                }
            )
            registry.add_issue(
                run_id, "canonicalization", scope_id, canonical_failures[-1], severity="error"
            )
            for row in scope_rows:
                curated.append(fallback_api_offer(row, scope_id, run_id, reason))
            for fallback in fallback_pdf_offers(scope_docs, scope_id, run_id, reason):
                curated.append(fallback)
        # 대응하지 못한 API 행과 PDF 선택지도 보존합니다.
        scope_complete = bool(scope_docs) and all(d.get("complete") for d in scope_docs)
        scope_correction_uncertain = bool(set(scope_pids) & uncertain_correction_pids)
        for offer in curated:
            if offer.get("scope_id") != scope_id:
                continue
            referenced_hashes = {
                str(f.get("sha256")) for f in offer.get("fields", []) if f.get("sha256")
            }
            referenced_hashes.update(
                str(s.get("sha256")) for s in offer.get("sources", []) if s.get("sha256")
            )
            if not referenced_hashes:
                referenced_hashes = {d["sha256"] for d in scope_docs}
            doc_links = []
            for document in scope_docs:
                if document["sha256"] not in referenced_hashes:
                    continue
                for pid in sorted(set(offer.get("pblanc_ids", [])) & document["pblanc_ids"]):
                    doc_links.append(
                        {
                            "sha256": document["sha256"],
                            "pblanc_id": pid,
                            "relation_status": (
                                "provisional" if document.get("provisional") else "current"
                            ),
                        }
                    )
            offer["documents"] = doc_links
            if scope_correction_uncertain and doc_links:
                offer.setdefault("validation_json", {})["correction_check_uncertain"] = True
            if offer.get("search_eligible") and (not scope_complete or not doc_links):
                offer["status"] = "needs_review"
                offer["search_eligible"] = False
                offer.setdefault("validation_json", {})["scope_complete"] = scope_complete
                offer["validation_json"]["correction_check_uncertain"] = scope_correction_uncertain
                offer["validation_json"]["current_document_links"] = bool(doc_links)
    # 일부만 파싱됐거나 정정 확인이 끝나지 않으면 관련 그룹을 기본 검색에서 제외합니다.
    for offer in curated:
        for m in report["mappings"]:
            if (
                m.get("revision_scope") == "partial"
                and m.get("current_status") == "current"
                and m["pblancId"] in offer.get("pblanc_ids", [])
                and offer.get("search_eligible")
            ):
                links = offer.setdefault("documents", [])
                if not any(
                    d.get("sha256") == m["sha256"] and d.get("pblanc_id") == m["pblancId"]
                    for d in links
                ):
                    links.append(
                        {
                            "pblanc_id": m["pblancId"],
                            "sha256": m["sha256"],
                            "relation_status": "current",
                        }
                    )
    # 승인된 보충 문서를 모두 포함하고 문서 간 금액 행은 섞지 않습니다.
    registry.save_canonical_offers(run_id, curated)
    report["canonical_offers"] = {
        "total": len(curated),
        "ready_for_filter": sum(1 for x in curated if x.get("search_eligible")),
        "needs_review": sum(1 for x in curated if x.get("status") == "needs_review"),
        "unresolved": sum(1 for x in curated if x.get("status") == "unresolved"),
        "scope_count": len(family_items),
        "cache_hits": report.get("canonicalization_cache_hits", 0),
        "validation_issues": len(canonical_failures),
    }
    report["canonicalization_issues"] = canonical_failures
    for issue in canonical_failures:
        registry.add_issue(
            run_id,
            "canonical_offer",
            issue.get("scope_id"),
            issue,
            severity=(
                "warning" if issue.get("type") != "gemini_canonicalization_failed" else "error"
            ),
        )
    stored_metadata_candidates = registry.rebuild_metadata_candidates(run_id)
    report["metadata_candidate_count"] = len(stored_metadata_candidates)
    progress(
        "metadata",
        f"SQLite 파생 검색 행 {report['canonical_offers']['ready_for_filter']:,}개 확정 · {report['canonical_offers']['needs_review']:,}개 검토 대기",
        len(family_items),
        max(1, len(family_items)),
        canonical_offers=report["canonical_offers"],
    )
    report["documents"] = [
        {
            **download,
            "parsed_pages": report["page_count_checks"]
            .get(download["document_id"], {})
            .get("parsed_page_count", 0),
            "physical_deduplicated": sum(
                1 for other in downloads if other["sha256"] == download["sha256"]
            )
            > 1,
        }
        for digest, download in unique_downloads.items()
    ]
    for pid, notice in notices.items():
        p_urls = [u for u in page_sources.values() if pid in u["pblanc_ids"]]
        inspected_count = sum(1 for entry in visited.values() if pid in entry.get("pblanc_ids", []))
        failed_count = sum(
            1
            for entry in visited.values()
            if pid in entry.get("pblanc_ids", []) and entry.get("error")
        )
        report["notices"].append(
            {
                "pblancId": pid,
                "display_name": (notice["rows"][0].get("pblancNm") if notice["rows"] else None),
                "source_row_count": len(notice["rows"]),
                "api_url_count": len(p_urls),
                "pages_checked": inspected_count,
                "inspection_status": (
                    "failed_or_unconfirmed"
                    if failed_count
                    else "checked" if inspected_count else "no_api_page_url"
                ),
                "document_count": len({d["sha256"] for d in downloads if pid in d["pblanc_ids"]}),
                "has_correction_page": pid in correction_pids,
            }
        )
    # 원본과 파생 행의 분리·병합·미해결 관계를 보고서에서 추적할 수 있게 합니다.
    lifecycle = {
        "status": "not_updated_incomplete_or_non_nationwide_snapshot",
        "seen_in_run": len(notices),
        "missing_from_same_scope_snapshot": 0,
    }
    current_ids = {
        str(row.get("pblancId")) for row in rows if isinstance(row, dict) and row.get("pblancId")
    }
    missing_previous = (
        sorted(prior_notice_ids - current_ids) if same_scope and snapshot_complete else []
    )
    api_comparison = registry.compare_api_runs(prior_run, run_id, snapshot_complete)
    registry.save_api_snapshot_delta(
        run_id, prior_run, same_scope, snapshot_complete, api_comparison
    )
    report["snapshot_delta"] = {
        "same_request_scope_as_previous_complete_snapshot": same_scope,
        "previous_complete_run_id": prior_run,
        "is_nationwide_scope": is_nationwide_scope,
        "snapshot_complete": snapshot_complete,
        "new_row_versions": sum(
            1 for x in registry.rows_for_run(run_id) if x["change_type"] == "new"
        ),
        "unchanged_row_versions": sum(
            1 for x in registry.rows_for_run(run_id) if x["change_type"] == "unchanged"
        ),
        "notice_ids_missing_from_this_snapshot": missing_previous,
        "lifecycle_updated": lifecycle,
        "api_row_comparison": api_comparison,
        "historical_data_retained_in_same_sqlite_database": True,
    }
    if not snapshot_complete:
        incomplete_issue = {
            "type": "api_snapshot_incomplete",
            "reported_total": expected_api_rows,
            "fetched_rows": len(rows),
            "is_nationwide_scope": is_nationwide_scope,
            "meaning": "행은 저장·검토하지만 전국 스냅샷의 부재/누락 결론이나 전역 수명주기 갱신에는 사용하지 않습니다.",
        }
        report["issues"].append(incomplete_issue)
        registry.add_issue(run_id, "api_snapshot", run_id, incomplete_issue, severity="warning")
    # 시간이 오래 걸리는 처리가 완료된 후 공고 상태를 갱신합니다.
    superseded = []
    for relation in api_revision_relations:
        current_id = relation["current_pblanc_id"]
        current_row = relation["source_row"]
        observed_url = str(current_row.get("url") or "")
        registry.save_correction_relation(
            run_id,
            current_id,
            relation["predecessor_pblanc_id"],
            observed_url or None,
            observed_url or None,
            "api_before_pblanc_id",
            "unknown",
            "new_notice_candidate",
            {"status_text": relation["status_text"], "api_row": current_row},
        )
    for row in rows:
        if not isinstance(row, dict):
            continue
        before = str(row.get("beforePblancId") or "").strip()
        pid = str(row.get("pblancId") or "").strip()
        status_text = str(row.get("sttusNm") or "")
        if (
            before
            and before != pid
            and any(term in status_text for term in ("정정", "변경", "수정"))
        ):
            superseded.append({"predecessor_pblanc_id": before, "current_pblanc_id": pid})
    if superseded and snapshot_complete:
        report["superseded_notice_relations"] = superseded
    # 교체된 공고는 이력에 보관하고 기본 검색에서 제외합니다.
    resolved_pairs = {
        (str(d["pblanc_id"]), d["sha256"])
        for offer in curated
        if offer.get("search_eligible")
        for d in offer.get("documents", [])
        if d.get("relation_status") == "current" and d.get("pblanc_id") and d.get("sha256")
    }
    eligible_hashes = {
        m["sha256"]
        for m in report["mappings"]
        if m["current_status"] == "current"
        and m["sha256"] in indexable_hashes
        and (
            m["link_status"] == "confirmed"
            or (
                m["link_status"] == "shared_source"
                and (not use_pdf_led_search or (str(m["pblancId"]), m["sha256"]) in resolved_pairs)
            )
        )
    }
    pages_to_index = [
        {"document_id": "sha256:" + digest, "pages": pages_by_hash[digest]}
        for digest in sorted(eligible_hashes)
        if digest in pages_by_hash
    ]
    chroma_backend = "colab_l4" if colab_index_url else "windows_local"
    if recovery_run_id and not recovery_index:
        prior = next(
            (r["summary"] for r in registry.list_runs(500) if r["run_id"] == recovery_run_id), {}
        )
        chroma_backend = prior.get("chroma_location") or "unknown"
        report["chroma"] = {
            "status": "not_attempted_recovery",
            "location": chroma_backend,
            "chunks": 0,
            "reused_chunks": 0,
        }
        progress("indexing", "복구 모드에서 임베딩·Chroma 색인은 실행하지 않았습니다.", 1, 1)
    elif pages_to_index:
        index_total_chunks = sum(
            len(chunks) for chunks in _pages_to_index_chunks(pages_to_index).values()
        )
        progress(
            "indexing",
            f"현재본 PDF {len(pages_to_index):,}개 · {index_total_chunks:,}개 청크를 Chroma에 색인합니다.",
            0,
            max(1, index_total_chunks),
        )
        index_metrics = {"reused_chunks": 0}

        # 검색 등록 진행 상황 전달
        def indexing_progress(event: dict) -> None:
            index_metrics["reused_chunks"] += int(event.get("reused_chunks") or 0)
            progress(
                "indexing",
                str(event.get("message") or "Chroma 색인 중"),
                int(event.get("current") or 0),
                int(event.get("total") or max(1, index_total_chunks)),
                document_id=event.get("document_id"),
                reused_chunks=event.get("reused_chunks", 0),
            )
        try:
            if colab_index_url:
                if not colab_index_token:
                    raise ValueError("Colab L4 색인 주소에는 Bearer 토큰이 필요합니다")
                report["chroma"] = {
                    "chunks": index_remote_colab(
                        pages_to_index,
                        colab_index_url,
                        colab_index_token,
                        progress_callback=indexing_progress,
                    ),
                    "location": "colab_l4",
                }
            else:
                report["chroma"] = {
                    "chunks": build_chroma(
                        pages_to_index, str(root / "chroma"), progress_callback=indexing_progress
                    ),
                    "location": "windows_local",
                }
            report["chroma"]["status"] = "ready"
            report["chroma"]["reused_chunks"] = index_metrics["reused_chunks"]
        except Exception as exc:
            report["chroma"] = {
                "status": "failed",
                "location": chroma_backend,
                "reused_chunks": index_metrics["reused_chunks"],
                "error": f"{type(exc).__name__}: {exc}",
            }
            report["issues"].append(
                {"entity_type": "chroma_index", "entity_id": run_id, **report["chroma"]}
            )
            registry.add_issue(run_id, "chroma_index", run_id, report["chroma"], severity="error")
        progress(
            "indexing",
            f"Chroma 색인 처리 완료 · 청크 {report.get('chroma',{}).get('chunks',0):,}개",
            index_total_chunks,
            max(1, index_total_chunks),
        )
    else:
        report["chroma"] = {
            "status": "not_attempted_no_indexable_pdfs",
            "location": chroma_backend,
            "chunks": 0,
            "reused_chunks": 0,
        }
        progress(
            "indexing", "현재 색인 가능한 완전한 PDF가 없어 Chroma를 변경하지 않았습니다.", 1, 1
        )
    report["totals"] = audit_totals(
        rows, notices, report["mappings"], report["documents"], expected_api_rows
    )
    report["totals"].update(
        {
            "unique_page_urls_inspected": len(page_sources),
            "pages_including_corrections_inspected": len(visited),
            "valid_pdf_download_observations": len(downloads),
            "unique_pdf_sha256": len(unique_downloads),
            "confirmed_notice_document_mappings": sum(
                1 for m in report["mappings"] if m["link_status"] == "confirmed"
            ),
            "shared_source_scope_unconfirmed_mappings": sum(
                1 for m in report["mappings"] if m["link_status"] == "shared_source"
            ),
            "unconfirmed_mapping_candidates": sum(
                1 for issue in report["issues"] if issue.get("entity_type") == "attachment_mapping"
            ),
            "cached_pdf_reuses": sum(1 for d in downloads if d.get("reused_cached_pdf")),
            "expired_or_missing_notice_data_retained": True,
            "api_rows_preserved": len(row_ids) == len(rows),
        }
    )
    report["totals"].update(registry.option_and_fact_counts(run_id))
    report["totals"].update(
        {
            "metadata_candidates": int(report.get("metadata_candidate_count", 0)),
            "canonical_offer_total": int((report.get("canonical_offers") or {}).get("total", 0)),
            "canonical_offer_ready_for_filter": int(
                (report.get("canonical_offers") or {}).get("ready_for_filter", 0)
            ),
            "canonical_offer_needs_review": int(
                (report.get("canonical_offers") or {}).get("needs_review", 0)
            ),
            "canonical_offer_unresolved": int(
                (report.get("canonical_offers") or {}).get("unresolved", 0)
            ),
            "canonicalization_cache_hits": int(
                (report.get("canonical_offers") or {}).get("cache_hits", 0)
            ),
            "canonicalization_validation_issues": int(
                (report.get("canonical_offers") or {}).get("validation_issues", 0)
            ),
            "api_pdf_option_matches": len(report.get("api_pdf_option_matches", [])),
            "confirmed_api_pdf_option_matches": sum(
                1
                for x in report.get("api_pdf_option_matches", [])
                if x.get("status") == "confirmed"
            ),
            "candidate_api_pdf_option_matches": sum(
                1
                for x in report.get("api_pdf_option_matches", [])
                if x.get("status") == "candidate"
            ),
            "api_pdf_metadata_failures": len(report.get("metadata_failures", [])),
        }
    )
    report["totals"]["confirmed_search_rows"] = sum(
        1
        for o in curated
        if o.get("search_eligible")
        and o.get("status") == "ready_for_filter"
        and not any(
            (o.get("validation_json") or {}).get(k)
            for k in ("correction_check_uncertain", "partial_parse", "api_only_review")
        )
        and any(d.get("relation_status") == "current" for d in o.get("documents", []))
    )
    report["totals"]["pdf_page_requests"] = gemini_page_service_state
    report["totals"]["unconfirmed_pages"] = len(report["page_failures"])
    report["totals"]["chroma_chunks"] = report.get("chroma", {}).get("chunks", 0)
    report["totals"]["chroma_reused_chunks"] = report.get("chroma", {}).get("reused_chunks", 0)
    report["totals"]["chroma_location"] = report.get("chroma", {}).get("location", chroma_backend)
    report["totals"]["chroma_status"] = report.get("chroma", {}).get("status", "unknown")
    known_usage = [
        item
        for item in report["gemini_usage"]
        if item.get("input_tokens") is not None or item.get("output_tokens") is not None
    ]
    priced_usage = [
        item for item in report["gemini_usage"] if item.get("estimated_cost_usd") is not None
    ]
    report["gemini_usage_summary"] = {
        "api_calls_recorded": len(report["gemini_usage"]),
        "calls_with_token_counts": len(known_usage),
        "calls_without_usage_metadata": len(report["gemini_usage"]) - len(known_usage),
        "input_tokens": sum(int(x.get("input_tokens") or 0) for x in known_usage),
        "cached_input_tokens": sum(int(x.get("cached_input_tokens") or 0) for x in known_usage),
        "tool_use_tokens": sum(int(x.get("tool_use_tokens") or 0) for x in known_usage),
        "output_tokens": sum(int(x.get("output_tokens") or 0) for x in known_usage),
        "thought_tokens": sum(int(x.get("thought_tokens") or 0) for x in known_usage),
        "reported_total_tokens": sum(int(x.get("total_tokens") or 0) for x in known_usage),
        "estimated_standard_paid_list_cost_usd": (
            sum(float(x["estimated_cost_usd"]) for x in priced_usage) if priced_usage else None
        ),
        "calls_with_estimated_cost": len(priced_usage),
        "cost_note": "Gemini 응답 usage 기준 추정치입니다. 무료 할당량, 할인/계약, 세금, 콘솔 반영 지연 및 비토큰 요금은 반영하지 않습니다.",
    }
    report["totals"].update(
        {
            "gemini_api_calls": len(report["gemini_usage"]),
            "gemini_input_tokens": report["gemini_usage_summary"]["input_tokens"],
            "gemini_output_tokens": report["gemini_usage_summary"]["output_tokens"],
            "gemini_estimated_cost_usd": report["gemini_usage_summary"][
                "estimated_standard_paid_list_cost_usd"
            ],
        }
    )
    report["audit_report_path"] = str(root / "audit_runs" / f"audit_report_{run_id}.json")
    canonical_review = bool(
        (report.get("canonical_offers") or {}).get("needs_review")
        or (report.get("canonical_offers") or {}).get("unresolved")
        or (report.get("canonical_offers") or {}).get("validation_issues")
    )
    final_status = (
        "review_required"
        if not snapshot_complete
        or canonical_review
        or report["issues"]
        or report["page_failures"]
        or report.get("download_failures")
        or report["totals"].get("status") == "review_required"
        else "complete"
    )
    progress(
        "complete",
        f"실행 완료 · {final_status} · API {len(rows):,}행 · PDF {len(unique_downloads):,}개",
        1,
        1,
        status=final_status,
        summary=report["totals"],
    )
    timing_end = time.monotonic()
    if active_timed_stage is not None:
        stage_durations[active_timed_stage] = stage_durations.get(active_timed_stage, 0.0) + max(
            0.0, timing_end - active_stage_started
        )
    elapsed_total = elapsed_offset + max(0.0, timing_end - pipeline_started)
    rounded_stages = {name: round(seconds, 2) for name, seconds in sorted(stage_durations.items())}
    report["timing"] = {
        "elapsed_seconds": round(elapsed_total, 2),
        "stage_durations_seconds": rounded_stages,
        "note": "API 조회부터 SQLite·PDF·Gemini·Chroma 저장까지의 앱 측정 시간입니다. Google API 처리·네트워크 대기 시간을 포함하며, 화면의 완료 표시 뒤 파일 저장에 드는 짧은 시간은 제외될 수 있습니다.",
    }
    report["totals"]["elapsed_seconds"] = round(elapsed_total, 2)
    report["totals"]["stage_durations_seconds"] = rounded_stages
    with registry.connect() as transaction:
        if snapshot_complete and is_nationwide_scope:
            report["snapshot_delta"]["lifecycle_updated"] = registry.update_lifecycle(
                run_id, rows, params, same_scope, transaction=transaction
            )
            if superseded:
                registry.mark_superseded(superseded, run_id, transaction=transaction)
        registry.finish_run(run_id, final_status, report["totals"], transaction=transaction)
        write_report(root, report)
    return report
