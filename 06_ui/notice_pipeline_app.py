"""PC 화면. 기존 데이터는 사용자가 연결한 Colab을 통해 Drive에서만 읽습니다."""
import os
import re
import json
import hashlib
from datetime import date, datetime
from pathlib import Path
import streamlit as st
from map_geometry import display_map_features, apply_map_event, API_REGIONS
from colab_client import RemoteRegistry
from local_settings import private_settings, resolve
from filter_debug import api_only, show_filter_debug
from myhome_api import probe_myhome
from notice_pipeline import (GEMINI_STANDARD_USD_PER_MILLION, answer_remote_colab,
                             route_question, preflight_colab_index, search_remote_colab_by_notice)
from notice_field_search import region_key, district_choices, district_relation
from notice_query import (KST, parse_question, merge_filters, describe_filters,
                          evaluate_query_offer, structured_answers, QueryPlan, requested_fields)
from collection_control import resumable
from data_view import show_audit, show_comparison, show_history, _format_elapsed
from progress_view import ScreenProgress, show_colab_stage, show_history_details

# 1. 아래 '실험 1'을 '실험 2'로 바꾸고 Ctrl+S. 화면과 VS Code 터미널에서 비교하세요.
EDIT_MARK = "집피티 PDF 중심 · 지역·단일 공고 상담 v10"
from PIL import Image
ASSETS = Path(__file__).resolve().parent / "assets"
logo = Image.open(ASSETS / "jippt_logo.png")
st.set_page_config(page_title="집피티", page_icon=logo, layout="wide")
st.image(logo, width=150)
st.caption("공공임대주택 공고문 AI 상담 서비스")
screen = ScreenProgress(6)
print(f"[화면 {screen.run}회] {EDIT_MARK}", flush=True)
screen.step(1, "개인 설정 확인", "local_settings.py → private_settings", "연결 설정 확인 → Colab 조회 또는 입력 대기")

def clear_connection():
    st.session_state.clear()
    for k in ("zpt_myhome", "zpt_gemini", "zpt_colab", "zpt_token"):
        st.session_state[k] = ""
    st.session_state["use_local_env"] = False


with st.sidebar:
    st.caption(f"Drive 전용 · 화면 실행 {screen.run}회 · {EDIT_MARK}")
    with st.expander("실행 위치와 버튼 안내"):
        st.code(str(Path(__file__).resolve()), language=None)
        st.caption("열린 파일에서 EDIT_MARK를 바꾸고 Ctrl+S → 화면 맨 위와 터미널에서 같은 글자 확인. 횟수는 클릭으로도 증가합니다.")
        st.caption("Rerun은 PC 화면을 처음부터 실행합니다. 저장 행과 Colab 코드는 그대로입니다. 답변 등 버튼 안의 코드는 그 버튼을 눌러야 실행됩니다.")
        st.caption("질문 변경 → Enter → 조건 재계산. 문서 답변은 ‘답변 찾기’를 누릅니다.")
        st.caption("저장 데이터 다시 읽기 → 저장된 행 재조회. 복구 → 새 실행 기록. 전체 업데이트 → 수집 및 분석.")
        st.caption("PC에서 저장한 파이프라인 코드는 Colab 노트북을 갱신한 뒤 적용됩니다.")
    if st.button("저장 데이터 다시 읽기", key="refresh_drive"):
        screen.record("저장 데이터 다시 읽기 · PC 세션의 조회 캐시 비우기")
        st.session_state.pop("cloud_data_id", None)
        st.session_state.pop("cloud_records", None)
        st.session_state.pop("jippt_chat_search_cache",None)
    st.header("이번 세션 연결")
    st.caption("내 드라이브 / PublicRentalRAG / run_output")
    st.caption("내 Colab 주소만 사용하세요. 수집 시 API 키가 그 주소로 전달됩니다.")
    st.button("입력한 키와 연결 정보 지우기", on_click=clear_connection, key="clear_connection")
    saved = private_settings(st)
    api_key=st.text_input("마이홈 API 인증키",type="password",key="zpt_myhome",autocomplete="off")
    gemini_key=st.text_input("Gemini API 키",type="password",key="zpt_gemini",autocomplete="off")
    browser_model = st.text_input(
        "Computer Use 모델", value=os.getenv("GEMINI_COMPUTER_USE_MODEL", "gemini-3.5-flash-lite")
    )
    parse_model = st.text_input(
        "PDF 파싱 모델", value=os.getenv("GEMINI_PARSE_MODEL", "gemini-3.1-flash-lite")
    )
    with st.expander("Gemini 예상 비용 단가", expanded=False):
        st.caption(
            "단위: USD / 100만 토큰. 기본값은 기존 키트의 참고 단가입니다. 실제 모델·계약 단가에 맞춰 입력하세요."
        )
        browser_default = GEMINI_STANDARD_USD_PER_MILLION.get(browser_model, {})
        parse_default = GEMINI_STANDARD_USD_PER_MILLION.get(parse_model, {})
        st.markdown("**Computer Use**")
        browser_input_rate = st.number_input(
            "입력 단가",
            min_value=0.0,
            value=float(browser_default.get("input", 0.0)),
            step=0.05,
            key=f"browser_input_rate_{browser_model}",
        )
        browser_cache_rate = st.number_input(
            "캐시 입력 단가",
            min_value=0.0,
            value=float(browser_default.get("cached", 0.0)),
            step=0.01,
            key=f"browser_cache_rate_{browser_model}",
        )
        browser_output_rate = st.number_input(
            "출력 단가",
            min_value=0.0,
            value=float(browser_default.get("output", 0.0)),
            step=0.05,
            key=f"browser_output_rate_{browser_model}",
        )
        st.markdown("**PDF 파싱**")
        parse_input_rate = st.number_input(
            "입력 단가 ",
            min_value=0.0,
            value=float(parse_default.get("input", 0.0)),
            step=0.05,
            key=f"parse_input_rate_{parse_model}",
        )
        parse_cache_rate = st.number_input(
            "캐시 입력 단가 ",
            min_value=0.0,
            value=float(parse_default.get("cached", 0.0)),
            step=0.01,
            key=f"parse_cache_rate_{parse_model}",
        )
        parse_output_rate = st.number_input(
            "출력 단가 ",
            min_value=0.0,
            value=float(parse_default.get("output", 0.0)),
            step=0.05,
            key=f"parse_output_rate_{parse_model}",
        )
        st.caption(
            "모델별 기본 단가는 코드와 함께 제공됩니다. 0은 단가 미설정이므로 예상 금액을 계산하지 않습니다."
        )
    st.divider()
    st.subheader("Colab 연결")
    colab_url=st.text_input("Colab 서비스 주소",key="zpt_colab",autocomplete="off")
    colab_token=st.text_input("Colab Bearer 토큰",type="password",key="zpt_token",autocomplete="off")
    colab_url = colab_url.strip().rstrip("/")
    colab_token = colab_token.strip()
    gemini_key = gemini_key.strip()
    api_key = api_key.strip()
    parse_model = parse_model.strip()
    browser_model = browser_model.strip()
    st.caption(
        "임베딩, 문서 검색과 Qwen 답변은 연결한 Colab에서 실행합니다."
    )
    from_file = not colab_url and not colab_token
    api_key, gemini_key, colab_url, colab_token = resolve(
        st, saved, api_key, gemini_key, colab_url, colab_token
    )

