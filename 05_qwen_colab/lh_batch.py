"""Run-scoped LH supplements. Never combine file ownership across notices."""
import hashlib,json,os,re,tempfile,time
from pathlib import Path
import requests
from notice_extra import inventory,pan,pages_by_id,fetch
from collection_control import check_stop

def retry(fn):
    for attempt in range(3):
        try:return fn()
        except (requests.ConnectionError,requests.Timeout,requests.exceptions.ChunkedEncodingError,requests.HTTPError):
            if attempt==2:raise
            time.sleep(2**attempt)

def extract(path,kind):
    if kind=='주택목록':
        from openpyxl import load_workbook
        with path.open('rb') as src:
            book=load_workbook(src,read_only=True,data_only=True,keep_links=False)
            try:
                pages=[]
                for sheet in book:
                    if sheet.sheet_state!='visible':continue
                    for i,row in enumerate(sheet.iter_rows(values_only=True),1):
                        line=' | '.join(f'{j}열 {v}' for j,v in enumerate(row,1) if v is not None)
                        if line:pages.append(f'{sheet.title} {i}행 · '+line)
                return pages
            finally:book.close()
    import fitz
    with fitz.open(str(path),filetype='pdf') as doc:
        if doc.is_repaired or not len(doc):raise ValueError('손상된 PDF')
        return [' '.join(p.get_text().split()) for p in doc] if kind in ('모집문','단지 자료') else []

def store_file(root,url,fid,kind):
    ext='.xlsx' if kind=='주택목록' else '.pdf'
    folder=root/('sheets' if ext=='.xlsx' else 'pdfs')
    folder.mkdir(parents=True,exist_ok=True)
    def transfer():
        with tempfile.NamedTemporaryFile(dir=folder,delete=False) as f:
            path=Path(f.name)
        try:
            with requests.get('https://apply.lh.or.kr/lhapply/lhFile.do?fileid='+fid,
                    headers={'Referer':url,'User-Agent':'Mozilla/5.0','Accept-Encoding':'identity','Connection':'close'},
                    stream=True,timeout=(12,65),allow_redirects=False) as res,path.open('wb') as out:
                res.raise_for_status()
                if res.status_code!=200:raise ValueError('LH 응답 확인 필요')
                for chunk in res.iter_content(131072):
                    check_stop()
                    out.write(chunk)
                if res.headers.get('Content-Length') and int(res.headers['Content-Length'])!=out.tell():
                    raise requests.exceptions.ChunkedEncodingError('길이 불일치')
            pages=extract(path,kind)
            with path.open('rb') as f:sha=hashlib.file_digest(f,'sha256').hexdigest()
            dest=folder/(sha+ext)
            if not dest.exists():os.replace(path,dest)
            with dest.open('rb') as f:
                if hashlib.file_digest(f,'sha256').hexdigest()!=sha:raise IOError('Drive 검증 실패')
            return sha,pages
        finally:path.unlink(missing_ok=True)
    return retry(transfer)

def index_path(store,run,pid):
    key=hashlib.sha256(json.dumps([run,pid]).encode()).hexdigest()
    return store.project/'jippt_assets'/'supplements'/(key+'.json')

def read(store,run,pid):
    path=index_path(store,run,pid)
    return json.loads(path.read_text(encoding='utf8')) if path.is_file() else [[],[]]

def refresh(store,run,pid,records,failed_only=False):
    from collection_control import CollectionStopped
    links=pages_by_id(records).get(pid,[])
    rows=[r['row'] for r in records if str(r.get('pblanc_id'))==pid]
    path=index_path(store,run,pid)
    path.parent.mkdir(parents=True,exist_ok=True)
    old,prior=read(store,run,pid) if failed_only else ([],[])
    docs={}; log=[]
    def save():
        with tempfile.NamedTemporaryFile(dir=path.parent,delete=False,mode='w',encoding='utf8') as f:
            json.dump([list(docs.values()),log],f,ensure_ascii=False)
        os.replace(f.name,path)
    if not links:raise ValueError('LH 상세 주소 없음')
    for url,exclusive in links:
        check_stop()
        try:
            if not exclusive:raise ValueError('공유 주소 · 연결 보류')
            data=retry(lambda:fetch(url))
            try:html=data.decode('utf-8-sig')
            except UnicodeDecodeError:html=data.decode('cp949')
            files=inventory(url,html,rows)
        except CollectionStopped:raise
        except Exception as e:
            log.append({'LH 공고':pan(url),'결과':str(e) if type(e)==ValueError else '페이지 확인 실패 · '+type(e).__name__})
            continue
        for fid,(name,kind) in files.items():
            check_stop()
            rec={'LH 공고':pan(url),'파일 ID':fid,'파일':name,'용도':kind}
            prev=next((x for x in prior if all(x.get(k)==v for k,v in rec.items()) and x.get('sha')),None)
            if prev and (path.parent.parent/('sheets' if kind=='주택목록' else 'pdfs')/(prev['sha']+Path(name).suffix.lower())).is_file():
                log.append(prev)
                for d in old:
                    if d['sha']==prev['sha'] and d['name']==name:docs[d['sha']]=d
                continue
            try:
                sha,pages=store_file(path.parent.parent,url,fid,kind)
                rec['sha']=sha
                rec['결과']='저장 완료 · 검색 제외'
                if pages and any(pages):
                    docs.setdefault(sha,dict(name=name,sha=sha,pages=pages,kind=kind))
                    rec['결과']=str(len(pages))+('행' if kind=='주택목록' else '쪽')+' · 저장 완료'
                elif pages:rec['결과']='저장 완료 · OCR 필요'
            except CollectionStopped:raise
            except Exception as e:rec['결과']='파일 처리 실패 · '+type(e).__name__
            log.append(rec)
    if failed_only and not docs and old and all('페이지 확인 실패' in r['결과'] for r in log):
        # A transient failure cannot replace the saved inventory.
        raise RuntimeError('LH 페이지 응답 실패 · 기존 기록 유지')
    save()
    return list(docs.values()),log

def batch(store,run,progress):
    records=store.registry.rows_for_run(run)
    ids=sorted(pages_by_id(records),key=lambda p:(p not in ('21677','21680','21685'),p))
    summary={}
    for i,p in enumerate(ids,1):
        check_stop()
        progress(dict(stage='downloads',message=f'LH 추가 자료 {p}',current=i,total=len(ids)))
        _,log=refresh(store,run,p,records)
        summary[p]=[r['결과'] for r in log if not r.get('sha')]
    return summary
