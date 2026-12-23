import unittest
from unittest.mock import MagicMock,patch
from collection_view import panel,records_by_id
from region_dialog import turn,region_ui
from supply_view import DATA,detail

class V10(unittest.TestCase):
    def setUp(self):
        self.catalog={p:dict(display_name=p,rows=[dict(signguNm=d,brtcNm='경상북도')]) for p,d in [('21677','김천시'),('19631','구미시')]}
        self.maps=[dict(pblanc_id='19631',file_name='original.pdf',page_count=11,link_status='confirmed',current_status='current')]
        self.cache={'21677':[[],[{'파일':'extra.pdf','sha':'x'}]],'19631':[[],[]]}
    def test_switch(self):
        st=MagicMock();st.button.return_value=False;st.checkbox.return_value=False
        for p in [None,'21677','19631']:
            st.selectbox.return_value=p
            st.dataframe.reset_mock()
            panel(st,self.catalog,self.maps,self.cache,{},'key',MagicMock(),'run')
            if not p:st.dataframe.assert_not_called()
            else:self.assertEqual(st.dataframe.call_args.args[0][0]['파일'],'extra.pdf' if p=='21677' else 'original.pdf')
    def test_region(self):
        a=turn('김천시공고 보여줘','김천시공고 보여줘',self.catalog,{},{},[],'경상북도','전체','','',{},set())
        self.assertEqual(a['ids'],['21677'])
    def test_history(self):
        st=MagicMock();st.session_state={};st.multiselect.return_value=[]
        st.button.return_value=False;st.chat_input.return_value=None
        with patch('cloud_assets_client.CloudAssets') as cloud:
            cloud.return_value.load.return_value=[dict(role='user',text='old')]
            args=(st,'key',self.catalog,{},{},[],'경상북도','전체','','',{},set())
            region_ui(*args)
            st.chat_message.assert_not_called()
            st.button.side_effect=lambda label,**kw:'불러오기' in label
            region_ui(*args)
            st.chat_message.assert_called_once()
    def test_21684(self):
        item=dict(display_name='신혼',rows=[dict(signguNm='',sumSuplyCo=25)])
        a=detail('21684',item,dict(document_ids=['sha256:'+DATA['21684']['sha']]),[],False)
        self.assertIn('87호',a['text'])
        self.assertIn('미기재 · 25호',a['text'])
        self.assertNotIn('44호',a['text'])
