"""화면 실행과 Colab 작업을 따로 표시합니다. 기록에는 인자, 질문, 인증 정보를 넣지 않습니다."""
from contextlib import contextmanager
from pathlib import Path
import sys
import time

import streamlit as st
from error_location import error_location


class ScreenProgress:
    def __init__(self, total):
        self.file = Path(sys._getframe(1).f_code.co_filename).resolve()
        st.session_state["screen_runs"] = st.session_state.get("screen_runs", 0) + 1
        self.run = st.session_state["screen_runs"]
        print(f"\n[화면 {self.run}회] {self.file}", flush=True)
        self.total = total
        self.begin = time.perf_counter()
        self.rows = []
        self.failed = False
        self.bar = st.empty()
        self.route = st.empty()
        self.visited = []
        self.waiting = st.empty()
        with st.expander("실행 순서와 코드 위치 · 이번 화면과 직전 화면"):
            st.caption("시간은 화면 실행 후 경과 시간입니다. 파일 옆 숫자는 단계를 시작하는 줄입니다. PC 캐시는 같은 세션에서 이미 받은 값입니다.")
            self.log = st.empty()
            if st.session_state.get("last_trace"):
                st.caption("직전 화면")
                st.code(st.session_state["last_trace"], language=None)

    def record(self, text):
        self.rows.append(f"{time.perf_counter() - self.begin:6.2f}초  {text}")
        self.log.code("\n".join(self.rows[-80:]), language=None)

    def at(self, code, following, *, caller=None):
        caller = caller or sys._getframe(1)
        site = f"{Path(caller.f_code.co_filename).name}:{caller.f_lineno}"
        print(f"[화면 {self.run}회] {site} → {code} → 다음 예정 {following}", flush=True)
        self.visited.append(code.split(" → ")[-1])
        self.route.caption(f"호출 {site} → 현재 {code} → 다음 예정 {following}")
        self.record(f"{site} → {code}")

    def step(self, number, label, code, following="화면 표시"):
        caller = sys._getframe(1)
        title = f"화면 {number}/{self.total} · {label}"
        self.bar.progress((number - 1) / self.total, text=title)
        self.at(code, following, caller=caller)

    @contextmanager
    def wait(self, label, following=None):
        frame = sys._getframe(1)
        while frame and Path(frame.f_code.co_filename).name not in {"notice_pipeline_app.py","data_view.py","notice_review.py","filter_debug.py"}:
            frame = frame.f_back
        site = f"{Path(frame.f_code.co_filename).name}:{frame.f_lineno}" if frame else "PC 화면"
        del frame
        self.record("호출 위치 · " + site)
        self.record("요청  " + label)
        try:
            with self.waiting.container():
                st.caption(f"호출 {site} → 현재 {label} → 다음 예정 {following or '응답 후 호출 위치로 복귀'}")
                with st.spinner(label + " · 응답 대기 중", show_time=False):
                    yield
        except Exception as exc:
            self.record(error_location(exc))
            self.failed = True
            self.record("실패  " + label)
            self.bar.warning("확인 필요 · " + label)
            raise
        else:
            self.record("응답  " + label)
        finally:
            self.waiting.empty()

    def finish(self, label="화면 준비 완료", *, error=False, idle=False):
        text = f"{label} · {time.perf_counter() - self.begin:.2f}초"
        if error or self.failed:
            self.bar.warning("확인 필요 · " + text)
        elif idle:
            self.bar.caption(text)
        else:
            self.bar.progress(1.0, text=text)
        self.route.caption("이번 화면에서 거친 단계 · " + " → ".join(self.visited))
        self.record(text)
        st.session_state["last_trace"] = "\n".join(self.rows[-80:])


# Colab이 보낸 stage를 보고 읽을 코드 위치를 찾습니다. PC가 진행률을 추측하지 않습니다.
STAGES = {
    "api": ("마이홈 조회", "myhome_api.py → fetch_myhome_api"),
    "register": ("원본 보존", "notice_pipeline.py → run_pipeline → save_api_rows"),
    "urls": ("공고 주소 정리", "notice_pipeline.py → run_pipeline"),
    "pages": ("공고 페이지 확인", "notice_pipeline.py → run_pipeline · pages"),
    "downloads": ("첨부파일 확인", "notice_pipeline.py → run_pipeline · downloads"),
    "parsing": ("PDF 분석 또는 재사용", "notice_pipeline.py → run_pipeline · parsing"),
    "metadata": ("검색 행 정리", "notice_pipeline.py → run_pipeline · metadata"),
    "indexing": ("Chroma 색인 확인", "notice_pipeline.py → run_pipeline · indexing"),
    "complete": ("실행 결과 정리", "notice_pipeline.py → run_pipeline · complete"),
}


