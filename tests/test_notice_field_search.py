# 이 파일의 테스트는 start.py test로 실행합니다.
import unittest
from notice_field_search import (
    build_pdf_search_offers,
    evaluate_search_offer,
    targeted_context,
    region_key,
)

# 예시 근거 항목 작성
def fact(key, value, unit=None, **kw):
    return {
        "field_name": key,
        "value": value,
        "unit": unit,
        "condition": None,
        "subject": None,
        "confidence_status": "explicit",
        **kw,
    }

# 예시 API 행 구성
def row(rid, **values):
    return {
        "row_id": rid,
        "pblanc_id": "P1",
        "row_index": int(rid[-1]),
        "row": {"pblancId": "P1", "pblancNm": "공고", "brtcNm": "인천광역시", **values},
    }

# 예시 문서 생성
def document(options=(), facts=(), **extra):
    return {
        "sha256": "a" * 64,
        "pblanc_ids": {"P1"},
        "complete": True,
        "pages": [
            {
                "page_number": 1,
                "elements": [
                    {
                        "element_id": "e1",
                        "title": "임대료",
                        "facts": list(facts),
                        "options": list(options),
                    }
                ],
            }
        ],
        **extra,
    }

# 예시 주택 선택지 생성
def option(label, *facts):
    return {"label": label, "facts": list(facts), "applicability_text": label}
