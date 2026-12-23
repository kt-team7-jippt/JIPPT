"""Reviewed tables apply exclusively to their verified PDF version."""
import json,re
from pathlib import Path
from notice_linkage import norm


DATA=json.loads(Path(__file__).with_name('assets').joinpath('reviewed.json').read_text(encoding='utf8'))

def rows_for(item):
    return [{'지역':r.get('signguNm') or '시군구 미기재','단지':r.get('hsmpNm') or '미기재',
             '주소':r.get('fullAdres') or '미기재','API 공급호수':r.get('sumSuplyCo')} for r in item['rows']]

def verified(pid,scope,docs,archive):
    data=DATA.get(pid)
    if not data:return False
    sha=data['sha'];did='sha256:'+sha
    main={d['sha'] for d in docs if d.get('kind')=='모집문'}
    if main and main!={sha}:return False
    if scope:
        rule=scope.get('document_rules',{}).get(did,{})
        if set(scope.get('document_ids',[]))!={did} or rule.get('restricted_options'):return False
        if 'allowed_pages' in rule and not {2,3}.issubset(rule['allowed_pages']):return False
        return True
    return main=={sha} or (pid=='21677' and archive)

def detail(pid,item,scope,docs,archive,q=''):
    if not verified(pid,scope,docs,archive):return
    data=DATA[pid];s=norm(q)
    if q and not re.search('보증금|월세|임대료|임대조건|단지|주택형|공급호수|공급지역|몇호|어느지역|주택목록|주택내역|모집지역|임대보증금|공급물량|몇세대|어디에|공급수|어느시',s):return
    if re.search('자격|절차|전환|계약금|잔금|신청방법|이하|이상|미만|초과',s):return
    file=next((d['name'] for d in docs if d['sha']==data['sha']),None) or (scope or {}).get('files',{}).get('sha256:'+data['sha']) or item['display_name']
    sources=[]
    if pid in ('21684','21685'):
        total='87호' if pid=='21684' else '44호(실)'
        lines=[f'본공고 2쪽 기준 전체 {total}입니다. 선택 범위의 API 공급정보입니다.']
        if re.search('보증금|월세|임대료|임대조건',s):
            if pid=='21684':lines.append('시중 시세의 30~40% 수준이며 적용 대상과 개별 주택 조건을 확인하세요.')
            else:lines.append('기본 임대조건은 1순위 보증금 100만원·시세 40%, 2·3순위 보증금 200만원·시세 50%입니다. 개별 월세는 주택마다 달라집니다.')
        for r in rows_for(item):
            lines.append(f"{r['지역']} · {r['API 공급호수']}호")
        lines.append('시군구가 비어 있는 행은 특정 지역에 배정하지 않습니다. 개별 금액은 공급주택목록에서 확인하세요.')
        sources.append(dict(file_name=file,page_number=2,quote=data['quote']))
        for d in docs:
            if d.get('kind')!='주택목록':continue
            terms=[t for t in ('진주','김해','창원','양산','거제','사천') if t in s]
            matches=[line for line in d['pages'] if any(t in line for t in terms)]
            if matches:
                lines.append('주택목록 원문 후보 · 열 제목과 단위를 확인하세요.')
                lines.extend(matches[:4])
                sources.append(dict(file_name=d['name'],page_number='시트 행',quote='\n'.join(matches[:4])))
    else:
        names={norm(r.get('hsmpNm')) for r in item['rows']}-{''}
        entries=data['rows']
        aliases={'감일':'하남감일','미사':'하남미사','b1bl':'하남감일','a26bl':'하남미사','삼락':'김천삼락','평화':'김천평화','의성':'경북의성','송정':'구미송정'}
        specific={v for k,v in aliases.items() if k in s}
        sizes=re.findall(r'(?<![a-z0-9])(\d{2}[ab]?(?:-1)?)(?=형|타입|㎡)',q.lower())
        groups=[g for g in ['대학생','신혼','청년','수급자','고령자'] if g in s]
        lines=['기본 임대조건 · PDF 3쪽']
        for name,typ,group,amount,rent,quote in entries:
            if not any(n in norm(name) or norm(name) in n for n in names):continue
            if specific and not any(x in name for x in specific):continue
            if sizes and typ.lower().rstrip('형') not in sizes:continue
            if groups and not any(g in group for g in groups):continue
            lines.append(f'{name} · {typ} {group} · 보증금 {amount:,}원 · '+(f'월 {rent:,}원' if rent else '장기전세 · 월 임대료 없음'))
            sources.append(dict(file_name=file,page_number=3,quote=quote))
        if not sources:return dict(text='선택 범위에서 해당 단지·주택형·대상의 조합을 확인하지 못했습니다.',sources=[],method='공급조건 확인 필요')
    if archive:lines.insert(0,'보관본 기준 · 최신 정정 여부 확인 필요')
    return dict(text='\n\n'.join(lines),sources=sources,method='PDF 버전 대조 · 공급정보 조회')