def code_step(point):
    """직전·현재는 실제로 받은 보고입니다. 다음은 분기에 따라 달라지는 안내입니다."""
    stage, phase, step_name, source = point
    if step_name:
        next_code = {"HTML 조회": "현재본 확인 또는 브라우저 보완",
                     "현재본 확인": "정정 공고 재조회 또는 PDF 링크 확인",
                     "PDF 후보 선택": "PDF 직접 요청 또는 브라우저 보완",
                     "PDF 직접 요청": "응답 확인 또는 브라우저 보완",
                     "PDF 응답 검사": "다음 PDF 또는 첨부 저장·브라우저 보완",
                     "브라우저 보완": "Playwright로 페이지 재확인",
                     "build_pdf_search_offers": "추가 대조 또는 build_review_offers",
                     "review_with_gemini": "build_review_offers",
                     "build_review_offers": "search_offers에 합치기",
                     "search_offers": "다음 공고 묶음 또는 save_canonical_offers",
                     "save_canonical_offers": "색인 대상 페이지 선택"}
        return source + " → " + step_name, next_code.get(step_name, "다음 공고")
    if stage == "api":
        if phase == "request":
            return source + " → read_page", "수신 성공 시 unpack_api_payload"
        if phase == "received":
            return source + " → api_rows.extend", "다음 쪽 요청 또는 validate_api_rows"
        if phase in ("complete", "reuse"):
            return source, "원본이 있으면 run_pipeline → save_api_rows"
        if phase == "error":
            return source, "오류 표시 후 종료"
        return source, "다음 쪽 확인 또는 전체 건수 검증"
    if stage == "parsing":
        steps = {
            "open": ("cached_pages", "저장본 확인 또는 parse_pdf_with_gemini"),
            "cache": ("캐시 확인", "누락 쪽 분리 또는 재사용"),
            "prepare": ("페이지 분리", "generate_content"),
            "request": ("generate_content", "응답 성공 시 JSON 검증"),
            "validate": ("응답 수신", "valid_structured_page → 캐시 저장 또는 실패 처리"),
            "writing": ("_atomic_write", "저장 결과 확인"),
            "sqlite": ("SQLite 반영", "페이지 확인 또는 replace_pdf_facts"),
            "facts": ("replace_pdf_facts", "색인 가능 여부 검사"),
            "finished": ("검사 종료", "다음 PDF 또는 정정 공고 확인"),
            "reuse": ("저장본 재사용", "SQLite 대조"),
        }
        name, following = steps.get(phase, (phase or "PDF 확인", "다음 쪽, SQLite 반영 또는 중지"))
        return source + " → " + name, following
    following = {"register":"group_notices", "urls":"공고 페이지 확인", "pages":"다음 페이지 또는 첨부 검사",
                 "downloads":"다음 첨부 또는 PDF 파싱", "metadata":"검색 행 정리 또는 색인 검사",
                 "indexing":"다음 문서 또는 실행 결과 저장", "complete":"DriveStorage.backup"}
    return source + " · " + STAGES.get(stage, (stage, ""))[0], following.get(stage, "다음 보고 대기")


def show_history_details(current):
    history = current.get("history") or {}
    path = current.get("code_path") or []
    if path:
        with st.expander("Colab에서 실제로 거친 코드 · 최근 40곳"):
            st.caption("위에서 아래 순서입니다. 같은 위치에서 연속으로 보낸 보고는 하나만 표시합니다.")
            st.code("\n".join(f"{i:02}  {code_step(p)[0]}" for i,p in enumerate(path,1)), language=None)
    if not history:
        return
    with st.expander("마이홈 API · PDF 파싱 세부 기록"):
        st.caption("이번 Colab 작업의 종류별 최근 50건입니다. 위가 최신입니다. 다음 작업 또는 런타임 종료 전까지 볼 수 있습니다.")
        for stage, title in (("api", "마이홈 API"), ("parsing", "PDF 파싱")):
            entries = history.get(stage)
            if not entries:
                continue
            st.markdown(f"**{title}**")
            lines = []
            for e in reversed(entries):
                row = {"경과(초)": e["seconds"], "진행 내용": e["message"]}
                if stage == "api":
                    row.update({"목록 쪽": e.get("page"), "수신 행": e.get("received"),
                                "누적 행": e["rows"], "전체 행": e.get("reported"), "공고 수": e.get("notices")})
                else:
                    row.update({"파일": e["file"], "PDF 쪽": e.get("page"), "총 쪽": e["pages"],
                                "확인": e["ready"], "재사용": e["reused"], "실패": e["failed"],
                                "누적 요청 시도": e["attempts"]})
                lines.append({**row, "코드 위치": e["source"]})
            st.dataframe(lines, hide_index=True, width="stretch", height=min(335, 40 + len(lines)*36))


