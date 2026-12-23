import unittest
from notice_linkage import linkage_evidence, body_filters_supported
from notice_retrieval import allowed_hit, CHUNK_VERSION
from notice_field_search import _document_notice_id
from test_notice_field_search import row, document, fact

class Linkage(unittest.TestCase):
    def setUp(self):
        self.raw=dict(pblancNm="2026년 다자녀 전세임대 입주자 수시모집 공고",url="https://example.org/notice?id=1",
                      beginDe="20261201",endDe="20261231")
        self.mapping=dict(current_status="current",link_status="confirmed",role="main_notice",
                          file_name="2026년다자녀전세임대입주자수시모집공고.pdf",
                          evidence={"source_page":self.raw["url"]})
        self.facts=[dict(field_name=k,raw_value=v,source_page=2,subject="접수",condition_text=None)
                    for k,v in [("application_start","2026.12.01."),("application_end","2026.12.31.")]]
    def proof(self, mapping=None, facts=None, ids=None):
        return linkage_evidence("1",[self.raw],mapping or self.mapping,
                                self.facts if facts is None else facts,ids or {"1"},{"1","2"})
    def test_period_and_source(self):
        self.assertTrue(self.proof()["date_pair_match"])
        self.assertEqual(self.proof()["score"],55)
        self.assertIsNone(self.proof({**self.mapping,"evidence":{"source_page":"https://example.org/notice?id=2"}}))
        self.assertIsNone(self.proof({**self.mapping,"current_status":"historical"}))
        self.assertIsNone(self.proof(ids={"1","2"}))
    def test_wrong_title_even_with_date(self):
        self.assertIsNone(self.proof({**self.mapping,"file_name":"국민임대 태백.pdf"}))
        self.assertIsNone(self.proof(facts=self.facts+[dict(field_name="notice_name",raw_value="태백 국민임대",source_page=1)]))
    def test_other_id(self):
        self.assertIsNone(self.proof(facts=self.facts+[dict(field_name="pblanc_id",raw_value="2",source_page=1)]))
    def test_subtype_not_overwritten(self):
        self.raw["pblancNm"]="2026 신혼 신생아 전세임대 I 입주자 모집"
        self.assertIsNone(self.proof({**self.mapping,"file_name":"2026 신혼 신생아 전세임대Ⅱ 입주자 모집.pdf"}))
    def test_filters_and_chunk_scope(self):
        self.assertTrue(body_filters_supported({"brtcNm":"서울특별시"}))
        for k,v in [("signguNm","강남구"),("houseTyNm","아파트"),("max_deposit_manwon",0),("open_only",True),("date_end","2026-12-31")]:
            self.assertFalse(body_filters_supported({"brtcNm":"서울특별시",k:v}))
        rules={"doc":{"allowed_pages":[1,2],"restricted_options":True,"option_ids":[]}}
        base=dict(document_id="doc",page_number=1,chunk_version=CHUNK_VERSION,evidence_scope="common")
        self.assertTrue(allowed_hit(base,["doc"],rules))
        self.assertFalse(allowed_hit({**base,"evidence_scope":"option","option_id":"x"},["doc"],rules))
        self.assertFalse(allowed_hit({**base,"page_number":3},["doc"],rules))
        self.assertFalse(allowed_hit({**base,"document_id":"other"},["doc"],rules))
        self.assertFalse(allowed_hit({**base,"chunk_version":"old"},["doc"],rules))
    def test_external_id_title_and_period(self):
        r=row("r1",pblancNm="2026 하남시 장기전세 예비입주자 모집공고",beginDe="20261201",endDe="20261231")
        r["pblanc_id"]="21680"
        d=document(facts=[fact("pblanc_id","2026000625"),fact("notice_name","하남시 장기전세 예비입주자 모집 안내"),fact("application_start","2026.12.01."),fact("application_end","2026.12.31.")],pblanc_ids={"21680"},shared_source=True,source_verified_pids=["21680"])
        self.assertEqual(_document_notice_id(d,{"21680":[r]}),"21680")
        d["source_verified_pids"]=[]
        self.assertIsNone(_document_notice_id(d,{"21680":[r]}))

    def test_registry_body_scope_without_canonical_offer(self):
        import tempfile, sqlite3
        from pathlib import Path
        from unittest.mock import patch
        from notice_registry import NoticeRegistry
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"test.sqlite"
            c=sqlite3.connect(path)
            c.executescript("""CREATE TABLE parsed_page(sha256,page_number,parser_name,model_name,prompt_fingerprint,status,structured_json);
            CREATE TABLE pdf_fact(sha256,source_page,field_name,raw_value,subject,condition_text,confidence_status,option_id);""")
            c.execute("INSERT INTO parsed_page VALUES('h',1,'p','m','f','parsed','{}')")
            c.execute("INSERT INTO pdf_fact VALUES('h',1,'application_method','온라인 접수',NULL,NULL,'explicit',NULL)")
            c.commit(); c.close()
            reg=NoticeRegistry.__new__(NoticeRegistry);reg.path=str(path)
            raw={**self.raw,"brtcNm":"서울특별시"}
            m={**self.mapping,"pblanc_id":"1","sha256":"h","page_count":1,"document_id":"sha256:h"}
            with patch.object(reg,"rows_for_run",return_value=[{"pblanc_id":"1","row":raw}]),patch.object(reg,"mappings_for_run",return_value=[m]),patch.object(reg,"list_lifecycle",return_value=[]):
                scope=reg.current_body_scopes("r",{"brtcNm":"서울특별시"})
                self.assertEqual(len(scope),1)
                self.assertTrue(scope[0]["body_only"])
                self.assertEqual(scope[0]["document_rules"]["sha256:h"]["option_ids"],[])
                self.assertEqual(reg.current_body_scopes("r",{"brtcNm":"경기도"}),[])
                self.assertEqual(reg.current_body_scopes("r",{"brtcNm":"서울특별시","houseTyNm":"아파트"}),[])
                m["page_count"]=2
                self.assertEqual(reg.current_body_scopes("r",{"brtcNm":"서울특별시"}),[])
