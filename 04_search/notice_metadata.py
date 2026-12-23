"""Topic hints are retrieval aids, never proof of eligibility or document ownership."""
from __future__ import annotations
import re

TOPICS = {
    "notice": ("공고 기본 정보", r"공고명|공고일|공급\s*유형|시행기관|모집공고|국민임대|영구임대|행복주택|매입임대|전세임대",
               "notice_name institution recruitment_date supply_type pblanc_id"),
    "housing": ("주택 정보", r"지역|시군구|주소|단지|위치|면적|공급형|평형|전용면적|주택\s*유형|공급\s*호수",
                "region district address complex_name housing_type exclusive_area supply_count household_count"),
    "rent": ("임대조건", r"보증금|월\s*(?:세|임대료)|임대료|임대\s*조건|전환보증금|관리비|임대기간|계약금",
             "deposit monthly_rent maintenance_fee contract_payment interim_payment balance_payment rent_period lease_period rentGtn mtRntchrg"),
    "eligibility": ("신청 자격", r"자격|대상|신혼|청년|고령|수급자|무주택|소득|자산|차량|연령|나이|혼인|세대|가점|우선순위|선정\s*기준|신청할\s*수",
                    "age_requirement income_requirement asset_limit vehicle_value_limit household_requirement residency_requirement priority_category selection_score eligibility eligibility_rule eligibility_requirement marital_requirement"),
    "schedule": ("모집 일정", r"접수\s*(?:기간|일정|시작|마감|종료)|모집\s*(?:기간|일정)|신청\s*(?:기간|일정)|마감|언제|발표일|계약일",
                 "application_start application_end announcement_date contract_date contract_schedule payment_schedule beginDe endDe"),
    "method": ("신청 방법", r"신청\s*(?:방법|절차|장소|경로)|접수\s*(?:방법|절차|장소|처)|청약\s*(?:방법|절차)|온라인|인터넷|현장|우편|방문|어떻게|어디서|접수처|문의처",
               "application_method application_procedure selection_procedure contact"),
    "documents": ("제출 서류", r"서류|구비|증명서|등본|초본|개인정보\s*동의|행정정보",
                  "required_documents documents"),
    "contract": ("계약 및 재계약", r"재계약|갱신\s*계약|계약\s*(?:체결|기간|종료|해지|해약|조건)|입주\s*(?:기한|기간|가능일)|최장\s*거주|거주\s*기간", ""),
    "caution": ("유의사항 및 제한사항", r"유의사항|주의사항|금지|제한사항|중복\s*신청|자격\s*상실|취소|불이익|위반|제외", ""),
    "privacy": ("개인정보 및 기타 안내", r"개인정보|민감정보|정보\s*수집|정보\s*보유|정보\s*파기|정보\s*제공|동의서|개인\s*정보", ""),
}
METADATA_VERSION = "topics-v2"
_LABELS = {k: v[0] for k, v in TOPICS.items()}
_FIELDS = {field.casefold(): k for k, v in TOPICS.items() for field in v[2].split()}

def field_topic(field):
    """Legacy single-topic classifier retained for regression and baseline comparison."""
    name = str(field or "").strip().casefold()
    exact = _FIELDS.get(name)
    if exact:
        return exact
    # Alias families actually observed in saved Gemini PDF facts.
    # These are hints, not eligibility decisions.
    if name in {"application_period", "contract_start", "contract_end", "contract_period",
                "document_submission_start", "document_submission_end", "submission_deadline",
                "waiting_list_announcement", "expected_move_in_date", "reserve_announcement_date"}:
        return "schedule"
    if name.startswith(("income_", "asset_", "eligibility_", "non_ownership_", "age_requirement_",
                        "household_", "vehicle_", "priority_", "selection_", "child_requirement",
                        "disability_", "marital_", "housing_subscription_")) or name in {
                        "application_requirement","application_eligibility","application_condition",
                        "application_restriction","target_group","target_audience","housing_requirement",
                        "gender_restriction","school_status","duplicate_application_policy"}:
        return "eligibility"
    if name.startswith(("deposit_", "rent_", "rental_", "conversion_", "lease_", "renewal_rent_",
                        "max_residency", "residency_period_limit")) or name in {"interest_rate","renewal_period"}:
        return "rent"
    if name.startswith(("parking_", "facility_", "convenience_facility", "housing_performance_")):
        return "housing"
    if name.startswith(("required_document", "document_", "consent_")) or name in {"file_format","file_size_limit"}:
        return "documents"
    if name in {"application_url","application_app","onsite_application_eligibility",
                "offline_application_eligibility","application_rule","maintenance_office_location"}:
        return "method"
    if name in {"notice_date","recruitment_announcement_date","recruitment_type"}:
        return "notice"
    return None