# 2. 서버 상태와 Drive 실행 목록을 조회합니다. 연결 전에는 여기서 멈춥니다.
needs_colab = not (colab_url and colab_token)
link_id=hashlib.sha256((colab_url+"|"+colab_token).encode()).hexdigest()
linked=st.session_state.get("cloud_link")==link_id
st.subheader("개인 Google Drive 연결")
# 파일에 설정한 주소·토큰 조합마다 한 번 자동 조회합니다. 실패 시 수동 재시도만 허용합니다.
if from_file and not needs_colab:
    if st.session_state.get("attempted_link") != link_id:
        st.session_state["attempted_link"] = link_id
        screen.record("개인 설정으로 저장 기록 자동 조회 · 수집과 유료 호출은 생략")
        linked = True
    st.caption("내 .env의 주소와 토큰으로 저장 기록을 조회합니다. 재연결이 필요할 때만 아래 버튼을 누르세요.")
else:
    st.caption("개인 Colab의 마지막 셀에서 주소와 토큰을 .env에 저장하거나 왼쪽에 직접 입력하세요.")
if st.button("Colab 연결 및 내 Drive 조회",disabled=needs_colab,key="link_colab"):
    linked=True
if st.button("마이홈 API 1쪽 점검",disabled=not api_key):
    try:
        if linked:
            message=RemoteRegistry(colab_url,colab_token,screen).call("probe",dict(api_key=api_key))
        else:
            with screen.wait("PC 마이홈 점검 · myhome_api.py → probe_myhome"):
                message=probe_myhome(api_key)
        st.success(("Colab · " if linked else "이 PC · ")+message)
    except (ValueError,RuntimeError) as exc:
        st.error(str(exc))
if not linked:
    st.session_state.pop("cloud_records",None)
    st.session_state.pop("cloud_data_id",None)
    st.session_state.pop("cloud_link",None)
    first, second, third = st.tabs(["공고 검색 및 AI 질문", "문서 수집 및 업데이트", "데이터 관리"], key="workspace_tabs")
    first.text_input("질문", disabled=True, placeholder="개인 Colab에 연결하면 저장된 공고를 검색할 수 있습니다.")
    second.info("연결 전에는 마이홈 키를 점검할 수 있습니다. 공고 수집과 중지는 Colab 연결 후 사용할 수 있습니다.")
    third.info("내 Drive에 연결하면 저장된 실행, PDF 및 Gemini 사용 기록을 확인할 수 있습니다.")
    screen.finish("Colab 연결 대기 · 주소와 토큰을 확인하세요", idle=True)
    st.stop()
screen.step(2, "연결과 저장 목록 확인", "colab_client.py → RemoteRegistry.call", "list_runs → 데이터 시점 선택")
try:
    registry=RemoteRegistry(colab_url,colab_token,screen)
    remote=registry.call("status")
    st.session_state["cloud_link"]=link_id
    cache_id=(link_id,remote.get("id"),remote.get("status"),remote.get("version"))
    if st.session_state.get("cloud_data_id")!=cache_id:
        st.session_state["cloud_data_id"]=cache_id
        st.session_state["cloud_records"]={}
        st.session_state.pop("jippt_chat_search_cache",None)
    registry.cache=st.session_state["cloud_records"]
    busy = remote["status"] == "running"
    if not remote.get("can_stop"):
        st.warning("이전 Colab 서버입니다. 진행 중인 작업은 그대로 두고 종료 후 새 main.ipynb를 실행하세요. 이전 서버에는 중지 기능이 없습니다.")
    elif not remote.get("detailed_progress"):
        st.info("이전 Colab에 연결되어 기본 진행률만 표시됩니다. 작업과 백업이 끝난 뒤 이번 버전의 main.ipynb를 새 런타임에서 실행하면 쪽별 기록을 볼 수 있습니다.")
    if remote.get("backup_error") and not busy:
        show_history_details(remote)
        st.error("Drive 백업 실패 · 런타임을 종료하지 마세요. Drive 연결을 확인하세요.")
        if st.button("백업 다시 시도"):
            registry.call("backup")
            screen.finish("백업 요청 완료")
            st.rerun()
        screen.finish("Drive 백업 실패", error=True)
        st.stop()
    if remote.get("status")=="failed":
        st.warning("직전 작업 · "+remote["error"])
    saved_runs=registry.list_runs()
    st.success(f"개인 Drive 연결 완료 · 최근 실행 {len(saved_runs)}개")
except (ValueError,RuntimeError) as exc:
    st.session_state.pop("cloud_link",None)
    st.error(str(exc))
    screen.finish("Colab 조회 실패 · 주소와 토큰 확인 후 연결 버튼으로 재시도", error=True)
    st.stop()

