import unittest,hashlib,base64
from unittest.mock import patch
from cloud_assets_client import CloudAssets

class Response:
    status_code=200
    def __enter__(self):return self
    def __exit__(self,*args):pass
    def iter_content(self,size):return iter([b'%PDF-']+[b'x'*524288]*51)

class LargePdfTests(unittest.TestCase):
    def test_stream_beyond_old_limit(self):
        cloud=CloudAssets('https://example.com','token')
        digest=hashlib.sha256();offset=0
        def call(action,body):
            nonlocal offset
            if action=='chunk':
                self.assertEqual(body['offset'],offset)
                data=base64.b64decode(body['data']);digest.update(data);offset+=len(data)
                return dict(offset=offset)
            self.assertEqual(body['sha'],digest.hexdigest())
            return dict(sha=digest.hexdigest(),pages=['본문'])
        with patch('cloud_assets_client.requests.get',return_value=Response()),patch.object(cloud,'call',side_effect=call):
            sha,pages=cloud.download('https://lh.example/file','https://lh.example/page','21677','1','test.pdf',True)
        self.assertGreater(offset,25000000)
