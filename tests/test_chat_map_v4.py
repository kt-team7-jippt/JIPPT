import json
import unittest
from pathlib import Path
from map_geometry import display_map_features, apply_map_event, API_REGIONS
from chat_answers import contextual_question, conversation_key, retrieval_question, simple_rent_answer, render_verified, unique_hits, error_message
ROOT=Path(__file__).resolve().parents[1]

class MapTest(unittest.TestCase):
    def test_display_offshore_only(self):
        g=json.loads((ROOT/"06_ui/assets/province_geometry_display.json").read_text())
        old=json.dumps(g)
        result=display_map_features(g)
        self.assertEqual(set(API_REGIONS),{x["code"] for x in result})
        self.assertEqual(old,json.dumps(g))
        gb=next(x for x in result if x["code"]=="47")
        self.assertEqual(1,gb["path"].count("M"))
        self.assertTrue(next(x for x in result if x["code"]=="50")["path"])
    def test_click_selectbox_sync_and_replay(self):
        state={"jippt_region":"서울특별시","selected_map_region":"11","jippt_district":"강남구","jippt_search":1}
        click={"event_id":"click1","code":"41"}
        self.assertTrue(apply_map_event(state,click,API_REGIONS))
        self.assertEqual("경기도",state["jippt_region"])
        self.assertNotIn("jippt_district",state)
        self.assertNotIn("jippt_search",state)
        state.update(selected_map_region="11",jippt_region="서울특별시")
        self.assertFalse(apply_map_event(state,click,API_REGIONS))
        self.assertEqual("서울특별시",state["jippt_region"])
        self.assertFalse(apply_map_event(state,{"code":"unknown","event_id":"click2"},API_REGIONS))

class ChatTest(unittest.TestCase):
    def setUp(self):
        self.scope={"document_ids":["sha256:a"],"document_rules":{"sha256:a":{"allowed_pages":[6]}}}
        self.quote="월 임대료 : 전세보증금에서 임대보증금을 뺀 나머지 금액에 대한 연 1.2~2.2% 이자"
        self.hit={"text":"■ 기본임대조건(입주자부담)\n- 임대보증금 : 100만원\n- "+self.quote,"pblanc_id":"19631","file_name":"notice.pdf","metadata":{"document_id":"sha256:a","page_number":6}}
    def test_context_and_isolation(self):
        h=[{"role":"user","text":"월세가 어떻게 돼?"},{"role":"assistant","text":"검증하지 않은 답변"}]
        q=contextual_question("그럼 얼마야?",h)
        self.assertIn("월세가 어떻게 돼?",q)
        self.assertNotIn("검증하지 않은 답변",q)
        self.assertEqual("신청 서류",contextual_question("신청 서류",h))
        self.assertNotEqual(conversation_key("c","r","1",self.scope),conversation_key("c","r","2",self.scope))
    def test_fast_answer_only_explicit_complete_rule(self):
        hits=unique_hits([self.hit,self.hit,dict(self.hit,metadata={"document_id":"sha256:b","page_number":6})],self.scope)
        self.assertEqual(1,len(hits))
        self.assertTrue(simple_rent_answer("월세가 어떻게 돼?",hits,self.scope))
        self.assertIsNone(simple_rent_answer("전세보증금과 임대보증금이 얼마야?",hits,self.scope))
        self.assertIsNone(simple_rent_answer("월세가 어떻게 돼?",[dict(self.hit,text="산정 예시\n"+self.hit["text"])],self.scope))
        self.assertIsNone(simple_rent_answer("월세가 어떻게 돼?",hits,dict(self.scope,body_only=True)))
        self.assertIsNone(simple_rent_answer("월세가 어떻게 돼?",hits+[dict(self.hit,text=self.hit["text"].replace("2.2%","3.2%"))],self.scope))
        self.assertNotIn("어떻게",retrieval_question("월세가 어떻게 돼?"))
    def test_quote_not_full_chunk(self):
        ans=render_verified({"items":[{"pblanc_id":"19631","evidence_id":"P1","quote":self.quote}]},[self.hit])
        self.assertIn(self.quote,ans["text"])
        self.assertNotIn("100만원",ans["text"])
        self.assertEqual(6,ans["sources"][0]["page_number"])
        bad=render_verified({"items":[{"pblanc_id":"wrong","evidence_id":"P1","quote":self.quote}]},[self.hit])
        self.assertFalse(bad["sources"])
        bad=render_verified({"items":[{"pblanc_id":"19631","evidence_id":"P1","quote":"월세 0원"}]},[self.hit])
        self.assertFalse(bad["sources"])
    def test_example_marked(self):
        ans=render_verified({"items":[{"pblanc_id":"19631","evidence_id":"P1","quote":"175만원"}]},[dict(self.hit,text="산정 예시 175만원")])
        self.assertIn("일반 조건 아님",ans["text"])
    def test_errors_by_stage(self):
        class E(Exception):pass
        e=E()
        e.response=type("R",(),{"status_code":503})()
        self.assertIn("Qwen 답변 생성 실패 (HTTP 503)",error_message("Qwen 답변 생성",e))
