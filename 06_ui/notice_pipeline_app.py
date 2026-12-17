"""Streamlit에서 데이터 경로, 갱신 작업, 지역 선택과 질의 결과를 표시합니다."""
from __future__ import annotations
import json
import csv
import io
import os
import queue
import re
import time
from concurrent.futures import ThreadPoolExecutor
from collections import deque
from datetime import date, datetime
from pathlib import Path
import streamlit as st
from map_geometry import geometry_contains, API_REGIONS, load_province_geometry, prepare_province_geometry
from notice_pipeline import (
    GEMINI_STANDARD_USD_PER_MILLION,
    answer_remote_colab,
    fetch_myhome_api,
    route_question,
    preflight_colab_index,
    preflight_local_index,
    run_pipeline,
    search_chroma_by_notice,
    search_remote_colab_by_notice,
    unpack_api_payload,
)
from notice_registry import NoticeRegistry
from notice_field_search import region_key
from notice_query import (
    KST,
    parse_question,
    merge_filters,
    describe_filters,
    evaluate_query_offer,
    structured_answers,
    QueryPlan,
    requested_fields,
)
from notice_review import review_controls
from collection_control import resumable
st.set_page_config(page_title="전국 공공임대 공고 지도", page_icon="🏠", layout="wide")
st.title("🏠 전국 공공임대 공고 지도")
st.caption(
    "MyHome API 원본 행을 보존하고, 공고문 PDF의 현재본·이전본·출처와 함께 조건을 검색합니다."
)
demo_mode = os.getenv("NOTICE_DEMO") == "1"
if demo_mode:
    st.info(
        "가상 공고 체험 · 검색창에 ‘경기 의왕시 월세 30만원 이하’를 입력하면 36형만 남습니다. 보증금 1500만원 이하까지 더하면 일치 결과가 없습니다. 체험은 조건 검색과 기본 복구에 한정됩니다."
    )
cloud_mode = os.getenv("ZPT_CLOUD")=="1" and not demo_mode
lite_mode = os.getenv("ZPT_LITE") == "1"

# 경과 시간을 분과 초로 표시
def _format_elapsed(seconds: float | int | None) -> str:
    try:
        value = max(0, int(float(seconds or 0)))
    except (TypeError, ValueError):
        value = 0
    minutes, remainder = divmod(value, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:d}:{minutes:02d}:{remainder:02d}" if hours else f"{minutes:02d}:{remainder:02d}"

def clear_connection():
    st.session_state.clear()
    for k in ("zpt_myhome","zpt_gemini","zpt_colab","zpt_token"):
        st.session_state[k]=""

st.session_state.setdefault("notice_output_dir",os.getenv("NOTICE_DATA_DIR") or str(Path.home()/"PublicRentalRAG"/"run_output"))
with st.sidebar:
    st.header("이번 세션 연결")
    st.caption("연결 정보는 새 세션에서 다시 입력합니다. 개인 Colab 런타임을 사용하세요.")
    st.button("입력한 키와 연결 정보 지우기",on_click=clear_connection,key="clear_connection")
    if cloud_mode:
        output_dir=None
        st.caption("내 드라이브 / PublicRentalRAG / run_output")
        st.caption("입력한 키는 연결한 개인 Colab으로 HTTPS 터널을 통해 전송됩니다. 본인이 실행한 주소만 사용하세요.")
    else:
        output_dir = st.text_input("공고 데이터 폴더",key="notice_output_dir",disabled=demo_mode,
            help="PDF와 DB를 둘 PC 폴더입니다. 이번에 입력한 경로는 설정 파일에 남기지 않습니다.")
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
        "Colab 주소를 입력하면 다음 업데이트의 임베딩·Chroma 색인과 Qwen 답변에 사용합니다. 검색은 선택한 데이터 시점에 기록된 색인 위치(이 PC 또는 Colab)를 따라갑니다."
    )
needs_colab = lite_mode and not (colab_url and colab_token)
busy = False
remote = {}
if cloud_mode:
    from colab_client import RemoteRegistry
    from myhome_api import probe_myhome
    import hashlib
    root=None
    link_id=hashlib.sha256((colab_url+"|"+colab_token).encode()).hexdigest()
    linked=st.session_state.get("cloud_link")==link_id
    st.subheader("개인 Google Drive 연결")
    st.caption("개인 Colab에서 새 main.ipynb를 실행한 뒤 마지막 셀의 서비스 주소와 토큰을 왼쪽에 입력하세요.")
    if st.button("Colab 연결 및 내 Drive 조회",disabled=needs_colab,key="link_colab"):
        linked=True
    if st.button("마이홈 API 1쪽 점검",disabled=not api_key):
        try:
            message=RemoteRegistry(colab_url,colab_token).call("probe",dict(api_key=api_key)) if linked else probe_myhome(api_key)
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
        st.stop()
    try:
        registry=RemoteRegistry(colab_url,colab_token)
        remote=registry.call("status")
        st.session_state["cloud_link"]=link_id
        cache_id=(link_id,remote.get("id"),remote.get("status"),remote.get("version"))
        if st.session_state.get("cloud_data_id")!=cache_id:
            st.session_state["cloud_data_id"]=cache_id
            st.session_state["cloud_records"]={}
        registry.cache=st.session_state["cloud_records"]
        busy = remote["status"] == "running"
        if not remote.get("can_stop"):
            st.warning("이전 Colab 서버입니다. 진행 중인 작업은 그대로 두고 종료 후 새 main.ipynb를 실행하세요. 이전 서버에는 중지 기능이 없습니다.")
        if remote.get("backup_error") and not busy:
            st.error("Drive 백업 실패 · 런타임을 종료하지 마세요. Drive 연결을 확인하세요.")
            if st.button("백업 다시 시도"):
                registry.call("backup")
                st.rerun()
            st.stop()
        if remote.get("status")=="failed":
            st.warning("직전 작업 · "+remote["error"])
        saved_runs=registry.list_runs()
        st.success(f"개인 Drive 연결 완료 · 최근 실행 {len(saved_runs)}개")
    except (ValueError,RuntimeError) as exc:
        st.session_state.pop("cloud_link",None)
        st.error(str(exc))
        st.stop()
else:
    if lite_mode:
        st.caption("경량 모드 · 단건 C 수집과 저장 공고 조회는 바로 가능합니다. 전국 갱신과 벡터 검색에는 Colab 주소와 토큰이 필요합니다. PC 색인은 python start.py --local-ai 로 실행하세요.")
        st.caption("브라우저로 재확인이 필요하면 터미널에서 python start.py browser 를 한 번 실행하세요.")
    needs_colab = lite_mode and not (colab_url and colab_token)
    raw_output_dir = str(output_dir or "").strip()
    if not raw_output_dir:
        st.error("프로젝트 데이터 폴더가 비어 있습니다. 기존 run_output 폴더 경로를 입력하세요.")
        st.stop()
    root = Path(raw_output_dir).expanduser()
    try:
        root.mkdir(parents=True, exist_ok=True)
        if not root.is_dir():
            raise NotADirectoryError(str(root))
        db_path = root / "notice_registry.sqlite3"
        registry = NoticeRegistry(db_path)
        saved_runs = registry.list_runs()
    except Exception as exc:
        st.error(f"프로젝트 데이터 폴더를 열 수 없습니다: {type(exc).__name__}: {exc}")
        st.stop()

search_tab, update_tab, data_tab = st.tabs(
    ["공고 검색 및 AI 질문", "문서 수집 및 업데이트", "데이터 관리"], key="workspace_tabs"
)

@st.fragment(run_every=3)
def show_job(job_id):
    try:
        current = registry.call("status")
        if current.get("id") != job_id or current["status"] != "running":
            st.rerun()
        event = current.get("event") or {}
        stopping = current.get("stop_requested")
        saving = current.get("saving")
        label = "Drive 백업 중" if saving else "중지 요청 접수" if stopping else "수집 진행 중"
        st.subheader(label)
        fraction = (event.get("current") or 0) / max(1, event.get("total") or 1)
        st.progress(float(max(0, min(1, fraction))))
        st.text(str(event.get("message") or "작업 준비 중")[:400])
        st.caption(f"현재 단계의 진행률 · 이번 실행에서 기록된 Gemini 호출 {current.get('api_calls', 0)}회")
        if st.button("수집 중지 및 저장", key="stop_"+job_id,
                     disabled=bool(stopping or saving or not current.get("can_stop"))):
            registry.call("stop", {"id": job_id})
            st.rerun()
        st.caption("중지하면 진행 중인 요청을 마친 뒤 저장합니다. 백업 확인 전에는 Colab을 종료하지 마세요.")
    except RuntimeError as exc:
        st.warning(str(exc))