@st.fragment(run_every=3)
def show_job(job_id):
    try:
        # 부분 재실행이 위쪽 화면 기록에 중복으로 쌓이지 않게 별도 클라이언트를 사용합니다.
        monitor = RemoteRegistry(colab_url, colab_token)
        current = monitor.call("status")
        if current.get("id") != job_id or current["status"] != "running":
            st.rerun()
        stopping = current.get("stop_requested")
        saving = current.get("saving")
        show_colab_stage(current)
        if st.button("수집 중지 및 저장", key="stop_"+job_id,
                     disabled=bool(stopping or saving or not current.get("can_stop"))):
            with st.spinner("중지 요청 전송 · notice_cloud.py → Cloud.call", show_time=True):
                monitor.call("stop", {"id": job_id})
            st.rerun()
        st.caption("중지하면 진행 중인 요청을 마친 뒤 저장합니다. 백업 확인 전에는 Colab을 종료하지 마세요.")
        show_history_details(current)
    except RuntimeError as exc:
        st.warning("Colab 상태 수신 실패 · 마지막 작업이 계속될 수 있습니다. " + str(exc))

if busy:
    show_job(remote["id"])
else:
    show_history_details(remote)
search_tab, update_tab, data_tab = st.tabs(
    ["공고 검색 및 AI 질문", "문서 수집 및 업데이트", "데이터 관리"], key="workspace_tabs"
)
with update_tab:
    if busy:
        st.info("화면 위쪽의 Colab 진행 상황과 중지 버튼을 확인하세요.")
    elif remote.get("status") == "stopped":
        st.success("수집 중지 및 Drive 백업 완료")
        st.caption("목록 저장 전 중지했다면 전체 업데이트로 다시 시작하세요. 저장된 목록은 아래에서 이어서 처리할 수 있습니다.")
    elif remote.get("status") == "done":
        result_totals = (remote.get("summary") or {}).get("totals") or {}
        st.success("처리 및 Drive 백업 완료 · 데이터 관리에서 누락과 색인 상태를 확인하세요.")
        deferred = (result_totals.get("pdf_page_requests") or {}).get("deferred", 0)
        if deferred:
            st.info(f"이번 한도로 보류된 PDF {deferred}쪽 · 아래에서 저장된 목록으로 이어서 수집할 수 있습니다.")


