"""공고 검토에 필요한 정보를 구성합니다."""
from __future__ import annotations
import json
import re

# 관리자가 입력한 페이지 범위 해석
def parse_pages(spec, count):
    spec = spec.strip()
    if spec == "*":
        return list(range(1, count + 1))
    if not spec:
        return []
    pages = set()
    for part in spec.split(","):
        matched = re.fullmatch(r"(\d{1,6})(?:\s*-\s*(\d{1,6}))?", part.strip())
        if not matched:
            raise ValueError("쪽은 1-4,7 형식으로 입력하세요.")
        a, b = int(matched[1]), int(matched[2] or matched[1])
        if not 1 <= a <= b <= count:
            raise ValueError(f"PDF 범위(1~{count}쪽)를 벗어났습니다.")
        pages.update(range(a, b + 1))
    return sorted(pages)

# 관리자 검토 결정과 사유 기록
def save_review(registry, run_id, pid, action, specs, reason):
    if action not in ("replace", "partial", "cancel", "reset") or not reason.strip():
        raise ValueError("판정과 확인 근거를 입력하세요.")
    files = [m for m in registry.mappings_for_run(run_id) if str(m["pblanc_id"]) == pid]
    sizes = {m["sha256"]: int(m["page_count"]) for m in files}
    if not sizes or not set(specs).issubset(sizes):
        raise ValueError("선택한 실행의 PDF를 확인하세요.")
    pages = {}
    if action in {"replace", "partial"}:
        if any(m["link_status"] != "confirmed" for m in files):
            raise ValueError("공고 ID 연결이 불분명한 문서에는 쪽 승인을 적용할 수 없습니다.")
        for digest, count in sizes.items():
            chosen = parse_pages(specs.get(digest, ""), count)
            if chosen:
                pages[digest] = chosen
        if action == "replace" and (
            len(pages) != 1 or any(len(v) != sizes[k] for k, v in pages.items())
        ):
            raise ValueError("현재본 지정은 PDF 하나에만 *를 입력하세요.")
        if action == "partial" and len(pages) < 2:
            raise ValueError("부분 정정은 원본·정정본 두 문서 이상의 유효 쪽을 지정하세요.")
    record = {"sizes": sizes, "pages": pages, "reason": reason.strip(), "action": action}
    with registry.connect() as db:
        db.execute(
            "INSERT INTO page_review(run_id,pblanc_id,decision_json) VALUES(?,?,?)",
            (run_id, pid, json.dumps(record, ensure_ascii=False)),
        )

# 파일 해시와 적용 범위를 검증한 뒤 검토 결과 반영
def apply_reviews(registry, run_id, report, blocked, correction_pids):
    with registry.connect() as db:
        latest = {
            r["pblanc_id"]: json.loads(r["decision_json"])
            for r in db.execute("SELECT * FROM page_review ORDER BY revision")
        }
    files = report["mappings"]
    cancelled = set()
    report["manual_reviews"] = {}
    for pid, review in latest.items():
        group = [m for m in files if str(m["pblancId"]) == pid and m.get("role")]
        action = review["action"]
        if not group or action == "reset":
            continue
        pages = review["pages"]
        checks = report["page_count_checks"]
        sizes = {m["sha256"]: checks.get(m["document_id"], {}).get("pdf_page_count") for m in group}
        changed = review["sizes"] != sizes
        if action == "cancel" and not changed:
            cancelled.add(pid)
        else:
            correction_files = {m["sha256"] for m in group if m["role"] == "correction_notice"}
            changed = (
                changed
                or pid in blocked
                or any(m["link_status"] != "confirmed" for m in group)
                or any(not checks.get("sha256:" + d, {}).get("index_eligible") for d in pages)
                or (
                    (pid in correction_pids or correction_files)
                    and not (correction_files & pages.keys())
                )
            )
        if changed:
            issue = {
                "entity_type": "stale_review",
                "entity_id": pid,
                "reason": "PDF 목록·연결·파싱 상태 또는 정정 관계가 달라져 이전 승인을 보류했습니다.",
            }
            report["issues"].append(issue)
            registry.add_issue(run_id, "stale_review", pid, issue, severity="warning")
        report["manual_reviews"][pid] = {
            "action": action,
            "applied": not changed,
            "reason": review["reason"],
        }
        for m in group:
            digest = m["sha256"]
            m["current_status"] = (
                "review" if changed else ("current" if digest in pages else "historical")
            )
            if not changed and digest in pages:
                m["allowed_pages"] = pages[digest]
                m["revision_scope"] = action
            m["manual_review"] = report["manual_reviews"][pid]
            registry.save_mapping(
                run_id,
                pid,
                digest,
                m["role"],
                m["revision_type"],
                m["revision_scope"],
                m["current_status"],
                m["link_status"],
                m,
            )
    return cancelled

# 공고 검토 입력 화면 구성
def review_controls(st, registry, run_id):
    with st.expander("정정본 확인 · 유효한 PDF 쪽 지정"):
        st.caption(
            "확인한 범위만 다음 복구·갱신부터 적용합니다. 이전 조회 기록은 그대로 남습니다. 파일 구성이 바뀌면 승인을 보류합니다."
        )
        if not st.checkbox("정정 검토 열기", key="open_review_" + run_id):
            return
        files = registry.mappings_for_run(run_id)
        pids = sorted(set(m["pblanc_id"] for m in files))
        if not pids:
            st.info("이 실행에 연결된 PDF가 없습니다.")
            return
        pid = st.selectbox("검토 공고 ID", pids, key="review_pid_" + run_id)
        current=registry.last_review(pid)
        if current:
            st.write("마지막 검토 기록", json.loads(current["decision_json"]))
        names = {
            "replace": "한 파일을 현재본으로 지정",
            "partial": "원본과 정정본의 유효 쪽 지정",
            "cancel": "취소 공고로 제외",
            "reset": "수동 판정 해제",
        }
        with st.form("review_" + run_id + pid):
            action = st.selectbox("판정", list(names), format_func=names.get)
            st.caption(
                "전부 포함은 *, 일부는 1-4,7 형식입니다. 빈칸은 제외합니다. 취소·해제는 쪽 입력을 무시합니다."
            )
            specs = {}
            for m in files:
                if m["pblanc_id"] != pid or m["sha256"] in specs:
                    continue
                st.text(f'{m["file_name"]} · {m["role"]} · {m["current_status"]}\n{m["file_path"]}')
                specs[m["sha256"]] = st.text_input(
                    f'유효 쪽 (총 {m["page_count"]}쪽) · {m["sha256"][:12]}',
                    key=run_id + pid + m["sha256"],
                )
            reason = st.text_input("판정 근거와 원문 위치")
            if st.form_submit_button("검토 기록 저장"):
                try:
                    if hasattr(registry,"save_remote_review"):
                        registry.save_remote_review(run_id,pid,action,specs,reason)
                    else:
                        save_review(registry, run_id, pid, action, specs, reason)
                except (RuntimeError,ValueError) as exc:
                    st.error(str(exc))
                else:
                    st.success(
                        "저장했습니다. 위에서 같은 실행을 복구하고 새 데이터 시점을 확인하세요. 처음 적용할 때는 색인 갱신도 선택하세요."
                    )