with update_tab:
    if busy:
        show_job(remote["id"])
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
    if not saved_runs and cloud_mode:
        st.info("개인 Drive에 저장된 실행이 없습니다. 아래에서 LH PDF 한 건부터 확인하세요.")
    elif not saved_runs:
        st.warning(
            "이 저장 위치에는 이전 실행 기록이 없습니다. 중단했던 실행을 이어서 하려면 기존 run_output 폴더를 선택하세요. 새 빈 폴더로 진행하면 이전 페이지 조사 결과를 찾지 못해 Gemini를 다시 부를 수 있습니다."
        )
    if not demo_mode:
        with st.expander("LH PDF 1건 테스트 · C 방식 · API 키 불필요"):
            from check_pdf import DEFAULT, check_one
            st.caption("테스트 파일은 run_output 옆 pdf_test 폴더에 따로 저장합니다. 공고 목록과 검색 색인은 그대로 유지됩니다.")
            test_url = st.text_input("LH 공고 상세 URL", value=DEFAULT, key="c_test_url")
            if st.button("PDF 1건 테스트",disabled=busy,key="c_test_run"):
                try:
                    with st.spinner("LH에서 공고문을 내려받아 확인하고 있습니다."):
                        if cloud_mode:
                            items=registry.call("pdf",{"args":[test_url.strip()]})
                            folder="내 드라이브/PublicRentalRAG/pdf_test"
                            count=len(items)
                        else:
                            folder, count=check_one(test_url.strip(),root.resolve())
                            items=[(r["file_name"],r["page_count"]) for r in json.loads((folder/"audit.json").read_text(encoding="utf-8"))["attachments"]]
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
    json_upload = st.file_uploader(
        "검토용 API JSON 업로드 (전국 최신 스냅샷으로는 간주하지 않음)",
        type=["json"],
        help="JSON 행은 별도 실행기록으로 보존하지만, 일부 지역·일부 페이지일 수 있어 전국 데이터의 누락 판정이나 수명주기 갱신에는 사용하지 않습니다.",
    )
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
        disabled=busy or demo_mode
        or needs_colab
        or not bool(gemini_key and parse_model)
        or (not bool(api_key) and not json_upload)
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
            recovery_paid = st.checkbox(
                "검색 행을 만들지 못한 공고에만 Gemini 추가 대조 허용",
                value=False,
                key="recovery_paid",
                help="관련 페이지를 안전하게 제한할 수 있을 때만 요청합니다. 비용이 발생할 수 있습니다.",
            )
            recovery_index = st.checkbox(
                "저장된 PDF로 Chroma 색인 갱신",
                value=False,
                help="임베딩 모델과 Colab 연결 또는 로컬 저장소를 사용합니다. Gemini PDF 파싱은 다시 실행하지 않습니다.",
            )
            st.caption(
                "기본 복구는 웹페이지 재조사, PDF 재다운로드, Gemini 호출, Chroma 색인을 실행하지 않습니다."
            )
            do_recover = st.button(
                "선택한 실행을 새 기록으로 복구",
                disabled=busy or (demo_mode and (recovery_index or recovery_paid))
                or not recovery_run_id
                or (recovery_paid and not gemini_key)
                or (recovery_index and needs_colab)
                or (recovery_index and bool(colab_url.strip()) and not colab_token.strip()),
            )

    resume = False
    resume_id = None
    if cloud_mode and not busy and remote.get("can_stop"):
        paused = {r["run_id"]: r for r in saved_runs if resumable(r)}
        if paused:
            st.subheader("중단되거나 보류된 수집 이어서 처리")
            resume_id = st.selectbox("저장된 마이홈 목록", list(paused),
                format_func=lambda rid: f"{paused[rid]['created_at'][:19]} · {paused[rid]['fetched_rows']}행 · {rid[:8]}")
            st.caption("선택한 목록으로 새 실행을 만듭니다. 공고 링크와 PDF는 다시 확인할 수 있으며 같은 파일·모델·설정의 검증된 페이지는 재사용합니다. 최신 전국 목록은 새로 조회하지 않습니다.")
            resume = st.button("저장된 목록으로 이어서 수집", disabled=not gemini_key or not parse_model)
    if cloud_mode and (do_update or do_recover or resume):
        try:
            if not do_recover or recovery_index:
                preflight_colab_index(colab_url, colab_token)
            uploaded_json_bytes = json_upload.getvalue() if json_upload else None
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
                api_key=api_key if not do_recover and not resume and uploaded_json_bytes is None else "",
                payload=json.loads(uploaded_json_bytes) if uploaded_json_bytes is not None and not do_recover and not resume else None,
                gemini_api_key=gemini_key if not do_recover or recovery_paid else None,
                gemini_model=parse_model,browser_model=browser_model,
                recovery_run_id=recovery_run_id if do_recover else None,
                recovery_index=bool(do_recover and recovery_index),
                max_new_pdf_pages=None,
                use_gemini_page_fallback=bool(use_gemini_page_fallback and not do_recover),
                allow_targeted_reconciliation=bool(recovery_paid if do_recover else targeted_review),
                gemini_price_config=price_config,force_refresh_attachments=force_refresh_attachments

            )
            registry.call("start", job_args)
            st.rerun()
        except Exception as exc:
            st.error(str(exc) if isinstance(exc, RuntimeError) else f"시작 확인 실패 · {type(exc).__name__} · 재연결 후 상태를 확인하세요.")
    elif not cloud_mode and (do_update or do_recover):
        workflow_started = time.monotonic()
        ui_active_stage = [None]
        ui_stage_started = [workflow_started]
        progress_queue = queue.Queue()
        progress_bar = st.progress(0.0, text="업데이트 준비 중")
        progress_message = st.empty()
        gemini_usage_status = st.empty()
        progress_log = st.empty()
        progress_events = deque(maxlen=100)
        active_run_id = [None]
        stage_ranges = {
            "api": (0.00, 0.08),
            "register": (0.08, 0.11),
            "urls": (0.11, 0.14),
            "pages": (0.14, 0.46),
            "downloads": (0.46, 0.62),
            "parsing": (0.62, 0.82),
            "metadata": (0.82, 0.90),
            "indexing": (0.90, 0.97),
            "complete": (1.00, 1.00),
        }

        # 단계별 작업 진행 상황 표시
        def show_progress(event: dict) -> None:
            if event.get("run_id"):
                active_run_id[0] = str(event["run_id"])
            stage = str(event.get("stage") or "register")
            message = str(event.get("message") or stage)
            now = time.monotonic()
            if stage != "gemini_usage" and stage != ui_active_stage[0]:
                ui_active_stage[0] = stage
                ui_stage_started[0] = now
            elapsed = max(0.0, now - workflow_started)
            stage_elapsed = max(0.0, now - ui_stage_started[0])
            if stage == "gemini_usage":
                calls = int(event.get("api_calls") or 0)
                input_tokens = int(event.get("input_tokens") or 0)
                output_tokens = int(event.get("output_tokens") or 0)
                estimate = event.get("estimated_cost_usd")
                price_text = (
                    f"예상 표준 요금 ${float(estimate):.6f}"
                    if estimate is not None
                    else "예상 비용은 사용량 또는 단가 미확인 호출 때문에 일부 미계산"
                )
                missing = int(event.get("calls_without_usage_metadata") or 0)
                unpriced = int(event.get("calls_without_price") or 0)
                gemini_usage_status.info(
                    f"Gemini 응답 기록 · 성공 응답 {calls:,}회 · 입력 {input_tokens:,} 토큰 · 출력 {output_tokens:,} 토큰 · {price_text} · 사용량 미제공 {missing:,}회 · 단가 미적용 {unpriced:,}회 · 전체 경과 {_format_elapsed(elapsed)}"
                )
                if not event.get("heartbeat"):
                    progress_events.append(message)
                    progress_log.markdown("\n".join(f"- {line}" for line in list(progress_events)[-6:]))
                return
            start, end = stage_ranges.get(stage, (0.05, 0.95))
            total = max(1, int(event.get("total") or 1))
            current = max(0, min(int(event.get("current") or 0), total))
            fraction = 1.0 if stage == "complete" else start + (end - start) * (current / total)
            try:
                progress_bar.progress(min(1.0, max(0.0, fraction)), text=message[:200])
            except Exception:
                progress_bar.progress(min(1.0, max(0.0, fraction)))
            detail = str(event.get("url") or event.get("file_name") or "")
            progress_message.caption(
                (
                    message
                    + (" · " + detail if detail and detail not in message else "")
                    + f" · 전체 경과 {_format_elapsed(elapsed)} · 현재 단계 {_format_elapsed(stage_elapsed)}"
                )[:500]
            )
            if not event.get("heartbeat"):
                progress_events.append(message)
                progress_log.markdown("\n".join(f"- {line}" for line in list(progress_events)[-6:]))
        try:
            uploaded_json_bytes = json_upload.getvalue() if json_upload else None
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

            # 전국 공고 갱신 절차 시작
            def do_update_workflow():
                worker_started = time.monotonic()
                if not do_recover and not re.fullmatch(
                    r"(?:models/)?[A-Za-z0-9._-]{1,100}", parse_model
                ):
                    raise ValueError("PDF 파싱 모델 이름을 확인하세요.")
                if do_recover and not recovery_index:
                    pass
                elif colab_url.strip():
                    progress_queue.put(
                        {
                            "stage": "api",
                            "message": "Gemini 작업 전에 Colab 주소·토큰·GPU·임베딩 모델을 확인합니다.",
                            "current": 0,
                            "total": 1,
                        }
                    )
                    preflight_colab_index(colab_url, colab_token)
                else:
                    progress_queue.put(
                        {
                            "stage": "api",
                            "message": "Gemini 작업 전에 로컬 Chroma 저장 공간과 임베딩 모델을 확인합니다. 첫 실행이면 모델을 내려받아 시간이 걸릴 수 있습니다.",
                            "current": 0,
                            "total": 1,
                        }
                    )
                    preflight_local_index(str(root / "chroma"))
                if do_recover:
                    saved_record = next(r for r in saved_runs if r["run_id"] == recovery_run_id)
                    rows = [r["row"] for r in registry.rows_for_run(recovery_run_id)]
                    reported_total = saved_record.get("reported_total")
                    request_params = {"source": "saved_snapshot", "recovery_of": recovery_run_id}
                    source_snapshot_complete = False
                    api_stats = None
                    progress_queue.put(
                        {
                            "stage": "api",
                            "message": f"저장된 API {len(rows):,}행을 재사용합니다.",
                            "current": len(rows),
                            "total": max(1, len(rows)),
                        }
                    )
                elif uploaded_json_bytes is not None:
                    payload = json.loads(uploaded_json_bytes)
                    rows, reported_total = unpack_api_payload(payload)
                    request_params = {"source": "uploaded_json"}
                    source_snapshot_complete = False
                    progress_queue.put(
                        {
                            "stage": "api",
                            "message": f"JSON에서 API 행 {len(rows):,}개를 읽었습니다.",
                            "current": len(rows),
                            "total": max(1, len(rows)),
                        }
                    )
                    api_stats = None
                else:
                    request_params = {}
                    progress_queue.put(
                        {
                            "stage": "api",
                            "message": "마이홈 API의 전체 페이지를 조회합니다.",
                            "current": 0,
                            "total": 1,
                        }
                    )
                    rows, api_stats = fetch_myhome_api(
                        api_key, request_params, progress_callback=progress_queue.put
                    )
                    reported_total = api_stats.get("reported_total")
                    source_snapshot_complete = api_stats.get(
                        "snapshot_complete", api_stats.get("matches") is True
                    )
                api_stage_seconds = max(0.0, time.monotonic() - worker_started)
                report = run_pipeline(
                    rows,
                    str(root),
                    gemini_api_key=(gemini_key if not do_recover or recovery_paid else None),
                    gemini_model=parse_model,
                    browser_model=browser_model,
                    expected_api_rows=reported_total,
                    api_request_params=request_params,
                    colab_index_url=colab_url or None,
                    colab_index_token=colab_token or None,
                    recovery_run_id=recovery_run_id if do_recover else None,
                    recovery_index=bool(do_recover and recovery_index),
                    max_new_pdf_pages=None,
                    use_gemini_page_fallback=use_gemini_page_fallback,
                    allow_targeted_reconciliation=bool(
                        recovery_paid if do_recover else targeted_review
                    ),
                    gemini_price_config=price_config,
                    progress_callback=progress_queue.put,
                    force_refresh_attachments=force_refresh_attachments,
                    api_snapshot_complete=source_snapshot_complete,
                    pre_pipeline_elapsed_seconds=max(0.0, time.monotonic() - workflow_started),
                    pre_pipeline_stage_durations={"api": api_stage_seconds},
                )
                return report, api_stats
            initial_event = {
                "stage": "api",
                "message": "업데이트를 시작합니다.",
                "current": 0,
                "total": 1,
            }
            latest_progress_event = initial_event
            show_progress(initial_event)
            with ThreadPoolExecutor(max_workers=1, thread_name_prefix="notice-update") as executor:
                future = executor.submit(do_update_workflow)
                while not future.done():
                    try:
                        event = progress_queue.get(timeout=0.5)
                        if event.get("stage") != "gemini_usage":
                            latest_progress_event = event
                        show_progress(event)
                        while True:
                            try:
                                event = progress_queue.get_nowait()
                            except queue.Empty:
                                break
                            if event.get("stage") != "gemini_usage":
                                latest_progress_event = event
                            show_progress(event)
                    except queue.Empty:
                        show_progress({**latest_progress_event, "heartbeat": True})
                while True:
                    try:
                        event = progress_queue.get_nowait()
                    except queue.Empty:
                        break
                    show_progress(event)
                report, api_stats = future.result()
            if api_stats is not None:
                st.session_state["last_api_stats"] = api_stats
            st.session_state["last_pipeline_result"] = {
                "run_id": report["run_id"],
                "totals": report["totals"],
                "snapshot_delta": report["snapshot_delta"],
                "timing": report.get("timing"),
            }
            page_cost = report["gemini_page_service"]
            st.write(
                {
                    "PDF 요청 시도": page_cost.get("attempts", 0),
                    "재사용 쪽": page_cost.get("reused", 0),
                    "한도 때문에 보류한 쪽": page_cost.get("deferred", 0),
                }
            )
            if page_cost.get("deferred"):
                st.warning(
                    "한도에 도달했습니다. 추가 파싱은 같은 폴더에서 전체 업데이트를 다시 실행하세요."
                )
            if do_recover or (
                not page_cost.get("deferred")
                and not page_cost.get("blocked")
                and not report.get("page_failures")
                and report["totals"].get("confirmed_search_rows", 0)
                and report["snapshot_delta"].get("snapshot_complete")
                and report["snapshot_delta"].get("is_nationwide_scope")
            ):
                st.session_state["saved_run_selection"] = report["run_id"]
            st.success(
                f"저장 완료 · API {report['totals']['api_rows']}행 · 공고 {report['totals']['notices']}개 · 고유 PDF {report['totals']['unique_pdf_sha256']}개"
            )
            if report.get("gemini_page_service", {}).get("blocked"):
                st.warning(
                    "Gemini 오류가 이어져 추가 PDF 파싱 요청을 중단했습니다. 저장된 페이지는 남아 있습니다. "
                    "감사 보고서에서 누락 페이지를 확인하고 다음 업데이트에서 이어 처리하세요."
                )
        except Exception as exc:
            while True:
                try:
                    show_progress(progress_queue.get_nowait())
                except queue.Empty:
                    break
            if active_run_id[0] and not cloud_mode:
                try:
                    registry.finish_run(
                        active_run_id[0],
                        "failed",
                        {
                            "error": f"{type(exc).__name__}: {exc}",
                            "last_progress": progress_events[-1] if progress_events else None,
                        },
                    )
                except Exception:
                    pass
                if not saved_runs:
                    st.session_state["saved_run_selection"] = active_run_id[0]
                st.warning(
                    "실패 기록은 데이터 시점에서 확인할 수 있습니다. 이전 조회 선택을 유지합니다."
                )
            progress_bar.progress(1.0, text="업데이트가 오류로 멈췄습니다")
            st.caption(
                "마지막으로 확인된 단계: "
                + (progress_events[-1] if progress_events else "API 수집 준비")
                + f" · 전체 경과 {_format_elapsed(time.monotonic()-workflow_started)}"
            )
            st.error(f"업데이트 중 오류: {type(exc).__name__}: {exc}")

    if json_upload and not do_update:
        st.info(
            "파일을 선택한 뒤 위의 ‘전체 페이지 조회 후 문서 업데이트’를 누르면 파이프라인에 저장됩니다."
        )


