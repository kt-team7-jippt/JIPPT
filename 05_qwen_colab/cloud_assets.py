"""Authenticated Drive storage for supplementary PDFs and chat history."""
import hashlib, json, os, re, tempfile, threading
from pathlib import Path
import base64
from fastapi import Depends, HTTPException

def install_assets(app,require_token,project,scratch):
    root=Path(project)/'jippt_assets'
    staging=Path(tempfile.mkdtemp(prefix='jippt-upload-',dir=scratch))
    lock=threading.Lock()
    def valid(value):
        if not isinstance(value,str) or not re.fullmatch('[a-f0-9]{64}',value):
            raise HTTPException(400,'잘못된 키')
        return value
    def atomic(path,data):
        path.parent.mkdir(parents=True,exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path.parent,delete=False) as f:
            tmp=Path(f.name)
            try:f.write(data)
            except Exception:
                tmp.unlink(missing_ok=True)
                raise
        try:os.replace(tmp,path)
        finally:tmp.unlink(missing_ok=True)
    @app.post('/v1/assets/{action}',dependencies=[Depends(require_token)])
    def assets(action:str,body:dict):
        if not Path(project).is_dir():
            raise HTTPException(503,'Drive 연결 확인 필요')
        if action in ('history-get','history-save','history-clear'):
            path=root/'history'/(valid(body.get('key'))+'.json')
            with lock:
                if action=='history-get':
                    return {'messages':json.loads(path.read_text(encoding='utf8')) if path.exists() else []}
                if action=='history-clear':path.unlink(missing_ok=True)
                else:
                    messages=body.get('messages')
                    if not isinstance(messages,list):raise HTTPException(400,'대화 형식 오류')
                    atomic(path,json.dumps(messages,ensure_ascii=False,default=str).encode())
            return {'ok':True}
        upload=valid(body.get('upload'))
        path=staging/(upload+'.part')
        with lock:
            if action=='abort':
                path.unlink(missing_ok=True)
                return {'ok':True}
            if action=='chunk':
                try:data=base64.b64decode(body['data'],validate=True)
                except Exception:raise HTTPException(400,'청크 형식 오류')
                if len(data)>1024*1024:raise HTTPException(400,'청크 크기 오류')
                offset=path.stat().st_size if path.exists() else 0
                if body.get('offset')!=offset:raise HTTPException(409,'청크 순서 오류')
                with path.open('ab') as f:f.write(data)
                return {'offset':offset+len(data)}
            if action=='finish':
                if not path.exists():raise HTTPException(404,'업로드 없음')
                with path.open('rb') as f:
                    if f.read(5)!=b'%PDF-':raise HTTPException(400,'PDF 아님')
                    f.seek(0)
                    sha=hashlib.file_digest(f,'sha256').hexdigest()
                if sha!=valid(body.get('sha')):raise HTTPException(409,'파일 해시 불일치')
                import fitz, shutil
                searchable=bool(body.get('searchable'))
                with fitz.open(str(path),filetype='pdf') as doc:
                    pages=[' '.join(p.get_text().split()) for p in doc] if searchable else []
                dest=root/'pdfs'/(sha+'.pdf')
                dest.parent.mkdir(parents=True,exist_ok=True)
                if not dest.exists():
                    with tempfile.NamedTemporaryFile(dir=dest.parent,delete=False) as f:tmp=Path(f.name)
                    try:
                        shutil.copyfile(path,tmp)
                        with tmp.open('rb') as f:actual=hashlib.file_digest(f,'sha256').hexdigest()
                        if actual!=sha:raise HTTPException(500,'Drive 파일 검증 실패')
                        os.replace(tmp,dest)
                    finally:tmp.unlink(missing_ok=True)
                pid=str(body.get('notice_id',''))
                if not re.fullmatch(r'[0-9]{1,20}',pid):raise HTTPException(400,'공고 ID 오류')
                name=str(body.get('name',''))[:500]
                fileid=str(body.get('file_id',''))[:30]
                manifest={'notice_id':pid,'file_id':fileid,'name':name,'sha256':sha}
                key=hashlib.sha256((pid+'|'+fileid+'|'+sha).encode()).hexdigest()
                atomic(root/'links'/(key+'.json'),json.dumps(manifest,ensure_ascii=False).encode())
                path.unlink(missing_ok=True)
                return {'sha':sha,'pages':pages,'saved':True}
        raise HTTPException(404,'지원하지 않는 작업')
