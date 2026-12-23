"""Separate per-region thread and schedule lookup."""
import hashlib,re
from notice_linkage import date_value,norm
from regional_metadata_search import authorized_facts,regional_search
from chat_answers import contextual_question,unique_hits,render_verified
from notice_extra import snapshot,historical,pages_by_id,load_extra,excerpts,role

FIELDS={
    '접수 시작':'application_start beginDe','접수 종료':'application_end endDe',
    '접수 기간':'application_period application_schedule','공고일':'announcement_date',
    '서류 제출':'document_submission_start document_submission_end submission_deadline document_submission_period',
    '당첨자 발표':'winner_announcement_date winner_announcement result_announcement_date',
    '계약':'contract_start contract_end contract_period contract_date contract_schedule'}
LABELS={k:label for label,keys in FIELDS.items() for k in keys.split()}

def intent(q):
    s=norm(q.split('현재 질문:')[-1])
    if re.search('입주시기|입주예정|언제입주|입주일정|계약기간|임대기간',s):return ''
    if re.search('모집일정|공급일정|전체일정|청약일정|^일정|공고일정|그중일정',s):return '전체'
    if not re.search('언제|몇일|며칠|언제부터|언제까지|공고날|마지막날|일정|기간|날짜|마감|시작일|종료일|공고일|기한|발표일|접수일|신청일',s):return ''
    for pat,label in [('서류','서류 제출'),('당첨|결과발표|발표일','당첨자 발표'),('계약','계약'),('공고일','공고일'),('모집|신청|접수|청약|마감','접수')]:
        if re.search(pat,s):return label
    return '전체' if '일정' in s and '입주' not in s else ''

def _period_answer(periods, facts):
    """Combine only unambiguous endpoints. Never borrow times from another option."""
    endpoints = {'접수 시작':set(), '접수 종료':set()}
    scopes=set()
    for f in facts:
        label=LABELS.get(f.get('field_name'))
        if label=='접수 기간':
            dates={date_value(x) for x in re.findall(r'20\d{2}[.년/ -]+\d{1,2}[.월/ -]+\d{1,2}',str(f['raw_value']))}
            if dates and not dates.issubset(set(next(iter(periods,(None,None))))):
                return None
        if label not in endpoints: continue
        if re.search('현장|방문|우편|순위|선착순|예산|온라인|인터넷', ' '.join(str(f.get(k,'')) for k in ('subject','condition_text','option_label','raw_value'))):
            return None
        raw=str(f['raw_value']).strip()
        day=date_value(raw)
        if not day or len(re.findall(r'20\d{2}(?=[.년/\d-])',raw))>1:
            return None
        match=re.search(r'(?<!\d)([01]?\d|2[0-3]):([0-5]\d)(?!\d)',raw)
        clock=''
        if match and not re.search('오전|오후|AM|PM',raw,re.I):
            clock=f'{int(match[1]):02}:{match[2]}'
        endpoints[label].add((day,clock))
        if clock or not periods:
            scopes.add((f.get('sha256'), f.get('option_id') or ''))
    if len(periods)>1 or len(scopes)>1:
        return None
    api=next(iter(periods),(None,None))
    values=[]
    for value,points in zip(api,endpoints.values()):
        days={d for d,t in points}
        times={t for d,t in points if t}
        if len(days)>1 or len(times)>1 or (value and days and value not in days):
            return ('일정 불일치 · 원문 확인 필요', '접수 날짜나 시간이 서로 달라 한 기간으로 확정할 수 없습니다.')
        day=value or next(iter(days),None)
        if not day:return None
        values.append(day+(' '+next(iter(times)) if times else ''))
    a,b=values
    if a[:10]>b[:10] or (len(a)==len(b) and a>b):return None
    origin='API' if not any(endpoints.values()) else ('API·PDF' if periods else 'PDF')
    return (f'{a} → {b} ({origin})', f'신청 접수는 {a}부터 {b}까지입니다. ({origin} 기준)')


