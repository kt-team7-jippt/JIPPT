"""Scope-bound dialogue and conservative, source-based response display."""
import re
import hashlib
import json
from notice_retrieval import allowed_hit

def conversation_key(connection,run_id,pid,scope):
    signature=json.dumps([connection,run_id,str(pid),scope.get("document_ids",[]),scope.get("document_rules",{})],sort_keys=True,ensure_ascii=False)
    return hashlib.sha256(signature.encode()).hexdigest()

def contextual_question(question,history):
    question=question.strip()
    # Only previous user questions; never feed old model prose as evidence.
    previous=next((x for x in reversed(history) if x.get("role")=="user"),None)
    if previous and re.search(r"그럼|그러면|그건|그거|그 경우|앞에서|아까|위에서|그중|얼마씩|^얼마[야인가요? ]*$|^언제[야인가요? ]*$|^어떻게[요? ]*$",question):
        return ("직전 질문(대화 맥락): "+previous.get("resolved_query",previous["text"])[-500:]+"\n현재 질문: "+question)[:3000]
    return question[:3000]

def retrieval_question(question):
    if re.fullmatch(r"\s*(?:월\s*(?:세|임대료))(?:가|는|이|은)?\s*(?:얼마(?:야|인가요|예요|인지)?|어떻게\s*(?:돼|되나요|계산해)|알려\s*줘)[\s?!요.]*",question):
        return "월 임대료 산정 기준 금액 이율"
    return question

def unique_hits(hits,scope):
    out=[]; seen=set()
    for h in hits:
        m=h.get("metadata") or {}
        key=(m.get("document_id"),m.get("page_number"),h.get("text"))
        if key in seen or not m.get("page_number") or not h.get("text") or not allowed_hit(m,scope["document_ids"],scope.get("document_rules",{})):
            continue
        seen.add(key);out.append(h)
    return out

def simple_rent_answer(question,hits,scope):
    """Fast path only for an explicit basic rent *rule* in a scoped retrieved chunk.
    No arithmetic or fixed price inferred from examples, percentages or API metadata.
    """
    if scope.get("body_only") or retrieval_question(question)==question:
        return None
    candidates={}
    for h in hits:
        raw=h["text"]
        if not re.search(r"기본\s*임대\s*조건",raw) or re.search(r"산정\s*예시|계산\s*예시|임차료지급보증",raw):
            continue
        for line in raw.splitlines():
            line=line.strip().lstrip("•-▪·* ").strip()
            if not re.fullmatch(r"월\s*임대료\s*[:：]\s*[^\n]{8,220}",line):
                continue
            if not (re.search(r"연\s*\d+(?:\.\d+)?",line) and "%" in line and "이자" in line):
                continue
            if re.search(r"예시|가정|할증|전환|단[, ]|제외|별도|\.{3}|…",line):
                continue
            candidates.setdefault(line,h)
    if len(candidates)!=1:
        return None
    quote,h=next(iter(candidates.items()))
    m=h["metadata"]
    return {"text":"월 임대료는 고정 금액이 아닌 공고에 명시된 산정 기준에 따라 달라집니다.\n\n- "+quote+"\n\n정확한 월 납부액과 적용 조건은 원문을 확인해 주세요.",
            "sources":[dict(file_name=h.get("file_name","PDF"),page_number=m["page_number"],quote=quote)],
            "method":"PDF 기본 임대조건 직접 인용"}

def render_verified(answer,hits):
    # Match server-verified accepted quotes to actual current evidence again.
    sources=[]; lines=[]; seen=set()
    for row in answer.get("items") or []:
        ref=row.get("evidence_id","")
        if not re.fullmatch(r"P[1-9][0-9]*",ref):continue
        i=int(ref[1:])-1
        if i>=len(hits):continue
        h=hits[i]; quote=row.get("quote","")
        if not isinstance(quote,str) or len(quote.strip())<4 or quote not in h.get("text","") or str(row.get("pblanc_id"))!=str(h.get("pblanc_id")):
            continue
        if quote in seen:continue
        seen.add(quote)
        example=bool(re.search(r"산정\s*예시|계산\s*예시|임대조건\s*예시|가정한\s*경우",h.get("text","")))
        lines.append("- "+("산정 예시(일반 조건 아님): " if example else "")+quote)
        sources.append(dict(file_name=h.get("file_name","PDF"),page_number=h["metadata"]["page_number"],quote=quote))
    if not lines:
        return dict(text="현재 검색에서 질문에 직접 답하는 원문 인용을 확인하지 못했습니다. 아래 검색 근거를 확인하거나 조건을 구체적으로 질문해 주세요.",sources=[],method="근거 미확인")
    return dict(text="공고문에서 확인한 내용입니다.\n\n"+"\n\n".join(lines),sources=sources,method="Qwen 인용 검증")

def error_message(stage,exc):
    status=getattr(getattr(exc,"response",None),"status_code",None)
    if status==401:return f"{stage} 실패: 인증 토큰이 맞지 않습니다. Colab 연결을 확인해 주세요."
    if status==422:return f"{stage} 실패: 요청 형식이 서버와 호환되지 않습니다. 실행 버전을 확인해 주세요."
    if status in (502,503,504):return f"{stage} 실패 (HTTP {status}): Colab 서버 또는 모델 처리 중 오류가 발생했습니다. 잠시 후 다시 시도해 주세요."
    if status:return f"{stage} 실패 (HTTP {status}). 연결을 확인해 주세요."
    return f"{stage} 실패 ({type(exc).__name__}). 연결 및 색인 상태를 확인해 주세요."