with update_tab:
    if not saved_runs:
        st.info("저장된 실행이 없습니다. 기존 자료가 있다면 새 수집 전에 Drive 계정과 PublicRentalRAG/run_output 경로를 확인하세요.")
    with st.expander("LH PDF 1건 테스트 · C 방식 · API 키 불필요"):
        from check_pdf import DEFAULT
        st.caption("공고 HTML → 현재본 ID → 파일 링크 → PDF 형식만 검사합니다. 이 버튼은 브라우저 보완 없이 끝납니다. pdf_test 폴더에 따로 저장하며 검색 결과는 바뀌지 않습니다.")
        test_url = st.text_input("LH 공고 상세 URL", value=DEFAULT, key="c_test_url")
        if st.button("PDF 1건 테스트",disabled=busy,key="c_test_run"):
            screen.waiting = st.empty()
            try:
                items=registry.call("pdf",{"args":[test_url.strip()]})
                folder="내 드라이브/PublicRentalRAG/pdf_test"
                count=len(items)
                st.success(f"C 방식 검증 완료 · PDF {count}개 · {folder}")
                for name,pages in items:
                    st.write(name,pages,"쪽")
            except Exception as exc:
                st.error(f"{exc} · 전체 업데이트는 C 실패 시 브라우저로 재확인합니다.")
    st.subheader("전국 API 데이터 업데이트")
    st.write(
        "업데이트는 마이홈 API의 전국 전체 페이지를 수집해 저장합니다. 서울·시군구 선택은 아래에서 저장된 전국 데이터를 필터링할 때만 적용되며 API를 다시 조회하지 않습니다."
    )
    region_codes = list(API_REGIONS)
    region_labels = {code: name for code, name in API_REGIONS.items()}
    allow_paid = st.checkbox("Gemini 비용이 발생할 수 있는 작업 허용", key="allow_paid")
    if not allow_paid:
        st.caption("검색과 기본 복구는 그대로 사용할 수 있습니다. 신규 수집, 이어서 수집, Gemini 추가 대조는 잠겨 있습니다.")
    use_gemini_page_fallback = st.checkbox(
        "파일명·링크가 애매할 때만 Gemini로 웹페이지 추가 확인",
        value=False,
        help="꺼져 있으면 명확한 PDF 파일명과 공고 ID·제목을 코드로 확인하고, 애매한 후보는 검토 대기로 남깁니다. PDF 파싱과 복잡한 API 대조에는 별도로 Gemini가 사용될 수 있습니다.",
    )
    targeted_review = st.checkbox(
        "검색 행을 만들지 못한 공고에만 Gemini 추가 대조 허용",
        value=False,
        help="관련 표·페이지가 제한 안에 들어오는 경우에만 추가 요청합니다. 비용이 발생할 수 있으며 큰 표는 검토 대기로 남깁니다.",
    )
    st.caption("새 PDF는 쪽수 제한 없이 분석합니다. 재사용할 수 없는 페이지와 추가 요청에는 비용이 발생할 수 있습니다.")
    force_refresh_attachments = st.checkbox(
        "일반 PDF도 매번 새로 다운로드해 확인",
        value=False,
        help="C 방식은 원격 PDF를 받아 해시를 대조합니다. 이 옵션은 브라우저 재확인 시에도 캐시를 사용하지 않도록 합니다.",
    )
    do_update = st.button(
        "전체 페이지 조회 후 문서 업데이트",
        type="primary",
        disabled=busy or not allow_paid
        or needs_colab
        or not bool(gemini_key and parse_model)
        or not api_key
        or (bool(colab_url.strip()) and not bool(colab_token.strip())),
    )
    recovery_run_id = None
    recovery_paid = False
    recovery_index = False
    do_recover = False
    if saved_runs:
        with st.expander("저장된 실행 복구 · 기존 PDF와 파싱 결과 재사용", expanded=False):
            st.write("기존 API·페이지·PDF 연결 기록으로 새 실행을 만듭니다. 원본 실행은 보존됩니다.")
            recovery_run_id = (
                st.selectbox(
                    "복구할 실행",
                    [r["run_id"] for r in saved_runs if r.get("fetched_rows", 0) > 0],
                    format_func=lambda rid: next(
                        f"{r['created_at'][:19]} · {r['fetched_rows']}행 · {r['status']} · {rid[:8]}"
                        for r in saved_runs
                        if r["run_id"] == rid
                    ),
                    key="recovery_run_id",
                )
                if any(r.get("fetched_rows", 0) > 0 for r in saved_runs)
                else None
            )
            if recovery_run_id:
                try:
                    evidence_counts = registry.recovery_summary(recovery_run_id)
                    st.caption("선택한 기록에서 확인된 저장 항목")
                    st.write(
                        {
                            "API 원본 행": evidence_counts["api_rows"],
                            "페이지 조사": evidence_counts["pages_inspected"],
                            "다운로드 PDF": evidence_counts["downloaded_pdfs"],
                            "연결 PDF": evidence_counts["mapped_pdfs"],
                            "저장 파싱 페이지 기록": evidence_counts["saved_parse_pages"],
                            "기존 정리 행": evidence_counts["canonical_offers"],
                        }
                    )
                    if not evidence_counts["downloaded_pdfs"] and not evidence_counts["mapped_pdfs"]:
                        st.warning(
                            "이 실행에는 PDF 연결·다운로드 기록이 없습니다. API와 저장된 페이지 조사만 복구할 수 있습니다."
                        )
                except Exception as exc:
                    st.warning(f"저장 항목 수를 확인하지 못했습니다 · {type(exc).__name__}")
            if not allow_paid:
                st.session_state["recovery_paid"] = False
            recovery_paid = st.checkbox(
                "검색 행을 만들지 못한 공고에만 Gemini 추가 대조 허용",
                value=False,
                key="recovery_paid", disabled=not allow_paid,
                help="관련 페이지를 안전하게 제한할 수 있을 때만 요청합니다. 비용이 발생할 수 있습니다.",
            )
            recovery_paid = recovery_paid and allow_paid
            recovery_index = st.checkbox(
                "저장된 PDF로 Chroma 색인 갱신",
                value=False,
                help="Colab에서 저장된 페이지를 임베딩해 Drive의 Chroma 색인을 갱신합니다. Gemini PDF 파싱은 다시 실행하지 않습니다.",
            )
            st.caption(
                "기본 복구는 웹페이지 재조사, PDF 재다운로드, Gemini 호출, Chroma 색인을 실행하지 않습니다."
            )
            do_recover = st.button(
                "선택한 실행을 새 기록으로 복구",
                disabled=busy or (recovery_paid and not allow_paid)
                or not recovery_run_id
                or (recovery_paid and not gemini_key)
                or (recovery_index and needs_colab)
                or (recovery_index and bool(colab_url.strip()) and not colab_token.strip()),
            )

    resume = False
    resume_id = None
    if not busy and remote.get("can_stop"):
        paused = {r["run_id"]: r for r in saved_runs if resumable(r)}
        if paused:
            st.subheader("중단되거나 보류된 수집 이어서 처리")
            resume_id = st.selectbox("저장된 마이홈 목록", list(paused),
                format_func=lambda rid: f"{paused[rid]['created_at'][:19]} · {paused[rid]['fetched_rows']}행 · {rid[:8]}")
            st.caption("선택한 목록으로 새 실행을 만듭니다. 공고 링크와 PDF는 다시 확인할 수 있으며 같은 파일·모델·설정의 검증된 페이지는 재사용합니다. 최신 전국 목록은 새로 조회하지 않습니다.")
            resume = st.button("저장된 목록으로 이어서 수집", disabled=not allow_paid or not gemini_key or not parse_model)
    if not allow_paid and (do_update or resume or (do_recover and recovery_paid)):
        st.warning("Gemini를 사용할 수 있는 작업은 잠겨 있습니다.")
        screen.finish("작업 잠김 · 시작하지 않았습니다", idle=True)
        st.stop()
    if do_update or do_recover or resume:
        screen.waiting = st.empty()
        try:
            if not do_recover or recovery_index:
                with screen.wait("색인 서비스 준비 · notice_pipeline.py → preflight_colab_index"):
                    preflight_colab_index(colab_url, colab_token)
            price_config = {
                browser_model: {
                    "input": browser_input_rate,
                    "cached": browser_cache_rate,
                    "output": browser_output_rate,
                },
                parse_model: {
                    "input": parse_input_rate,
                    "cached": parse_cache_rate,
                    "output": parse_output_rate,
                },
            }

            job_args = dict(
                resume_id=resume_id if resume else None,
                api_key=api_key if do_update else "",
                payload=None,
                gemini_api_key=gemini_key if not do_recover or recovery_paid else None,
                gemini_model=parse_model,browser_model=browser_model,
                recovery_run_id=recovery_run_id if do_recover else None,
                recovery_index=bool(do_recover and recovery_index),
                max_new_pdf_pages=None,
                use_gemini_page_fallback=bool(use_gemini_page_fallback and not do_recover),
                allow_targeted_reconciliation=bool(recovery_paid if do_recover else targeted_review),
                gemini_price_config=price_config,force_refresh_attachments=force_refresh_attachments

            )
            screen.record("작업 선택 · " + ("기존 실행 복구" if do_recover else "이어서 수집" if resume else "전국 업데이트"))
            registry.call("start", job_args)
            screen.finish("Colab에 시작 요청 전달 완료 · 진행 상태 조회 중")
            st.rerun()
        except Exception as exc:
            st.error(str(exc) if isinstance(exc, RuntimeError) else f"시작 확인 실패 · {type(exc).__name__} · 재연결 후 상태를 확인하세요.")

# 3. 선택한 데이터 시점의 공고를 불러옵니다.
runs = saved_runs
with data_tab:
    st.subheader("저장 현황")
    st.caption("내 드라이브 / PublicRentalRAG / run_output · Chroma는 같은 프로젝트의 chroma 폴더에 저장됩니다.")
    if runs:
        st.dataframe([{"시작":r["created_at"][:19], "기록":r["run_id"][:8], "상태":r["status"],
            "API 행":r["fetched_rows"], "PDF":r["summary"].get("unique_pdf_sha256"),
            "Gemini 호출":r["summary"].get("gemini_api_calls"), "색인":r["summary"].get("chroma_status")} for r in runs],
            hide_index=True, width="stretch")
        st.caption("상세 내역은 검색 탭의 데이터 시점을 따릅니다. 빈 값은 집계 전이거나 기록이 없는 항목입니다.")
    else:
        st.info("아직 저장된 실행이 없습니다.")