def _summarize_periods(result,base):
    ids=result['ids']
    if not ids:return
    grouped={}
    for pid in ids:
        answer=result['answers'][pid]
        period=answer.get('period')
        if period and '불일치' not in period:
            grouped.setdefault(period,[]).append(pid)
    n=sum(map(len,grouped.values()))
    if n:
        period,group=max(grouped.items(),key=lambda pair:len(pair[1]))
        if len(group)==len(ids):
            summary=('모든 공고의 접수 기간이 같습니다. ' if n>1 else '')+result['answers'][group[0]]['conclusion']
        elif len(group)>1:
            summary=f'{len(ids)}건 중 {len(group)}건은 '+result['answers'][group[0]]['conclusion']
        else:
            earliest=min(k.split(' → ')[1][:10] for k in grouped)
            first=[p for k,g in grouped.items() if k.split(' → ')[1][:10]==earliest for p in g]
            summary=f"확인된 {n}건 중 가장 이른 접수 마감일은 {earliest}입니다. (공고 {', '.join(first)})"
    else:
        summary='공고별로 접수 기간을 하나로 확정하기 어렵습니다.'
    if n<len(ids):summary+=f' {len(ids)-n}건은 아래 세부 일정을 확인해 주세요.'
    result['text']=summary
    result['period_rows']=[{'공고 ID':p,'접수 기간':result['answers'][p].get('period','세부 일정 확인'),
                            '공고명':base[p]['display_name']} for p in ids]

def schedule(q,item,scope,facts,archive=False):
    kind=intent(q)
    if not kind:return
    lines=[];sources=[];pair=None
    if kind in ('전체','접수'):
        periods={}
        for r in item['rows']:
            a,b=(date_value(r.get(k)) for k in ('beginDe','endDe'))
            if (a or b) and not (a and b and a>b):
                periods.setdefault((a,b),set()).add(r.get('hsmpNm') or '')
        for (a,b),names in periods.items():
            group=', '.join(sorted(names-{''})) if len(periods)>1 else ''
            lines.append(f"저장 API 접수 기간 {group} · {a or '시작 미확인'} ~ {b or '종료 미확인'}")
    if archive and kind!='공고일':
        page=snapshot()['pages'][14]
        data=snapshot()['schedule']
        lines.append('2026-12-17 보관 PDF 15쪽 · 2027년 일정 · 최신 정정 여부 확인 필요')
        lines.extend(v for k,v in data.items() if kind in ('전체',k))
        sources.append(dict(file_name=snapshot()['name'],page_number=15,quote=page[page.index('공급대상 신청접수'):]))
    else:
        verified=authorized_facts(scope,facts)
        if kind in ('접수','전체'):
            pair=_period_answer(periods,verified)
            if pair:
                period,conclusion=pair
                lines=[conclusion]+(lines if '불일치' in period else [])
        for f in verified:
            label=LABELS.get(f.get('field_name'),'')
            if not label or (kind!='전체' and not label.startswith(kind)):continue
            raw=' · '.join(dict.fromkeys(str(f[k]) for k in ('subject','option_label','raw_value','condition_text') if f.get(k)))
            line=f"PDF {f['source_page']}쪽 {label} · {raw}"
            if line in lines:continue
            if not (kind in ('접수','전체') and pair and '불일치' not in period
                    and label in ('접수 시작','접수 종료') and not f.get('condition_text')
                    and not re.search('현장|방문|온라인|인터넷|우편|순위',raw)):
                lines.append(line)
            sources.append(dict(file_name=scope.get('files',{}).get('sha256:'+f['sha256'],f['sha256'][:10]),page_number=f['source_page'],quote=raw))
    if lines and kind=='전체' and not any('접수' in line or '신청' in line for line in lines):
        lines.append('신청 접수 일정은 미확인입니다. 공고일과 접수일은 다를 수 있습니다.')
    if lines:
        lines.append('단지별 시간과 변경 사항은 공식 원문에서 확인하세요.' if sources else 'API 접수일만 확인했습니다. 현장 일정·발표일 등은 원문 확인이 필요합니다.')
        answer=dict(text='\n\n'.join(lines),sources=sources,method='일정 직접 조회')
        if not archive and kind in ('접수','전체') and pair:
            answer.update(period=period,conclusion=conclusion)
        return answer

