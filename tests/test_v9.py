import unittest, tempfile, requests
from unittest.mock import patch,Mock
from types import SimpleNamespace
from pathlib import Path
from supply_view import DATA,detail,rows_for
from notice_extra import inventory,snapshot
from lh_batch import refresh,read,extract
from test_v5_dialog import URL,rows,item

class Trials(unittest.TestCase):
    def test_retry_and_restore(self):
        html="<script>var panId='2015122300021205';var currPanId='';var panKdCd='01';var currPanKdCd='';</script>"+''.join(f'<a href="{u}">{n}</a>' for n,u in snapshot()['links'])
        import fitz
        def get(url,**kw):
            if not seen:
                seen.append(1)
                raise requests.exceptions.ChunkedEncodingError()
            doc=fitz.open();doc.new_page().insert_text((40,40),url)
            r=Mock(status_code=200,headers={})
            r.iter_content.return_value=[doc.tobytes()]
            ctx=Mock();ctx.__enter__=Mock(return_value=r);ctx.__exit__=Mock(return_value=False)
            return ctx
        seen=[]
        records=[dict(pblanc_id='21677',row=r) for r in rows]
        with tempfile.TemporaryDirectory() as tmp,patch('lh_batch.fetch',return_value=html.encode()),patch('lh_batch.time.sleep'),patch('lh_batch.requests.get',side_effect=get) as g:
            store=SimpleNamespace(project=Path(tmp))
            d,l=refresh(store,'a','21677',records)
            self.assertEqual((len(d),len(l),g.call_count),(5,8,9))
            self.assertEqual(read(store,'a','21677'),[d,l])
            refresh(store,'a','21677',records,True)
            self.assertEqual(g.call_count,9)
            self.assertEqual(read(store,'b','21677'),[[],[]])
    def test_hanam(self):
        pid='21680'
        s=dict(document_ids=['sha256:'+DATA[pid]['sha']])
        v=dict(display_name='하남',rows=[dict(hsmpNm=n) for n in ['하남감일 2단지','하남미사 26단지']])
        self.assertEqual(len(detail(pid,v,s,[],False)['sources']),3)
        a=detail(pid,v,s,[],False,'감일 84형 보증금')
        self.assertIn('372,448,000',a['text'])
        self.assertNotIn('미사',a['text'])
        self.assertIsNone(detail(pid,v,dict(document_ids=['other']),[],False))
    def test_21677(self):
        self.assertEqual(len(detail('21677',item,{},[],True)['sources']),16)
        self.assertIn('66,300',detail('21677',item,{},[],True,'삼락 월세')['text'])
    def test_21685(self):
        pid='21685'
        v=dict(display_name='경남',rows=[dict(signguNm=n,sumSuplyCo=c,houseSn=0) for n,c in [('진주시',15),('김해시',12),('',17)]])
        self.assertEqual(len(rows_for(v)),3)
        a=detail(pid,v,dict(document_ids=['sha256:'+DATA[pid]['sha']]),[],False)
        self.assertIn('시군구 미기재 · 17호',a['text'])
        self.assertNotIn('0원',a['text'])
    def test_correction(self):
        h="""<script>var panId='123';var currPanId='123';var panKdCd='02';var currPanKdCd='02';var sOtxtPanId='122';</script><a href="javascript:fileDownLoad('42')">하남권장기전세공고문.pdf</a>"""
        self.assertIn('42',inventory(URL.split('=')[0]+'=123',h,[]))
    def test_sheet(self):
        import openpyxl
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'data'
            book=openpyxl.Workbook();book.active.append(['진주시',15]);book.save(path)
            self.assertIn('진주시',extract(path,'주택목록')[0])
