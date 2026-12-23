"""Read-only notice discovery. API metadata is a catalogue, not rent evidence."""
from collections import defaultdict
from notice_field_search import region_key, district_choices, district_relation, _row_district
from notice_linkage import date_value, source_key


def region_districts(records, region):
    return sorted({d for r in records if r.get("row_status") == "valid"
                   and region_key(r["row"].get("brtcNm")) == region_key(region)
                   for d in district_choices(_row_district(r), region)})


def discover(records, region, district, lifecycle, today, open_only=False):
    grouped = defaultdict(list)
    if not region:
        return {}
    for r in records:
        raw = r.get("row") or {}
        pid = str(r.get("pblanc_id") or "")
        if not pid or r.get("row_status") != "valid" or region_key(raw.get("brtcNm")) != region_key(region):
            continue
        state = lifecycle.get(pid, {})
        status = state.get("effective_lifecycle_status", state.get("lifecycle_status", "unknown_period"))
        if status not in ("active", "unknown_period"):
            continue
        relation = district_relation(_row_district(r), district, region) if district else True
        if relation is False:
            continue
        start, end = date_value(raw.get("beginDe")), date_value(raw.get("endDe"))
        if open_only and not (start and end and start <= today <= end):
            continue
        grouped[pid].append((raw, relation))
    return {pid: dict(display_name=items[0][0].get("pblancNm") or pid,
                      district_verified=any(rel is True for _, rel in items),
                      rows=[r for r, _ in items])
            for pid, items in sorted(grouped.items())}


def direct_pdf_scope(pid, name, mappings, api_rows):
    """Only a current, exclusively owned, fully confirmed main/whole correction PDF.
    Shared or ambiguous documents must use the team's existing restricted scope.
    No option/amount similarity is needed for a confirmed document.
    """
    pid = str(pid)
    owners = defaultdict(set)
    for m in mappings:
        if m.get("current_status") == "current":
            owners[m.get("sha256")].add(str(m.get("pblanc_id")))
    urls = {source_key(r.get("url")) for r in api_rows} - {None}
    rules, files = {}, {}
    for m in mappings:
        digest = m.get("sha256")
        did = m.get("document_id")
        ev = m.get("evidence") or {}
        if (str(m.get("pblanc_id")) != pid or not digest or did != "sha256:" + digest
                or m.get("current_status") != "current" or owners[digest] != {pid}
                or m.get("link_status") != "confirmed"
                or m.get("role") not in ("main_notice", "correction_notice")
                or ev.get("current_status") not in (None, "current")):
            continue
        if m["role"] == "correction_notice" and ev.get("revision_scope") != "full":
            continue
        sources = [ev.get("source_page")] + [x.get("source_page") for x in ev.get("source_observations", []) if isinstance(x,dict)]
        if not any(source_key(s) in urls for s in sources if s):
            continue
        count = int(m.get("page_count") or 0)
        if count < 1:
            continue
        pages = list(range(1,count+1))
        if "allowed_pages" in ev:
            pages = [p for p in pages if p in (ev.get("allowed_pages") or [])]
        if not pages:
            continue
        rules[did] = {"allowed_pages": pages}
        files[did] = m.get("file_name") or did
    if not files:
        return None
    return dict(pblanc_id=pid,display_name=name,document_ids=sorted(files),
                document_rules=rules,files=files,status="ready",body_only=False)


def regional_money_screen(question, catalog, scopes, offers):
    """Conservative monetary candidate screen; never infer eligibility or absence.
    Only verified PDF fields on the same offer/option in a direct current PDF scope.
    """
    from notice_query import _price_filters
    from notice_field_search import _norm
    from notice_retrieval import allowed_hit, CHUNK_VERSION
    limits = _price_filters(question)
    if not limits:
        return [], False
    required = {field: (limits.get("min_"+kind+"_manwon"),limits.get("max_"+kind+"_manwon"))
                for field,kind in (("rentGtn","deposit"),("mtRntchrg","monthly_rent"))
                if any("min_"+kind+"_manwon" == k or "max_"+kind+"_manwon" == k for k in limits)}
    matches = defaultdict(list)
    checked = defaultdict(int)
    for offer in offers:
        pids = {str(x) for x in offer.get("pblanc_ids",[])}
        if len(pids) != 1:
            continue
        pid = next(iter(pids))
        scope = scopes.get(pid)
        if pid not in catalog or not scope:
            continue
        validation = offer.get("validation") or {}
        if validation.get("correction_check_uncertain") or validation.get("api_only_review"):
            continue
        # A field must be source-verified, not merely a value obtained from API.
        values = {}
        bad = False
        for field,(low,high) in required.items():
            fs = [f for f in offer.get("fields",[]) if f.get("source_type") == "pdf"
                  and f.get("filter_key",f.get("field_name")) == field]
            if not fs:
                bad=True; break
            selected=[]
            for f in fs:
                digest=f.get("sha256"); page=f.get("page_number"); oid=f.get("option_id")
                if f.get("validation_status")!="verified" or not digest or not isinstance(page,int) or page<1:
                    bad=True; break
                if f.get("applicability_scope") not in ("option_specific","notice_wide"):
                    bad=True; break
                meta=dict(document_id="sha256:"+digest,page_number=page,option_id=oid or "",
                          evidence_scope="option" if oid else "common" if f.get("applicability_scope")=="notice_wide" else "unknown",
                          chunk_version=CHUNK_VERSION)
                if not allowed_hit(meta,scope["document_ids"],scope.get("document_rules",{})):
                    bad=True; break
                value=_norm(field,f.get("raw_value"),f.get("unit_text"))
                if not value or value[0]!=value[1]:
                    bad=True; break
                selected.append((value[0],digest,oid,page,f.get("condition_text") or ""))
            if bad or len({x[0] for x in selected})!=1 or len({(x[1],x[2],x[4]) for x in selected})!=1:
                bad=True; break
            values[field]=selected[0]
        if bad or len(values)!=len(required):
            continue
        if len({(x[1],x[2],x[4]) for x in values.values()})!=1:
            continue
        checked[pid]+=1
        if all((lo is None or values[f][0]>=lo) and (hi is None or values[f][0]<=hi)
               for f,(lo,hi) in required.items()):
            matches[pid].append({"선택지":offer.get("option_label") or "공고 공통",
                "금액 조건": " / ".join(("보증금" if f=="rentGtn" else "월세")+f" {v[0]*10000:,.0f}원 ({v[3]}쪽)" for f,v in values.items())})
    rows=[]
    for pid,item in catalog.items():
        if matches[pid]:
            for m in matches[pid]:
                rows.append({"공고 ID":pid,"공고명":item["display_name"],**m,"상태":"PDF 금액 조건 일치 · 자격/주소 별도 확인"})
        else:
            rows.append({"공고 ID":pid,"공고명":item["display_name"],"선택지":"","금액 조건":"",
                         "상태":"확인된 일치 금액 없음 · 나머지 선택지 미확인" if checked[pid] else "금액 근거 미확인"})
    return sorted(rows,key=lambda r:not r["상태"].startswith("PDF 금액 조건 일치")), True
