"""Session-local supplementary LH documents. Never writes to the production registry."""
import re, json, hashlib, tempfile, shutil, os
from pathlib import Path
from functools import lru_cache
from urllib.parse import urlsplit, parse_qs
from html.parser import HTMLParser
from concurrent.futures import ThreadPoolExecutor
from notice_versions import read_lh_version,check_lh_versions
from notice_browser import _lh_file_id
from notice_linkage import norm, date_value

def pan(url):
    try:u=urlsplit(str(url or ''))
    except ValueError:return None
    ids=parse_qs(u.query).get('panId',[])
    if (u.scheme=='https' and u.netloc=='apply.lh.or.kr' and
        u.path=='/lhapply/apply/wt/wrtanc/selectWrtancInfo.do' and len(ids)==1 and ids[0].isdigit()):
        return ids[0]

def pages_by_id(records):
    owners={}; urls={}
    for record in records:
        row=record.get('row') or {}
        pid=str(record.get('pblanc_id') or '')
        for key in ('url','pcUrl','mobileUrl'):
            url=row.get(key)
            k=pan(url)
            if k:
                owners.setdefault(k,set()).add(pid)
                urls.setdefault(pid,{})[k]=url
    return {pid:[(url,len(owners[k])==1) for k,url in links.items()] for pid,links in urls.items()}

@lru_cache
def snapshot():
    return json.loads(Path(__file__).with_name('assets').joinpath('21677.json').read_text(encoding='utf8'))

def historical(pid,item,links,scope,mappings):
    if (pid!='21677' or len(links)!=1 or not links[0][1] or pan(links[0][0])!='2015122300021205'
        or not all(x in norm(item['display_name']) for x in ('김천','구미','의성','행복주택'))
        or not item['rows'] or any((date_value(r.get('beginDe')),date_value(r.get('endDe'))) !=
        ('2027-01-05','2027-01-08') for r in item['rows'])):
        return False
    sha=snapshot()['sha']
    if scope and set(scope['document_ids'])!={'sha256:'+sha}: return False
    if scope:
        rule=scope.get('document_rules',{}).get('sha256:'+sha,{})
        if rule.get('restricted_options') or not set(range(1,36)).issubset(rule.get('allowed_pages',range(1,36))):return False
    return not any(str(m.get('pblanc_id'))==pid and (m.get('sha256')!=sha or
        m.get('current_status')!='current' or m.get('link_status')!='confirmed') for m in mappings)

def role(name,rows):
    s=norm(name)
    if re.search('매뉴얼|양식|샘플|서식|신청서|동의서|위임장|작성방법',s):return '참고 양식'
    if re.search('정정|수정|변경|취소',s):return '버전 확인 필요'
    if re.search('주택목록|주택내역',s):return '단지 자료'
    if re.search('입주자모집|모집공고|공고문',s):return '모집문'
    if any(len(norm(r.get('hsmpNm')))>=3 and norm(r.get('hsmpNm')) in s for r in rows):return '단지 자료'
    return '분류 확인 필요'

class Inventory(HTMLParser):
    def __init__(self):
        super().__init__()
        self.scripts=[];self.links=[];self.a=None
    def handle_starttag(self,tag,attrs):
        a=dict(attrs)
        if tag=='a' and 'hidden' not in a and not re.search('display:none|visibility:hidden',(a.get('style') or '').replace(' ','').lower()):
            self.a=[a.get('href'),[]]
    def handle_data(self,text):
        if self.lasttag=='script':self.scripts.append(text)
        if self.a:self.a[1].append(text)
    def handle_endtag(self,tag):
        if tag=='a' and self.a:
            self.links.append((''.join(self.a[1]).strip(),self.a[0]))
            self.a=None

def inventory(url,html,rows):
    parser=Inventory();parser.feed(html)
    v=read_lh_version(url,parser.scripts)
    if not v or check_lh_versions([v],{url}) not in ('ordinary','consistent'):
        raise ValueError('정정·취소 또는 현행 여부 미확인')
    links={}
    for name,href in parser.links:
        fid=_lh_file_id(url,href)
        if fid and name.lower().endswith('.xlsx') and re.search('주택목록|주택내역|공급목록',norm(name)):
            if fid in links and links[fid][0]!=name:raise ValueError('파일명 충돌')
            links[fid]=(name,'주택목록')
        if fid and name.lower().endswith('.pdf'):
            if fid in links and links[fid][0]!=name:raise ValueError('파일명 충돌')
            links[fid]=(name,role(name,rows))
    if not links:raise ValueError('PDF 링크 없음')
    if not any(k=='모집문' for _,k in links.values()) or any(k=='버전 확인 필요' for _,k in links.values()):
        raise ValueError('본공고 또는 정정 관계 확인 필요')
    return links