if busy:
    runs = [r for r in runs if r["status"] in ("complete","review_required")]
    search_tab.info("새 자료를 처리 중입니다. 이전 저장본으로 검색할 수 있습니다. 중지 버튼은 화면 위쪽에 있습니다.")
if not runs:
    search_tab.text_input("질문", disabled=True, placeholder="검색 가능한 공고가 준비되면 질문할 수 있습니다.")
    search_tab.info("문서 수집 및 업데이트 탭에서 진행 상황을 확인하세요. PDF 질의응답에는 분석된 문서와 검색 색인이 필요합니다.")
    screen.finish("조회할 완료 기록 대기 중" if busy else "저장 기록 없음 · Drive 계정과 경로 확인", idle=True)
    st.stop()

screen.step(3, "데이터 시점과 검토 기록 확인", "data_view.py → show_audit", "rows_for_run")
with search_tab:
    st.divider()
    st.subheader("저장된 공고 조회")
    run_labels = {
        run["run_id"]: f"{run['created_at'][:19]} · {run['fetched_rows']}행 · {run['status']}"
        + (
            f" · {_format_elapsed(run.get('summary',{}).get('elapsed_seconds'))}"
            if run.get("summary", {}).get("elapsed_seconds") is not None
            else ""
        )
        for run in runs
    }
    latest_national_run_id = registry.latest_run_id_for_scope({})

    # 전국 조회 결과를 사용할 수 있는지 확인
    def _usable_national(run):
        data = run.get("summary") or {}
        page_stats = data.get("pdf_page_requests") or {}
        return (
            run.get("status") in {"complete", "review_required"}
            and run.get("request_params") == {}
            and data.get("confirmed_search_rows", data.get("canonical_offer_ready_for_filter", 0)) > 0
            and not page_stats.get("deferred")
            and not page_stats.get("blocked")
            and not data.get("unconfirmed_pages")
            and (registry.api_snapshot_delta_for_run(run["run_id"]) or {}).get("snapshot_complete")
        )
    default_run_id = next((r["run_id"] for r in runs if _usable_national(r)), None)
    default_run_id = (
        default_run_id or next((r["run_id"] for r in runs if r["summary"].get("chroma_status")=="ready"), None) or latest_national_run_id or registry.latest_run_id() or runs[0]["run_id"]
    )
    run_ids = list(run_labels)
    if default_run_id not in run_labels:
        default_run_id = runs[0]["run_id"]
    if remote.get("status") == "done" and st.session_state.get("seen_job") != remote.get("id"):
        st.session_state["seen_job"] = remote.get("id")
        finished = (remote.get("summary") or {}).get("run_id")
        if finished in run_labels:
            st.session_state["saved_run_selection"] = finished
    if st.session_state.get("saved_run_selection") not in run_labels:
        st.session_state["saved_run_selection"] = default_run_id
    latest_attempt = runs[0]
    if latest_attempt["run_id"] != latest_national_run_id:
        st.info(
            "최근 작업은 전국 수집 완료본과 다른 실행입니다. 복구·시험·실패 기록은 데이터 시점에서 따로 열 수 있습니다."
        )
    selected_run_id = st.selectbox(
        "데이터 시점",
        run_ids,
        format_func=lambda x: (
            "최신 전국 스냅샷 · "
            if x == latest_national_run_id
            else "최근 실행 · " if x == latest_attempt["run_id"] else "과거 · "
        )
        + run_labels[x] + " · " + x[:8],
        key="saved_run_selection",
    )
    selected_run_record = next((run for run in runs if run["run_id"] == selected_run_id), {})
    selected_run_summary = selected_run_record.get("summary") or {}
    incomplete_run = selected_run_record.get("status") in {"failed", "interrupted", "started"}
    if incomplete_run:
        st.warning(
            "중단되었거나 진행 중인 실행입니다. 저장된 공고는 질문할 수 있습니다. 누락된 PDF나 색인은 복구 후 사용할 수 있습니다."
        )
    if selected_run_summary.get("pdf_page_requests"):
        cost = selected_run_summary["pdf_page_requests"]
        st.caption(
            f"Gemini PDF · 요청 시도 {cost.get('attempts',0)}쪽 · 재사용 {cost.get('reused',0)}쪽 · 한도 보류 {cost.get('deferred',0)}쪽"
        )
    if selected_run_summary.get("chroma_status") != "ready":
        st.info(
            "이 실행에서 색인을 완성하지 않았습니다. 검색 결과가 없거나 과거 색인이면 ‘저장된 PDF로 Chroma 색인 갱신’을 선택해 복구하세요."
        )



with data_tab:
    show_audit(registry, selected_run_id, selected_run_summary, busy)

