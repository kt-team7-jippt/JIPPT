import sys, unittest
from pathlib import Path
root=Path(__file__).resolve().parents[1]
for folder in ("03_storage","04_search","06_ui"):
    sys.path.insert(0,str(root/folder))
from notice_metadata import topic_metadata, scoped_facts, page_hints, field_topic, field_topics, fact_topics, question_topics
from notice_retrieval import retrieve_notice, chunk_fingerprint, CHUNK_VERSION
from pdf_notice_search import regional_money_screen

class FakeCollection:
    def __init__(self, fail_extra=False):
        self.calls=[];self.fail_extra=fail_extra
    def query(self,where,**kwargs):
        self.calls.append(where)
        extra=len(self.calls)>1
        if extra and self.fail_extra:
            raise ValueError("simulated supplemental query failure")
        text="신청자격: 무주택" if extra else "공고 안내"
        meta={"document_id":"sha256:a","page_number":2 if extra else 1,"chunk_index":0,
              "chunk_version":CHUNK_VERSION,"evidence_scope":"common"}
        return {"documents":[[text]],"metadatas":[[meta]],"distances":[[.4 if extra else .3]]}

class HybridTest(unittest.TestCase):
    def setUp(self):
        self.scope={"document_ids":["sha256:a"],"document_rules":{"sha256:a":{"allowed_pages":[1,2]}}}
        self.fact={"sha256":"a","source_page":2,"field_name":"income_requirement","raw_value":"100%",
                   "confidence_status":"explicit","subject":"공고 공통"}
    def test_topics(self):
        tags=topic_metadata("monthly_rent: 20만원 | 신청 자격: 무주택")
        self.assertEqual(tags["topic_rent"],1)
        self.assertEqual(tags["topic_eligibility"],1)
        self.assertEqual(tags["topic_documents"],0)
    def test_observed_field_aliases(self):
        self.assertEqual(field_topic("eligibility_criteria"), "eligibility")
        self.assertEqual(field_topic("application_period"), "schedule")
        self.assertEqual(field_topic("lease_term"), "rent")
        self.assertEqual(field_topic("document_name"), "documents")
    def test_multilabel_fact(self):
        fact=dict(self.fact,field_name="surcharge_rate",raw_value="120",
                  condition_text="소득기준 초과, 갱신계약 시")
        self.assertTrue({"rent","eligibility","contract"}.issubset(fact_topics(fact)))
        for question in ("재계약 조건", "임대료는 얼마", "소득 기준"):
            rows=scoped_facts(self.scope,[fact],question)
            self.assertEqual(len(rows),1)
            self.assertEqual(page_hints(rows),[{"document_id":"sha256:a","page_number":2}])
    def test_context_resolves_generic_field(self):
        self.assertIn("privacy",fact_topics({"field_name":"retention_period","raw_value":"5년","subject":"개인정보"}))
        self.assertIn("documents",fact_topics({"field_name":"validity_period","raw_value":"6개월","subject":"금융정보 등 제공 동의서"}))
        self.assertEqual(fact_topics({"field_name":"retention_period","raw_value":"5년"}),())
        self.assertEqual(fact_topics({"field_name":"ai_service_duration","raw_value":"3","subject":"AI 아파트 서비스"}),())
    def test_new_topic_flags(self):
        tags=topic_metadata("surcharge_rate: 120 | 소득기준 초과, 재계약 시")
        for key in ("rent","eligibility","contract"):
            self.assertEqual(tags["topic_"+key],1)
        self.assertEqual(len([k for k in tags if k.startswith("topic_") and k!="topic_version"]),10)
        self.assertIn("caution",question_topics("유의사항을 알려주세요"))
        self.assertIn("privacy",question_topics("개인정보 보유기간"))
    def test_unclassified_vector_search(self):
        coll=FakeCollection()
        result=retrieve_notice(coll,[[0.]],"특이사항 설명",self.scope,2,None)
        self.assertEqual(result["status"],"candidate_chunks_found")
        self.assertEqual(len(coll.calls),1)
        self.assertEqual(result["hits"][0]["text"],"공고 안내")
        self.assertEqual(result["metadata_topics"],[])
    def test_multilabel_does_not_expand_scope(self):
        fact=dict(self.fact,field_name="surcharge_rate",condition_text="소득기준 초과, 갱신계약 시")
        self.assertFalse(scoped_facts(self.scope,[dict(fact,source_page=3),dict(fact,sha256="other")],"재계약"))
        self.assertFalse(scoped_facts(self.scope,[dict(fact,confidence_status="ambiguous")],"재계약"))
    def test_facts_scoped(self):
        facts=[self.fact,dict(self.fact,sha256="b"),dict(self.fact,source_page=3),
               dict(self.fact,confidence_status="ambiguous")]
        rows=scoped_facts(self.scope,facts,"소득 기준")
        self.assertEqual(len(rows),1)
        self.assertEqual(page_hints(rows),[{"document_id":"sha256:a","page_number":2}])
    def test_restricted_options(self):
        scope={"document_ids":["sha256:a"],"document_rules":{"sha256:a":{
            "allowed_pages":[2],"restricted_options":True,"option_ids":["o1"]}}}
        self.assertEqual(len(scoped_facts(scope,[dict(self.fact,option_id="o2")],"소득")),0)
        self.assertEqual(len(scoped_facts(scope,[dict(self.fact,subject="미확인")],"소득")),0)
        self.assertEqual(len(scoped_facts(scope,[dict(self.fact,option_id="o1")],"소득")),1)
    def test_hybrid_keeps_baseline(self):
        coll=FakeCollection()
        result=retrieve_notice(coll,[[0.]],"신청 자격",dict(self.scope,page_hints=[{"document_id":"sha256:a","page_number":2},{"document_id":"sha256:b","page_number":2}]),2,None)
        self.assertEqual(result["status"],"candidate_chunks_found")
        self.assertEqual({h["metadata"]["page_number"] for h in result["hits"]},{1,2})
        self.assertNotIn("sha256:b",str(coll.calls))
        self.assertGreater(len(coll.calls),1)
    def test_fallback(self):
        result=retrieve_notice(FakeCollection(True),[[0.]],"신청 자격",self.scope,2,None)
        self.assertEqual(result["status"],"candidate_chunks_found")
        self.assertEqual(result["hits"][0]["text"],"공고 안내")
    def test_vector_mode(self):
        coll=FakeCollection()
        retrieve_notice(coll,[[0.]],"신청 자격",self.scope,2,None,"vector")
        self.assertEqual(len(coll.calls),1)
    def test_fingerprint(self):
        m=dict(document_id="sha256:a",page_number=1,chunk_index=0)
        self.assertNotEqual(chunk_fingerprint(["x"],[m],"model"),
                            chunk_fingerprint(["x"],[dict(m,**topic_metadata("x"))],"model"))
    def test_money_screen(self):
        catalog={"1":{"display_name":"A"},"2":{"display_name":"B"}}
        offer={"pblanc_ids":["1"],"option_label":"36형","fields":[{
            "source_type":"pdf","field_name":"mtRntchrg","raw_value":"20","unit_text":"만원",
            "validation_status":"verified","sha256":"a","page_number":2,"option_id":"o1",
            "applicability_scope":"option_specific"}]}
        rows,yes=regional_money_screen("월세 20만원 이하",catalog,{"1":self.scope},[offer])
        self.assertTrue(yes)
        self.assertTrue(rows[0]["상태"].startswith("PDF 금액 조건 일치"))
        self.assertEqual(rows[1]["상태"],"금액 근거 미확인")
        offer["fields"][0]["source_type"]="api"
        rows,_=regional_money_screen("월세 20만원 이하",catalog,{"1":self.scope},[offer])
        self.assertTrue(all(r["상태"]=="금액 근거 미확인" for r in rows))
    def test_no_cross_option_money_pair(self):
        fields=[dict(source_type="pdf",field_name=key,raw_value="10",unit_text="만원",
                validation_status="verified",sha256="a",page_number=2,option_id=oid,
                applicability_scope="option_specific") for key,oid in [("rentGtn","o1"),("mtRntchrg","o2")]]
        rows,_=regional_money_screen("보증금 20만원 이하 월세 20만원 이하",{"1":{"display_name":"A"}},{"1":self.scope},[{"pblanc_ids":["1"],"fields":fields}])
        self.assertEqual(rows[0]["상태"],"금액 근거 미확인")

if __name__=="__main__":
    unittest.main()
