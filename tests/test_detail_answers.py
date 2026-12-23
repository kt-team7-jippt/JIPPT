import unittest
from chat_answers import detail_answer
from notice_retrieval import detail_intent, detail_priority, detail_candidates
from notice_metadata import question_topics

class DetailTests(unittest.TestCase):
    def setUp(self):
        self.scope={"document_ids":["sha256:a"],"document_rules":{"sha256:a":{"allowed_pages":[3]}}}
    def hit(self,text,page=3,doc="sha256:a",idx=0):
        return dict(text=text,file_name="a.pdf",metadata=dict(document_id=doc,page_number=page,chunk_index=idx))
    def test_intent(self):
        self.assertEqual("move_in",detail_intent("입주시기 알려줘"))
        self.assertIn("schedule",question_topics("입주시기 알려줘"))
        self.assertEqual("application",detail_intent("신청 절차가 어떻게 돼"))
        self.assertIsNone(detail_intent("신청 자격과 방법"))
        self.assertGreater(detail_priority("입주예정일: 2027년 3월","move_in"),0)
        self.assertEqual(0,detail_priority("전입신고가 가능한 주택","move_in"))
    def test_date_and_scope(self):
        ans=detail_answer("입주시기 알려줘",[self.hit("입주예정일: 2027년 3월"),self.hit("입주예정일: 2028년 5월",doc="b")],self.scope)
        self.assertIn("2027년 3월",ans["text"])
        self.assertNotIn("2028",ans["text"])
        self.assertEqual(3,ans["sources"][0]["page_number"])
        self.assertIsNone(detail_answer("입주시기 알려줘",[self.hit("입주자 선정 후 안내")],self.scope))
    def test_flow(self):
        hits=[self.hit("[페이지 3 흐름도 신청] 입주신청 → 자격확인 | 조건: 확인 필요"),
              self.hit("[페이지 3 흐름도 신청] 자격확인 → 대상자 선정 | 조건: 확인 필요")]
        ans=detail_answer("신청 절차가 어떻게 돼",hits,self.scope)
        self.assertIn("입주신청 → 자격확인 → 대상자 선정",ans["text"])
        self.assertIsNone(detail_answer("신청 절차가 어떻게 돼",hits,dict(self.scope,body_only=True)))
    def test_branch_and_mixed(self):
        hits=[self.hit("[페이지 3 흐름도 신청] 신청 → 선정 | 조건: 온라인"),
              self.hit("[페이지 3 흐름도 신청] 신청 → 방문 | 조건: 현장")]
        ans=detail_answer("신청 방법",hits,self.scope)
        self.assertIn("온라인",ans["text"])
        self.assertIn("현장",ans["text"])
        self.assertIsNone(detail_answer("신청 방법",hits+[self.hit("[페이지 3 흐름도 별도] 신청 → 계약")],self.scope))
    def test_scoped_scan(self):
        rows=[self.hit("입주예정일: 2027년 3월"),self.hit("입주예정일: 2028년 4월",doc="b")]
        class Collection:
            def get(self,**kwargs):
                return {"documents":[r["text"] for r in rows],"metadatas":[r["metadata"] for r in rows]}
        out=detail_candidates(Collection(),{},self.scope["document_ids"],self.scope["document_rules"],"move_in",8)
        self.assertEqual(1,len(out))
        self.assertIsNone(out[0]["distance"])