# 4. 질문을 해석하고 저장된 검색 행을 조건과 비교합니다.
with search_tab:
    with st.expander("이전 PC 자료를 Google Drive로 옮기기"):
        st.caption("기존 .jippt PDF와 공고별 대화를 복사합니다. PC 원본은 유지됩니다.")
        if st.button("기존 PC 자료 Drive로 복사"):
            try:
                from cloud_assets_client import CloudAssets
                with st.spinner("Drive에 이전 자료 복사 중"):
                    n=CloudAssets(colab_url,colab_token).migrate_local()
                st.success(f"{n}개 자료 복사 완료")
            except Exception as exc:
                st.error("이전 중 오류 · "+type(exc).__name__+" · 일부 자료는 이미 복사됐을 수 있습니다.")
    st.subheader("지역 선택 및 공고 검색")
    from pdf_notice_search import discover, region_districts, direct_pdf_scope
    from regional_metadata_search import catalogue_rows, regional_search
    from notice_metadata import scoped_facts, page_hints
    import streamlit.components.v1 as components
    from chat_answers import (conversation_key, contextual_question, retrieval_question, unique_hits,
                              simple_rent_answer, detail_answer, render_verified, error_message)
    from time import perf_counter
    from notice_retrieval import allowed_hit
    from notice_linkage import source_key

    screen.step(4, "저장된 공고 읽기", "notice_registry.py → rows_for_run", "지역 선택")
    saved_api_rows = registry.rows_for_run(selected_run_id)
    saved_offers = registry.canonical_offers_for_run(selected_run_id, include_review=True)
    lifecycle = {str(x["pblanc_id"]): x for x in registry.list_lifecycle(include_archived=True)}
    mappings = registry.mappings_for_run(selected_run_id)
    options = ["시도를 선택하세요"] + list(region_labels.values())
    selected_code = st.session_state.get("selected_map_region", "")
    left, right = st.columns([1.25, 1], gap="medium")
    with left:
        @st.cache_data(show_spinner=False)
        def map_features():
            geometry=json.loads((ASSETS/"province_geometry_display.json").read_text(encoding="utf-8"))
            return display_map_features(geometry)
        map_component=components.declare_component("jippt_province_map_v4",path=str(ASSETS/"map_component"))
        event=map_component(features=map_features(),selected=selected_code,key="jippt_province_map_v4",default=None)
        if apply_map_event(st.session_state,event,region_labels):
            st.rerun()
        st.caption("행정구역 경계: admdongkor · CC BY 4.0 · 공고 검색용 지도(동해 외곽 섬 표시 생략)")
    with right:
        st.markdown("### 어느 지역의 공공주택을 찾으세요?")
        def change_region():
            name = st.session_state["jippt_region"]
            st.session_state["selected_map_region"] = next((k for k,v in region_labels.items() if v==name),"")
            st.session_state.pop("jippt_district",None)
            st.session_state.pop("jippt_search",None)
        if "jippt_region" not in st.session_state:
            st.session_state["jippt_region"]=region_labels.get(selected_code,options[0])
        region = st.selectbox("광역시도",options,key="jippt_region",on_change=change_region)
        chosen = region if region != options[0] else None
        districts = ["전체"]+region_districts(saved_api_rows,chosen) if chosen else ["전체"]
        if st.session_state.get("jippt_district") not in districts:
            st.session_state.pop("jippt_district",None)
        district = st.selectbox("시군구",districts,key="jippt_district",disabled=not chosen)
        open_only = st.checkbox("현재 접수 중인 공고만 보기",key="jippt_open")
        if st.button("공고 찾기",type="primary",use_container_width=True,disabled=not chosen):
            st.session_state["jippt_search"] = (selected_run_id,chosen,district,open_only)
        def reset_region():
            for k in ("selected_map_region","jippt_region","jippt_district","jippt_open","jippt_search"):
                st.session_state.pop(k,None)
        st.button("전국으로 초기화",on_click=reset_region,use_container_width=True)
    current = (selected_run_id,chosen,district,open_only)
    valid_filters = True
    catalog = {}
    if chosen and st.session_state.get("jippt_search")==current:
        catalog = discover(saved_api_rows,chosen,None if district=="전체" else district,lifecycle,datetime.now(KST).date().isoformat(),open_only)
    if chosen and st.session_state.get("jippt_search") != current:
        st.caption("공고 찾기를 누르면 저장된 공고를 조회합니다.")
    screen.step(5,"공고 검색","pdf_notice_search.py → discover","선택 공고의 현재 PDF 검색")
    # The catalogue is intentionally independent from ready_for_filter.
    if st.session_state.get("jippt_search")==current and chosen:
        st.subheader(f"{chosen} 공고 목록")
        st.caption(f"저장 시점: {run_labels[selected_run_id]} · {len(catalog)}건 · API 지역 기준, 신청 자격 미판정")
        scopes = {}
        for pid, item in catalog.items():
            direct = direct_pdf_scope(pid,item["display_name"],mappings,item["rows"])
            if direct:
                scopes[pid]=direct
        missing=set(catalog)-set(scopes)
        if missing:
            try:
                ids=[o["offer_id"] for o in saved_offers if missing.intersection(map(str,o.get("pblanc_ids",[])))
                     and o.get("search_eligible") and o.get("status")=="ready_for_filter"]
                for scope in registry.current_documents_by_notice_for_offers(selected_run_id,ids) if ids else []:
                    pid=str(scope["pblanc_id"])
                    if pid in missing and scope.get("document_ids"):
                        scopes[pid]=scope
                if set(catalog)-set(scopes):
                    for scope in registry.current_body_scopes(selected_run_id,{"brtcNm":chosen},False):
                        pid=str(scope["pblanc_id"])
                        if pid in catalog and pid not in scopes and scope.get("document_ids"):
                            scopes[pid]=scope
            except Exception:
                st.caption("일부 공고의 제한 검색 범위 조회 실패. 목록은 계속 표시합니다.")
        # Collect only facts from an already-authorized current scope. The client caches each SHA.
        facts_by_pid={}
        failed_fact_reads=0
        with st.spinner("현재 공고의 저장된 메타데이터를 불러옵니다."):
            for pid,scope in scopes.items():
                facts_by_pid[pid]=[]
                for did in scope["document_ids"]:
                    if did.startswith("sha256:"):
                        try:
                            facts_by_pid[pid].extend(registry.facts_for_sha(did.removeprefix("sha256:")))
                        except Exception:
                            failed_fact_reads+=1
        if failed_fact_reads:
            st.caption(f"PDF 추출정보 조회 실패 {failed_fact_reads}건. 공고명/API 목록은 계속 표시합니다.")
        if catalog:
            st.dataframe(catalogue_rows(catalog,scopes,facts_by_pid),hide_index=True,width="stretch")
            st.caption("공고명·API 접수기간과 PDF 추출값을 구분합니다. 추출값은 원문 확인 전 확정 정보가 아닙니다.")
        if not catalog:
            st.info("저장된 목록에서 해당 지역의 후보를 찾지 못했습니다.")
        else:
            from region_dialog import attachments,region_ui,schedule,local_answer
            region_key_v5=hashlib.sha256(str(current).encode()).hexdigest()
            extra_docs,archives=attachments(st,saved_api_rows,catalog,scopes,mappings,region_key_v5,colab_url,colab_token,registry,selected_run_id)
            region_ui(st,region_key_v5,catalog,scopes,facts_by_pid,saved_offers,chosen,district,colab_url,colab_token,extra_docs,archives)
            st.divider()
            pid = st.selectbox("질문할 공고",list(catalog),index=None,placeholder="공고를 선택하세요",format_func=lambda x: catalog[x]["display_name"]+" · "+x,
                key="notice_"+hashlib.sha256(str(current).encode()).hexdigest()[:12])
            if pid is not None:
                item=catalog[pid]
                st.caption("선택한 공고의 PDF만 검색합니다. 지역·금액·자격은 원문에 근거가 있을 때만 안내합니다.")
                url=next((r.get("url") for r in item["rows"] if source_key(r.get("url"))),None)
                if url:
                    st.link_button("공식 공고 원문 보기",url)
                scope=scopes.get(pid) or {}
                from supply_view import detail,rows_for
                with st.expander("공급정보 · 단지 및 시군구별 상세",expanded=pid in ("21677","21680","21685","21684")):
                    st.dataframe(rows_for(item),hide_index=True)
                    for sheet in extra_docs.get(pid,[]):
                        if sheet.get("kind")=="주택목록":
                            st.caption(sheet["name"]+" · 공고 전체 원문 · 시군구와 열 단위를 확인하세요.")
                            needle=st.text_input("주택목록에서 주소·지역 검색",key="sheet_"+pid+sheet["sha"])
                            st.dataframe([{"엑셀 원문":line} for line in sheet["pages"] if needle.strip() in line],hide_index=True)
                    table=detail(pid,item,scope,extra_docs.get(pid,[]),pid in archives)
                    if table:st.write(table["text"])
                    elif pid in ("21677","21680","21685","21684"):st.caption("PDF 버전 또는 검색 범위 미확인 · API 행만 표시합니다.")
                chat_key=conversation_key(link_id,selected_run_id,pid,scope)
                histories=st.session_state.setdefault("jippt_chat_v4",{})
                from notice_history import history_key
                local_key=history_key(selected_run_id,pid,scope)
                from cloud_assets_client import CloudAssets
                store=CloudAssets(colab_url,colab_token)
                st.markdown("### 선택 공고 챗봇 상담")
                persist=st.checkbox("Google Drive에 공고별 대화 기록 저장",value=True,key="persist_notice_"+chat_key,
                                    help="질문과 답변이 개인 Colab에 연결된 Google Drive에 저장됩니다.")
                if chat_key not in histories:
                    try:
                        histories["saved_"+chat_key]=store.load(local_key) if persist else []
                        histories[chat_key]=[]
                    except Exception:
                        st.error("Drive 대화를 읽지 못했습니다. Colab 연결과 새 노트북을 확인하세요.")
                        st.stop()
                history=histories[chat_key]
                saved_chat=histories.setdefault("saved_"+chat_key,[])
                if saved_chat and st.button("이전 공고 대화 불러오기",key="load_notice_"+chat_key):
                    history[:0]=saved_chat
                    saved_chat.clear()
                st.caption(item["display_name"])
                if st.button("이 공고 대화 초기화",key="clear_chat_"+chat_key):
                    history.clear()
                    saved_chat.clear()
                    try:
                        store.clear(local_key)
                    except Exception:
                        st.error("Drive 저장 기록 삭제에 실패했습니다.")
                        st.stop()
                    st.rerun()
                if pid in archives:
                    st.caption("21677 · 2026-12-17 보관본을 참고합니다. 최신 정정 여부는 공식 페이지에서 확인하세요.")
                elif not scope and not extra_docs.get(pid):
                    st.caption("이 공고의 현재 PDF 검색 범위가 확인되지 않았습니다. 질문은 입력할 수 있으며, 근거 연결 상태를 확인해 주세요.")
                chat_box=st.container(height=500,border=True)
                def show_message(entry):
                    with st.chat_message(entry["role"]):
                        st.write(entry["text"])
                        if entry.get("sources"):
                            with st.expander("답변 출처"):
                                for src in entry["sources"]:
                                    st.caption(f"{src['file_name']} · PDF {src['page_number']}쪽")
                                    st.text(src["quote"])
                        if entry.get("hits"):
                            with st.expander("검색된 PDF 근거"):
                                for hit in entry["hits"]:
                                    st.caption(f"{hit['file_name']} · PDF {hit['metadata']['page_number']}쪽")
                                    st.text(hit["text"])
                        if entry.get("metadata"):
                            with st.expander("관련 PDF 메타데이터 (추출값)"):
                                st.dataframe(entry["metadata"],hide_index=True,width="stretch")
                        if entry.get("method"):
                            st.caption(entry["method"])
                with chat_box:
                    if not history:
                        st.caption("임대료, 신청 자격, 모집 일정 등 공고에 대해 질문해 주세요.")
                    for entry in history:
                        show_message(entry)
                # Append new turns to this container, which is above the single input.
                question=st.chat_input("공고에 대해 이어서 질문하세요",key="ask_"+chat_key,max_chars=3000)
                if question:
                    query=contextual_question(question,history)
                    user_entry=dict(role="user",text=question,resolved_query=query)
                    history.append(user_entry)
                    with chat_box:
                        show_message(user_entry)
                        status=st.empty()
                        hits=[];metadata_rows=[];stage="PDF 검색";timings={}
                        response=dict(text="이 공고에 연결된 현재 PDF 검색 범위를 확인하지 못했습니다. 공식 공고 원문을 확인하거나 PDF 연결·색인을 복구해 주세요.",sources=[],method="근거 미확인")
                        try:
                            direct_schedule=schedule(question,item,scope,facts_by_pid.get(pid,[]),pid in archives)
                            supply=detail(pid,item,scope,extra_docs.get(pid,[]),pid in archives,question)
                            if supply and not direct_schedule:
                                response=supply
                            elif direct_schedule:
                                response=direct_schedule
                                if not response["sources"] and extra_docs.get(pid):
                                    from notice_extra import excerpts
                                    response["sources"]=excerpts("공급일정 접수기간",extra_docs[pid])
                            elif scope:
                                status.caption("PDF 메타데이터와 원문 검색 중…")
                                started=perf_counter()
                                try:
                                    metadata_rows=scoped_facts(scope,facts_by_pid.get(pid,[]),query)
                                    hints=page_hints(metadata_rows)
                                except Exception:
                                    metadata_rows=[];hints=[]
                                    status.caption("일부 메타데이터 미확인 · PDF 원문 검색 계속…")
                                search_scope=dict(scope,page_hints=hints)
                                search_query=retrieval_question(query)
                                search_cache=st.session_state.setdefault("jippt_chat_search_cache",{})
                                search_key=hashlib.sha256(json.dumps([chat_key,search_query,search_scope.get("page_hints",[])],sort_keys=True,ensure_ascii=False).encode()).hexdigest()
                                prequick=detail_answer(query,[],scope,metadata_rows)
                                if prequick:
                                    result={"hits":[],"status":"metadata_direct"}
                                elif search_key in search_cache:
                                    result=search_cache[search_key]
                                else:
                                    result=search_remote_colab_by_notice(search_query,colab_url,colab_token,[search_scope],top_k_per_notice=8)[0]
                                    if result.get("status")=="candidate_chunks_found" and result.get("hits"):
                                        if len(search_cache)>=16:
                                            search_cache.pop(next(iter(search_cache)))
                                        search_cache[search_key]=result
                                files=scope.get("files") or {}
                                for hit in unique_hits(result.get("hits",[]),scope):
                                    meta=hit["metadata"]
                                    # Use already loaded mapping names without per-hit remote calls.
                                    file_name=files.get(meta["document_id"]) or meta.get("file_name") or next((m.get("file_name") for m in mappings if m.get("document_id")==meta["document_id"]),None) or "PDF"
                                    hits.append(dict(hit,pblanc_id=pid,display_name=item["display_name"],file_name=file_name))
                                timings["검색"]=perf_counter()-started
                                if prequick:
                                    response=prequick
                                elif hits:
                                    quick=(detail_answer(query,hits,scope,metadata_rows)
                                           or simple_rent_answer(query,hits,scope))
                                    if quick:
                                        response=quick
                                    else:
                                        from notice_retrieval import detail_intent, detail_priority
                                        intent=detail_intent(query)
                                        if intent == "move_in":
                                            hits=[h for h in hits if detail_priority(h["text"],intent)>0]
                                        if intent and not hits:
                                            response=dict(text="현재 검색 근거에서 해당 일정을 확인하지 못했습니다. 공고 원문을 확인해 주세요.",sources=[],method="일정 근거 미확인")
                                            status.empty()
                                            entry=dict(role="assistant",**response,hits=[],metadata=metadata_rows[:50])
                                            history.append(entry)
                                            show_message(entry)
                                            st.rerun()
                                        stage="Qwen 답변 생성"
                                        status.caption("PDF 검색 완료 · Qwen이 답변 근거를 확인 중…")
                                        started=perf_counter()
                                        coverage=[dict(result,body_only=bool(scope.get("body_only")),pblanc_id=pid,display_name=item["display_name"])]
                                        answer=answer_remote_colab(query,colab_url,colab_token,hits,notice_coverage=coverage,max_new_tokens=240)
                                        response=render_verified(answer,hits)
                                        if intent == "application":
                                            response["text"]+="\n\n검색된 일부 근거의 인용입니다. 전체 순서와 접수 경로는 원문을 확인해 주세요."
                                        if answer.get("context_trimmed"):
                                            response["text"]+="\n\n일부 검색 근거가 모델 입력 한도로 생략되었습니다."
                                        timings["Qwen"]=perf_counter()-started
                                else:
                                    response=dict(text="현재 색인에서 질문에 사용할 원문 근거를 찾지 못했습니다. 공고문에 정보가 없다는 뜻은 아닙니다.",sources=[],method="근거 미확인")
                        except Exception as exc:
                            if isinstance(exc,RuntimeError) and ("서버 버전" in str(exc)):
                                message="Colab 검색 서버 버전이 다릅니다. v2 이상 main.ipynb와 연결 주소를 확인해 주세요."
                            else:
                                message=error_message(stage,exc)
                            response=dict(text=message+"\n\n동일한 질문을 다시 보내면 재시도할 수 있습니다.",sources=[],method="처리 오류 · 자동 재요청 안 함")
                        status.empty()
                        if response.get("method") not in ("일정 직접 조회","PDF 버전 대조 · 공급정보 조회","공급조건 확인 필요"):
                            local=local_answer(question,extra_docs.get(pid),pid in archives)
                            if local:
                                if not response.get("sources"):
                                    response=local
                                else:
                                    response["sources"].extend(local["sources"])
                        # Render the full answer within the chat scroll area, never below the input.
                        entry=dict(role="assistant",**response,hits=hits,metadata=metadata_rows[:50])
                        if timings:
                            print("[공고 상담 단계] "+" / ".join(f"{k} {v:.1f}초" for k,v in timings.items()),flush=True)
                        history.append(entry)
                        if persist:
                            try:
                                store.save(local_key,saved_chat+history)
                            except Exception:
                                st.warning("Drive에 대화를 저장하지 못했습니다.")
                        show_message(entry)