def show_api(detail):
    if detail["phase"] == "reuse":
        return
    total, rows = detail["reported"], detail["rows"]
    if total and total > 0:
        st.progress(min(1.0, rows / total), text=f"원본 {rows:,} / {total:,}행 수신 · 공고 {detail['notices']:,}개")
    else:
        st.caption(f"원본 {rows:,}행 수신 · 공고 {detail['notices']:,}개 · 전체 행 수 미확인")
    amount = "응답 전" if detail["received"] is None else f"{detail['received']:,}행 수신"
    st.caption(f"마이홈 {detail['page']}쪽 · 요청 크기 {detail['batch']}행 · {amount}")


def show_pdf(d):
    ids = ", ".join(d["notice_ids"]) or "미확인"
    st.text(f"파일 {d['doc']}/{d['docs']} · {d['file']}\n공고 ID {ids}")
    page = f" · 현재 {d['page']}쪽" if d.get("page") else ""
    st.progress(min(1.0, d["ready"] / max(1, d["pages"])),
                text=f"이 파일에서 확인한 페이지 {d['ready']}/{d['pages']}쪽{page}")
    st.caption(f"이 파일 · 재사용 {d['reused']}쪽 · 분석 실패 {d['failed']}쪽 · "
               f"한도 보류 {d['deferred']}쪽 · 생략 {d['skipped']}쪽 · 캐시 저장 오류 {d['cache_errors']}쪽")
    st.caption(f"이번 작업 전체 · PDF 페이지 Gemini 요청 시도 {d['attempts']}회")


def show_colab_stage(current):
    event = current.get("event") or {}
    stage = event.get("stage")
    label, code = STAGES.get(stage, ("준비", "notice_cloud.py → Cloud.run"))
    done, total = event.get("current") or 0, event.get("total") or 0
    if current.get("saving"):
        label, code, total = "Drive 백업", "drive_storage.py → DriveStorage.backup", 0
    if current.get("stop_requested") and not current.get("saving"):
        label = "중지 요청 접수 · " + label
    detail = event.get("detail") if not current.get("saving") else None
    title = f"Colab · {label} · {code}"
    if detail and stage in ("api", "parsing"):
        st.status(f"Colab · {label} · {event['message']}", state="running")
        if stage == "api":
            show_api(detail)
        else:
            show_pdf(detail)
        st.caption("마지막 보고 위치 · " + detail["source"])
    elif total > 1 and stage in {"api", "pages", "downloads", "parsing", "indexing", "metadata"}:
        # parsing은 문서당 1000으로 환산한 값도 오므로 건수로 표시하지 않습니다.
        ratio = min(1.0, max(0.0, done / total))
        count = f"{ratio:.0%}" if stage == "parsing" else f"{done:,}/{total:,}"
        st.progress(ratio, text=f"{title} · 단계 진행 {count}")
    else:
        st.status(title + " · 처리 중", state="running")
    if not detail and not current.get("saving") and event.get("message"):
        st.text(str(event["message"])[:400])
    path = current.get("code_path") or []
    if path:
        before = code_step(path[-2])[0] if len(path)>1 else "notice_cloud.py · Cloud.run"
        now, following = code_step(path[-1])
        if current.get("saving"):
            before, now, following = now, "drive_storage.py → DriveStorage.backup", "백업 결과 표시"
        elif current.get("stop_requested"):
            following = "진행 중 요청 정리 후 중지 및 백업"
        st.caption(f"직전 보고 · {before}  \n현재 보고 · {now}  \n다음 예정 · {following}")
    if "since_event" in current:
        st.caption(f"작업 시작 후 {current['elapsed']:.0f}초 · 마지막 진행 보고 후 {current['since_event']:.0f}초")
        if current["since_event"] >= 30:
            st.caption("Colab 상태 조회는 정상입니다. 새 진행 보고를 기다리고 있습니다. 같은 작업을 다시 시작하지 마세요.")
    st.caption(f"상태 수신 {time.strftime('%H:%M:%S')} · 약 3초마다 확인 · 전체 Gemini 사용 기록 {current.get('api_calls', 0)}회")