def local_answer(q,docs,archive):
    src=excerpts(q,docs or ([snapshot()] if archive else []))
    if src:
        label='LH 첨부 검색 후보' if docs else '2026-12-17 보관본 검색 후보 · 최신 여부 미확인'
        return dict(text=label+'\n\n'+'\n\n'.join(f"{s['file_name']} {s['page_number']}쪽 · …{s['quote']}…" for s in src[:2]),sources=src,method='PDF 텍스트 발췌 · 표의 열과 조건은 원문 확인')

def attachments(st,records,catalog,scopes,mappings,key,colab_url,colab_token,registry,run):
    urls=pages_by_id(records)
    cache=st.session_state.setdefault('lh_extra_'+hashlib.sha256((colab_url+run).encode()).hexdigest(),{})
    archive={p for p,item in catalog.items() if historical(p,item,urls.get(p,[]),scopes.get(p),mappings)}
    from collection_view import panel
    missing=[p for p in catalog if p not in cache]
    if missing:
        try:cache.update(registry.call('lh_read',dict(args=[run,missing])))
        except Exception:st.warning('추가 자료를 읽지 못했습니다. Colab 연결을 확인하세요.')
    panel(st,catalog,mappings,cache,urls,key,registry,run)
    # Do not pass a different district's dedicated attachment to the regional search.
    result={}
    for p,(docs,log) in cache.items():
        if p not in catalog:continue
        item=catalog[p]
        result[p]=[d for d in docs if d.get('kind')!='단지 자료' or role(d['name'],item['rows'])=='단지 자료']
    return result, {p for p in archive if p not in cache or
        any(d["sha"]==snapshot()["sha"] for d in cache[p][0]) or
        (not cache[p][0] and all("정정" not in row["결과"] and "본공고" not in row["결과"] for row in cache[p][1]))}

def choose(q,base,prev,follow):
    requested=set(re.findall(r'(?<!\d)\d{5}(?!\d|원|만)',q))
    ids=requested&set(base)
    if requested and not ids:return {}
    if ids:return {p:v for p,v in base.items() if p in ids}
    if follow and prev is not None and not re.search('전체|처음부터|새로',q):
        return {p:v for p,v in base.items() if p in prev}
    return base

def retrieve(q,subset,scopes,facts,url,token):
    from notice_pipeline import search_remote_colab_by_notice,answer_remote_colab
    from notice_metadata import scoped_facts,page_hints
    ids=[p for p in subset if scopes.get(p)]
    out={}
    for start in range(0,len(ids),4):
        batch=ids[start:start+4]
        try:
            request=[]
            for p in batch:
                s=scopes[p]
                try:hints=page_hints(scoped_facts(s,facts.get(p,[]),q))
                except Exception:hints=[]
                request.append(dict(s,pblanc_id=p,display_name=subset[p]['display_name'],page_hints=hints))
            results=search_remote_colab_by_notice(q,url,token,request,top_k_per_notice=3)
            hits=[];coverage=[]
            for p,r in zip(batch,results):
                s=scopes[p]
                if str(r.get('pblanc_id'))!=p:continue
                coverage.append(dict(r,body_only=bool(s.get('body_only')),display_name=subset[p]['display_name']))
                for h in unique_hits(r.get('hits') or [],s):
                    m=h['metadata']
                    hits.append(dict(h,pblanc_id=p,display_name=subset[p]['display_name'],file_name=s.get('files',{}).get(m['document_id']) or m.get('file_name') or 'PDF'))
            if not hits:continue
            try:answer=answer_remote_colab(q,url,token,hits,notice_coverage=coverage,max_new_tokens=480)
            except Exception:answer={}
            for p in batch:
                a=render_verified({'items':[x for x in answer.get('items',[]) if str(x.get('pblanc_id'))==p]},hits)
                if not a['sources']:
                    a['sources']=[dict(file_name=h['file_name'],page_number=h['metadata']['page_number'],quote=h['text']) for h in hits if h['pblanc_id']==p]
                out[p]=a
        except Exception as exc:
            for p in batch:out[p]=dict(text='검색 실패 · '+type(exc).__name__,sources=[])
    return out

