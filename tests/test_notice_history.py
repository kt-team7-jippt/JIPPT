import tempfile
import unittest
from pathlib import Path
from notice_history import NoticeHistory,history_key

class HistoryTests(unittest.TestCase):
    def test_persistence_isolation_reset(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'history.sqlite3'
            a=history_key('run','21677',{})
            b=history_key('run','21682',{})
            store=NoticeHistory(path)
            store.save(a,[dict(role='user',text='모집 일정',resolved_query='모집 일정'),dict(role='assistant',text='접수일',hits=['large'])])
            other=NoticeHistory(path)
            self.assertEqual(other.load(a)[0]['text'],'모집 일정')
            self.assertNotIn('hits',other.load(a)[1])
            self.assertEqual(other.load(b),[])
            other.clear(a)
            self.assertEqual(store.load(a),[])
    def test_scope_isolation(self):
        self.assertNotEqual(history_key('run','1',{}),history_key('run','1',{'document_ids':['new']}))