class PDFSearchTests(unittest.TestCase):

    # 선택지 분리와 미연결 행 보존 검증
    def test_options_never_cross_join_and_api_missing_option_is_preserved(self):
        rows = [row("r1", houseTyNm="26형"), row("r2", houseTyNm="36형")]
        doc = document(
            [
                option(
                    "26형",
                    fact("housing_type", "26형"),
                    fact("deposit", "1000", "만원"),
                    fact("monthly_rent", "10", "만원"),
                ),
                option(
                    "36형",
                    fact("housing_type", "36형"),
                    fact("deposit", "2000", "만원"),
                    fact("monthly_rent", "15", "만원"),
                ),
                option(
                    "46형",
                    fact("housing_type", "46형"),
                    fact("deposit", "3000", "만원"),
                    fact("monthly_rent", "20", "만원"),
                ),
            ]
        )
        offers = build_pdf_search_offers(rows, [doc], "s", "run")
        self.assertEqual(len(offers), 3)
        self.assertTrue(all(o["search_eligible"] for o in offers))
        self.assertEqual(
            evaluate_search_offer(
                offers[0],
                {"brtcNm": "인천광역시", "min_deposit_manwon": 1800, "max_monthly_rent_manwon": 10},
            )[0],
            "no_match",
        )
        self.assertEqual(
            evaluate_search_offer(offers[2], {"brtcNm": "인천광역시", "min_deposit_manwon": 2500})[
                0
            ],
            "match",
        )
        self.assertFalse(offers[2]["validation_json"]["api_row_linked"])

    # 누락·충돌 필드의 선택적 표시 검증
    def test_missing_and_conflicting_fields_are_possible_only_when_requested(self):
        rows = [row("r1", houseTyNm="매입임대", rentGtn=99999999)]
        doc = document(
            [option("매입임대", fact("housing_type", "매입임대"), fact("deposit", "1000", "만원"))]
        )
        offer = build_pdf_search_offers(rows, [doc], "s", "run")[0]
        self.assertIn("rentGtn", offer["validation_json"]["conflict_fields"])
        self.assertEqual(evaluate_search_offer(offer, {"brtcNm": "인천광역시"})[0], "match")
        self.assertEqual(
            evaluate_search_offer(offer, {"brtcNm": "인천광역시", "max_deposit_manwon": 1200})[0],
            "possible",
        )
        self.assertEqual(
            evaluate_search_offer(offer, {"brtcNm": "인천광역시", "max_monthly_rent_manwon": 20})[
                0
            ],
            "possible",
        )
        self.assertEqual(evaluate_search_offer(offer, {"brtcNm": "서울특별시"})[0], "no_match")

    # 지역 누락 시 타 지역 유입 방지 검증
    def test_missing_region_does_not_flood_other_regions(self):
        self.assertEqual(
            evaluate_search_offer(
                {"search_eligible": False, "fields": []}, {"brtcNm": "인천광역시"}
            )[0],
            "no_match",
        )

    # 지역명 접미사와 API 검토 후보 검증
    def test_region_suffixes_and_api_only_review(self):
        self.assertEqual(region_key("인천"), region_key("인천광역시"))
        self.assertEqual(region_key("충청북도"), region_key("충북"))
        review = {
            "search_eligible": False,
            "validation": {"api_only_review": True},
            "fields": [{"filter_key": "brtcNm", "raw_value": "인천광역시"}],
        }
        self.assertEqual(
            evaluate_search_offer(review, {"brtcNm": "인천광역시", "max_deposit_manwon": 1000})[0],
            "possible",
        )
        self.assertEqual(evaluate_search_offer(review, {"brtcNm": "서울특별시"})[0], "no_match")

    # 조건부 금액 확정 방지 검증
    def test_conditional_money_does_not_become_confirmed(self):
        doc = document(
            [
                option(
                    "26형",
                    fact("housing_type", "26형"),
                    fact("deposit", "1000", "만원", condition="전환 시"),
                )
            ]
        )
        offer = build_pdf_search_offers([row("r1")], [doc], "s", "run")[0]
        self.assertEqual(
            evaluate_search_offer(offer, {"brtcNm": "인천광역시", "max_deposit_manwon": 1200})[0],
            "possible",
        )

    # 다른 조건이 미확인이어도 불일치 제외 검증
    def test_known_mismatch_excludes_even_if_another_field_unknown(self):
        doc = document(
            [option("26형", fact("housing_type", "26형"), fact("deposit", "1000", "만원"))]
        )
        offer = build_pdf_search_offers([row("r1")], [doc], "s", "run")[0]
        self.assertEqual(
            evaluate_search_offer(
                offer, {"brtcNm": "인천광역시", "houseTyNm": "36형", "max_monthly_rent_manwon": 10}
            )[0],
            "no_match",
        )

    # 공유 PDF의 일괄 배정 방지 검증
    def test_shared_pdf_not_assigned_to_each_notice(self):
        doc = document(facts=[fact("region", "인천광역시")], pblanc_ids={"P1", "P2"})
        self.assertEqual(build_pdf_search_offers([row("r1")], [doc], "s", "run"), [])

    # 공유 PDF의 공고 ID 확인 검증
    def test_shared_pdf_requires_unique_explicit_notice_id(self):
        doc = document(
            facts=[fact("pblanc_id", "P1"), fact("region", "인천광역시")],
            pblanc_ids={"P1", "P2"},
            shared_source=True,
        )
        offers = build_pdf_search_offers([row("r1")], [doc], "s", "run")
        self.assertEqual(offers[0]["pblanc_ids"], ["P1"])
        doc["pages"][0]["elements"][0]["facts"].append(fact("pblanc_id", "P2"))
        self.assertEqual(build_pdf_search_offers([row("r1")], [doc], "s", "run"), [])

    # 조건부 상한과 확정 금액 구분 검증
    def test_conditional_bound_is_not_treated_as_exact_money(self):
        doc = document(
            [option("26형", fact("housing_type", "26형"), fact("deposit", "1000만원 이하"))]
        )
        offer = build_pdf_search_offers([row("r1")], [doc], "s", "run")[0]
        self.assertEqual(
            evaluate_search_offer(offer, {"brtcNm": "인천광역시", "max_deposit_manwon": 1200})[0],
            "possible",
        )

    # 추가 검토 범위 제한 검증
    def test_targeted_context_is_bounded_and_drops_unrelated_elements(self):
        doc = document(facts=[fact("deposit", "1000", "만원")])
        doc["pages"][0]["elements"].append({"element_id": "e2", "content": "제출 서류 안내"})
        context = targeted_context([row("r1")], [doc])
        self.assertIsNotNone(context)
        self.assertEqual(len(context[1][0]["pages"][0]["elements"]), 1)
        self.assertIsNone(targeted_context([row("r1")], [doc], max_chars=10))
        self.assertIsNone(targeted_context([row("r1")], [doc], max_pages=0))

    # 불완전한 파싱 표시 검증
    def test_partial_parse_is_marked_and_never_invents_missing_values(self):
        doc = document(facts=[fact("region", "인천광역시")], complete=False)
        offer = build_pdf_search_offers([row("r1")], [doc], "s", "run")[0]
        self.assertTrue(offer["validation_json"]["partial_parse"])
        self.assertEqual(offer["documents"][0]["relation_status"], "provisional")
        self.assertEqual(
            evaluate_search_offer(offer, {"brtcNm": "인천광역시", "max_deposit_manwon": 1000})[0],
            "possible",
        )

    # 적용 범위가 없는 금액의 확정 방지 검증
    def test_unscoped_global_price_does_not_become_confirmed(self):
        doc = document(facts=[fact("deposit", "1000", "만원")])
        offer = build_pdf_search_offers([row("r1")], [doc], "s", "run")[0]
        self.assertEqual(
            evaluate_search_offer(offer, {"brtcNm": "인천광역시", "max_deposit_manwon": 1200})[0],
            "possible",
        )
        doc["pages"][0]["elements"][0]["facts"][0]["subject"] = "공고 공통"
        offer = build_pdf_search_offers([row("r1")], [doc], "s", "run")[0]
        self.assertEqual(
            evaluate_search_offer(offer, {"brtcNm": "인천광역시", "max_deposit_manwon": 1200})[0],
            "match",
        )

    # 잠정 자료의 확정 방지 검증
    def test_provisional_pdf_never_becomes_a_confirmed_match(self):
        doc = document(
            [option("26형", fact("housing_type", "26형"), fact("deposit", "1000", "만원"))],
            provisional=True,
        )
        offer = build_pdf_search_offers([row("r1")], [doc], "s", "run")[0]
        state, reasons = evaluate_search_offer(
            offer, {"brtcNm": "인천광역시", "max_deposit_manwon": 1200}
        )
        self.assertEqual(state, "possible")
        self.assertIn("정정 여부·현재본 확인 필요", reasons)
if __name__ == "__main__":
    unittest.main()
