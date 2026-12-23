"""페이지의 표와 본문을 검색용 근거로 분리합니다."""
from __future__ import annotations
import re
from notice_retrieval import CHUNK_VERSION, application_priority, split_passage

from notice_metadata import topic_metadata

EMBEDDING_MODEL_ID = "jhgan/ko-sroberta-multitask"

# 구조화된 표와 본문을 검색용 문장으로 변환
def structured_page_text(page: dict) -> list[str]:
    out = []
    pno = page.get("page_number")
    out.extend(f"[페이지 {pno} 페이지 메모] {note}" for note in page.get("page_notes", []) if note)
    for el in page.get("elements", []):
        title = str(el.get("title") or "제목 미확인")
        typ = el.get("type", "unknown")
        if typ == "table":
            cols = el.get("column_paths") or el.get("columns") or []
            for ri, row in enumerate(el.get("rows", []), 1):
                cells = row.get("cells", [])
                pairs = []
                for ci, val in enumerate(cells):
                    pairs.append(
                        f"{cols[ci] if ci < len(cols) else f'열{ci+1}(헤더 확인 필요)'}: {val}"
                    )
                out.append(
                    f"[페이지 {pno} 표 {title} 행 {ri}] "
                    + " | ".join(pairs)
                    + (f" | 행 구분: {row['row_label']}" if row.get("row_label") else "")
                )
        elif el.get("content") or el.get("text"):
            out.append(f"[페이지 {pno} {typ} {title}] {el.get('content') or el.get('text')}")
        elif el.get("items"):
            out.append(f"[페이지 {pno} {typ} {title}] " + " → ".join(map(str, el["items"])))
        if typ == "process_flow":
            node_names = {n.get("id"): n.get("name", "") for n in el.get("nodes", [])}
            # 흐름도의 개별 상자에도 일정과 장소가 들어갈 수 있습니다.
            for node in el.get("nodes") or []:
                detail = " · ".join(
                    str(node[key]) for key in ("name", "date", "detail") if node.get(key)
                )
                if detail:
                    out.append(f"[페이지 {pno} 흐름도 {title}] {detail}")
            out.extend(
                f"[페이지 {pno} 흐름도 {title}] {node_names.get(edge.get('from'),edge.get('from'))} → {node_names.get(edge.get('to'),edge.get('to'))} | 조건: {edge.get('condition') or edge.get('label') or '확인 필요'}"
                for edge in el.get("edges", [])
            )
        for oi, option in enumerate(el.get("options", []) or [], 1):
            option_label = option.get("label") or f"선택지 {oi}"
            out.append(
                f"[페이지 {pno} 선택지 {option_label}] 적용 문구: {option.get('applicability_text') or '원문에서 확인 필요'}"
            )
            for fact in option.get("facts", []) or []:
                out.append(
                    f"[페이지 {pno} 선택지 {option_label} 조건] {fact.get('field_name')}: {fact.get('value')} {fact.get('unit') or ''} | 조건: {fact.get('condition') or '표시 없음'}"
                )
        for fact in el.get("facts", []) or []:
            out.append(
                f"[페이지 {pno} 공고 공통 또는 대상 미확인 조건] {fact.get('field_name')}: {fact.get('value')} {fact.get('unit') or ''} | 대상: {fact.get('subject') or '원문에 특정 대상 없음'} | 조건: {fact.get('condition') or '표시 없음'}"
            )
        for k in ("conditions", "notes", "uncertainties"):
            if el.get(k):
                out.append(f"[페이지 {pno} {title} {k}] " + " / ".join(map(str, el[k])))
    if not page.get("elements") and page.get("text"):
        out.append(f"[페이지 {pno} PDF 원문 텍스트] {page['text']}")
    return out

# 긴 본문을 문맥이 겹치는 청크로 분할
def chunk_text(text: str, size=900, overlap=120) -> list[str]:
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if not text:
        return []
    chunks = []
    start = 0
    while start < len(text):
        end = min(start + size, len(text))
        if end < len(text):
            pivot = max(text.rfind("\n", start, end), text.rfind(" ", start, end))
            if pivot > start + size // 2:
                end = pivot
        chunks.append(text[start:end].strip())
        start = max(end - overlap, start + 1)
        if end >= len(text):
            break
    return [x for x in chunks if x]

_NOTICE_COMMON = re.compile(
    r"공고\s*(?:전체|공통)|전체\s*공통|공통\s*적용|모든\s*(?:신청자|주택|선택지)\s*(?:공통|적용)"
)

# 주택 선택지별 근거 분리
def _evidence_units(page: dict, digest: str):
    from notice_offers import _option_id
    number = int(page["page_number"])
    # 원문 페이지와 주석만으로 주택 선택지를 특정할 수 없습니다.
    for text in structured_page_text(
        {**page, "elements": [], "text": "" if page.get("elements") else page.get("text")}
    ):
        yield text, "unknown", "", ""
    for el in page.get("elements") or []:
        eid = str(el.get("element_id") or "").strip()
        options = el.get("options") or []
        common = bool(
            not options
            and el.get("type") not in {"table", "form", "unknown"}
            and _NOTICE_COMMON.search(str(el.get("title") or ""))
        )
        base = {**el, "options": [], "facts": []}
        for text in structured_page_text({"page_number": number, "elements": [base]}):
            yield text, "common" if common else "unknown", "", eid
        for fact in el.get("facts") or []:
            # 공통 제목만으로 적용 범위가 불분명한 항목을 전체에 적용하지 않습니다.
            subject = str(fact.get("subject") or "").strip()
            shared = (
                not options
                and fact.get("confidence_status") == "explicit"
                and _NOTICE_COMMON.fullmatch(subject)
            )
            unit = {"facts": [fact]}
            for text in structured_page_text({"page_number": number, "elements": [unit]}):
                yield text, "common" if shared else "unknown", "", eid
        for option in options:
            oid = _option_id(digest, number, eid, option) if eid else ""
            unit = {"options": [option]}
            for text in structured_page_text({"page_number": number, "elements": [unit]}):
                yield text, "option" if oid else "unknown", oid, eid

# 페이지를 색인용 청크로 변환
def _pages_to_index_chunks(pages_by_doc: list[dict]) -> dict[str, list[dict]]:
    result = {}
    for item in pages_by_doc:
        did = item["document_id"]
        digest = str(item.get("sha256") or did.removeprefix("sha256:"))
        chunks = []
        for page in item["pages"]:
            number = int(page["page_number"])
            ci = 0
            for line, kind, oid, eid in _evidence_units(page, digest):
                for text in split_passage(line):
                    meta = {
                        "document_id": did,
                        "page_number": number,
                        "chunk_index": ci,
                        "embedding_model": EMBEDDING_MODEL_ID,
                        "chunk_version": CHUNK_VERSION,
                        "evidence_scope": kind,
                        "application_score": application_priority(text, wants_venue=False),
                        "venue_score": application_priority(text, wants_venue=True),
                        **topic_metadata(text),
                    }
                    if oid:
                        meta["option_id"] = oid
                    if eid:
                        meta["element_id"] = eid
                    chunks.append({"id": f"{did}:{number}:{ci}", "text": text, "metadata": meta})
                    ci += 1
        result[did] = chunks
    return result