with data_tab:
    # Preserve the team's condition audit, separate from catalogue discovery.
    filters={"brtcNm":chosen,"signguNm":None if district=="전체" else district,
             "api_amount_unit":"원","open_only":open_only}
    decisions, matched, possible = {}, [], []
    for offer in saved_offers:
        states=[lifecycle.get(str(pid),{}).get("effective_lifecycle_status",
            lifecycle.get(str(pid),{}).get("lifecycle_status","unknown_period")) for pid in offer.get("pblanc_ids",[])]
        if not chosen or (states and not any(x in ("active","unknown_period") for x in states)):
            state,reasons="미평가",["지역 미선택 또는 종료·이전 공고"]
        else:
            state,reasons=evaluate_query_offer(offer,filters,datetime.now(KST),
                legacy=offer.get("validation",{}).get("projection")!="pdf_led_v1")
            if incomplete_run and state=="match":
                state,reasons="possible",reasons+["실행 완료 전 자료"]
        decisions[offer["offer_id"]]=(state,reasons)
        if state=="match" and offer.get("search_eligible") and offer.get("status")=="ready_for_filter":
            matched.append(offer)
        elif state=="possible":
            possible.append(offer)
    if chosen:
        try:
            show_filter_debug(registry,selected_run_id,saved_api_rows,saved_offers,decisions,
                matched,possible,filters,"rag")
        except RuntimeError as exc:
            st.warning("공고별 진단 조회 실패: "+str(exc))
    screen.step(6,"저장 자료 진단","data_view.py → show_comparison · show_history","완료")
    show_comparison(registry, selected_run_id, saved_api_rows, saved_offers)
    show_history(registry, selected_run_id)
screen.finish("PC 화면 준비 완료 · Colab 작업은 별도로 진행 중" if busy else "PC 화면 준비 완료")