def detail_answer(question, hits, scope, metadata_rows=()):
    """명시된 입주 일정 또는 흐름도 연결만 표시합니다. 불완전하면 기존 경로로 넘깁니다."""
    from notice_retrieval import detail_intent
    intent = detail_intent(question)
    if not intent or scope.get("body_only"):
        return None
    hits = unique_hits(hits, scope)
    sources = []
    def cite(h, quote):
        m = h["metadata"]
        sources.append(dict(file_name=h.get("file_name", "PDF"), page_number=m["page_number"], quote=quote))
    if intent == "move_in":
        lines = []
        seen = set()
        pattern = r"입\s*주\s*(?:예정\s*(?:일|월|시기|기간)?|시기|일정|일자|개시|시작|가능\s*일|기한)\s*[:：]?\s*[^\n|]{0,110}"
        for h in hits:
            for match in re.finditer(pattern, h["text"]):
                quote = match.group().strip()
                # 일정과 무관한 용어 설명을 날짜로 해석하지 않습니다.
                if not re.search(r"\d{4}\s*[.년/-]|\d{1,2}\s*월|추후|별도\s*안내|개별\s*안내|계약\s*후", quote):
                    continue
                if quote not in seen:
                    seen.add(quote); lines.append("- "+quote); cite(h, quote)
        if lines:
            return dict(text="공고에 표시된 입주 일정입니다. 적용 대상과 세부 일정은 원문을 확인해 주세요.\n\n"+"\n".join(lines),
                        sources=sources, method="PDF 입주 일정 직접 확인")
        # 추출값은 해당 문서·페이지가 실제 검색 범위에 있을 때만 별도로 표시합니다.
        valid = []
        for row in metadata_rows:
            if str(row.get("field","")).casefold() != "expected_move_in_date":
                continue
            did, page = row.get("document_id"), row.get("page_number")
            from notice_retrieval import allowed_hit, CHUNK_VERSION
            # 선택지 제한이 있으면 메타데이터만으로 선택지를 확정하지 않습니다.
            rule = (scope.get("document_rules") or {}).get(did, {})
            if did not in scope["document_ids"] or rule.get("restricted_options"):
                continue
            if not allowed_hit(dict(document_id=did,page_number=page,chunk_version=CHUNK_VERSION),
                               scope["document_ids"],scope.get("document_rules",{})):
                continue
            value = str(row.get("value") or "").strip()
            if value:
                valid.append((value, row.get("condition") or "", row.get("subject") or "", page, did))
        if len({(v,c,sub) for v,c,sub,_,_ in valid}) == 1:
            v,c,sub,page,did=valid[0]
            name=(scope.get("files") or {}).get(did,"PDF")
            sources=[dict(file_name=name,page_number=page,quote=v)]
            return dict(text="PDF 추출 입주 일정은 "+v+"입니다."+("\n\n대상·조건 · "+" / ".join(x for x in (sub,c) if x) if sub or c else "")+"\n\n원문에서 적용 여부를 확인해 주세요.",
                        sources=sources,method="PDF 일정 메타데이터")
        return None
    # 흐름도의 명시적 연결만 같은 문서·쪽·제목 안에서 합칩니다.
    groups = {}
    for h in hits:
        raw = h["text"]
        header = re.search(r"\[페이지\s+\d+\s+(?:흐름도|process_flow)\s+([^\]]+)\]", raw, re.I)
        if not header or "→" not in raw:
            continue
        key=(h["metadata"]["document_id"], h["metadata"]["page_number"], header.group(1))
        body=raw[header.end():].strip()
        body=re.split(r"\s*\|\s*조건\s*[:：]",body,maxsplit=1)
        chain=body[0].strip()
        parts=[p.strip() for p in chain.split("→")]
        if len(parts)<2 or any(not p or len(p)>45 or re.search(r"…|\.\.\.|\[|\]",p) for p in parts):
            continue
        if not re.search(r"신청|접수|청약|자격|선정|계약|입주",chain):
            continue
        group=groups.setdefault(key,[])
        if not any(e[0]==chain for e in group):
            group.append((chain,parts,body[1].strip() if len(body)>1 else "",h))
    if not groups:
        return None
    # 서로 다른 흐름도는 섞지 않습니다.
    if len(groups)!=1:
        return None
    edges=next(iter(groups.values()))
    if len(edges)<2 and not (len(edges)==1 and len(edges[0][1])>=3):
        return None
    links=[(parts[0],parts[1]) for _,parts,_,_ in edges if len(parts)==2]
    starts={a for a,b in links}-{b for a,b in links}
    ordered=[]
    if len(starts)==1 and len(links)==len(edges) and len({a for a,b in links})==len(links) and len({b for a,b in links})==len(links):
        node=next(iter(starts)); visited=set()
        while node not in visited:
            visited.add(node); ordered.append(node)
            nxt=next((b for a,b in links if a==node),None)
            if nxt is None: break
            node=nxt
        if len(ordered)!=len(links)+1: ordered=[]
    if ordered and not any(c and c!="확인 필요" for _,_,c,_ in edges):
        text=" → ".join(ordered)
    else:
        text="\n".join("- "+chain+(" (조건 · "+cond+")" if cond and cond!="확인 필요" else "") for chain,_,cond,_ in edges)
    for chain,_,_,h in edges:
        cite(h,chain)
    return dict(text="공고문 흐름도에서 확인한 신청 절차 연결입니다. 전체 단계는 원문에서 확인해 주세요.\n\n"+text,
                sources=sources,method="PDF 흐름도 연결 확인")
