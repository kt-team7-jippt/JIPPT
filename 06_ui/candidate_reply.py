"""미검증 후보를 확정 결과와 분리하여 안내한다."""
import re


def candidate_reply(question, offers, filters):
    text = re.sub(r"\s+", "", question)
    # 제목에서 대상이 명시된 공고만 안내한다. 자격 판정은 하지 않는다.
    groups = [("신혼", ("신혼",)), ("청년", ("청년",)), ("고령", ("고령",)), ("다자녀", ("다자녀",))]
    wanted = [terms for key, terms in groups if key in text]
    listing = bool(re.search(r"공고.*(?:있|보여|알려|찾)|목록|리스트", text))
    if not listing or not wanted or re.search(r"제외|말고|아닌|빼고", text):
        return "현재 검증된 검색 근거가 없어 답변을 확정할 수 없습니다. 공고별 PDF 연결 및 분석 상태를 확인해 주세요."
    found = {}
    for offer in offers:
        name = str(offer.get("display_name") or "")
        if not all(any(term in name for term in terms) for terms in wanted):
            continue
        for pid in offer.get("pblanc_ids", []):
            if pid:
                found[str(pid)] = name
    if not found:
        return "현재 저장된 확인 필요 후보의 공고명에서 해당 대상을 찾지 못했습니다. 신청 가능한 공고가 없다는 의미는 아닙니다."
    lines = ["저장된 공고명에서 관련 후보를 찾았습니다. (미검증 후보, 확정 일치 아님)"]
    lines.extend(f"- {name} (공고 ID: {pid})" for pid, name in sorted(found.items()))
    lines.append("출처: 저장된 MyHome API/PDF 대조 후보의 공고명. 신청 자격, 접수 기간, 금액 및 세부 지역 조건은 확인되지 않았습니다. PDF 근거가 확보되면 세부 조건을 확인할 수 있습니다.")
    return "\n\n".join(lines)
