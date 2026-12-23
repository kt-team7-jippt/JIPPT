import unittest
from regional_metadata_search import regional_search, catalogue_rows, authorized_facts

class RegionalMetadataSearchTest(unittest.TestCase):
    def setUp(self):
        names={"19832":"2026년 신혼·신생아 전세임대 Ⅱ 입주자 수시모집 공고",
               "19833":"2026년 신혼·신생아 전세임대 Ⅰ 입주자 수시모집 공고",
               "19631":"2026년 청년 전세임대 1순위 입주자 수시모집",
               "21604":"서울 일반 매입임대주택 예비입주자 모집공고",
               "21605":"서울 고령자 매입임대주택 예비입주자 모집공고",
               "19834":"2026 다자녀 전세임대 입주자 수시모집 공고"}
        self.cat={pid:dict(display_name=name,rows=[dict(brtcNm="서울특별시",suplyTyNm="전세임대" if "전세임대" in name else "매입임대",beginDe="20260324",endDe="20261231",mtRntchrg=0)]) for pid,name in names.items()}
        self.scopes={pid:dict(document_ids=["sha256:"+pid],document_rules={"sha256:"+pid:{"allowed_pages":[2,3]}}) for pid in names}
    def fact(self,pid,field,value,**kw):
        return dict(dict(sha256=pid,source_page=2,field_name=field,raw_value=value,confidence_status="explicit",option_id="1",option_label="26형",unit_text="원"),**kw)
    def search(self,q,facts=None):
        return regional_search(q,self.cat,self.scopes,facts or {},[],"서울특별시","전체")
    def test_newlywed_titles(self):
        rows,other,supported=self.search("신혼 공고 찾아줘")
        self.assertTrue(supported)
        self.assertEqual({"19832","19833"},{r["공고 ID"] for r in rows})
        self.assertEqual({"21604"},{r["공고 ID"] for r in other})
        self.assertTrue(all("자격 별도 확인" in r["상태"] for r in rows))
    def test_gimhae(self):
        cat={pid:dict(display_name=name,rows=[dict(signguNm="김해시",suplyTyNm="매입임대")])
             for pid,name in [("21683","신혼·신생아매입임대Ⅱ"),("21684","신혼·신생아매입임대Ⅰ"),("21685","청년매입임대 예비입주자 모집공고")]}
        rows,other,_=regional_search("김해시 신혼부부 공고 찾아줘",cat,{}, {}, [],"경상남도","김해시")
        self.assertEqual(["21683","21684"],[r["공고 ID"] for r in rows])
        self.assertFalse(other)
    def test_multiple_targets(self):
        self.cat["21604"]["display_name"]="청년·신혼부부 행복주택"
        rows,_,_=self.search("신혼 공고",{"19631":[self.fact("19631","target","신혼부부")]})
        self.assertTrue({"19631","21604"} <= {r["공고 ID"] for r in rows})
    def test_pdf_related_candidate(self):
        facts={"21604":[self.fact("21604","eligibility","신혼부부")],"21605":[self.fact("21604","eligibility","신혼부부")]}
        rows,_,_=self.search("신혼 공고",facts)
        self.assertEqual({"19832","19833","21604"},{r["공고 ID"] for r in rows})
    def test_money(self):
        facts={"19832":[self.fact("19832","monthly_rent","150000")],
               "19833":[self.fact("19833","interest_rate","2%",unit_text="%")],
               "21604":[self.fact("21604","monthly_rent","250000")],
               "21605":[self.fact("21605","monthly_rent","15",unit_text="")]}
        rows,_,_=self.search("월세 20만원 이하인 공고를 찾아줘",facts)
        self.assertEqual("19832",rows[0]["공고 ID"])
        by={r["공고 ID"]:r for r in rows}
        self.assertIn("범위 일치 후보",by["19832"]["상태"])
        self.assertIn("150000",by["19832"]["금액 조건"])
        self.assertIn("2쪽",by["19832"]["출처"])
        self.assertIn("고정 금액",by["19833"]["상태"])
        self.assertIn("전체 일치 아님",by["21604"]["상태"])
        self.assertIn("확인 필요",by["21605"]["상태"])
        self.assertIn("0원으로 처리하지 않음",by["19631"]["금액 조건"])
    def test_no_cross_option(self):
        q="보증금 1000만원 이하 월세 20만원 이하"
        fs=[self.fact("19832","deposit","1000000"),self.fact("19832","monthly_rent","150000",option_id="2")]
        rows,_,_=self.search(q,{"19832":fs})
        self.assertFalse(any("범위 일치 후보" in r["상태"] for r in rows))
        fs[1]["option_id"]="1"
        rows,_,_=self.search(q,{"19832":fs})
        self.assertTrue(any("범위 일치 후보" in r["상태"] for r in rows))
    def test_scope(self):
        f=self.fact("19832","monthly_rent","150000")
        scope=dict(document_ids=["sha256:19832"],document_rules={"sha256:19832":dict(allowed_pages=[2],restricted_options=True,option_ids=["1"])})
        self.assertEqual([f],authorized_facts(scope,[f,dict(f,source_page=3),dict(f,option_id="2"),dict(f,sha256="other")]))
    def test_catalogue(self):
        rows=catalogue_rows(self.cat,self.scopes,{})
        row=next(r for r in rows if r["공고 ID"]=="19832")
        self.assertIn("신혼",row["모집 대상"])
        self.assertIn("2026-12-31",row["접수 기간"])
    def test_unsupported(self):
        self.assertFalse(self.search("신청 서류 안내")[2])
        with self.assertRaises(ValueError):self.search("경기도 신혼 공고")
        with self.assertRaises(ValueError):self.search("신혼 제외 청년 공고")