# Explicit alias families: no guess based on words such as "period" or "limit" alone.
_EXTRA_FIELDS = {
    "notice": "announcement_date_reference notice_section",
    "housing": "housing_scope total_parking_count block complex_size disabled_parking_count floor_limit floor_material maintenance_requirement region_grade underground_parking_entrance_count underground_parking_height community_support_limit",
    "rent": "surcharge_rate surcharge_condition renewal_condition decrease_conversion_rate increase_conversion_rate loan_banks",
    "eligibility": "total_asset_calculation foreigner_eligibility building_value_standard definition_non_homeowner definition_of_disabled ownership_date_criteria ownership_standard_date school_opening_date birth_child_definition birth_date_range debt_definition definition_non_homeowner depreciation_rate exclusion_criteria exclusion_requirement housing_ownership_check_method intellectual_disability_criteria low_income_class_definition minor_child_count_criteria point_duplication_policy real_estate_calculation_method regular_income_inquiry_order subscription_requirement tie_breaker 부채_정의 acquisition_price acquisition_price_limit acquisition_period application_category",
    "schedule": "move_in_date_criteria",
    "method": "housing_application_rule reapplication_policy",
    "documents": "financial_asset_consent_validity service_target_documents",
    "contract": "surcharge_rate surcharge_condition renewal_condition contract_type contract_start contract_end contract_period contract_date contract_schedule renewal_limit renewal_period renewal_contract_limit renewal_count renewal_eligibility additional_renewal_condition max_residency maximum_residency_period residency_limit total_residency_limit total_residency_limit_with_children lease_term lease_period rent_period lease_term_extension move_in_date_criteria cancellation_condition illegal_subletting_restriction",
    "caution": "caution cancellation_condition duplicate_residency_policy duplicate_application_policy illegal_subletting_restriction loss_of_status_criteria loss_priority_criteria preliminary_tenant_status_loss waiting_list_exclusion_policy exclusion_criteria exclusion_requirement point_duplication_policy notice_deemed_read_time notice_deemed_received_time",
    "privacy": "sensitive_data_retention sensitive_info_retention financial_asset_consent_validity financial_asset_inquiry_purpose applicant_info applicant_name",
}
_ALIAS_SETS = {k: set(v.split()) for k,v in _EXTRA_FIELDS.items()}

# Strong contextual clues (not the broad query vocabulary). Use to add topical hints
# from the fact's value, subject and condition without treating generic labels as proof.
_CONTEXT = {
    "housing": r"전용\s*면적|공급\s*호수|주차\s*(?:장|대수)|주택\s*유형|단지명|도로명\s*주소|주거약자용\s*주택\s*편의시설",
    "rent": r"보증금|월\s*(?:세|임대료)|임대료|할증\s*(?:률|없음)|전환\s*보증금|계약금|관리비",
    "eligibility": r"신청\s*자격|입주\s*자격|무주택|소득\s*(?:기준|수준|초과|산정)|총\s*자산|자산\s*(?:기준|보유|산정)|부동산가액|주택\s*소유\s*여부|생계[·・ㆍ\s]*의료급여\s*수급자|상시근로소득|가점|외국인\s*(?:신청|자격)|우선순위",
    "schedule": r"접수\s*(?:기간|마감|시작|종료)|모집\s*(?:기간|일정)|서류\s*제출\s*기한|당첨자\s*발표|계약\s*일자|입주\s*기한",
    "method": r"신청\s*(?:방법|절차|장소)|접수\s*(?:방법|처)|청약\s*(?:방법|절차)|인터넷\s*청약|현장\s*접수|우편\s*접수|MyMy\s*서비스",
    "documents": r"제출\s*서류|서류\s*제출|구비\s*서류|증명서|등본|초본|동의서|제공\s*동의",
    "contract": r"재계약|갱신\s*계약|계약\s*(?:체결|기간|종료|해지|해약)|입주\s*기한|최장\s*거주|거주\s*기간|임차권|임대차",
    "caution": r"유의사항|주의사항|금지|불이익|위반|자격\s*상실|계약\s*취소|중복\s*신청",
    "privacy": r"개인정보|민감정보|고유식별정보|휴대전화번호|금융정보\s*(?:등|제공)|정보\s*(?:보유|수집|처리|파기|제공)|제공\s*동의",
}

