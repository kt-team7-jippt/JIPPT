"""공고별 검색 후보와 본문 근거를 다룹니다."""
from __future__ import annotations
import re
import math
from notice_metadata import TOPICS, METADATA_VERSION, question_topics, topics_for_text
CHUNK_VERSION = "scoped-v2"
# 두 환경에서 같은 텍스트를 만든 뒤 실제 토크나이저의 입력 한도를 확인합니다.
TEXT_BUDGET = 124
OVERLAP = 18
POOL = 24

# 문장과 표의 경계를 고려해 근거 분할
def split_passage(text: str) -> list[str]:
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if not text:
        return []
    header = re.match(r"\[[^\]\n]{1,36}\]\s*", text)
    prefix = header.group().rstrip() + " " if header else ""
    body = text[header.end() :] if header else text
    if not body:
        return [text[:TEXT_BUDGET]]
    width = TEXT_BUDGET - len(prefix)
    chunks = []
    # 절차 제목과 이어지는 시간·장소를 함께 보존합니다.
    # 현장신청 제목과 주소를 분리하면 검색 의도가 달라질 수 있습니다.
    markers = [
        m.start()
        for m in re.finditer(r"[\[【■]\s*(?:현장|인터넷|온라인|모바일)\s*(?:신청|접수|청약)", body)
    ]
    start = 0
    while start < len(body):
        end = min(len(body), start + width)
        boundary = next((n for n in markers if start + OVERLAP < n < end and n + width > end), None)
        if boundary is not None and end < len(body):
            part = body[start:boundary].strip()
            if part:
                chunks.append(prefix + part)
            start = boundary
            continue
        if end < len(body):
            # 셀이나 문장의 경계를 우선하며 끝부분을 중복 생성하지 않습니다.
            for sep in (" | ", "\n", ". ", " "):
                boundary = body.rfind(sep, start + width * 2 // 3, end)
                if boundary > start:
                    end = boundary + len(sep)
                    break
        part = body[start:end].strip()
        if part:
            chunks.append(prefix + part)
        if end >= len(body):
            break
        start = end - OVERLAP
    return chunks

# 모델 입력 길이 초과 검사
def verify_token_budget(model, texts):
    tokenizer = getattr(model, "tokenizer", None)
    limit = getattr(model, "max_seq_length", None)
    if tokenizer is None or not isinstance(limit, int) or limit <= 0:
        return  # 입력 한도가 명시되지 않은 인코더도 처리합니다.
    encoded = tokenizer(texts, add_special_tokens=True, truncation=False, padding=False)
    sizes = [len(ids) for ids in encoded["input_ids"]]
    if len(sizes) != len(texts) or any(size > limit for size in sizes):
        raise ValueError(
            f"청크의 토큰 수가 모델 한도({limit})를 넘거나 개수가 다릅니다. 기존 색인을 유지합니다."
        )
_INITIAL_QUESTION = re.compile(
    r"(?:신청|청약|접수)\s*(?:방법|절차|과정|기간|마감|장소|접수처|어디)|접수처|"
    r"어디(?:서|에서|에|로)\s*(?:신청|접수|청약)|현장\s*(?:신청|청약|접수)|어떻게\s*(?:신청|청약)"
)
_DOCUMENT_QUESTION = re.compile(
    r"서류\s*(?:제출|접수|심사)|제출\s*서류|구비\s*서류|마이데이터|mymy", re.I
)
_VENUE_QUESTION = re.compile(r"장소|접수처|어디|주소")
_INITIAL_HEADING = re.compile(
    r"신청\s*접수\s*[(（]\s*(?:온라인|현장|인터넷)|"
    r"(?:인터넷|온라인|모바일|PC|현장|방문|입주|청약)\s*(?:청약\s*)?"
    r"(?:신청|접수)\s*(?:방법|절차|장소|기간)|(?:청약|신청)\s*접수\s*(?:장소|방법|절차|기간)",
    re.I,
)
_INITIAL_STEP = re.compile(
    r"신청\s*접수|청약\s*(?:접수|신청)|(?:인터넷|온라인|현장|방문|모바일)\s*(?:신청|접수)|"
    r"신청\s*(?:방법|절차|장소)|(?:청약|신청|접수)처"
)
_DOCUMENT_STEP = re.compile(
    r"마이데이터|mymy|행정정보\s*제공\s*요구서|서류\s*(?:제출|접수)|"
    r"청약\s*결과\s*확인|계약\s*체결|전자계약|기한\s*내\s*미제출",
    re.I,
)
_VENUE_DETAIL = re.compile(
    r"고객\s*상담실|행정\s*복지센터|주민센터|주택전시관|현장\s*접수센터|"
    r"(?:접수|신청)\s*(?:장소|처)\s*[:：]\s*\S|\d+\s*층\s*\d+\s*호|청약플러스|https?://apply\."
)

# 신청 절차와 접수 장소 관련 구절에 우선순위 부여
def application_priority(text: str, *, wants_venue: bool) -> int:
    text = " ".join(text.split())
    heading = bool(_INITIAL_HEADING.search(text))
    initial = heading or bool(_INITIAL_STEP.search(text))
    venue = bool(_VENUE_DETAIL.search(text))
    if _DOCUMENT_STEP.search(text) and not (
        heading or (initial and venue and "현장신청" in text.replace(" ", ""))
    ):
        return -1
    if not initial:
        return 0
    in_person = bool(re.search(r"현장\s*(?:접수|신청|청약)", text))
    return (
        (3 if heading else 1)
        + (3 if wants_venue and venue else 0)
        + (4 if wants_venue and venue and in_person else 0)
    )
# 주제별 검색과 재정렬은 기존 의도 분석 모듈을 참고했습니다.
_TOPICS = {
    "eligibility": (
        r"자격|신청\s*대상",
        r"신청\s*자격|입주\s*자격|무주택|자격\s*요건|혼인\s*기간|공급\s*대상",
    ),
    "documents": (
        r"서류|구비",
        r"제출\s*서류|구비\s*서류|신청\s*서류|주민등록|가족관계증명서|혼인관계증명서",
    ),
    "income": (r"소득", r"월평균\s*소득|소득\s*기준|도시근로자|소득\s*요건|소득\s*금액"),
    "contract": (r"계약", r"계약\s*체결|전자계약|계약금|계약\s*절차"),
}

# 여러 질문 항목이 포함되도록 후보 재정렬
def diversify(hits, topics, k):
    pending = []
    for rank, hit in enumerate(hits, 1):
        scores = {
            name: min(3, len(set(re.findall(_TOPICS[name][1], hit["text"])))) for name in topics
        }
        pending.append((rank, hit, scores))
    covered = set()
    out = []
    while pending and len(out) < k:

        # 후보의 관련도 점수 계산
        def score(row):
            rank, hit, scores = row
            return (
                1 / rank**0.5
                + 0.30 * sum(scores.values())
                + 0.35 * sum(n > 0 and topic not in covered for topic, n in scores.items())
            )
        best = max(pending, key=score)
        rank, hit, scores = best
        out.append(dict(hit, vector_rank=rank, intent_scores=scores))
        covered.update(name for name, n in scores.items() if n)
        pending.remove(best)
    return out

# 검색 조건을 논리 연산자로 결합
def _join(operator, clauses):
    return clauses[0] if len(clauses) == 1 else {operator: clauses}

# 허용된 문서와 페이지로 검색 범위 제한
def search_where(document_ids, document_rules):
    rules = document_rules or {}
    free = [doc for doc in document_ids if doc not in rules]
    choices = [{"document_id": {"$in": free}}] if free else []
    for did in document_ids:
        if did not in rules:
            continue
        rule = rules[did]
        conditions = [{"document_id": did}]
        if "allowed_pages" in rule:
            pages = rule["allowed_pages"]
            if not pages:
                continue
            conditions.append({"page_number": {"$in": pages}})
        if rule.get("restricted_options"):
            conditions.append({"chunk_version": CHUNK_VERSION})
            scopes = [{"evidence_scope": "common"}]
            options = rule.get("option_ids") or []
            if options:
                scopes.append(
                    {"$and": [{"evidence_scope": "option"}, {"option_id": {"$in": options}}]}
                )
            conditions.append(_join("$or", scopes))
        choices.append(_join("$and", conditions))
    return _join("$or", choices) if choices else None

# 검색 결과가 허용된 범위에 있는지 재검사
def allowed_hit(metadata, document_ids, document_rules):
    did = metadata.get("document_id")
    if did not in document_ids:
        return False
    rule = (document_rules or {}).get(did, {})
    if "allowed_pages" in rule and metadata.get("page_number") not in (rule["allowed_pages"] or []):
        return False
    if not rule.get("restricted_options"):
        return True
    if metadata.get("chunk_version") != CHUNK_VERSION:
        return False
    if metadata.get("evidence_scope") == "common":
        return not metadata.get("option_id")
    return (
        metadata.get("evidence_scope") == "option"
        and bool(metadata.get("option_id"))
        and metadata["option_id"] in (rule.get("option_ids") or [])
    )

def detail_intent(query):
    """질문 전체를 좁은 일정·신청 절차 질문으로 분류합니다."""
    q = str(query).split("현재 질문:")[-1].strip()
    if re.search(r"자격|소득|자산|서류|보증금|월세|임대료|계약금", q):
        return None
    if re.search(r"입\s*주\s*(?:시기|일정|예정|날짜|일|기간|가능)|언제\s*입주|입주.*언제", q):
        return "move_in"
    if re.search(r"(?:신청|청약|접수)\s*(?:절차|방법|과정)|어떻게\s*(?:신청|청약|접수)", q):
        return "application"
    return None

def detail_priority(text, intent):
    if intent == "move_in":
        if re.search(r"입\s*주\s*(?:예정|시기|일정|일자|시작|개시|기간|기한|가능)|입주자\s*입주|move_in_date", text, re.I):
            return 5 if re.search(r"\d{4}|\d{1,2}\s*월|추후|별도\s*안내", text) else 3
        return 0
    if intent == "application":
        if re.search(r"신청\s*자격|입주\s*자격|개인정보|서류\s*제출|제출\s*서류", text) and "→" not in text:
            return 0
        if "→" in text and re.search(r"신청|접수|청약|자격확인|선정|계약", text):
            return 6
        if re.search(r"신청\s*(?:방법|절차)|청약\s*(?:방법|절차)|인터넷\s*청약|현장\s*접수|입주\s*신청|apply\.lh", text, re.I):
            return 4
        if re.search(r"자격\s*확인|대상자\s*선정|계약\s*체결", text):
            return 2
    return 0

def detail_candidates(collection, where, docs, rules, intent, limit):
    """현재 공고 범위의 색인을 페이지 단위로 읽어 날짜·절차 근거를 보완합니다."""
    if not intent or not hasattr(collection, "get"):
        return []
    candidates = []
    offset = 0
    # 매우 큰 공고에서 무한 조회하지 않도록 상한을 둡니다.
    while offset < 12000:
        batch = collection.get(where=where, limit=500, offset=offset, include=["documents", "metadatas"])
        texts, metas = batch.get("documents") or [], batch.get("metadatas") or []
        for text, meta in zip(texts, metas):
            if not text or not meta or not allowed_hit(meta, docs, rules):
                continue
            priority = detail_priority(text, intent)
            if priority:
                candidates.append(dict(text=text, metadata=meta, distance=None,
                                       detail_priority=priority, lexical_supplement=True))
        if len(texts) < 500:
            break
        offset += len(texts)
    candidates.sort(key=lambda h: (-h["detail_priority"], h["metadata"].get("page_number", 0),
                                   h["metadata"].get("chunk_index", 0)))
    return candidates[:limit]

# 공고별 벡터 검색 및 보완 검색
def retrieve_notice(collection, vector, query, scope, top_k, max_distance, method="hybrid"):
    docs = scope["document_ids"]
    rules = scope.get("document_rules") or {}
    k = max(1, min(int(top_k), 8))
    result = {
        **scope,
        "max_distance": max_distance,
        "best_distance": None,
        "hits": [],
        "distance_rule": (
            "normalized_embedding_l2_squared; lower_is_closer"
            if max_distance is not None
            else "threshold_disabled"
        ),
    }
    if not docs:
        return dict(result, status="no_current_pdf_mapping")
    try:
        where = search_where(docs, rules)
        if not where:
            return dict(result, status="no_candidate_chunks")
        topics = [name for name, (trigger, _) in _TOPICS.items() if re.search(trigger, query)]
        initial = bool(
            _INITIAL_QUESTION.search(query)
            and not _DOCUMENT_QUESTION.search(query)
            and "contract" not in topics
        )
        venue = bool(_VENUE_QUESTION.search(query))
        intent = detail_intent(query) if method == "hybrid" else None
        if intent:
            initial = False
        found = {}
        wanted = question_topics(query) if method != "vector" else ()
        if method == "vector":
            initial, topics = False, []
        supplemental_errors = []

        # 조건에 맞는 후보 수집
        def collect(condition, count):
            raw = collection.query(
                query_embeddings=vector,
                n_results=count,
                where=condition,
                include=["documents", "metadatas", "distances"],
            )
            texts = (raw.get("documents") or [[]])[0]
            metas = (raw.get("metadatas") or [[]])[0]
            distances = (raw.get("distances") or [[]])[0]
            # 근사 검색에서 후보가 부족하면 소규모 집합에 한해 전체 거리를 다시 구합니다.
            if len(texts) < count and vector is not None:
                try:
                    small = collection.get(
                        where=condition, limit=257, include=["documents", "metadatas", "embeddings"]
                    )
                    rows = small.get("embeddings")
                    if rows is not None and len(texts) < len(rows) <= 256:
                        v = vector[0]
                        if all(len(row) == len(v) for row in rows):
                            distances = [
                                sum((float(a) - float(b)) ** 2 for a, b in zip(row, v))
                                for row in rows
                            ]
                            texts, metas = small["documents"], small["metadatas"]
                except (TypeError, AttributeError, KeyError, NotImplementedError, ValueError):
                    pass  # 일부 저장소는 임베딩 반환을 지원하지 않습니다.
            for text, meta, distance in zip(texts, metas, distances):
                if not text or not meta or not allowed_hit(meta, docs, rules):
                    continue
                distance = float(distance)
                if not math.isfinite(distance):
                    continue
                key = (
                    meta.get("document_id"),
                    meta.get("page_number"),
                    meta.get("chunk_index"),
                    text,
                )
                hit = {"text": text, "metadata": meta, "distance": distance}
                if key not in found or distance < found[key]["distance"]:
                    found[key] = hit
        collect(where, k if method == "vector" else POOL if initial or topics or wanted else k)
        baseline = sorted(found.values(),key=lambda h:h["distance"])
        # Topic-specific search is additive. Old indexes have no topic_* keys.
        for topic in wanted:
            try:
                collect({"$and":[where,{"topic_version":METADATA_VERSION},{"topic_"+topic:1}]}, POOL)
            except Exception as exc:
                supplemental_errors.append(type(exc).__name__)
        if method == "hybrid":
            # SQLite metadata page hints are intersected with the original scope.
            pairs = {}
            for hint in (scope.get("page_hints") or [])[:12]:
                did, page = hint.get("document_id"),hint.get("page_number")
                if did in docs and isinstance(page,int) and page > 0:
                    rule = rules.get(did,{})
                    if "allowed_pages" not in rule or page in rule["allowed_pages"]:
                        pairs.setdefault(did,set()).add(page)
            for did,pages in pairs.items():
                try:
                    collect({"$and":[where,{"document_id":did},{"page_number":{"$in":sorted(pages)}}]},POOL)
                except Exception as exc:
                    supplemental_errors.append(type(exc).__name__)
        if intent and max_distance is None:
            try:
                for hit in detail_candidates(collection, where, docs, rules, intent, 24):
                    meta = hit["metadata"]
                    key = (meta.get("document_id"), meta.get("page_number"), meta.get("chunk_index"), hit["text"])
                    # 검색 점수를 추정하지 않고 어휘 보완 근거로 구분합니다.
                    if key not in found:
                        found[key] = hit
                    else:
                        found[key]["detail_priority"] = hit["detail_priority"]
            except (TypeError, AttributeError, ValueError) as exc:
                supplemental_errors.append(type(exc).__name__)
        result["metadata_topics"] = list(wanted)
        result["metadata_search_warnings"] = supplemental_errors
        if initial:
            # 미리 계산한 메타데이터로 벡터 상위 24개 밖의 후보도 평가합니다.
            extra = {"venue_score": {"$gte": 4}} if venue else {"application_score": {"$gte": 3}}
            try:
                collect({"$and": [where, extra]}, POOL)
            except Exception as exc:
                supplemental_errors.append(type(exc).__name__)
        if not found:
            try:
                indexed = collection.get(
                    where={"document_id": {"$in": docs}}, limit=1, include=["metadatas"]
                )
                status = "no_candidate_chunks" if indexed.get("ids") else "no_chunks_indexed"
            except Exception:
                status = "no_candidate_chunks"
            return dict(result, status=status)
        result["best_distance"] = min((h["distance"] for h in found.values() if h["distance"] is not None), default=None)
        eligible = [
            h for h in found.values() if max_distance is None or (h["distance"] is not None and h["distance"] <= max_distance)
        ]
        if not eligible:
            return dict(result, status="no_match_over_threshold")
        for hit in eligible:
            hit["retrieval_priority"] = (
                application_priority(hit["text"], wants_venue=venue) if initial else 0
            )
        eligible = [h for h in eligible if h["retrieval_priority"] >= 0]
        eligible.sort(
            key=lambda h: (
                -h["retrieval_priority"],
                h["distance"] if h["distance"] is not None else 4.0,
                h["metadata"].get("document_id", ""),
                h["metadata"].get("page_number", 0),
                h["metadata"].get("chunk_index", 0),
            )
        )
        if intent and eligible:
            # 절차의 연결선과 일정 표기를 먼저 확보하고 같은 페이지의 중복을 줄입니다.
            for hit in eligible:
                hit["detail_priority"] = max(hit.get("detail_priority", 0), detail_priority(hit["text"], intent))
            eligible.sort(key=lambda h: (-h["detail_priority"], h["distance"] if h["distance"] is not None else 4.0,
                                        h["metadata"].get("page_number", 0),
                                        h["metadata"].get("chunk_index", 0)))
            result["hits"] = eligible[:k]
        elif method != "vector" and wanted and not initial and eligible:
            # Rerank bounded candidates. Retain at least one broad vector candidate when available.
            broad = [h for h in baseline if h in eligible]
            covered = set()
            pending = list(eligible)
            ranked = []
            while pending and len(ranked) < k:
                def score(h):
                    tags = set(topics_for_text(h["text"])) & set(wanted)
                    return (-h["distance"] + .15*len(tags)+.10*len(tags-covered))
                best = max(pending,key=score)
                pending.remove(best); ranked.append(best)
                covered.update(set(topics_for_text(best["text"])) & set(wanted))
            if broad and k >= 2 and broad[0] not in ranked:
                ranked[-1] = broad[0]
            result["hits"] = ranked
        else:
            result["hits"] = diversify(eligible, topics, k) if topics and not initial else eligible[:k]
        result["status"] = "candidate_chunks_found" if result["hits"] else "no_candidate_chunks"
        return result
    except Exception as exc:
        return dict(result, status="search_failed", error=f"{type(exc).__name__}: {exc}")

# 청크 내용과 검색 범위의 지문 계산
def chunk_fingerprint(documents, metadatas, model_id):
    import hashlib
    import json
    if not documents or len(documents) != len(metadatas):
        return None
    keys = set()
    rows = []
    for text, meta in zip(documents, metadatas):
        if not meta or meta.get("embedding_model") not in {None, model_id}:
            return None
        try:
            key = int(meta["page_number"]), int(meta["chunk_index"])
        except (KeyError, TypeError, ValueError):
            return None
        if key in keys:
            return None
        keys.add(key)
        labels = [
            meta.get(name)
            for name in (
                "chunk_version",
                "element_id",
                "evidence_scope",
                "option_id",
                "application_score",
                "venue_score",
                "topic_version",
                *("topic_"+topic for topic in TOPICS),
            )
        ]
        rows.append((*key, hashlib.sha256(str(text).encode("utf-8")).hexdigest(), labels))
    payload = json.dumps(
        {"model": model_id, "chunks": sorted(rows)}, separators=(",", ":"), ensure_ascii=False
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()

# 새 색인을 검증한 뒤 검색에 공개
def publish_generation(
    collection,
    document_id,
    generation,
    expected,
    *,
    replace=True,
    expected_fingerprint=None,
    model_id=None,
):
    stage_id = f"__staging__:{generation}:{document_id}"
    staged = collection.get(where={"document_id": stage_id}, include=["documents", "metadatas"])
    ids = list(staged.get("ids") or [])
    metas = list(staged.get("metadatas") or [])
    if len(ids) != expected or len(set(ids)) != expected or len(metas) != expected or expected < 1:
        raise ValueError(f"새 색인 세대 청크가 모두 도착하지 않았습니다: {len(ids)}/{expected}")
    if any(
        meta.get("index_generation") != generation or meta.get("target_document_id") != document_id
        for meta in metas
    ):
        raise ValueError("문서의 색인 세대 또는 대상이 일치하지 않습니다.")
    if (
        expected_fingerprint
        and chunk_fingerprint(staged.get("documents") or [], metas, model_id)
        != expected_fingerprint
    ):
        raise ValueError("전송된 본문 또는 선택지 범위가 요청한 청크 묶음과 다릅니다.")
    publish = []
    for meta in metas:
        row = dict(meta)
        row.pop("target_document_id", None)
        row["document_id"] = document_id
        publish.append(row)
    try:
        for offset in range(0, len(ids), 512):
            collection.update(
                ids=ids[offset : offset + 512], metadatas=publish[offset : offset + 512]
            )
        current = collection.get(where={"document_id": document_id}, include=["metadatas"])
        committed = {
            i
            for i, meta in zip(current.get("ids") or [], current.get("metadatas") or [])
            if (meta or {}).get("index_generation") == generation
        }
        if committed != set(ids):
            raise RuntimeError("새 색인이 일부만 반영되어 이전 색인을 유지합니다.")
    except Exception:
        # 일부만 수정된 자료가 검색에 노출되지 않도록 합니다.
        for offset in range(0, len(ids), 512):
            collection.delete(ids=ids[offset : offset + 512])
        raise
    stale = [i for i in (current.get("ids") or []) if i not in committed]
    if replace and stale:
        for offset in range(0, len(stale), 512):
            collection.delete(ids=stale[offset : offset + 512])
    # 메타데이터가 병합될 수 있으므로 공개본을 보존하고 중단된 임시 행만 지웁니다.
    hidden = collection.get(where={"target_document_id": document_id}, include=["metadatas"])
    leftovers = [
        i
        for i, meta in zip(hidden.get("ids") or [], hidden.get("metadatas") or [])
        if str((meta or {}).get("document_id", "")).startswith("__staging__:")
        and (meta or {}).get("index_generation") != generation
    ]
    if leftovers:
        for offset in range(0, len(leftovers), 512):
            collection.delete(ids=leftovers[offset : offset + 512])