def turn(q,query,base,scopes,facts,offers,region,district,url,token,docs,archive):
    from notice_query import _region_filters
    from notice_field_search import district_relation,_row_district
    wanted=_region_filters(q,region).get('signguNm') if region else None
    if wanted:
        if district and district!='전체' and wanted!=district:
            raise ValueError('선택한 지역과 질문의 시군구가 다릅니다. 시군구를 전체로 바꿔 주세요.')
        district=wanted
        narrowed={}
        for p,item in base.items():
            chosen=[r for r in item['rows'] if district_relation(_row_district({'row':r}),wanted,region) is True]
            if chosen:narrowed[p]=dict(item,rows=chosen)
        base=narrowed
        if not base:return dict(text=wanted+'에 해당하는 API 행을 확인하지 못했습니다.',ids=[])
        if re.search('공고|목록|보여|찾아',q) and not re.search('자격|보증금|월세|임대료|신혼|신생아|다자녀|고령|청년|대학생|장애인|수급자|한부모|임대|주택|신청|서류|방법|절차|일정|기간|마감|입주',q):
            return dict(ids=list(base),text=f'{wanted} 공고 {len(base)}건 · API 기준',
                rows=[{'공고 ID':p,'공고명':v['display_name'],'지역':wanted,'단지':' / '.join(dict.fromkeys(r.get('hsmpNm') for r in v['rows'] if r.get('hsmpNm'))) or '미기재'} for p,v in base.items()])
    named={norm(r.get('hsmpNm')) for v in base.values() for r in v['rows']
           if len(norm(r.get('hsmpNm')))>=3 and norm(r.get('hsmpNm')) in norm(q)}
    if named:
        base={p:v for p,v in base.items() if any(norm(r.get('hsmpNm')) in named for r in v['rows'])}
    if not base:return dict(text='선택 범위에 해당하는 후보가 없습니다. 전체 공고로 다시 질문하세요.',ids=[])
    from supply_view import detail
    if not intent(q) and (len(base)==1 or named or '비교' in q):
        answers={p:a for p,v in base.items() if (a:=detail(p,v,scopes.get(p),docs.get(p,[]),p in archive,q))}
        if answers and len(answers)==len(base):
            return dict(ids=list(answers),answers=answers,text='선택 범위의 공급정보입니다.')
    rows,other,filtered=regional_search(q,base,scopes,facts,offers,region,district)
    ids=list(dict.fromkeys(r['공고 ID'] for r in rows)) if filtered else list(base)
    summary = f'검색 결과 {len(ids)}건' if filtered else f'검토 범위 {len(ids)}건'
    if other: summary += f' · 대상·유형 확인 필요 {len(other)}건'
    result=dict(ids=ids,rows=rows,other=other,answers={},text=summary)
    if not ids and not other:result['text']='일치 근거가 없습니다. 전체 공고로 범위를 바꿔 보세요.'
    if filtered and not intent(q) and not re.search(r'서류|자격|방법|절차|입주\s*시기|소득|자산|비교|문의|어디|언제|알려줘.*내용',q):return result
    waiting={}
    for p in ids:
        a=schedule(q,base[p],scopes.get(p),facts.get(p,[]),p in archive)
        if a:
            if not a['sources'] and docs.get(p):
                a['sources']=excerpts('공급일정 접수기간',docs[p])
            result['answers'][p]=a
        else:waiting[p]=base[p]
    result['answers'].update(retrieve(query,waiting,scopes,facts,url,token))
    for p in waiting:
        a=result['answers'].get(p)
        local=local_answer(q,docs.get(p),p in archive)
        if local:
            if a and a.get('method')=='Qwen 인용 검증':a['sources'].extend(local['sources'])
            else:result['answers'][p]=local
        elif not a:result['answers'][p]=dict(text='검색 가능한 PDF 근거 미확인',sources=[])
    if intent(q) in ('접수','전체'):
        _summarize_periods(result,base)
    return result