def field_topics(field):
    name = str(field or "").strip().casefold()
    previous = field_topic(name)
    result = {previous} if previous else set()
    result.update(k for k, aliases in _ALIAS_SETS.items() if name in aliases)
    if name.startswith(("renewal_", "lease_term", "contract_")):
        result.add("contract")
    if name.startswith(("sensitive_data_", "sensitive_info_", "personal_data_", "privacy_")):
        result.add("privacy")
    return tuple(k for k in TOPICS if k in result)

def fact_topics(fact):
    result = set(field_topics(fact.get("field_name")))
    text = " | ".join(str(fact.get(k) or "") for k in ("raw_value","subject","condition_text"))
    result.update(k for k,pat in _CONTEXT.items() if re.search(pat,text,re.I))
    return tuple(k for k in TOPICS if k in result)

def topics_for_text(text):
    text = str(text or "")
    result = {k for k, (_, pat, _) in TOPICS.items() if re.search(pat, text, re.I)}
    for field in re.findall(r"(?<![\w])([A-Za-z][A-Za-z0-9_]*)\s*:", text):
        result.update(field_topics(field))
    return tuple(k for k in TOPICS if k in result)

def question_topics(question):
    topics = set(topics_for_text(question))
    if re.search(r"입\s*주\s*(?:시기|일정|예정|날짜|언제|일|기간|가능|해|하)|언제\s*입주", str(question), re.I):
        topics.add("schedule")
    return tuple(k for k in TOPICS if k in topics)

def topic_metadata(text):
    topics = set(topics_for_text(text))
    return {"topic_version": METADATA_VERSION, **{"topic_"+k: int(k in topics) for k in TOPICS}}

def scoped_facts(scope, facts, question):
    """Extracted SQLite facts are page hints only. Enforce same document/page/option scope."""
    from notice_retrieval import allowed_hit, CHUNK_VERSION
    wanted = set(question_topics(question))
    if not wanted:
        return []
    rows = []
    for f in facts:
        categories = fact_topics(f)
        if not wanted.intersection(categories) or f.get("confidence_status") != "explicit":
            continue
        if not f.get("sha256") or not isinstance(f.get("source_page"), int) or f["source_page"] < 1:
            continue
        body = f.get("fact") or {}
        value = f.get("raw_value")
        if value is None or str(value).strip() == "":
            continue
        oid = f.get("option_id")
        subject = f.get("subject") or body.get("subject") or ""
        # Same explicit common scope criterion as notice_chunks; unknown stays unknown.
        common = bool(not oid and re.fullmatch(r"공고\s*(?:전체|공통)|전체\s*공통|공통\s*적용|모든\s*(?:신청자|주택|선택지)\s*(?:공통|적용)", str(subject).strip()))
        meta = dict(document_id="sha256:"+f["sha256"], page_number=f["source_page"],
                    chunk_version=CHUNK_VERSION, evidence_scope="option" if oid else "common" if common else "unknown",
                    option_id=oid or "")
        if not allowed_hit(meta, scope["document_ids"], scope.get("document_rules",{})):
            continue
        rows.append(dict(document_id=meta["document_id"],page_number=meta["page_number"],
                         category=" · ".join(_LABELS[k] for k in categories),categories=list(categories),field=f["field_name"],value=str(value),unit=f.get("unit_text") or "",
                         subject=subject,condition=f.get("condition_text") or "",
                         option=f.get("option_label") or "",option_id=oid or "",
                         status="PDF 추출값 · 원문 검토 필요"))
    return rows

def page_hints(rows, limit=12):
    """Only document/page pairs; not new authorization or answer evidence."""
    pairs = {}
    for r in rows:
        key = (r["document_id"],r["page_number"])
        pairs[key] = pairs.get(key,0)+1
    return [{"document_id":d,"page_number":p} for d,p in sorted(pairs,key=lambda x:(-pairs[x],x))[:limit]]