def fetch(url,ref=None):
    import requests
    headers={'User-Agent':'Mozilla/5.0'}
    if ref:headers['Referer']=ref
    with requests.get(url,headers=headers,timeout=(6,18),allow_redirects=False,stream=True) as res:
        if res.status_code!=200:raise ValueError('HTTP '+str(res.status_code))
        b=bytearray()
        for chunk in res.iter_content(65536):
            b.extend(chunk)
            if len(b)>25000000:raise ValueError('크기 제한')
        return bytes(b)

def read_pdf(data):
    import fitz
    if not data.startswith(b'%PDF-'):raise ValueError('PDF 아님')
    with fitz.open(stream=data,filetype='pdf') as d:
        pages=[' '.join(p.get_text().split()) for p in d]
    if not any(pages):raise ValueError('OCR 필요')
    return pages


def load_extra(links,rows,cloud,pid):
    docs={}; log=[]; jobs=[]
    for url,exclusive in links:
        try:
            if not pan(url) or not exclusive:raise ValueError('여러 공고가 공유하는 주소 · 자동 연결 보류')
            data=fetch(url)
            try:html=data.decode('utf-8-sig')
            except UnicodeDecodeError:html=data.decode('cp949')
            for fid,(name,kind) in inventory(url,html,rows).items():
                rec={'LH 공고':pan(url),'파일 ID':fid,'파일':name,'용도':kind,'결과':'검색 제외'}
                log.append(rec)
                jobs.append((url,rec))
        except Exception as e:log.append({'LH 공고':pan(url),'결과':str(e) if type(e)==ValueError else type(e).__name__})
    def download(job):
        url,rec=job
        try:
            return cloud.download('https://apply.lh.or.kr/lhapply/lhFile.do?fileid='+rec['파일 ID'],
                                  url,pid,rec['파일 ID'],rec['파일'],rec['용도'] in ('모집문','단지 자료'))
        except Exception as e:
            rec['결과']=str(e) if type(e)==ValueError else type(e).__name__
            return None,None
    with ThreadPoolExecutor(4) as pool:
        for (_,rec),(sha,pages) in zip(jobs,pool.map(download,jobs)):
            if sha:
                if rec['용도'] not in ('모집문','단지 자료'):
                    rec['결과']='저장 완료 · 검색 제외'
                else:
                    rec['결과']='중복' if sha in docs else f'{len(pages)}쪽 · 저장 완료'
                    docs.setdefault(sha,dict(name=rec['파일'],pages=pages,sha=sha))
    return list(docs.values()),log

def excerpts(query,docs):
    terms=set(re.findall(r'[가-힣0-9]{2,}',query))
    terms={re.sub(r'(에서|에는|으로|은|는|가|을|를|이|도)$','',w) for w in terms}
    terms-={'알려줘','어떻게','그럼','얼마','언제','공고','그중'}
    for pat,words in [('월세|임대료','월임대료 임대조건'),('신청방법|절차','신청방법 접수방법'),('모집일정|접수기간','공급일정 청약접수')]:
        if re.search(pat,norm(query)):terms.update(words.split())
    terms={t for t in terms if len(t)>=2}
    out=[]
    specific=[d for d in docs if d.get('kind')=='단지 자료' and any(t in norm(d['name']) for t in terms if len(t)>=3 and t not in ('행복주택','임대조건','임대료','공급일정'))]
    for doc in specific or docs:
        best=(0,0,'')
        for i,page in enumerate(doc['pages'],1):
            for pos in range(0,len(page),260):
                text=page[pos:pos+400]
                s=norm(text)
                score=sum(len(t) for t in terms if t in s)
                if score>best[0]:best=(score,i,text)
        if best[0]:out.append((best[0]+sum(len(t) for t in terms if t in doc['name']),dict(file_name=doc['name'],page_number=('시트 행' if doc.get('kind')=='주택목록' else best[1]),quote=best[2])))
    return [s for _,s in sorted(out,key=lambda x:-x[0])[:5]]
