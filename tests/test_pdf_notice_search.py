import sys
import unittest
from pathlib import Path
root=Path(__file__).resolve().parents[1]
for name in ("03_storage","04_search","06_ui"):
    sys.path.insert(0,str(root/name))
from pdf_notice_search import discover, direct_pdf_scope, region_districts

class PDFNoticeSearchTest(unittest.TestCase):
    def setUp(self):
        self.raw=dict(brtcNm="경기도",signguNm="부천시 원미구",pblancNm="테스트 공고",url="https://example.org/notice?id=1",beginDe="20261201",endDe="20261231")
        self.r=dict(pblanc_id="1",row_status="valid",row=self.raw)
        self.m=dict(pblanc_id="1",sha256="a",document_id="sha256:a",current_status="current",link_status="confirmed",
                    role="main_notice",page_count=8,file_name="notice.pdf",evidence={"source_page":self.raw["url"]})
    def test_region_without_offer(self):
        self.assertIn("1",discover([self.r],"경기도","부천시",{},"2026-12-19"))
        self.assertNotIn("1",discover([self.r],"경기도","안양시",{},"2026-12-19"))
        self.assertIn("부천시",region_districts([self.r],"경기도"))
    def test_open_filter(self):
        self.assertEqual({},discover([self.r],"경기도",None,{},"2027-01-01",True))
    def test_scope_current_only(self):
        scope=direct_pdf_scope("1","공고",[self.m],[self.raw])
        self.assertEqual(["sha256:a"],scope["document_ids"])
        for change in (dict(current_status="historical"),dict(link_status="shared_source"),dict(role="attachment"),dict(pblanc_id="2"),dict(evidence={"source_page":"https://example.org/notice?id=2"})):
            self.assertIsNone(direct_pdf_scope("1","공고",[dict(self.m,**change)],[self.raw]))
    def test_multi_owner_rejected(self):
        self.assertIsNone(direct_pdf_scope("1","공고",[self.m,dict(self.m,pblanc_id="2")],[self.raw]))
    def test_page_rule(self):
        scope=direct_pdf_scope("1","공고",[dict(self.m,evidence=dict(self.m["evidence"],allowed_pages=[2,3,9]))],[self.raw])
        self.assertEqual([2,3],scope["document_rules"]["sha256:a"]["allowed_pages"])
    def test_partial_correction_blocked(self):
        self.assertIsNone(direct_pdf_scope("1","공고",[dict(self.m,role="correction_notice")],[self.raw]))

if __name__=="__main__":
    unittest.main()