runs = saved_runs if cloud_mode else registry.list_runs()
with data_tab:
    st.subheader("저장 현황")
    if cloud_mode:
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
    search_tab.info("새 자료를 처리 중입니다. 이전 저장본으로 검색할 수 있습니다. 중지 버튼은 문서 수집 및 업데이트 탭에 있습니다.")
if not runs:
    search_tab.text_input("질문", disabled=True, placeholder="검색 가능한 공고가 준비되면 질문할 수 있습니다.")
    search_tab.info("문서 수집 및 업데이트 탭에서 진행 상황을 확인하세요. PDF 질의응답에는 분석된 문서와 검색 색인이 필요합니다.")
    st.stop()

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
    if cloud_mode and remote.get("status") == "done" and st.session_state.get("seen_job") != remote.get("id"):
        st.session_state["seen_job"] = remote.get("id")
        finished = (remote.get("summary") or {}).get("run_id")
        if finished in run_labels and (remote.get("summary") or {}).get("totals",{}).get("chroma_status") == "ready":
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
        + run_labels[x],
        key="saved_run_selection",
    )
    selected_run_record = next((run for run in runs if run["run_id"] == selected_run_id), {})
    selected_run_summary = selected_run_record.get("summary") or {}
    incomplete_run = selected_run_record.get("status") in {"failed", "interrupted", "started"}
    if incomplete_run:
        st.warning(
            "중단되었거나 진행 중인 실행입니다. 진단 기록과 확인 필요 후보만 표시합니다. 작업이 끝난 뒤 복구하거나 업데이트하세요."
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
    st.caption(f"선택한 실행 · {selected_run_id[:8]}")
    if not busy:
        review_controls(st, registry, selected_run_id)
    if selected_run_summary.get("elapsed_seconds") is not None:
        stage_name_ko = {
            "api": "마이홈 API 조회",
            "register": "원본 저장",
            "urls": "URL 정리",
            "pages": "웹페이지 조사",
            "downloads": "첨부 다운로드·검증",
            "parsing": "PDF 파싱",
            "metadata": "API·PDF 대조와 SQLite 정리",
            "indexing": "임베딩·Chroma 색인",
            "complete": "완료 처리",
        }
        stage_times = selected_run_summary.get("stage_durations_seconds") or {}
        with st.expander(
            f"이 실행의 소요 시간 · {_format_elapsed(selected_run_summary['elapsed_seconds'])}",
            expanded=False,
        ):
            st.write(
                {
                    stage_name_ko.get(name, name): _format_elapsed(seconds)
                    for name, seconds in stage_times.items()
                }
            )
            st.caption(
                "총 시간에는 API·Gemini·브라우저·네트워크 대기가 들어갑니다. Gemini 응답에 걸린 시간만 따로 계산한 값은 아닙니다."
            )
    if cloud_mode:
        selected_audit_path="Drive"
        selected_audit_report=registry.audit(selected_run_id)
    else:
        selected_audit_path = root / "audit_runs" / f"audit_report_{selected_run_id}.json"
        if not selected_audit_path.exists():
            latest_candidate = root / "audit_report.json"
            try:
                latest_payload = (
                    json.loads(latest_candidate.read_text(encoding="utf-8"))
                    if latest_candidate.exists()
                    else {}
                )
                if latest_payload.get("run_id") == selected_run_id:
                    selected_audit_path = latest_candidate
            except (OSError, ValueError, TypeError):
                pass
        selected_audit_report = {}
        if selected_audit_path.exists():
            try:
                selected_audit_report = json.loads(selected_audit_path.read_text(encoding="utf-8"))
            except (OSError, ValueError, TypeError):
                selected_audit_report = {}
    input_policy = selected_audit_report.get("gemini_input_policy") or {}
    with st.expander("반복 실행에서 예전 자료와 이번 자료가 만나는 방식", expanded=False):
        st.caption(
            "예전 API 행과 PDF 파싱값은 Gemini 요청에 보내지 않습니다. Gemini는 이번 실행에서 관찰·검증한 API 행, URL 페이지 근거, 현재 PDF 페이지 구조만 보고 검색용 행을 제안합니다. 예전 자료와의 변경 비교는 토큰을 쓰는 Gemini 판단에 섞지 않고 SQLite가 실행별 원본·SHA·정정 관계를 기준으로 기록합니다."
        )
        if input_policy:
            st.write(
                {
                    "이번 Gemini 요청에 포함한 이전 실행 API 행": input_policy.get(
                        "previous_run_api_rows_included", 0
                    ),
                    "이번 Gemini 요청에 포함한 이전 실행 PDF": input_policy.get(
                        "previous_run_pdf_documents_included", 0
                    ),
                    "현재 실행 자료만 사용": input_policy.get("uses_only_current_run_inputs", False),
                    "처리 방식": input_policy.get("reason"),
                }
            )
        st.caption(
            "아래 전국 스냅샷 대조표는 API 원본의 실행 간 차이를, SQLite 정리 결과 비교는 검색용 파생 행의 차이를 보여 줍니다. 각 실행의 ‘원본 API ↔ PDF에서 정리한 값 대조’ 표와 JSON/CSV 내려받기로 행별 출처도 확인할 수 있습니다."
        )
    selected_chroma_backend = str(selected_run_summary.get("chroma_location") or "")
    selected_chroma_status = str(selected_run_summary.get("chroma_status") or "")
    if selected_chroma_backend in {"colab_l4", "windows_local"}:
        backend_label = "Colab Chroma" if selected_chroma_backend == "colab_l4" else "이 PC의 Chroma"
        st.caption(
            f"선택한 실행의 검색 색인 위치: {backend_label} · 색인 상태: {selected_chroma_status or '이전 실행 기록'}"
        )
        if selected_chroma_status == "failed":
            st.warning(
                "이 실행에서는 Chroma 색인 작업이 실패했습니다. SQLite의 원본·대조 기록은 남아 있으며, 현재본 청크가 없거나 이전에 같은 SHA로 저장된 청크만 검색될 수 있습니다."
            )
    elif selected_run_summary:
        st.caption(
            "이전 실행 기록에는 Chroma 저장 위치가 없습니다. 검색 시 현재 사이드바 연결 설정을 사용합니다."
        )
    snapshot_record = registry.api_snapshot_delta_for_run(selected_run_id)
    if snapshot_record:
        snapshot_comparison = snapshot_record.get("comparison") or {}
        if not snapshot_record.get("snapshot_complete"):
            st.warning(
                "이 실행은 전국 API 전체 응답으로 검증되지 않았습니다. 받은 행은 검토할 수 있지만, 빠진 공고가 없다고 단정하지 않으며 전국 전체 비교·최신화 완료로 보지 않습니다."
            )
        with st.expander("이번 전국 수집과 기존 SQLite 스냅샷 비교", expanded=False):
            if not snapshot_record.get("previous_run_id"):
                st.info(
                    "비교할 이전의 완전한 동일 범위 스냅샷이 없습니다. 이번 수집은 기준 스냅샷으로 저장됩니다."
                )
            st.write(
                {
                    "이전 완전 수집 run_id": snapshot_record.get("previous_run_id"),
                    "전국 응답 완전성": bool(snapshot_record.get("snapshot_complete")),
                    "기존 원본 행 수": snapshot_comparison.get("previous_raw_row_count"),
                    "이번 원본 행 수": snapshot_comparison.get("current_raw_row_count"),
                    "동일 원본 행 반복 수": snapshot_comparison.get("exact_row_occurrences_unchanged"),
                    "새 원본 행 버전 수": snapshot_comparison.get("new_row_version_occurrences"),
                    "완전 응답에서 미수록으로 보이는 행 수": snapshot_comparison.get(
                        "not_seen_old_row_occurrences"
                    ),
                    "새 pblancId": snapshot_comparison.get("new_pblanc_ids"),
                    "완전 응답에서 보이지 않은 pblancId": snapshot_comparison.get(
                        "pblanc_ids_absent_from_complete_snapshot"
                    ),
                }
            )
            local_history = snapshot_comparison.get("prior_local_history") or {}
            st.write(
                {
                    "기존 SQLite 전체 이력 실행 수": local_history.get("historical_run_count"),
                    "기존 SQLite 전체 이력 API 행 수": local_history.get("historical_raw_row_count"),
                    "이번 행 중 과거에 같은 원본이 있던 수": local_history.get(
                        "current_raw_rows_seen_exactly_in_local_history"
                    ),
                    "이번 행 중 로컬 이력에서 처음 본 수": local_history.get(
                        "current_raw_row_occurrences_new_to_local_history"
                    ),
                    "과거에는 있었지만 현재 전국 응답에는 없는 공고 ID": local_history.get(
                        "historically_observed_pblanc_ids_not_in_current_snapshot"
                    ),
                    "과거 이력과 값이 달라 보이는 후보": len(
                        local_history.get("historical_composite_change_candidates") or []
                    ),
                }
            )
            changes = snapshot_comparison.get("composite_key_change_candidates") or []
            if changes:
                st.markdown("**같은 pblancId·houseSn 묶음의 변경 후보**")
                st.dataframe(
                    [
                        {
                            "pblancId": item["pblanc_id"],
                            "houseSn 진단값": item["houseSn_diagnostic_value"],
                            "연결 상태": item["pairing_status"],
                            "필드 변경 후보": json.dumps(item["field_differences"], ensure_ascii=False),
                            "이전 API 행": json.dumps(item["previous_rows"], ensure_ascii=False),
                            "현재 API 행": json.dumps(item["current_rows"], ensure_ascii=False),
                        }
                        for item in changes
                    ],
                    width="stretch",
                    hide_index=True,
                )
            history_changes = local_history.get("historical_composite_change_candidates") or []
            if history_changes:
                st.markdown("**기존 로컬 이력과 달라 보이는 API 행 후보**")
                st.dataframe(
                    [
                        {
                            "pblancId": item["pblanc_id"],
                            "houseSn 진단값": item["houseSn_diagnostic_value"],
                            "이전 실행": item["previous_run_id"],
                            "이전 조회 범위": json.dumps(item["previous_scope"], ensure_ascii=False),
                            "연결 상태": item["pairing_status"],
                            "필드 변경 후보": json.dumps(item["field_differences"], ensure_ascii=False),
                        }
                        for item in history_changes
                    ],
                    width="stretch",
                    hide_index=True,
                )
            st.caption(
                "이 비교는 변경 후보를 보여 주는 감사자료입니다. pblancId·houseSn 값이 같다고 같은 행이라고 확정하거나 원본을 합치지 않습니다. 원본 행은 실행별로 그대로 남습니다."
            )
            st.download_button(
                "이 실행 API 스냅샷 비교 JSON 다운로드",
                json.dumps(snapshot_comparison, ensure_ascii=False, indent=2),
                file_name=f"api_snapshot_delta_{selected_run_id}.json",
                mime="application/json",
                key=f"snapshot_delta_download_{selected_run_id}",
            )
            previous_snapshot_run_id = str(snapshot_record.get("previous_run_id") or "")
            if previous_snapshot_run_id:
                derived_delta = registry.compare_canonical_offer_runs(
                    previous_snapshot_run_id, selected_run_id
                )
                with st.expander("SQLite 정리 결과: 직전 전국본과 이번 실행 비교", expanded=False):
                    if not snapshot_record.get("snapshot_complete"):
                        st.warning(
                            "이번 API 조회가 완전한 전국 응답으로 확인되지 않았습니다. 아래 파생 행 차이는 참고용이며, 최신 전국본 교체로 해석하면 안 됩니다."
                        )
                    st.write(
                        {
                            "이전 파생 행 수": derived_delta["previous_offer_count"],
                            "이번 파생 행 수": derived_delta["current_offer_count"],
                            "완전히 같은 정리 행 수": derived_delta["unchanged_exact_rows"],
                            "이전 실행에만 있는 후보": len(derived_delta["previous_only_candidates"]),
                            "이번 실행에만 있는 후보": len(derived_delta["current_only_candidates"]),
                        }
                    )
                    if derived_delta["previous_offer_count"] == 0 and registry.rows_for_run(
                        previous_snapshot_run_id
                    ):
                        st.warning(
                            "이전 실행에는 API 원본은 있지만 현재 방식의 정리 행(canonical_offer)이 저장되지 않은 구버전일 수 있습니다. 따라서 ‘이번 실행에만 있음’은 실제 신규 공고가 아니라 이전 버전에서 정리 행을 만들지 않았던 결과일 수 있습니다."
                        )
                    st.caption(
                        derived_delta["matching_rule"]
                        + " ‘이전 실행에만 있음’은 삭제 명령이 아니며, ‘이번 실행에만 있음’은 신규·변경 후보입니다. 원본 API 행과 이전 SQLite 자료는 보존됩니다."
                    )
                    for label, key in (
                        ("이전 실행에만 있는 정리 행", "previous_only_candidates"),
                        ("이번 실행에만 있는 정리 행", "current_only_candidates"),
                    ):
                        candidates = derived_delta[key]
                        if candidates:
                            st.markdown(f"**{label}**")
                            st.dataframe(
                                [
                                    {
                                        "공고 ID": ", ".join(item.get("pblanc_ids") or []),
                                        "공고명": item.get("display_name"),
                                        "작업": item.get("operation"),
                                        "선택지": item.get("option_label"),
                                        "상태": item.get("status"),
                                        "검색 가능": item.get("search_eligible"),
                                        "필터값": json.dumps(
                                            item.get("fields") or [], ensure_ascii=False
                                        ),
                                        "원본 행 내용 해시": ", ".join(
                                            item.get("source_api_row_hashes") or []
                                        ),
                                        "PDF SHA": ", ".join(item.get("document_sha256s") or []),
                                    }
                                    for item in candidates[:500]
                                ],
                                width="stretch",
                                hide_index=True,
                            )
                    st.download_button(
                        "전국 이전본 ↔ 이번본 SQLite 정리 행 비교 JSON 다운로드",
                        json.dumps(derived_delta, ensure_ascii=False, indent=2),
                        file_name=f"canonical_offer_delta_{selected_run_id[:12]}.json",
                        mime="application/json",
                        key=f"canonical_delta_download_{selected_run_id}",
                    )
            else:
                st.caption("같은 범위의 이전 완전 전국본이 없어 실행 간 파생 행 비교는 아직 없습니다.")
    gemini_usage = registry.gemini_usage_for_run(selected_run_id)
    if gemini_usage:
        with st.expander("이번 실행의 Gemini 토큰·예상 비용", expanded=False):
            with_usage = [
                x
                for x in gemini_usage
                if x.get("input_tokens") is not None or x.get("output_tokens") is not None
            ]
            priced = [x for x in gemini_usage if x.get("estimated_cost_usd") is not None]
            u1, u2, u3, u4 = st.columns(4)
            u1.metric("Gemini API 호출", len(gemini_usage))
            u2.metric("입력 토큰", f"{sum(int(x.get('input_tokens') or 0) for x in with_usage):,}")
            u3.metric(
                "출력 토큰",
                f"{sum(int(x.get('output_tokens') or 0)+int(x.get('thought_tokens') or 0) for x in with_usage):,}",
            )
            estimated = sum(float(x["estimated_cost_usd"]) for x in priced) if priced else None
            u4.metric(
                "예상 비용 (USD)",
                f"${estimated:.6f}" if estimated is not None else "단가/사용량 미확인",
            )
            st.dataframe(
                [
                    {
                        "기능": x["operation"],
                        "모델": x["model"],
                        "입력 토큰": x["input_tokens"],
                        "캐시 토큰": x["cached_input_tokens"],
                        "도구 토큰": x["tool_use_tokens"],
                        "출력 토큰": x["output_tokens"],
                        "생각 토큰": x["thought_tokens"],
                        "전체 토큰": x["total_tokens"],
                        "예상 비용 (USD)": (
                            None
                            if x["estimated_cost_usd"] is None
                            else round(x["estimated_cost_usd"], 8)
                        ),
                    }
                    for x in gemini_usage
                ],
                width="stretch",
                hide_index=True,
            )
            st.caption(
                f"토큰 사용량 확인 {len(with_usage)}/{len(gemini_usage)}회 · 단가까지 적용해 비용을 계산한 호출 {len(priced)}/{len(gemini_usage)}회"
            )
            st.caption(
                "Google 응답 usage와 설정 단가로 계산한 표준 유료 요금 추정치입니다. 실패한 HTTP 요청은 응답 usage가 없어 별도 금액으로 계산할 수 없고, 무료 할당량, 할인/계약, 세금, 콘솔 반영 지연 및 별도 요금도 반영하지 않습니다. 실제 청구액은 Google AI Studio 사용량 화면에서 확인하세요."
            )
    revision_rows = registry.revision_comparisons_for_run(selected_run_id)
    reconciliation_rows = registry.reconciliations_for_run(selected_run_id)
    api_pdf_matches = registry.api_pdf_option_matches_for_run(selected_run_id)
    if revision_rows or reconciliation_rows or api_pdf_matches:
        with st.expander("정정 PDF와 기존 자료 대조", expanded=False):
            if revision_rows:
                status_labels = {
                    "unchanged": "같음",
                    "changed_candidate": "변경 후보",
                    "new_in_correction": "정정본에 새로 추출",
                    "not_found_in_correction_parse": "정정본에서 미발견(삭제 확정 아님)",
                    "pairing_unconfirmed": "이전본·정정본 짝 미확인",
                }
                st.caption(
                    "정정 PDF는 전체 공고의 현재본으로 검색합니다. 아래 표는 이전 PDF와 정정 PDF에서 추출한 값의 차이를 페이지·선택지 단위로 비교합니다."
                )
                st.dataframe(
                    [
                        {
                            "공고 ID": item["pblanc_id"],
                            "항목": item["field_name"],
                            "범위": json.dumps(item["scope"], ensure_ascii=False),
                            "이전 PDF 값": json.dumps(item["previous_values"], ensure_ascii=False),
                            "정정 PDF 값": json.dumps(item["correction_values"], ensure_ascii=False),
                            "비교 결과": status_labels.get(
                                item["comparison_status"], item["comparison_status"]
                            ),
                            "이전 SHA": item["previous_sha256"],
                            "정정 SHA": item["correction_sha256"],
                        }
                        for item in revision_rows
                    ],
                    width="stretch",
                    hide_index=True,
                )
                st.caption(
                    "‘정정본에서 미발견’은 파싱 누락일 수 있어 삭제로 확정하지 않습니다. API 원본값도 자동 덮어쓰지 않고 별도 보존합니다."
                )
            if reconciliation_rows:
                st.markdown("**API 행과 공고문 PDF 값 대조**")
                reconciliation_labels = {
                    "match": "일치",
                    "mismatch": "불일치(검토 필요)",
                    "unconfirmed": "미확인",
                }
                st.dataframe(
                    [
                        {
                            "공고 ID": item["pblanc_id"],
                            "항목": item["field_name"],
                            "API 값": json.dumps(item["api_value"], ensure_ascii=False),
                            "PDF 값": json.dumps(item["pdf_value"], ensure_ascii=False),
                            "상태": reconciliation_labels.get(item["status"], item["status"]),
                            "근거": json.dumps(item["evidence"], ensure_ascii=False),
                        }
                        for item in reconciliation_rows
                    ],
                    width="stretch",
                    hide_index=True,
                )
                st.caption(
                    "명확한 공고 공통 텍스트·날짜만 자동 대조합니다. 금액 단위가 불명확하거나 선택지와 API 행을 연결할 근거가 없으면 ‘미확인’으로 둡니다. ‘불일치’도 원문 페이지와 함께 검토 후보로 보이며 API 값을 자동 덮어쓰지 않습니다."
                )
            if api_pdf_matches:
                st.markdown("**API 행과 PDF 주택 선택지 연결 검사**")
                match_labels = {
                    "confirmed": "직접 근거로 연결",
                    "candidate": "후보 (행 연결 미확정)",
                    "unmatched": "연결하지 않음",
                }
                st.dataframe(
                    [
                        {
                            "공고 ID": item["pblanc_id"],
                            "API 행 ID": item["row_id"],
                            "PDF SHA": item["sha256"],
                            "선택지 ID": item["option_id"],
                            "상태": match_labels.get(item["status"], item["status"]),
                            "근거 문구": item.get("evidence", {}).get("evidence_quote"),
                            "연결 근거 필드": ", ".join(
                                item.get("evidence", {}).get("matched_api_fields", [])
                            ),
                            "검증": json.dumps(
                                item.get("evidence", {}).get("validation", {}), ensure_ascii=False
                            ),
                        }
                        for item in api_pdf_matches
                    ],
                    width="stretch",
                    hide_index=True,
                )
                st.caption(
                    "이 표는 기존 직접 매핑 진단 기록입니다. 현재 기본 조건 필터는 이 후보 표가 아니라 API/PDF 전체 대조 후 검증된 canonical_offer만 사용합니다."
                )


with search_tab:
    st.subheader("질문과 검색 조건")
    question = st.text_input(
        "질문",
        placeholder="경기 의왕시 월세 30만원 이하 공고의 신청 방법을 알려줘",
        max_chars=3000,
        key="notice_question",
    ).strip()
    auto_filters = st.checkbox("질문의 지역·주택 유형·금액·접수 중 조건을 함께 적용", value=True)
    include_archived = st.toggle(
        "종료·이전 공고도 포함",
        value=False,
        help="끄면 모집 종료·정정으로 대체됨·같은 API 범위의 최신 조회에서 빠진 공고를 숨깁니다. 과거 실행 선택 시 당시 행과 문서 매핑을 조회할 수 있습니다.",
    )
    raw_items = registry.rows_for_run(selected_run_id)
    lifecycle = {item["pblanc_id"]: item for item in registry.list_lifecycle(include_archived=True)}
    all_offers = registry.canonical_offers_for_run(selected_run_id, include_review=True)

    # 공급조건의 화면 표시 여부 판정
    def _offer_is_visible(offer):
        states = [
            lifecycle.get(str(pid), {}).get(
                "effective_lifecycle_status",
                lifecycle.get(str(pid), {}).get("lifecycle_status", "unknown_period"),
            )
            for pid in offer.get("pblanc_ids", [])
        ]
        return (
            include_archived
            or not states
            or any(state in {"active", "unknown_period"} for state in states)
        )
    search_offers = [
        x
        for x in all_offers
        if x.get("search_eligible") and x.get("status") == "ready_for_filter" and _offer_is_visible(x)
    ]

    # 검색 후보의 필드 값 수집
    def _candidate_values(offers, key):
        return sorted(
            {
                str(f.get("raw_value") or "").strip()
                for o in offers
                for f in o.get("fields", [])
                if f.get("filter_key") == key and str(f.get("raw_value") or "").strip()
            }
        )
    region_options = list(dict.fromkeys(region_labels.values()))
    col_left, col_right = st.columns([1.6, 1], gap="large")
    selected_region = None
    with col_left:
        with st.container(border=True):
            st.markdown("### 전국 지도")
            geometry_path = None if cloud_mode else root / "province_geometry.json"
            geometry = registry.geometry() if cloud_mode else load_province_geometry(geometry_path)
            if geometry:
                selected_code = st.session_state.get("selected_map_region", "")
                region_map = __import__("folium").Map(
                    location=[36, 127.7], zoom_start=7, tiles="OpenStreetMap", scrollWheelZoom=False
                )
                import folium
                folium.GeoJson(
                    geometry,
                    style_function=lambda feature: {
                        "color": (
                            "#00879B"
                            if feature["properties"].get("api_code") == selected_code
                            else "#FFFFFF"
                        ),
                        "weight": 3 if feature["properties"].get("api_code") == selected_code else 1.4,
                        "fillColor": (
                            "#69B9C9"
                            if feature["properties"].get("api_code") == selected_code
                            else "#B9DFEA"
                        ),
                        "fillOpacity": 0.9,
                    },
                    tooltip=folium.GeoJsonTooltip(fields=["api_name"], aliases=["광역시도"]),
                ).add_to(region_map)
                bounds = geometry.get("bbox")
                if bounds:
                    region_map.fit_bounds(
                        [[bounds[1], bounds[0]], [bounds[3], bounds[2]]], padding=(12, 12)
                    )
                from streamlit_folium import st_folium
                event = st_folium(
                    region_map,
                    height=500,
                    use_container_width=True,
                    key=f"province_map_{selected_code or 'all'}",
                    returned_objects=["last_object_clicked"],
                )
                clicked = event.get("last_object_clicked") if event else None
                if clicked:

                    hit = next(
                        (
                            f
                            for f in geometry["features"]
                            if geometry_contains(f["geometry"], clicked["lng"], clicked["lat"])
                        ),
                        None,
                    )
                    if hit:
                        st.session_state["selected_map_region"] = hit["properties"]["api_code"]
                        st.rerun()
            else:
                st.info(
                    "기존 Streamlit 지도 형식을 사용합니다. 처음 한 번만 행정구역 경계 파일을 준비하세요."
                )
                if st.button("지도 경계 준비", key="prepare_map_geometry",disabled=busy):
                    try:
                        with st.spinner("지도 경계 데이터를 내려받고 코드·지역명을 확인합니다…"):
                            if cloud_mode:
                                registry.call("map")
                                registry.cache.clear()
                            else:
                                prepare_province_geometry(geometry_path)
                        st.rerun()
                    except Exception as exc:
                        st.error(f"지도 준비 실패: {type(exc).__name__}: {exc}")
    selected_code = st.session_state.get("selected_map_region", "")
    with col_right:
        with st.container(border=True):
            st.markdown("### 지역 선택")
            if st.button(
                "시도 선택 해제" if selected_code else "시도 선택 필요",
                key="clear_region_selection",
                type="secondary",
                width="stretch",
            ):
                st.session_state["selected_map_region"] = ""
                st.rerun()
            short = {
                "11": "서울",
                "12": "전남광주",
                "26": "부산",
                "27": "대구",
                "28": "인천",
                "30": "대전",
                "31": "울산",
                "36": "세종",
                "41": "경기",
                "43": "충북",
                "44": "충남",
                "47": "경북",
                "48": "경남",
                "50": "제주",
                "51": "강원",
                "52": "전북",
            }
            for start in range(0, len(region_codes), 2):
                buttons = st.columns(2)
                for column, code in zip(buttons, region_codes[start : start + 2]):
                    if column.button(
                        ("✓ " if code == selected_code else "") + short.get(code, region_labels[code]),
                        key=f"map_region_{code}",
                        help=region_labels[code],
                        type="primary" if code == selected_code else "secondary",
                        width="stretch",
                    ):
                        st.session_state["selected_map_region"] = code
                        st.rerun()
            st.caption(
                "지역 지도 선택은 API와 PDF를 대조한 SQLite 검색 행을 필터링합니다. API 업데이트 범위에는 영향을 주지 않습니다."
            )
    selected_region = region_labels.get(selected_code)
    open_only = st.checkbox("현재 접수 중인 공고만 보기 (한국 시간)")
    with st.expander("검색 조건", expanded=True):
        f1, f2, f3 = st.columns(3)
        region_select_options = ["시도를 선택하세요"] + region_options
        region_default_index = (
            region_options.index(selected_region) + 1 if selected_region in region_options else 0
        )
        with f1:
            chosen_region = st.selectbox(
                "광역시도 (필수)", region_select_options, index=region_default_index
            )
        region_scoped_offers = (
            [
                item
                for item in all_offers
                if _offer_is_visible(item)
                and (
                    item.get("search_eligible")
                    or item.get("validation", {}).get("projection") == "pdf_led_v1"
                )
                and any(
                    region_key(chosen_region) == region_key(v)
                    for v in _candidate_values([item], "brtcNm")
                )
            ]
            if chosen_region != "시도를 선택하세요"
            else []
        )
        district_options = _candidate_values(region_scoped_offers, "signguNm")
        with f2:
            chosen_district = st.selectbox(
                "시군구", ["전체"] + district_options, disabled=chosen_region == "시도를 선택하세요"
            )
        location_scoped_offers = (
            region_scoped_offers
            if chosen_district == "전체"
            else [
                item
                for item in region_scoped_offers
                if chosen_district in _candidate_values([item], "signguNm")
            ]
        )
        house_options = _candidate_values(location_scoped_offers, "houseTyNm")
        with f3:
            chosen_house = st.selectbox(
                "주택 유형", ["전체"] + house_options, disabled=chosen_region == "시도를 선택하세요"
            )
        api_amount_unit = st.selectbox(
            "API 금액 원본 단위",
            ["원", "만원"],
            index=0,
            help="API 원본 숫자를 원 또는 만원으로 해석할지 정합니다. PDF 금액은 PDF 원문 단위가 명시된 경우에만 환산합니다.",
        )
        d1, d2 = st.columns(2)
        with d1:
            min_deposit = st.number_input("보증금 하한 (만원)", min_value=0, value=0, step=100)
        with d2:
            max_deposit = st.number_input(
                "보증금 상한 (만원)",
                min_value=0,
                value=0,
                step=100,
                help="0은 상한을 설정하지 않은 상태입니다.",
            )
        r1, r2 = st.columns(2)
        with r1:
            min_rent = st.number_input("월 임대료 하한 (만원)", min_value=0, value=0, step=1)
        with r2:
            max_rent = st.number_input(
                "월 임대료 상한 (만원)",
                min_value=0,
                value=0,
                step=1,
                help="0은 상한을 설정하지 않은 상태입니다.",
            )
        date_enabled = st.checkbox("모집 기간과 겹치는 공고만 보기")
        if date_enabled:
            date_range = st.date_input(
                "조회할 기간", value=(datetime.now(KST).date(), datetime.now(KST).date())
            )
        else:
            date_range = None
    filters = {
        "brtcNm": None if chosen_region == "시도를 선택하세요" else chosen_region,
        "signguNm": None if chosen_district == "전체" else chosen_district,
        "houseTyNm": None if chosen_house == "전체" else chosen_house,
        "min_deposit_manwon": min_deposit if min_deposit > 0 else None,
        "max_deposit_manwon": max_deposit if max_deposit > 0 else None,
        "min_monthly_rent_manwon": min_rent if min_rent > 0 else None,
        "max_monthly_rent_manwon": max_rent if max_rent > 0 else None,
        "api_amount_unit": api_amount_unit,
    }
    if date_range:
        if isinstance(date_range, tuple) and len(date_range) == 2:
            filters["date_start"] = date_range[0].isoformat()
            filters["date_end"] = date_range[1].isoformat()
        elif isinstance(date_range, date):
            filters["date_start"] = date_range.isoformat()
            filters["date_end"] = date_range.isoformat()
    plan = QueryPlan(fields=requested_fields(question))
    valid_filters = True
    try:
        if date_enabled and not filters.get("date_end"):
            raise ValueError("조회 기간의 시작일과 종료일을 모두 지정하세요.")
        if auto_filters:
            plan = parse_question(question, filters["brtcNm"], filters["signguNm"])
        filters = merge_filters(filters, plan)
        filters["open_only"] = open_only or plan.open_only
        chosen_region = filters["brtcNm"] or "시도를 선택하세요"
        if auto_filters and re.search(
            "청년|신혼|고령자|행복주택|매입임대|영구임대|국민임대|전세임대", question
        ):
            st.warning(
                "신청자 자격이나 공급 유형은 자동 필터에 포함되지 않습니다. 아래 실제 적용 조건과 공고 원문을 확인하세요."
            )
        st.caption(
            "실제 적용 조건 · " + (describe_filters(filters, filters["open_only"]) or "시도 선택 대기")
        )
    except ValueError as exc:
        valid_filters = False
        st.error(str(exc) + " 질문 자동 적용을 끄고 직접 선택할 수도 있습니다.")
    now_kst = datetime.now(KST)
    evaluated = {
        o["offer_id"]: evaluate_query_offer(
            o, filters, now_kst, legacy=o["validation"].get("projection") != "pdf_led_v1"
        )
        for o in all_offers
        if valid_filters and filters.get("brtcNm") and _offer_is_visible(o)
    }
    if incomplete_run:
        evaluated = {
            oid: (
                ("possible", reasons + ["실행 완료 전 자료"])
                if status == "match"
                else (status, reasons)
            )
            for oid, (status, reasons) in evaluated.items()
        }
    filtered = [
        o
        for o in all_offers
        if o["offer_id"] in evaluated
        and o.get("search_eligible")
        and o.get("status") == "ready_for_filter"
        and evaluated[o["offer_id"]][0] == "match"
    ]
    possible = [
        o
        for o in all_offers
        if o["offer_id"] in evaluated and evaluated[o["offer_id"]][0] == "possible"
    ]
    visible_ids = sorted({str(pid) for item in filtered for pid in item.get("pblanc_ids", [])})
    if chosen_region == "시도를 선택하세요":
        st.info(
            "검색을 시작하려면 광역시도를 먼저 선택하세요. 시군구·기간·유형·금액은 필요할 때만 추가하면 됩니다."
        )
    else:
        if valid_filters:
            st.info(
                f"{chosen_region} · 일치 공고 {len(visible_ids)}건 · 일치 조건 {len(filtered)}행 · 확인 필요 {len(possible)}행 · {run_labels[selected_run_id]}"
            )

    # 원본 자료의 필드 값 조회
    def _source_values(candidate, key, wanted_source=None):
        values = []
        for item in candidate.get("fields", []):
            if item.get("filter_key") != key:
                continue
            if wanted_source and item.get("source_type") != wanted_source:
                continue
            value = str(item.get("raw_value") or "").strip()
            if not value:
                continue
            unit = str(item.get("unit_text") or "").strip()
            suffix = f" {unit}" if unit else ""
            page = f" · {item.get('page_number')}쪽" if item.get("page_number") else ""
            state = item.get("validation_status")
            mark = " · 충돌" if state == "conflict" else " · 미확인" if state != "verified" else ""
            values.append(f"{value}{suffix}{page}{mark}")
        return " / ".join(dict.fromkeys(values))
    if filtered:
        data_rows = []
        for item in filtered:
            data_rows.append(
                {
                    "공고 ID": ", ".join(item.get("pblanc_ids", [])),
                    "공고명": item.get("display_name"),
                    "정리 방식": item.get("operation"),
                    "선택지": item.get("option_label"),
                    "시도 (API / PDF)": _source_values(item, "brtcNm", "api")
                    + " / "
                    + _source_values(item, "brtcNm", "pdf"),
                    "시군구 (API / PDF)": _source_values(item, "signguNm", "api")
                    + " / "
                    + _source_values(item, "signguNm", "pdf"),
                    "주택 유형 (API / PDF)": _source_values(item, "houseTyNm", "api")
                    + " / "
                    + _source_values(item, "houseTyNm", "pdf"),
                    "보증금 (API / PDF 원문)": _source_values(item, "rentGtn", "api")
                    + " / "
                    + _source_values(item, "rentGtn", "pdf"),
                    "월 임대료 (API / PDF 원문)": _source_values(item, "mtRntchrg", "api")
                    + " / "
                    + _source_values(item, "mtRntchrg", "pdf"),
                    "모집 기간 (API / PDF)": _source_values(item, "beginDe", "api")
                    + "–"
                    + _source_values(item, "endDe", "api")
                    + " / "
                    + _source_values(item, "beginDe", "pdf")
                    + "–"
                    + _source_values(item, "endDe", "pdf"),
                    "상태": (
                        "일부 항목 충돌·미확인"
                        if item.get("validation", {}).get("conflict_fields")
                        else (
                            "일부 페이지 미확인"
                            if item.get("validation", {}).get("partial_parse")
                            else (
                                "조건 근거 확인 · 정정 여부 미확인"
                                if item.get("validation", {}).get("correction_check_uncertain")
                                else "검색 가능 · 근거 검증 완료"
                            )
                        )
                    ),
                }
            )
        st.dataframe(data_rows, width="stretch", hide_index=True)
        with st.expander("공고별 API 행 원문", expanded=False):
            pid_to_show = st.selectbox("공고 ID", visible_ids, key="raw_notice_id")
            st.dataframe(
                [
                    x["row"]
                    for x in raw_items
                    if x["row_status"] == "valid" and str(x["pblanc_id"]) == pid_to_show
                ],
                width="stretch",
                hide_index=True,
            )
        st.caption(
            "PDF의 명시된 근거와 API 대조 결과를 표시합니다. 각 필드의 원문과 원본 API 행은 별도로 보존됩니다."
        )
    else:
        if filters.get("brtcNm") and valid_filters:
            st.info(
                "현재 조건에 확실히 일치하는 검색 행이 없습니다. 확인 필요 후보와 원본 대조표를 살펴보세요."
            )
    if chosen_region != "시도를 선택하세요":
        with st.expander(
            f"확인 필요 후보 · {len(possible):,}개 조건 행", expanded=bool(possible and not filtered)
        ):
            st.caption(
                "선택한 지역에서 일부 조건이 미확인·충돌인 후보입니다. 모든 조건이 일치한다고 확인된 결과는 아닙니다."
            )
            if possible:
                candidates = []
                for item in possible:
                    reasons = evaluated[item["offer_id"]][1]
                    candidates.append(
                        {
                            "공고 ID": ", ".join(item.get("pblanc_ids", [])),
                            "공고명": item.get("display_name"),
                            "선택지": item.get("option_label"),
                            "근거": (
                                "API 원본만 · PDF 연결 미확인"
                                if item.get("validation", {}).get("api_only_review")
                                else "PDF 조건 · 추가 확인 필요"
                            ),
                            "확인할 조건": ", ".join(reasons),
                            "시도": _source_values(item, "brtcNm"),
                            "주택 유형": _source_values(item, "houseTyNm"),
                            "보증금": _source_values(item, "rentGtn"),
                            "월 임대료": _source_values(item, "mtRntchrg"),
                            "모집 시작": _source_values(item, "beginDe"),
                            "모집 종료": _source_values(item, "endDe"),
                        }
                    )
                page_size = 100
                page = 1
                if len(candidates) > page_size:
                    page = st.number_input(
                        "후보 페이지",
                        min_value=1,
                        max_value=(len(candidates) + page_size - 1) // page_size,
                        value=1,
                        step=1,
                        key="possible_page_"
                        + selected_run_id
                        + "_"
                        + str(hash(json.dumps(filters, sort_keys=True))),
                    )
                st.dataframe(
                    candidates[(page - 1) * page_size : page * page_size],
                    width="stretch",
                    hide_index=True,
                )
            else:
                st.info("현재 조건에서 별도로 표시할 확인 필요 후보가 없습니다.")


with data_tab:
    with st.expander("원본 API ↔ PDF에서 정리한 값 대조·오류 확인", expanded=False):
        st.markdown("""
        위쪽 검색 화면은 `ready_for_filter` 상태의 파생 행만 사용합니다. 이 표에는 검색 확정 행과 검토 대기 행을 모두 표시해,
        어떤 API 원본 행이 어떤 PDF 페이지·선택지·사실과 연결됐는지, 쪼개기/합치기/미확인이 어떻게 저장됐는지 확인할 수 있습니다.
        모든 원본 행은 별도로 보존하며, 자동 연결이 애매하면 누락이 아니라 `미확인/검토 대기`로 남습니다.
        """)
        review_offers = registry.canonical_offers_for_run(selected_run_id, include_review=True)
        row_lookup = {str(x["row_id"]): x for x in raw_items}
        used_row_ids = set()
        review_rows = []
        for offer in review_offers:
            source_rows = {str(x.get("row_id")) for x in offer.get("sources", []) if x.get("row_id")}
            source_rows.update(
                str(f.get("source_api_row_id"))
                for f in offer.get("fields", [])
                if f.get("source_api_row_id")
            )
            used_row_ids.update(source_rows)
            api_originals = [
                {
                    "row_id": rid,
                    "row_index": row_lookup[rid].get("row_index"),
                    "pblanc_id": row_lookup[rid].get("pblanc_id"),
                    "raw": row_lookup[rid].get("row"),
                }
                for rid in sorted(source_rows)
                if rid in row_lookup
            ]
            if not offer.get("fields"):
                review_rows.append(
                    {
                        "offer_id": offer["offer_id"],
                        "scope_id": offer.get("scope_id"),
                        "operation": offer.get("operation"),
                        "status": offer.get("status"),
                        "search_eligible": offer.get("search_eligible"),
                        "pblanc_ids": offer.get("pblanc_ids"),
                        "display_name": offer.get("display_name"),
                        "api_rows": api_originals,
                        "field": None,
                        "documents": offer.get("documents"),
                        "validation": offer.get("validation"),
                        "proposal": offer.get("proposal"),
                    }
                )
            for field in offer.get("fields", []):
                review_rows.append(
                    {
                        "offer_id": offer["offer_id"],
                        "scope_id": offer.get("scope_id"),
                        "operation": offer.get("operation"),
                        "status": offer.get("status"),
                        "search_eligible": offer.get("search_eligible"),
                        "pblanc_ids": offer.get("pblanc_ids"),
                        "display_name": offer.get("display_name"),
                        "api_rows": api_originals,
                        "field": {
                            **(field.get("field") or {}),
                            "filter_key": field.get("filter_key"),
                            "validation_status": field.get("validation_status"),
                            "source_type": field.get("source_type"),
                            "raw_value": field.get("raw_value"),
                            "unit_text": field.get("unit_text"),
                            "page_number": field.get("page_number"),
                            "sha256": field.get("sha256"),
                        },
                        "documents": offer.get("documents"),
                        "validation": offer.get("validation"),
                        "proposal": offer.get("proposal"),
                    }
                )
        uncovered_rows = [x for x in raw_items if str(x["row_id"]) not in used_row_ids]
        counts = {}
        for item in review_offers:
            counts[item.get("status", "unknown")] = counts.get(item.get("status", "unknown"), 0) + 1
        st.caption(
            f"API 원본 {len(raw_items):,}행 · 정리 제안 {len(review_offers):,}개 · 상태별 {json.dumps(counts,ensure_ascii=False)} · 파생 행에 아직 연결되지 않은 API 원본 {len(uncovered_rows):,}행"
        )
        if uncovered_rows:
            st.warning(
                "아래 원본 행은 파생 행에 연결되지 않았습니다. 자동으로 숨기지 않고 별도 목록으로 표시합니다."
            )
            st.dataframe(
                [
                    {
                        "row_id": x["row_id"],
                        "원본 행 번호": x.get("row_index"),
                        "공고 ID": x.get("pblanc_id"),
                        "원본 JSON": json.dumps(x.get("row"), ensure_ascii=False),
                    }
                    for x in uncovered_rows
                ],
                width="stretch",
                hide_index=True,
            )
        if review_rows:
            display_rows = []
            for item in review_rows:
                field = item.get("field") or {}
                sources = field.get("source_ref_ids") or []
                display_rows.append(
                    {
                        "공고 ID": ", ".join(item.get("pblanc_ids") or []),
                        "공고명": item.get("display_name"),
                        "파생 offer_id": item.get("offer_id"),
                        "정리 방식": item.get("operation"),
                        "검증 상태": item.get("status"),
                        "기본 필터 표시": item.get("search_eligible"),
                        "항목": field.get("field_name"),
                        "필터 키": field.get("filter_key"),
                        "API 원본 행 전체": json.dumps(
                            item.get("api_rows") or [], ensure_ascii=False, default=str
                        ),
                        "출처 종류": field.get("source_type"),
                        "원문 값": field.get("raw_value"),
                        "단위": field.get("unit_text"),
                        "조건/적용 범위": field.get("condition_text")
                        or field.get("applicability_scope"),
                        "PDF 근거 문구": field.get("evidence_quote"),
                        "대조 상태": field.get("comparison_status"),
                        "근거 ID": ", ".join(map(str, sources)),
                        "PDF 쪽": field.get("page_number"),
                        "PDF SHA256": field.get("sha256"),
                        "선택지 ID": field.get("option_id"),
                        "현재 연결 PDF": json.dumps(item.get("documents") or [], ensure_ascii=False),
                        "검증 세부": json.dumps(item.get("validation") or {}, ensure_ascii=False),
                    }
                )
            st.dataframe(display_rows[:1200], width="stretch", hide_index=True)
            review_payload = json.dumps(
                {
                    "run_id": selected_run_id,
                    "raw_api_rows": raw_items,
                    "canonical_offers": review_offers,
                    "uncovered_api_rows": uncovered_rows,
                    "field_rows": review_rows,
                },
                ensure_ascii=False,
                indent=2,
                default=str,
            ).encode("utf-8")
            st.download_button(
                "원본 API ↔ 파생 행 전체 대조 JSON 내려받기",
                review_payload,
                file_name=f"api_canonical_review_{selected_run_id[:12]}.json",
                mime="application/json",
                key="download_canonical_review_json",
            )
            csv_buffer = io.StringIO()
            csv_fields = list(display_rows[0].keys()) if display_rows else []
            writer = csv.DictWriter(csv_buffer, fieldnames=csv_fields, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(display_rows)
            st.download_button(
                "파생 행·필드 비교표 CSV 내려받기",
                csv_buffer.getvalue().encode("utf-8-sig"),
                file_name=f"api_canonical_review_{selected_run_id[:12]}.csv",
                mime="text/csv",
                key="download_canonical_review_csv",
                disabled=not bool(display_rows),
            )
        else:
            st.info(
                "이 실행에는 비교할 PDF 추출 메타데이터가 없습니다. PDF 다운로드·검증·파싱 상태를 아래 오류 목록에서 확인하세요."
            )
        duplicate_rows = [
            x
            for x in raw_items
            if x.get("exact_duplicate_count", 1) > 1
            or x.get("composite_duplicate_count", 1) > 1
            or x.get("composite_variant_count", 1) > 1
        ]
        st.markdown(f"#### 반복·값 변형이 있는 API 원본 행 ({len(duplicate_rows):,}행)")
        st.caption(
            "중복 진단은 원본 행을 제거하지 않습니다. houseSn은 PDF 페이지나 단지에 연결하는 키가 아닙니다."
        )
        if duplicate_rows:
            st.dataframe(
                [
                    {
                        "원본 행 번호": x.get("row_index"),
                        "공고 ID": x.get("pblanc_id"),
                        "houseSn": x.get("house_sn"),
                        "동일 JSON 반복 수": x.get("exact_duplicate_count"),
                        "같은 pblancId+houseSn 행 수": x.get("composite_duplicate_count"),
                        "같은 복합키의 서로 다른 값 조합 수": x.get("composite_variant_count"),
                        "전체 원본 JSON": json.dumps(x.get("row", {}), ensure_ascii=False),
                    }
                    for x in duplicate_rows[:1200]
                ],
                width="stretch",
                hide_index=True,
            )
            if len(duplicate_rows) > 1200:
                st.caption(
                    "화면에는 처음 1,200행만 표시합니다. 원본 API 행은 SQLite와 api_rows.jsonl에 모두 보존됩니다."
                )
        else:
            st.caption("이 실행에서는 반복 또는 값 변형으로 표시된 API 행이 없습니다.")
        page_inspections = registry.inspections_for_run(selected_run_id)
        st.markdown(f"#### 페이지별 조사 결과 ({len(page_inspections):,}개 URL/페이지)")
        if page_inspections:
            page_rows = []
            for item in page_inspections:
                info = item.get("report") or {}
                summary = info.get("summary") or {}
                page_rows.append(
                    {
                        "조사 페이지 URL": item.get("url"),
                        "제목": item.get("page_title"),
                        "상태": item.get("status"),
                        "첨부 후보 수": summary.get(
                            "attachment_candidates", summary.get("pdf_candidates")
                        ),
                        "정정 링크 후보 수": summary.get("correction_link_candidates"),
                        "Gemini가 고른 PDF 수": summary.get("gemini_notice_pdf_selections"),
                        "페이지 불확실성/오류": item.get("error") or info.get("uncertainty"),
                        "조사 요약": json.dumps(summary, ensure_ascii=False),
                    }
                )
            st.dataframe(page_rows, width="stretch", hide_index=True)
        else:
            st.caption("이 실행에는 저장된 페이지 조사 결과가 없습니다.")
        failed_downloads = [
            x
            for x in registry.downloads_for_run(selected_run_id)
            if x.get("status") not in {"valid_pdf", "reused_cached_pdf"}
        ]
        st.markdown(f"#### 다운로드 실패·미확인 ({len(failed_downloads):,}건)")
        if failed_downloads:
            st.dataframe(
                [
                    {
                        "공고 ID": x.get("pblanc_id"),
                        "파일명": x.get("file_name"),
                        "상태": x.get("status"),
                        "오류": x.get("error"),
                        "파일 URL": x.get("file_url"),
                        "발견 페이지": x.get("source_page_url"),
                        "근거": json.dumps(x.get("evidence") or {}, ensure_ascii=False),
                    }
                    for x in failed_downloads
                ],
                width="stretch",
                hide_index=True,
            )
        else:
            st.caption(
                "기록된 다운로드 실패는 없습니다. 첨부 후보가 발견되지 않은 경우는 아래 실행 문제 목록을 확인하세요."
            )
        issue_rows = registry.issues_for_run(selected_run_id)
        st.markdown(f"#### 파싱 누락·매핑·기타 실행 문제 ({len(issue_rows):,}건)")
        if issue_rows:
            st.dataframe(
                [
                    {
                        "심각도": x.get("severity"),
                        "상태": x.get("status"),
                        "대상 종류": x.get("entity_type"),
                        "대상 ID": x.get("entity_id"),
                        "문제 상세": json.dumps(x.get("details") or {}, ensure_ascii=False),
                    }
                    for x in issue_rows
                ],
                width="stretch",
                hide_index=True,
            )
        else:
            st.caption("SQLite에 기록된 실행 문제는 없습니다. 전체 감사 보고서도 함께 확인하세요.")


with search_tab:
    st.divider()
    st.subheader("조건 검색과 공고문 질의응답")
    st.caption("위에서 입력한 질문을 현재 결과에 적용합니다. 신청 방법·소득·서류는 PDF에서 찾습니다.")
    offer_by_id = {str(x["offer_id"]): x for x in filtered}
    offer_choices = list(offer_by_id)

    # 선택 목록에 표시할 주택 설명 구성
    def _offer_label(offer_id):
        item = offer_by_id.get(str(offer_id), {})
        pids = ", ".join(item.get("pblanc_ids", []))
        return f"{item.get('display_name') or '공고 조건'} · {pids} · {item.get('option_label') or item.get('operation')}"
    search_all_filtered = st.checkbox(
        "현재 필터 결과 전체 공고를 질의 대상으로 사용",
        value=True,
        help="기본값은 전체입니다. 지역·기간·보증금·월세 조건 중 선택한 조건만 적용된 결과 전체에서 답을 찾습니다.",
    )
    if search_all_filtered:
        selected_offer_ids = offer_choices
        st.caption(f"질의 대상: 검증된 현재 공고 조건 전체 {len(selected_offer_ids):,}개")
    else:
        selected_offer_ids = st.multiselect(
            "질의할 공고 조건",
            offer_choices,
            default=[],
            format_func=_offer_label,
            help="필터 결과 중 일부 공고만 골라 질문합니다. 한 공고에 여러 선택지가 있으면 각각 표시됩니다.",
        )
    selected_offers = [offer_by_id[x] for x in selected_offer_ids if x in offer_by_id]
    selected_pblanc_ids = sorted(
        {str(pid) for offer in selected_offers for pid in offer.get("pblanc_ids", []) if str(pid)}
    )
    with st.expander("공고별 근거 검색 설정", expanded=False):
        top_k_per_notice = st.slider(
            "공고마다 찾을 청크 수",
            min_value=1,
            max_value=4,
            value=2,
            help="질문 임베딩은 한 번 만들고, 각 공고 PDF 안에서 이 개수만큼 따로 찾습니다. 최종 Qwen 근거는 최대 12개이므로 공고 수가 많으면 공고마다 가져오는 개수를 자동으로 낮춥니다.",
        )
        use_distance_threshold = st.checkbox(
            "최대 Chroma 거리 점수 임계값 사용",
            value=False,
            help="기본은 꺼짐입니다. 점수는 확률이 아니며 질문·표현·모델에 따라 달라집니다. 검증한 뒤 사용하고, 임계값을 넘지 못하면 ‘검색 근거를 못 찾음’으로만 표시합니다.",
        )
        max_distance_input = st.number_input(
            "최대 거리 점수 (0~4, 낮을수록 가까움)",
            min_value=0.0,
            max_value=4.0,
            value=1.2,
            step=0.05,
            disabled=not use_distance_threshold,
            help="현재 임베딩은 정규화되어 있고 Chroma의 기본 L2 제곱 거리를 사용합니다. 모든 질문에 맞는 공통 임계값은 없으므로, 실제 PDF 질문 예시에서 오탐·누락을 확인해 조정하세요.",
        )
    max_distance_threshold = float(max_distance_input) if use_distance_threshold else None
    too_many_notices = len(selected_pblanc_ids) > 12
    if too_many_notices and question and route_question(question) == "rag":
        st.warning(
            f"공고문 비교 질문은 한 번에 최대 12개 공고를 근거와 함께 비교합니다. 현재 {len(selected_pblanc_ids)}개입니다. 시군구·기간·금액 조건을 더 좁히거나 일부 공고만 선택하세요."
        )
    if question and st.button(
        "답변 찾기",
        type="primary",
        disabled=not selected_offer_ids or (too_many_notices and route_question(question) == "rag"),
    ):
        route = route_question(question)
        if route == "structured" or plan.fields:
            st.info("선택한 공고의 조건별 값입니다. PDF와 API 원본값은 출처별로 표시합니다.")
            st.dataframe(
                structured_answers(selected_offers, plan.fields, now_kst),
                width="stretch",
                hide_index=True,
            )
        if route == "rag" and demo_mode:
            st.info("가상 공고 체험에서는 임베딩과 문서 검색을 실행하지 않습니다.")
        if route == "rag" and not demo_mode:
            notice_scopes = registry.current_documents_by_notice_for_offers(
                selected_run_id, selected_offer_ids
            )
            if not notice_scopes:
                st.warning(
                    "선택한 파생 행에 연결된 현재 PDF가 없습니다. 원본 API ↔ 파생 행 대조표에서 연결 상태를 확인하세요."
                )
            else:
                try:
                    effective_top_k = min(int(top_k_per_notice), max(1, 12 // len(notice_scopes)))
                    if effective_top_k != top_k_per_notice:
                        st.caption(
                            f"Qwen 근거 최대 12개에 맞춰 공고마다 {effective_top_k}개 청크를 가져옵니다."
                        )
                    backend_is_known = selected_chroma_backend in {"colab_l4", "windows_local"}
                    search_on_colab = selected_chroma_backend == "colab_l4" or (
                        not backend_is_known and bool(colab_url and colab_token)
                    )
                    with st.spinner("공고문 청크를 검색하고 있습니다…"):
                        if lite_mode and not search_on_colab:
                            st.warning("이 기록의 PC 색인은 python start.py --local-ai 로 앱을 실행한 뒤 검색할 수 있습니다.")
                            notice_results=[]
                        elif selected_chroma_backend == "colab_l4" and not (colab_url and colab_token):
                            st.error(
                                "선택한 데이터 시점의 Chroma는 Colab Drive에 있습니다. 해당 Colab 런타임을 켜고 현재 서비스 주소와 Bearer 토큰을 입력해야 그 색인을 검색할 수 있습니다. PC의 빈 색인으로 자동 전환하지 않았습니다."
                            )
                            notice_results = [
                                {
                                    **scope,
                                    "status": "index_unavailable",
                                    "best_distance": None,
                                    "max_distance": max_distance_threshold,
                                    "distance_rule": (
                                        "threshold_disabled"
                                        if max_distance_threshold is None
                                        else "normalized_embedding_l2_squared"
                                    ),
                                    "hits": [],
                                }
                                for scope in notice_scopes
                            ]
                        elif search_on_colab:
                            notice_results = search_remote_colab_by_notice(
                                question,
                                colab_url,
                                colab_token,
                                notice_scopes,
                                top_k_per_notice=effective_top_k,
                                max_distance=max_distance_threshold,
                            )
                        else:
                            notice_results = search_chroma_by_notice(
                                question,
                                str(root / "chroma"),
                                notice_scopes,
                                top_k_per_notice=effective_top_k,
                                max_distance=max_distance_threshold,
                            )
                    coverage = []
                    hits = []
                    per_notice_budget = max(1, 12 // max(1, len(notice_results)))
                    for result in notice_results:
                        coverage.append(
                            {
                                k: result.get(k)
                                for k in (
                                    "pblanc_id",
                                    "display_name",
                                    "status",
                                    "best_distance",
                                    "max_distance",
                                    "distance_rule",
                                )
                            }
                        )
                        doc_limit = min(effective_top_k, per_notice_budget)
                        for hit in result.get("hits", [])[:doc_limit]:
                            meta = hit.get("metadata", {})
                            doc = registry.document_for_id(meta.get("document_id", "")) or {}
                            hit["file_name"] = (
                                doc.get("file_name")
                                or Path(doc.get("file_path", "")).name
                                or "파일명 미확인"
                            )
                            hit["pblanc_id"] = result.get("pblanc_id")
                            hit["display_name"] = result.get("display_name")
                            meta["file_name"] = hit["file_name"]
                            hits.append(hit)
                    status_labels = {
                        "candidate_chunks_found": "유사 청크 후보 발견",
                        "no_match_over_threshold": "임계값 이내 후보 없음",
                        "no_chunks_indexed": "검색 색인 청크 없음",
                        "no_current_pdf_mapping": "현재 공고 PDF 연결 없음",
                        "no_candidate_chunks": "검색 후보를 확인하지 못함",
                        "index_unavailable": "검색 색인을 열 수 없음",
                        "search_failed": "검색 오류",
                    }
                    st.dataframe(
                        [
                            {
                                "공고 ID": item.get("pblanc_id"),
                                "공고명": item.get("display_name"),
                                "공고별 검색 상태": status_labels.get(
                                    item.get("status"), item.get("status")
                                ),
                                "가장 가까운 거리": item.get("best_distance"),
                                "사용한 최대 거리": (
                                    item.get("max_distance")
                                    if item.get("max_distance") is not None
                                    else "사용 안 함"
                                ),
                                "거리 해석": item.get("distance_rule"),
                            }
                            for item in coverage
                        ],
                        width="stretch",
                        hide_index=True,
                    )
                    if any(r.get("status") == "search_failed" for r in notice_results):
                        st.warning(
                            "일부 공고의 검색에 실패했습니다. 색인 경로와 버전을 확인한 뒤 저장된 PDF로 색인을 갱신하세요."
                        )
                    if colab_url and colab_token and hits:
                        try:
                            answer = answer_remote_colab(
                                question, colab_url, colab_token, hits, notice_coverage=coverage
                            )
                        except Exception as exc:
                            answer = {}
                            st.warning(
                                f"Qwen 응답을 받지 못했습니다. 아래 검색 근거를 확인하세요. ({type(exc).__name__})"
                            )
                        if answer:
                            st.text(answer["answer"])
                            st.caption(
                                "Qwen이 선택하고 원문과 대조한 인용입니다. 아래에는 인용하지 않은 검색 후보도 표시합니다."
                            )
                        if answer.get("context_trimmed"):
                            st.warning(
                                "질문 대상 공고가 많거나 근거가 길어 Qwen 입력 한도에 맞게 일부 청크 문장을 줄여 보냈습니다. 중요한 세부사항은 표시된 PDF 쪽수를 열어 원문을 확인하세요."
                            )
                        st.caption(
                            "Qwen은 공고별 검색 상태와 PDF 근거를 함께 받았습니다. ‘근거 없음’은 현재 검색에서 찾지 못했다는 뜻이며, 공고문 원문에 절대 없다는 확정은 아닙니다."
                        )
                    else:
                        if not hits:
                            st.info(
                                "임계값을 통과한 근거 청크가 없습니다. 공고별 상태를 보고 원문 연결·파싱을 확인하세요."
                            )
                        else:
                            st.info(
                                "Colab L4 주소를 연결하면 공고별 검색 상태와 근거를 Qwen에 전달해 답변합니다. 지금은 찾은 근거만 표시합니다."
                            )
                    if hits:
                        st.download_button(
                            "검색 근거 JSON 저장",
                            json.dumps(
                                {"question": question, "coverage": coverage, "hits": hits},
                                ensure_ascii=False,
                                indent=2,
                            ).encode("utf-8"),
                            file_name="search_evidence.json",
                            mime="application/json",
                            on_click="ignore",
                        )
                    for hit in hits:
                        meta = hit.get("metadata", {})
                        st.markdown(
                            f"**{hit.get('pblanc_id')} · {hit.get('display_name')} · {hit.get('file_name','파일명 미확인')} · PDF {meta.get('page_number','?')}쪽 · 청크 {meta.get('chunk_index','?')} · 거리 {hit.get('distance')}**"
                        )
                        st.text(hit.get("text", ""))
                except Exception as exc:
                    st.error(f"문서 검색/답변 실패: {type(exc).__name__}: {exc}")


with data_tab:
    st.divider()
    st.subheader("실행 점검·과거 자료")
    last = st.session_state.get("last_pipeline_result")
    if last:
        st.json(last)
    if (bool(selected_audit_report) if cloud_mode else selected_audit_path.exists()):
        st.caption(f"선택한 데이터 시점의 감사 보고서: {selected_audit_path}")
        st.download_button(
            "선택한 실행의 감사 보고서 다운로드",
            json.dumps(selected_audit_report,ensure_ascii=False).encode() if cloud_mode else selected_audit_path.read_bytes(),
            file_name=f"audit_report_{selected_run_id[:12]}.json",
            mime="application/json",
            key=f"selected_audit_download_{selected_run_id}",
        )
    else:
        st.caption(
            "선택한 과거 실행의 별도 감사 JSON은 없습니다. SQLite 안의 원본 행·대조·오류 기록은 그대로 조회할 수 있습니다."
        )
    with st.expander("저장된 공고 수명주기 보기"):
        st.dataframe(
            [
                {
                    **{
                        k: item.get(k)
                        for k in (
                            "pblanc_id",
                            "display_name",
                            "begin_date",
                            "end_date",
                            "last_seen_at",
                            "last_seen_run",
                        )
                    },
                    "상태": item.get("effective_lifecycle_status", item.get("lifecycle_status")),
                }
                for item in registry.list_lifecycle(include_archived=True)
            ],
            width="stretch",
            hide_index=True,
        )
    st.caption(
        "보관·종료는 별도 폴더로 복사하는 과정이 아닙니다. 기존 SQLite 실행기록과 PDF/Chroma는 지정한 저장 폴더에 그대로 두고 상태만 표시합니다."
    )

