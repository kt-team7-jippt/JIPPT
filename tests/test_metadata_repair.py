"""검색 회귀: 출처/시군구/금액은 서로 다른 검증 단위."""
import unittest
import tempfile
from pathlib import Path
import hashlib
from notice_field_search import (
    build_pdf_search_offers, evaluate_search_offer, district_choices, district_relation
)
from notice_query import evaluate_query_offer
from notice_offers import build_review_offers
from gemini_table_projection import project_cached_gemini_tables
from test_notice_field_search import row, document, option, fact

def api(n, name, district, deposit, rent):
    return row("r"+str(n), brtcNm="경기도", signguNm=district, hsmpNm=name,
               fullAdres="경기도 "+district+" 도로 1", houseTyNm="아파트",
               rentGtn=deposit, mtRntchrg=rent)

class MetadataRepair(unittest.TestCase):
    def test_hierarchical_district(self):
        self.assertEqual(district_choices("부천시원미구","경기도"),["부천시","부천시 원미구"])
        self.assertIs(district_relation("부천시 원미구","부천시"),True)
        self.assertIsNone(district_relation("부천시","부천시 원미구"))
        self.assertIs(district_relation("남양주시","양주시"),False)
        self.assertIs(district_relation("부천시 소사구","부천시 원미구"),False)

    def test_city_common_and_complex_location_without_api_price(self):
        rows=[api(1,"A","부천시 원미구",10000000,100000),
              api(2,"B","부천시 소사구",20000000,200000)]
        opts=[option("A 학생",fact("complex_name","A"),fact("deposit","1000","만원"),fact("monthly_rent","10","만원")),
              option("A 청년",fact("complex_name","A"),fact("deposit","1200","만원"),fact("monthly_rent","12","만원")),
              option("불명",fact("deposit","1500","만원"),fact("monthly_rent","15","만원"))]
        offers=build_pdf_search_offers(rows,[document(opts)],"s","r")
        self.assertEqual(len(offers),3)
        self.assertEqual([x["validation_json"]["api_row_linked"] for x in offers],[True,False,False])
        self.assertEqual([evaluate_query_offer(x,{"brtcNm":"경기도","signguNm":"부천시"})[0]
                          for x in offers],["match"]*3)
        self.assertEqual([evaluate_query_offer(x,{"brtcNm":"경기도","signguNm":"부천시 원미구"})[0]
                          for x in offers],["match","match","possible"])
        self.assertEqual(evaluate_query_offer(offers[0],{"brtcNm":"경기도","signguNm":"부천시 소사구"})[0],"no_match")
        # 미연결 API B 원본은 공통 지역을 참조했다는 이유로 사라지지 않는다.
        self.assertEqual(len(build_review_offers(rows,offers,"s","r")),1)

    def test_two_prices_unique_without_housing_type(self):
        rows=[api(1,"A","부천시 원미구",10000000,100000),
              api(2,"B","부천시 소사구",20000000,200000)]
        opts=[option("후보",fact("deposit","2000","만원"),fact("monthly_rent","20","만원"))]
        o=build_pdf_search_offers(rows,[document(opts)],"s","r")[0]
        self.assertEqual(o["validation_json"]["linked_api_row_ids"],["r2"])
        self.assertEqual(o["validation_json"]["api_link_method"],"unique_money_pair")

    def test_duplicate_price_does_not_guess_district(self):
        rows=[api(1,"A","부천시 원미구",10000000,100000),
              api(2,"B","부천시 소사구",10000000,100000)]
        o=build_pdf_search_offers(rows,[document([option("후보",fact("deposit","1000","만원"),fact("monthly_rent","10","만원"))])],"s","r")[0]
        self.assertFalse(o["validation_json"]["api_row_linked"])
        self.assertEqual(evaluate_search_offer(o,{"brtcNm":"경기도","signguNm":"부천시 원미구"})[0],"possible")

    def test_explicit_other_complex_prevents_money_join(self):
        r=api(1,"A","부천시 원미구",10000000,100000)
        o=build_pdf_search_offers([r],[document([option("B",fact("complex_name","B"),fact("housing_type","아파트"),fact("deposit","1000","만원"),fact("monthly_rent","10","만원"))])],"s","r")[0]
        self.assertFalse(o["validation_json"]["api_row_linked"])

    def test_source_date_and_conflicting_id(self):
        d=document(facts=[fact("pblanc_id","2026.12.07."),fact("region","인천광역시")],shared_source=True,source_verified_pids=["P1"])
        self.assertEqual(len(build_pdf_search_offers([row("r1")],[d],"s","r")),1)
        d["pages"][0]["elements"][0]["facts"].append(fact("pblanc_id","P2"))
        self.assertEqual(build_pdf_search_offers([row("r1")],[d],"s","r"),[])

    def test_external_id_needs_title_and_verified_origin(self):
        r=api(1,"A","하남시",10000000,0)
        r["pblanc_id"]="21680";r["row"].update(pblancId="21680",pblancNm="2026 하남시 장기전세 예비입주자 모집공고")
        d=document(facts=[fact("pblanc_id","2026000625"),fact("notice_name","하남시 장기전세주택 예비입주자 모집"),fact("deposit","1000","만원",subject="공통")],pblanc_ids={"21680"},shared_source=True,source_verified_pids=["21680"])
        self.assertEqual(len(build_pdf_search_offers([r],[d],"s","r")),1)
        d["source_verified_pids"]=[]
        self.assertEqual(build_pdf_search_offers([r],[d],"s","r"),[])

    def test_api_only_review_filters_known_district(self):
        r=api(1,"A","부천시 원미구",10000000,100000)
        x=build_review_offers([r],[],"s","r")[0]
        self.assertEqual(evaluate_query_offer(x,{"brtcNm":"경기도","signguNm":"부천시"})[0],"possible")
        self.assertEqual(evaluate_query_offer(x,{"brtcNm":"경기도","signguNm":"부천시 소사구"})[0],"no_match")

    def test_cached_table_source_row_checked_and_original_unchanged(self):
        import pymupdf
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/"test.pdf"
            with pymupdf.open() as pdf:
                page=pdf.new_page()
                for x,v in [(30,"A"),(110,"26"),(160,"10,000"),(240,"1,000"),(320,"9,000"),(400,"100,000")]:
                    page.insert_text((x,100),v)
                pdf.save(path)
            digest=hashlib.sha256(path.read_bytes()).hexdigest()
            headers=["단지","공급형","임대조건 > 임대보증금(천원) > 계","임대조건 > 임대보증금(천원) > 계약금","임대조건 > 임대보증금(천원) > 잔금","임대조건 > 월임대료(원)"]
            e={"type":"table","element_id":"t1","columns":headers,"rows":[{"cells":["A","26","10,000","1,000","9,000","100,000"]},
               {"cells":["A","36","30,000","3,000","27,000","300,000"]}],"options":[]}
            pages=[{"page_number":1,"elements":[e]}]
            updated,n=project_cached_gemini_tables(pages,path,digest)
            self.assertEqual(n,1)
            self.assertEqual(e["options"],[])
            self.assertEqual(len(updated[0]["elements"][0]["options"]),1)
            self.assertEqual(project_cached_gemini_tables(pages,path,"wrong")[1],0)
            # 원문 숫자에 없는 허위 조건은 생성하지 않음
            e["rows"]=[{"cells":["A","26","10,000","1,000","9,000","300,000"]}]
            self.assertEqual(project_cached_gemini_tables(pages,path,digest)[1],0)

if __name__=="__main__":
    unittest.main()
