"""Authenticated cloud-only persistence. PDF bytes pass through memory."""
import hashlib, secrets, base64, re
import requests

class CloudAssets:
    def __init__(self,url,token):
        if not re.fullmatch(r'https://[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)+',url):
            raise ValueError('Colab 주소 확인 필요')
        self.url=url
        self.headers={'Authorization':'Bearer '+token,'ngrok-skip-browser-warning':'1'}

    def call(self,action,body):
        r=requests.post(self.url+'/v1/assets/'+action,json=body,headers=self.headers,
                        timeout=(15,180),allow_redirects=False)
        if r.status_code!=200:raise RuntimeError(f'클라우드 저장 요청 실패 HTTP {r.status_code} · 새 Colab 노트북 확인')
        return r.json()

    def download(self,url,ref,notice_id,file_id,name,searchable):
        upload=secrets.token_hex(32)
        digest=hashlib.sha256();offset=0
        try:
            with requests.get(url,headers={'User-Agent':'Mozilla/5.0','Referer':ref},
                              timeout=(15,90),allow_redirects=False,stream=True) as res:
                if res.status_code!=200:raise RuntimeError('LH HTTP '+str(res.status_code))
                for chunk in res.iter_content(512*1024):
                    if not chunk:continue
                    digest.update(chunk)
                    ans=self.call('chunk',dict(upload=upload,offset=offset,data=base64.b64encode(chunk).decode()))
                    offset+=len(chunk)
                    if ans['offset']!=offset:raise RuntimeError('전송 크기 불일치')
            result=self.call('finish',dict(upload=upload,sha=digest.hexdigest(),notice_id=notice_id,
                                           file_id=file_id,name=name,searchable=searchable))
            if result.get('sha')!=digest.hexdigest():raise RuntimeError('전송 해시 불일치')
            return result['sha'],result['pages']
        except Exception:
            try:self.call('abort',dict(upload=upload))
            except Exception:pass
            raise

    def migrate_file(self,path):
        from pathlib import Path
        path=Path(path)
        upload=secrets.token_hex(32);digest=hashlib.sha256();offset=0
        try:
            with path.open('rb') as f:
                while chunk:=f.read(512*1024):
                    digest.update(chunk)
                    ans=self.call('chunk',dict(upload=upload,offset=offset,data=base64.b64encode(chunk).decode()))
                    offset+=len(chunk)
                    if ans['offset']!=offset:raise RuntimeError('전송 크기 불일치')
            return self.call('finish',dict(upload=upload,sha=digest.hexdigest(),notice_id='0',
                file_id='legacy',name=path.name,searchable=False))
        except Exception:
            try:self.call('abort',dict(upload=upload))
            except Exception:pass
            raise

    def migrate_local(self):
        from pathlib import Path
        import sqlite3,json
        from contextlib import closing
        root=Path.home()/'.jippt'
        count=0
        for pdf in (root/'pdfs').glob('*.pdf'):
            self.migrate_file(pdf);count+=1
        db=root/'notice_history.sqlite3'
        if db.is_file():
            with closing(sqlite3.connect(db.resolve().as_uri()+'?mode=ro',uri=True)) as conn:
                for key,messages in conn.execute('SELECT key,messages FROM chats'):
                    if not self.load(key):
                        self.save(key,json.loads(messages));count+=1
        return count

    def load(self,key):return self.call('history-get',dict(key=key))['messages']
    def save(self,key,messages):
        slim=[{k:v for k,v in m.items() if k not in ('hits','metadata')} for m in messages]
        self.call('history-save',dict(key=key,messages=slim))
    def clear(self,key):self.call('history-clear',dict(key=key))
