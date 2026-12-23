import unittest,tempfile,hashlib,base64
from pathlib import Path
from fastapi import FastAPI
from cloud_assets import install_assets

class CloudAssetsTest(unittest.TestCase):
    def test_upload_and_history(self):
        with tempfile.TemporaryDirectory() as d:
            app=FastAPI()
            install_assets(app,lambda:None,d,d)
            endpoint=next(r.endpoint for r in app.routes if getattr(r,'path','')=='/v1/assets/{action}')
            import fitz
            doc=fitz.open();doc.new_page().insert_text((72,72),'Notice');data=doc.tobytes();doc.close()
            key='a'*64;sha=hashlib.sha256(data).hexdigest()
            endpoint('chunk',dict(upload=key,offset=0,data=base64.b64encode(data).decode()))
            result=endpoint('finish',dict(upload=key,sha=sha,notice_id='21677',file_id='123',name='notice.pdf',searchable=True))
            self.assertTrue(result['saved'])
            self.assertTrue((Path(d)/'jippt_assets/pdfs'/(sha+'.pdf')).exists())
            endpoint('history-save',dict(key=key,messages=[{'role':'user','text':'hello'}]))
            self.assertEqual(len(endpoint('history-get',dict(key=key))['messages']),1)
            endpoint('history-clear',dict(key=key))
            self.assertEqual(endpoint('history-get',dict(key=key))['messages'],[])
