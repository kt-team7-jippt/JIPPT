import unittest
from unittest.mock import patch
from notice_extra import snapshot,inventory,historical,pages_by_id,excerpts
from notice_browser import _dom_pdf_selections
from region_dialog import schedule,choose,turn,retrieve

URL='https://apply.lh.or.kr/lhapply/apply/wt/wrtanc/selectWrtancInfo.do?panId=2015122300021205'
rows=[dict(url=URL,beginDe='20270105',endDe='20270108',hsmpNm=n) for n in ('구미송정','김천삼락','김천평화','경북의성')]
item=dict(display_name='김천시 구미시 의성군 행복주택 예비입주자 모집',rows=rows)
class Dialog(unittest.TestCase):
    def test_8_links(self):
        pairs=snapshot()['links']
        page=dict(url=URL,pdf_filename_links=[dict(file_name=n,url=u,anchor_index=i) for i,(n,u) in enumerate(pairs)])
        self.assertEqual([x['file_link_url'] for x in _dom_pdf_selections([page],rows)],[pairs[0][1]])
        html="<script>var panId='2015122300021205';var currPanId='';var panKdCd='01';var currPanKdCd='';</script>"+''.join(f'<a href="{u}">{n}</a>' for n,u in pairs)
        inv=inventory(URL,html,rows)
        self.assertEqual(len(inv),8)
        self.assertEqual(sum(k=='단지 자료' for n,k in inv.values()),4)
        with self.assertRaises(ValueError):inventory(URL,html.replace("'01'","'03'"),rows)
    def test_ownership(self):
        data=[dict(row=r,pblanc_id='21677') for r in rows]
        self.assertTrue(historical('21677',item,pages_by_id(data)['21677'],{},[]))
        self.assertFalse(historical('21682',item,[(URL,True)],{},[]))
        data.append(dict(row=rows[0],pblanc_id='21682'))
        self.assertFalse(pages_by_id(data)['21677'][0][1])
        data.append(dict(row=dict(url=URL+'1'),pblanc_id='21677'))
        self.assertEqual(len(pages_by_id(data)['21677']),2)
    def test_snapshot(self):
        a=schedule('모집 일정을 알려줘',item,{},[],True)
        self.assertIn('김천삼락 1/7',a['text'])
        self.assertIn('01.07',a['sources'][0]['quote'])
        self.assertEqual(a['sources'][0]['page_number'],15)
        self.assertTrue(excerpts('신청방법', [snapshot()]))
    def test_dates(self):
        self.assertIsNone(schedule('입주시기 언제야',item,{},[]))
        self.assertIsNone(schedule('당첨자 발표일',item,{},[]))
        x=dict(rows=[rows[0],dict(beginDe='20270110',endDe='20270112')])
        a=schedule('청약 기간',x,{},[])['text']
        self.assertIn('2027-01-10',a)
        self.assertNotIn('2027-01-05 ~ 2027-01-12',a)
    def test_follow(self):
        base={'19832':dict(display_name='신혼 전세임대',rows=rows),'21677':item}
        args=({},{},[],None,None,'','',{},set())
        a=turn('신혼 공고 찾아줘','신혼',base,*args)
        self.assertEqual(a['ids'],['19832'])
        subset=choose('그중 모집 일정',base,a['ids'],True)
        b=turn('그중 모집 일정','모집 일정',subset,*args)
        self.assertEqual(list(b['answers']),['19832'])
        self.assertEqual(choose('전체',base,b['ids'],True),base)
        self.assertEqual(choose('그중',base,[],True),{})
    def test_multi(self):
        base={'21677':item,'21682':item}
        scopes={p:dict(document_ids=[p]) for p in base}
        hits=[dict(pblanc_id=p,hits=[dict(metadata=dict(document_id=d,page_number=1),text=d+' 자격 요건') for d in base]) for p in base]
        answers=dict(items=[dict(evidence_id='P1',quote='21677 자격 요건',pblanc_id='21677'),dict(evidence_id='P1',quote='21677 자격 요건',pblanc_id='21682')])
        with patch('notice_pipeline.search_remote_colab_by_notice',return_value=hits),patch('notice_pipeline.answer_remote_colab',return_value=answers):
            out=retrieve('자격 요건',base,scopes,{},'','')
        self.assertIn('21677',out['21677']['text'])
        self.assertNotIn('21677',str(out['21682']))
    def test_mock_downloads(self):
        from notice_extra import load_extra
        html="<script>var panId='2015122300021205';var currPanId='';var panKdCd='01';var currPanKdCd='';</script>"+''.join(f'<a href="{u}">{n}</a>' for n,u in snapshot()['links'])
        def download(url,ref=None):
            return url.encode() if ref else html.encode()
        from unittest.mock import Mock
        cloud=Mock()
        cloud.download.side_effect=lambda url,ref,pid,fid,name,searchable:(url,['본문'] if searchable else [])
        with patch('notice_extra.fetch',side_effect=download):
            docs,log=load_extra([(URL,True)],rows,cloud,'21677')
        self.assertEqual(len(log),8)
        self.assertEqual(len(docs),5)
    def test_explicit(self):
        base={'21677':item,'21682':item}
        self.assertEqual(list(choose('21677 모집일정',base,['21682'],True)),['21677'])
        self.assertFalse(choose('21677 모집일정',{'21682':item},None,True))

class ScheduleConclusion(unittest.TestCase):
    def test_six(self):
        q='모집 기간 안내해줘'
        base={str(i):dict(display_name='모집공고',rows=[dict(beginDe='20260324',endDe='20261231')]) for i in range(6)}
        scope=dict(document_ids=['sha256:abc'],document_rules={'sha256:abc':{'allowed_pages':[1,3]}})
        facts=[dict(sha256='abc',source_page=p,option_id='1',confidence_status='explicit',
                    field_name='application_'+k,raw_value=v) for p,k,v in
               [(1,'start','2026.03.24'),(1,'end','2026.12.31'),(3,'end','2026. 12. 31. 18:00'),(3,'start','2026. 03. 24. 10:00')]]
        result=turn(q,q,base,{p:scope for p in base},{p:facts for p in base},[],None,None,'','',{},set())
        self.assertIn('2026-03-24 10:00부터 2026-12-31 18:00까지',result['text'])
        self.assertEqual(len(result['period_rows']),6)
        self.assertEqual(len(result['answers']['0']['sources']),4)
        self.assertNotIn('PDF 1쪽',result['answers']['0']['text'])
        facts[2]['raw_value']='2026.12.30 18:00'
        self.assertIn('불일치',schedule(q,base['0'],scope,facts)['period'])
    def test_different(self):
        q='모집 기간 안내해줘'
        base={str(i):dict(display_name='공고',rows=[dict(beginDe='20260324',endDe='2026123'+str(i))]) for i in range(2)}
        result=turn(q,q,base,{},{},[],None,None,'','',{},set())
        self.assertIn('2026-12-30',result['text'])