def region_ui(st,key,catalog,scopes,facts,offers,region,district,url,token,docs,archive):
    st.markdown('### 지역 전체 공고 챗봇 상담')
    selected=st.multiselect('비교할 공고 · 비워 두면 지역 전체',list(catalog),format_func=lambda p:p+' · '+catalog[p]['display_name'],key='pick_'+key)
    base={p:v for p,v in catalog.items() if not selected or p in selected}
    thread=hashlib.sha256(str((key,sorted(base))).encode()).hexdigest()
    from cloud_assets_client import CloudAssets
    cloud=CloudAssets(url,token)
    state_key='region_history_'+thread
    if state_key not in st.session_state:
        try:st.session_state['saved_'+state_key]=cloud.load(thread)
        except Exception:
            st.error('Drive 지역 대화 기록을 읽지 못했습니다. Colab을 확인하세요.')
            return
        st.session_state[state_key]=[]
    saved=st.session_state['saved_'+state_key]
    if saved and st.button('이전 지역 대화 불러오기',key='load_'+thread):
        st.session_state[state_key][:0]=saved
        saved.clear()
    hist=st.session_state[state_key]
    follow=st.checkbox('이전 결과에서 이어서 질문 · “전체”로 시작하면 범위 초기화',value=True,key='follow_'+thread)
    if st.button('지역 대화 초기화',key='reset_'+thread):
        try:cloud.clear(thread)
        except Exception:
            st.error('Drive 기록 삭제 실패')
            return
        saved.clear()
        hist.clear()
        st.rerun()
    def display(msg):
        with st.chat_message(msg['role']):
            st.write(msg['text'])
            if msg.get('period_rows'):
                st.dataframe(msg['period_rows'],hide_index=True)
            if msg.get('rows') and (not msg.get('period_rows') or any('금액 조건' in r for r in msg['rows'])):
                st.dataframe(msg['rows'],hide_index=True)
            if msg.get('other'):
                with st.expander('대상·유형 미확인'):st.dataframe(msg['other'],hide_index=True)
            for p,a in msg.get('answers',{}).items():
                if msg.get('period_rows'):
                    with st.expander(p+' · 세부 일정 및 근거'):
                        st.write(a['text'])
                        for src in a.get('sources',[]):
                            st.caption(f"{src['file_name']} · {src['page_number']}쪽")
                            st.text(src['quote'])
                    continue
                st.markdown('**'+p+' · '+catalog[p]['display_name']+'**')
                st.write(a['text'])
                if a.get('sources'):
                    with st.expander(p+' · 근거 확인'):
                        for s in a['sources']:
                            st.caption(f"{s['file_name']} · {s['page_number']}쪽")
                            st.text(s['quote'])
    box=st.container(height=390,border=True)
    with box:
        if not hist:st.empty()
        for msg in hist:display(msg)
    with st.container():
        q=st.chat_input('여러 공고에 대해 이어서 질문하세요',key='region_q_'+thread,max_chars=3000)
    if q:
        prev=next((m['ids'] for m in reversed(hist) if 'ids' in m),None)
        from notice_query import _region_filters
        try:new_place=_region_filters(q,region).get('signguNm')
        except ValueError:new_place=None
        subset=choose(q,base,prev,follow and not new_place)
        query=contextual_question(q,hist) if follow and prev and set(subset)<=set(prev) and not re.search('전체|처음부터|새로',q) else q
        hist.append(dict(role='user',text=q,resolved_query=query))
        with box:
            display(hist[-1])
            try:
                with st.spinner('공고별 일정과 근거 확인 중'):
                    ans=turn(q,query,subset,scopes,facts,offers,region,district,url,token,docs,archive)
            except ValueError as e:ans=dict(text=str(e))
            except Exception as e:ans=dict(text='지역 질문 처리 오류 · '+type(e).__name__)
            hist.append(dict(role='assistant',**ans))
            try:cloud.save(thread,saved+hist)
            except Exception:st.warning('Drive에 지역 대화를 저장하지 못했습니다.')
            display(hist[-1])
