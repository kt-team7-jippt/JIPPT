"""Read existing run records independently of supplementary downloads."""
from collections import defaultdict

def records_by_id(catalog,mappings,cache):
    records=defaultdict(list)
    for m in mappings:
        p=str(m.get('pblanc_id'))
        if p not in catalog:continue
        records[p].append({'기록':'기본 수집','파일':m.get('file_name') or '이름 미확인',
            '용도':{'main_notice':'모집문','correction_notice':'정정문'}.get(m.get('role'),m.get('role') or '미확인'),
            '결과':('{}'.format(m.get('page_count'))+'쪽 · ' if m.get('page_count') else '')+
                {'current':'실행 당시 현행','historical':'이전본'}.get(m.get('current_status'),m.get('current_status') or '시점 미확인')+
                ' · '+{'confirmed':'연결 확인','shared_source':'공유 출처'}.get(m.get('link_status'),'연결 검토')})
    summary=[]
    for p,item in catalog.items():
        n=len(records[p])
        log=cache[p][1] if p in cache else []
        records[p].extend({'기록':'추가 수집',**{k:v for k,v in r.items() if k!='sha'}} for r in log)
        saved=sum(bool(r.get('sha')) for r in log)
        summary.append({'공고 ID':p,'공고명':item['display_name'],'기본 PDF 기록':n,
            '추가 수집':f'저장 {saved} · 실패/보류 {len(log)-saved}' if log else '기록 없음' if p in cache else '조회 미완료'})
    return records,summary

def panel(st,catalog,mappings,cache,urls,key,registry,run):
    with st.expander('관리 · 공고별 수집 기록 및 LH 첨부',expanded=False):
        p=st.selectbox('수집 기록을 확인할 공고',list(catalog),index=None,placeholder='공고를 선택하세요',
            format_func=lambda pid:pid+' · '+catalog[pid]['display_name'],key='one_record_'+key)
        if p:
            if st.button('저장 기록 새로고침',key='refresh_log_'+key):
                try:cache.update(registry.call('lh_read',dict(args=[run,[p]])))
                except Exception:st.warning('Drive 조회 실패 · 기존 표시를 유지합니다.')
            if urls.get(p):
                log=cache.get(p,([],[]))[1]
                retry=st.button('실패한 첨부만 재시도',key='retry_'+key,disabled=not any(not r.get('sha') for r in log))
                if st.button('선택 공고의 LH 첨부 다시 확인',key='extra_go_'+key) or retry:
                    with st.spinner(p+' · LH 첨부 확인 중'):
                        try:cache[p]=registry.call('lh_refresh',dict(args=[run,p],failed_only=retry))
                        except Exception as e:st.error(p+' · '+str(e))
            else:st.caption('지원하는 LH 상세 주소가 없어 기존 기록만 표시합니다.')
        records,summary=records_by_id(catalog,mappings,cache)
        if p:
            st.write(p+' · 선택 실행 수집 기록')
            if records[p]:st.dataframe(records[p],hide_index=True)
            elif p in cache:st.caption('선택 실행에 기본 PDF 연결 및 추가 수집 기록이 없습니다.')
            else:st.caption('기본 PDF 연결 없음 · 추가 기록 조회 미완료')
        if st.checkbox('지역 내 전체 공고 수집 현황 보기',key='all_log_'+key):
            st.dataframe(summary,hide_index=True)
            st.caption('기본과 추가 기록에는 동일 파일이 포함될 수 있습니다. 저장 여부와 검색 가능 여부는 다릅니다.')
