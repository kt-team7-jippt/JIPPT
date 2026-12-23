"""SQLite에 실행 이력과 공고, 문서, 페이지 정보를 기록하고 조회합니다."""
from __future__ import annotations
from notice_json import stable_json as _json
import hashlib
import json
import re
import sqlite3
import uuid
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from notice_offers import UI_FILTER_API_FIELDS, UI_FILTER_FIELD_ALIASES, ui_filter_key
class VerifiedAttachmentCache(dict):
    """사용할 때 첨부파일을 검증하는 저장소"""

    # 첨부파일 조회에 필요한 상태 초기화
    def __init__(self, entries):
        super().__init__(entries)
        self._verified = {}

    # 저장된 첨부파일을 확인하고 반환
    def get(self, key, default=None):
        if key not in self._verified:
            item = super().get(key)
            intact = False
            if item:
                try:
                    digest = hashlib.sha256()
                    with Path(item["file_path"]).open("rb") as stream:
                        for block in iter(lambda: stream.read(1024 * 1024), b""):
                            digest.update(block)
                    intact = digest.hexdigest() == str(item["sha256"])
                except (OSError, KeyError, TypeError):
                    pass
            self._verified[key] = item if intact else None
        return self._verified[key] or default

# 값을 비교용 문자열로 정리
def _text(value: Any) -> str | None:
    if value is None:
        return None
    value = str(value).strip()
    return value if value else None

# 정수로 변환 가능한 값 확인
def _int_value(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    raw = re.sub(r"[,\s원₩]", "", str(value).strip())
    if not raw:
        return None
    try:
        return int(float(raw))
    except (TypeError, ValueError, OverflowError):
        return None

# 날짜 표현 표준화
def _date_value(value: Any) -> str | None:
    if value is None:
        return None
    raw = re.sub(r"[^0-9]", "", str(value))
    if len(raw) >= 8:
        candidate = raw[:8]
        try:
            return datetime.strptime(candidate, "%Y%m%d").date().isoformat()
        except ValueError:
            return None
    return None
PDF_FILTER_FIELD_ALIASES = dict(UI_FILTER_FIELD_ALIASES)

# PDF 금액 범위를 만원 단위로 변환
def _pdf_money_interval_manwon(value: Any, unit: Any = None) -> tuple[float, float] | None:
    raw = str(value or "").strip()
    unit_text = str(unit or "").strip()
    if not raw:
        return None
    range_parts = re.split(r"\s*(?:~|～|∼|부터\s*~?\s*|–|—)\s*", raw)
    if len(range_parts) > 2:
        return None
    parts = range_parts if len(range_parts) == 2 else [raw]

    # 금액 한 개의 단위 해석
    def amount(text: str) -> float | None:
        text = text.strip()
        text = re.sub(r"\s+", "", text)
        explicit_unit = re.sub(r"\s+", "", unit_text)
        if not re.search(r"억|만|원", text) and explicit_unit:
            text += explicit_unit
        if not re.fullmatch(r"[0-9][0-9.,천백십억만]*원?", text) or not re.search(
            r"[억만]|원$", text
        ):
            return None
        # 같은 칸에 적힌 보증금과 월세를 합산하지 않습니다.
        if text.count("억") > 1 or text.count("만") > 1 or re.search(r"만.*억", text):
            return None
        from notice_money import amount_won
        try:
            return amount_won(text) / 10000
        except ValueError:
            return None
    parsed = [amount(part) for part in parts]
    if any(v is None for v in parsed):
        return None
    return (min(parsed), max(parsed)) if len(parsed) == 2 else (parsed[0], parsed[0])
class _RegistryConnection(sqlite3.Connection):
    """사용 후 연결을 닫는 SQLite 연결 객체"""

    # DB 작업 종료 시 연결 정리
    def __exit__(self, *exc):
        try:
            return super().__exit__(*exc)
        finally:
            self.close()

# 한국 시간 기준 오늘 날짜 계산
def _korea_today():
    # 마감일은 한국 날짜로 판단하고 감사 시각은 협정 세계시로 기록합니다.
    return datetime.now(timezone(timedelta(hours=9))).date().isoformat()

# 페이지 구조와 필수 값 검증
def valid_structured_page(page, number):
    if (
        not isinstance(page, dict)
        or page.get("page_number") != number
        or not isinstance(page.get("elements"), list)
    ):
        return False
    if not isinstance(page.get("page_notes", []), list):
        return False
    for element in page["elements"]:
        if not isinstance(element, dict) or element.get("source_page", number) != number:
            return False
        for key in ("options", "facts", "rows", "nodes", "edges"):
            parts = element.get(key, [])
            if not isinstance(parts, list) or any(not isinstance(v, dict) for v in parts):
                return False
        for key in ("notes", "conditions", "uncertainties", "items", "columns", "column_paths"):
            if key in element and not isinstance(element[key], list):
                return False
        for row in element.get("rows", []):
            if not isinstance(row.get("cells", []), list):
                return False
        for opt in element.get("options", []):
            if not isinstance(opt.get("facts", []), list) or not all(
                isinstance(x, dict) for x in opt.get("facts", [])
            ):
                return False
    return True

# 저장된 페이지 묶음 검증
def _valid_saved_pages(rows, parser_name=""):
    result = {}
    for number, raw in rows:
        try:
            page = json.loads(raw)
            if valid_structured_page(page, number) or (
                parser_name != "gemini_structured_page_v1"
                and isinstance(page, dict)
                and page.get("page_number") == number
                and "elements" not in page
                and isinstance(page.get("text"), str)
            ):
                result[number] = page
        except (ValueError, TypeError):
            continue
    return result

# API 원본과 통합 공급조건에서 지역·유형·날짜를 같은 기준으로 읽기
def _location_and_dates(filters):
    region = _text(filters.get("brtcNm"))
    district = _text(filters.get("signguNm"))
    house_type = _text(filters.get("houseTyNm"))
    supply_type = _text(filters.get("suplyTyNm"))
    date_start = _date_value(filters.get("date_start"))
    date_end = _date_value(filters.get("date_end"))
    return region, district, house_type, supply_type, date_start, date_end

# 만원 단위 검색 조건과 원본 API의 금액 단위를 구분해 읽기
def _money_filters(filters):
    min_deposit = _int_value(filters.get("min_deposit_manwon"))
    max_deposit = _int_value(filters.get("max_deposit_manwon"))
    min_rent = _int_value(filters.get("min_monthly_rent_manwon"))
    max_rent = _int_value(filters.get("max_monthly_rent_manwon"))
    api_unit = str(filters.get("api_amount_unit") or "원")
    return min_deposit, max_deposit, min_rent, max_rent, api_unit

class NoticeRegistry:
    """실행 이력과 공고 자료를 관리하는 SQLite 저장소"""

    # SQLite 파일 경로와 테이블 준비
    def __init__(self, path: str | Path = "run_output/notice_registry.sqlite3"):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    # SQLite 연결 열기
    def connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(self.path, timeout=30, factory=_RegistryConnection)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA foreign_keys=ON")
        # 드라이브 동기화를 위해 부속 파일 대신 단일 DB 파일을 사용합니다.
        con.execute("PRAGMA journal_mode=DELETE")
        con.execute("PRAGMA synchronous=FULL")
        return con

    # 기본 테이블과 이전 버전 호환 구조 준비
    def _initialize(self) -> None:
        schema = Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")
        with self.connect() as con:
            con.executescript(schema)

    def backup_to(self, target):
        from contextlib import closing
        with self.connect() as src, closing(sqlite3.connect(target)) as dest:
            src.backup(dest, pages=512)
            if dest.execute("PRAGMA quick_check").fetchone()[0]!="ok":
                raise RuntimeError("SQLite 백업 검사 실패")

    def last_review(self, pid):
        with self.connect() as db:
            row=db.execute("SELECT * FROM page_review WHERE pblanc_id=? ORDER BY revision DESC LIMIT 1",(pid,)).fetchone()
            return dict(row) if row else None

    # 새 실행 기록 생성 및 이전 중단 상태 정리
    def start_run(
        self,
        run_id: str,
        request_params: dict | None = None,
        reported_total: int | None = None,
        fetched_rows: int = 0,
    ) -> None:
        with self.connect() as con:
            # 중단된 실행의 행을 보존하고 새 실행 전에 상태를 표시합니다.
            con.execute(
                """UPDATE api_run SET status='interrupted',
                summary_json=? WHERE status='started'""",
                (_json({"reason": "이번 실행을 마무리하기 전에 다음 실행이 시작됐습니다."}),),
            )
            con.execute(
                """INSERT OR REPLACE INTO api_run
                (run_id,created_at,request_params_json,reported_total,fetched_rows,status,summary_json)
                VALUES(?,?,?,?,?,'started','{}')""",
                (
                    run_id,
                    datetime.now(timezone.utc).isoformat(),
                    _json(request_params or {}),
                    reported_total,
                    fetched_rows,
                ),
            )

    # Gemini 요청별 사용량 저장
    def save_gemini_usage(self, run_id: str, item: dict) -> str:
        request_id = str(item.get("request_id") or "").strip()
        if item.get("usage_id"):
            usage_id = str(item["usage_id"])
        elif request_id:
            # 요청 ID로 실시간 기록과 최종 보고의 중복 집계를 막습니다.
            stable_key = f"{run_id}|{request_id}|{item.get('operation')}"
            usage_id = "gusage:" + hashlib.sha256(stable_key.encode()).hexdigest()[:24]
        else:
            # 요청 ID가 없는 응답은 각각 별도의 사건으로 기록합니다.
            usage_id = "gusage:" + uuid.uuid4().hex
        with self.connect() as con:
            con.execute(
                """INSERT OR REPLACE INTO gemini_usage
                (usage_id,run_id,model,operation,request_id,input_tokens,cached_input_tokens,tool_use_tokens,
                 output_tokens,thought_tokens,total_tokens,input_rate_usd_per_million,cached_rate_usd_per_million,
                 output_rate_usd_per_million,estimated_cost_usd,cost_basis,usage_json,recorded_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    usage_id,
                    run_id,
                    str(item.get("model") or "unknown"),
                    str(item.get("operation") or "unknown"),
                    item.get("request_id"),
                    item.get("input_tokens"),
                    item.get("cached_input_tokens"),
                    item.get("tool_use_tokens"),
                    item.get("output_tokens"),
                    item.get("thought_tokens"),
                    item.get("total_tokens"),
                    item.get("input_rate_usd_per_million"),
                    item.get("cached_rate_usd_per_million"),
                    item.get("output_rate_usd_per_million"),
                    item.get("estimated_cost_usd"),
                    item.get("cost_basis"),
                    _json(item.get("raw_usage") or item),
                    item.get("recorded_at") or datetime.now(timezone.utc).isoformat(),
                ),
            )
        return usage_id

    # 해당 실행의 Gemini 사용량 조회
    def gemini_usage_for_run(self, run_id: str) -> list[dict]:
        with self.connect() as con:
            rows = con.execute(
                "SELECT * FROM gemini_usage WHERE run_id=? ORDER BY recorded_at,usage_id", (run_id,)
            ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["raw_usage"] = json.loads(item.pop("usage_json") or "{}")
            result.append(item)
        return result

    # 최근 실행 ID 조회
    def latest_run_id(self) -> str | None:
        with self.connect() as con:
            row = con.execute(
                "SELECT run_id FROM api_run WHERE status IN ('complete','review_required') ORDER BY created_at DESC, rowid DESC LIMIT 1"
            ).fetchone()
        return row[0] if row else None

    # 같은 조회 조건의 최근 완료 실행 탐색
    def latest_run_id_for_scope(self, request_params: dict | None = None) -> str | None:
        with self.connect() as con:
            row = con.execute(
                """SELECT r.run_id FROM api_run r
                LEFT JOIN api_snapshot_delta d ON d.run_id=r.run_id
                WHERE r.request_params_json=? AND r.status IN ('complete','review_required')
                  AND COALESCE(d.snapshot_complete,
                      CASE WHEN r.reported_total IS NOT NULL AND r.reported_total=r.fetched_rows THEN 1 ELSE 0 END)=1
                ORDER BY r.created_at DESC,r.rowid DESC LIMIT 1""",
                (_json(request_params or {}),),
            ).fetchone()
        return str(row[0]) if row else None

    # 공고별 최신 문서 연결 조회
    def latest_current_mappings_for_notices(self, pblanc_ids: list[str]) -> list[dict]:
        ids = list(dict.fromkeys(str(x).strip() for x in pblanc_ids if str(x).strip()))
        if not ids:
            return []
        placeholders = ",".join("?" for _ in ids)
        with self.connect() as con:
            rows = con.execute(
                f"""WITH ranked AS (
                    SELECT n.pblanc_id,n.run_id,
                        ROW_NUMBER() OVER(PARTITION BY n.pblanc_id ORDER BY r.created_at DESC,r.rowid DESC) AS rn
                    FROM notice n JOIN api_run r ON r.run_id=n.run_id
                    LEFT JOIN api_snapshot_delta d ON d.run_id=r.run_id
                    WHERE r.status IN ('complete','review_required') AND r.request_params_json='{{}}'
                      AND COALESCE(d.snapshot_complete,
                          CASE WHEN r.reported_total IS NOT NULL AND r.reported_total=r.fetched_rows THEN 1 ELSE 0 END)=1
                      AND n.pblanc_id IN ({placeholders})
                ), latest AS (
                    SELECT pblanc_id,run_id FROM ranked WHERE rn=1
                )
                SELECT nd.*,d.document_id,d.file_path,d.file_name,d.page_count,d.sha256
                FROM notice_document nd JOIN document d ON d.sha256=nd.sha256
                JOIN latest l ON l.pblanc_id=nd.pblanc_id AND l.run_id=nd.run_id
                WHERE nd.current_status='current' AND nd.link_status IN ('confirmed','shared_source')
                ORDER BY nd.pblanc_id,d.file_name""",
                tuple(ids),
            ).fetchall()
        return [{**dict(row), "evidence": json.loads(row["evidence_json"] or "{}")} for row in rows]

    # API 수집 결과의 변경점 저장
    def save_api_snapshot_delta(
        self,
        run_id: str,
        previous_run_id: str | None,
        same_scope: bool,
        snapshot_complete: bool,
        comparison: dict,
    ) -> None:
        with self.connect() as con:
            con.execute(
                """INSERT OR REPLACE INTO api_snapshot_delta
                (run_id,previous_run_id,same_scope,snapshot_complete,comparison_json,saved_at)
                VALUES(?,?,?,?,?,?)""",
                (
                    run_id,
                    previous_run_id,
                    int(bool(same_scope)),
                    int(bool(snapshot_complete)),
                    _json(comparison),
                    datetime.now(timezone.utc).isoformat(),
                ),
            )

    # 실행별 API 변경점 조회
    def api_snapshot_delta_for_run(self, run_id: str) -> dict | None:
        with self.connect() as con:
            row = con.execute(
                "SELECT * FROM api_snapshot_delta WHERE run_id=?", (run_id,)
            ).fetchone()
        if not row:
            return None
        item = dict(row)
        item["comparison"] = json.loads(item.pop("comparison_json") or "{}")
        return item

    # 두 실행의 원본 API 행 비교
    def compare_api_runs(
        self, previous_run_id: str | None, current_run_id: str, current_snapshot_complete: bool
    ) -> dict:
        current = self.rows_for_run(current_run_id)
        previous = self.rows_for_run(previous_run_id) if previous_run_id else []
        old_counts: dict[str, int] = {}
        new_counts: dict[str, int] = {}
        for item in previous:
            old_counts[item["row_sha256"]] = old_counts.get(item["row_sha256"], 0) + 1
        for item in current:
            new_counts[item["row_sha256"]] = new_counts.get(item["row_sha256"], 0) + 1
        unchanged = sum(
            min(old_counts.get(digest, 0), count) for digest, count in new_counts.items()
        )
        added = sum(
            max(0, count - old_counts.get(digest, 0)) for digest, count in new_counts.items()
        )
        absent = sum(
            max(0, count - new_counts.get(digest, 0)) for digest, count in old_counts.items()
        )

        # 비교 후 남은 행 계산
        def residual(items, other_counts):
            remaining = dict(other_counts)
            output = []
            for item in items:
                digest = item["row_sha256"]
                if remaining.get(digest, 0):
                    remaining[digest] -= 1
                else:
                    output.append(item)
            return output
        old_residual = residual(previous, new_counts)
        new_residual = residual(current, old_counts)
        old_groups: dict[tuple[str, str], list[dict]] = {}
        new_groups: dict[tuple[str, str], list[dict]] = {}
        for target, items in ((old_groups, old_residual), (new_groups, new_residual)):
            for item in items:
                pid = str(item.get("pblanc_id") or "").strip()
                house = str(item.get("house_sn") or "").strip()
                if pid and house:
                    target.setdefault((pid, house), []).append(item)
        change_candidates = []
        for key in sorted(set(old_groups) & set(new_groups)):
            olds = old_groups[key]
            news = new_groups[key]
            old_rows = [x["row"] for x in olds]
            new_rows = [x["row"] for x in news]
            fields = sorted(set().union(*(set(x) for x in old_rows + new_rows)))
            differences = []
            for field in fields:
                before = [row.get(field) for row in old_rows]
                after = [row.get(field) for row in new_rows]
                if _json(before) != _json(after):
                    differences.append(
                        {"field": field, "previous_values": before, "current_values": after}
                    )
            change_candidates.append(
                {
                    "pblanc_id": key[0],
                    "houseSn_diagnostic_value": key[1],
                    "pairing_status": (
                        "candidate_unconfirmed"
                        if len(olds) == len(news) == 1
                        else "ambiguous_group"
                    ),
                    "previous_rows": [
                        {
                            "row_index": x["row_index"],
                            "row_sha256": x["row_sha256"],
                            "row": x["row"],
                        }
                        for x in olds
                    ],
                    "current_rows": [
                        {
                            "row_index": x["row_index"],
                            "row_sha256": x["row_sha256"],
                            "row": x["row"],
                        }
                        for x in news
                    ],
                    "field_differences": differences,
                }
            )
        previous_ids = {str(x.get("pblanc_id")) for x in previous if x.get("pblanc_id")}
        current_ids = {str(x.get("pblanc_id")) for x in current if x.get("pblanc_id")}
        return {
            "previous_run_id": previous_run_id,
            "current_run_id": current_run_id,
            "previous_raw_row_count": len(previous),
            "current_raw_row_count": len(current),
            "exact_row_occurrences_unchanged": unchanged,
            "new_row_version_occurrences": added,
            "not_seen_old_row_occurrences": absent if current_snapshot_complete else None,
            "possible_absent_old_row_occurrences_in_incomplete_snapshot": (
                absent if not current_snapshot_complete else 0
            ),
            "new_pblanc_ids": sorted(current_ids - previous_ids),
            "pblanc_ids_absent_from_complete_snapshot": (
                sorted(previous_ids - current_ids) if current_snapshot_complete else []
            ),
            "absence_conclusion": (
                "complete_snapshot_only"
                if current_snapshot_complete
                else "not_made_current_snapshot_incomplete"
            ),
            "composite_key_change_candidates": change_candidates,
            "prior_local_history": self.compare_current_snapshot_to_local_history(
                current_run_id, current_snapshot_complete
            ),
            "identity_rule": "원본 행의 해시가 정확히 일치하는 건수를 셉니다. (pblancId, houseSn)은 진단용 묶음 기준으로만 사용하며 API 행은 삭제하거나 병합하지 않습니다.",
        }

    # 현재 목록과 이전 수집 이력 대조
    def compare_current_snapshot_to_local_history(
        self, current_run_id: str, current_snapshot_complete: bool
    ) -> dict:
        with self.connect() as con:
            current_run = con.execute(
                "SELECT created_at FROM api_run WHERE run_id=?", (current_run_id,)
            ).fetchone()
            if not current_run:
                return {"historical_run_count": 0, "historical_raw_row_count": 0}
            current_at = str(current_run[0])
            current_rows = con.execute(
                "SELECT pblanc_id,house_sn,raw_json,row_sha256,row_index FROM api_row WHERE run_id=? ORDER BY row_index",
                (current_run_id,),
            ).fetchall()
            history_rows = con.execute(
                """SELECT ar.pblanc_id,ar.house_sn,ar.raw_json,ar.row_sha256,ar.row_index,
                    ar.run_id,r.created_at,r.request_params_json
                FROM api_row ar JOIN api_run r ON r.run_id=ar.run_id
                WHERE r.created_at<? AND ar.run_id<>?
                ORDER BY r.created_at DESC,r.rowid DESC,ar.row_index""",
                (current_at, current_run_id),
            ).fetchall()
            history_run_count = con.execute(
                "SELECT COUNT(*) FROM api_run WHERE created_at<? AND run_id<>?",
                (current_at, current_run_id),
            ).fetchone()[0]
        historical_hash_counts: dict[str, int] = {}
        historical_ids = set()
        latest_groups: dict[tuple[str, str], dict[str, Any]] = {}
        for record in history_rows:
            item = dict(record)
            digest = str(item["row_sha256"])
            historical_hash_counts[digest] = historical_hash_counts.get(digest, 0) + 1
            if item.get("pblanc_id"):
                historical_ids.add(str(item["pblanc_id"]))
            pid = str(item.get("pblanc_id") or "").strip()
            house = str(item.get("house_sn") or "").strip()
            if not pid or not house:
                continue
            key = (pid, house)
            group = latest_groups.get(key)
            if group is None:
                latest_groups[key] = {
                    "run_id": item["run_id"],
                    "created_at": item["created_at"],
                    "request_params": json.loads(item["request_params_json"] or "{}"),
                    "rows": [item],
                }
            elif group["run_id"] == item["run_id"]:
                group["rows"].append(item)
        current_hash_counts: dict[str, int] = {}
        current_ids = set()
        current_groups: dict[tuple[str, str], list[dict]] = {}
        new_current_rows = []
        for record in current_rows:
            item = dict(record)
            digest = str(item["row_sha256"])
            current_hash_counts[digest] = current_hash_counts.get(digest, 0) + 1
            if item.get("pblanc_id"):
                current_ids.add(str(item["pblanc_id"]))
            if historical_hash_counts.get(digest, 0) == 0:
                new_current_rows.append(item)
            pid = str(item.get("pblanc_id") or "").strip()
            house = str(item.get("house_sn") or "").strip()
            if pid and house:
                current_groups.setdefault((pid, house), []).append(item)
        new_to_history = sum(
            max(0, count - historical_hash_counts.get(digest, 0))
            for digest, count in current_hash_counts.items()
        )
        candidate_changes = []
        for key, current_group in sorted(current_groups.items()):
            previous_group = latest_groups.get(key)
            if not previous_group or not any(
                x["row_sha256"] not in historical_hash_counts for x in current_group
            ):
                continue
            old_rows = [json.loads(x["raw_json"]) for x in previous_group["rows"]]
            new_rows = [json.loads(x["raw_json"]) for x in current_group]
            fields = sorted(set().union(*(set(x) for x in old_rows + new_rows)))
            differences = []
            for field in fields:
                before = [x.get(field) for x in old_rows]
                after = [x.get(field) for x in new_rows]
                if _json(before) != _json(after):
                    differences.append(
                        {"field": field, "previous_values": before, "current_values": after}
                    )
            if differences:
                candidate_changes.append(
                    {
                        "pblanc_id": key[0],
                        "houseSn_diagnostic_value": key[1],
                        "previous_run_id": previous_group["run_id"],
                        "previous_scope": previous_group["request_params"],
                        "pairing_status": (
                            "candidate_unconfirmed"
                            if len(old_rows) == len(new_rows) == 1
                            else "ambiguous_group"
                        ),
                        "field_differences": differences,
                        "previous_rows": [
                            {"row_index": x["row_index"], "row": json.loads(x["raw_json"])}
                            for x in previous_group["rows"]
                        ],
                        "current_rows": [
                            {"row_index": x["row_index"], "row": json.loads(x["raw_json"])}
                            for x in current_group
                        ],
                    }
                )
        return {
            "historical_run_count": int(history_run_count),
            "historical_raw_row_count": len(history_rows),
            "current_raw_rows_seen_exactly_in_local_history": sum(
                min(count, historical_hash_counts.get(digest, 0))
                for digest, count in current_hash_counts.items()
            ),
            "current_raw_row_occurrences_new_to_local_history": new_to_history,
            "historically_observed_pblanc_ids_not_in_current_snapshot": sorted(
                historical_ids - current_ids
            ),
            "historical_absence_conclusion": (
                "not_in_current_nationwide_snapshot"
                if current_snapshot_complete
                else "not_in_partial_snapshot_unconfirmed"
            ),
            "historical_composite_change_candidates": candidate_changes,
            "note": "모든 과거 실행의 API 원본과 비교한 보조 진단입니다. 이전 지역 실행에서 보였던 공고가 이번 전국 응답에 없더라도 삭제로 처리하지 않습니다. houseSn은 연결 키가 아니라 후보 묶음에만 씁니다.",
        }

    # 실행별 해시 건수 집계
    def hash_counts_for_run(self, run_id: str | None) -> dict[str, int]:
        if not run_id:
            return {}
        with self.connect() as con:
            rows = con.execute(
                "SELECT row_sha256,COUNT(*) FROM api_row WHERE run_id=? GROUP BY row_sha256",
                (run_id,),
            ).fetchall()
        return {str(row[0]): int(row[1]) for row in rows}

    # 실행에 포함된 공고 ID 조회
    def notice_ids_for_run(self, run_id: str | None) -> set[str]:
        if not run_id:
            return set()
        with self.connect() as con:
            rows = con.execute("SELECT pblanc_id FROM notice WHERE run_id=?", (run_id,)).fetchall()
        return {str(row[0]) for row in rows}

    # 공고의 모집 상태 및 이력 갱신
    def update_lifecycle(
        self,
        run_id: str,
        rows: list[Any],
        scope_params: dict | None = None,
        same_scope_as_previous: bool = False,
        *,
        transaction=None,
    ) -> dict:
        today = _korea_today()
        scope_key = _json(scope_params or {})
        grouped: dict[str, list[dict]] = {}
        for row in rows:
            if isinstance(row, dict) and _text(row.get("pblancId")):
                grouped.setdefault(_text(row.get("pblancId")) or "", []).append(row)
        now = datetime.now(timezone.utc).isoformat()
        seen = set(grouped)
        with self.connect() if transaction is None else nullcontext(transaction) as con:
            for pid, items in grouped.items():
                first = items[0]
                display = _text(first.get("pblancNm"))
                begins = [
                    value for value in (_date_value(item.get("beginDe")) for item in items) if value
                ]
                ends = [
                    value for value in (_date_value(item.get("endDe")) for item in items) if value
                ]
                begin = min(begins) if begins else None
                # 한 공고 안에서도 주택별 접수기간이 다를 수 있어 일부 날짜 누락으로 공고를 숨기지 않습니다.
                end = max(ends) if ends else None
                if any(value >= today for value in ends):
                    status = "active"
                elif ends and len(ends) == len(items):
                    status = "expired"
                else:
                    status = "unknown_period"
                con.execute(
                    """INSERT INTO notice_lifecycle
                    (pblanc_id,display_name,first_seen_at,last_seen_at,last_seen_run,last_checked_run,scope_key,
                     begin_date,end_date,lifecycle_status,last_api_json)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(pblanc_id) DO UPDATE SET display_name=COALESCE(excluded.display_name,notice_lifecycle.display_name),
                    last_seen_at=excluded.last_seen_at,last_seen_run=excluded.last_seen_run,last_checked_run=excluded.last_checked_run,
                    scope_key=excluded.scope_key,begin_date=excluded.begin_date,end_date=excluded.end_date,
                    lifecycle_status=excluded.lifecycle_status,last_api_json=excluded.last_api_json""",
                    (
                        pid,
                        display,
                        now,
                        now,
                        run_id,
                        run_id,
                        scope_key,
                        begin,
                        end,
                        status,
                        _json(items),
                    ),
                )
            if same_scope_as_previous:
                old = con.execute(
                    "SELECT pblanc_id FROM notice_lifecycle WHERE scope_key=?", (scope_key,)
                ).fetchall()
                missing = [str(x[0]) for x in old if str(x[0]) not in seen]
                for pid in missing:
                    con.execute(
                        "UPDATE notice_lifecycle SET last_checked_run=?,lifecycle_status='not_in_latest_snapshot' WHERE pblanc_id=?",
                        (run_id, pid),
                    )
            # 이력을 삭제하지 않고 오늘 날짜로 마감 여부를 판단합니다.
            con.execute(
                """UPDATE notice_lifecycle SET lifecycle_status='expired' WHERE end_date IS NOT NULL AND end_date<?
                AND lifecycle_status NOT IN ('superseded_by_correction','unknown_period')""",
                (today,),
            )
            # 이전에 사라졌다가 다시 확인된 공고는 마감일이 지나지 않았으면 활성화합니다.
            con.execute(
                """UPDATE notice_lifecycle SET lifecycle_status='active',last_checked_run=?
                WHERE last_seen_run=? AND end_date IS NOT NULL AND end_date>=?""",
                (run_id, run_id, today),
            )
        return {
            "seen_in_run": len(seen),
            "missing_from_same_scope_snapshot": len(missing) if same_scope_as_previous else 0,
        }

    # 대체된 공고 표시
    def mark_superseded(self, relations: list[dict], run_id: str, *, transaction=None) -> None:
        with self.connect() if transaction is None else nullcontext(transaction) as con:
            for relation in relations:
                predecessor = str(relation.get("predecessor_pblanc_id") or "").strip()
                if predecessor:
                    con.execute(
                        """UPDATE notice_lifecycle SET lifecycle_status='superseded_by_correction',
                        last_checked_run=? WHERE pblanc_id=?""",
                        (run_id, predecessor),
                    )

    # 공고 상태 이력 조회
    def list_lifecycle(self, include_archived: bool = False) -> list[dict]:
        today = _korea_today()
        with self.connect() as con:
            if include_archived:
                rows = con.execute(
                    """SELECT *,CASE WHEN end_date IS NOT NULL AND end_date<?
                    AND lifecycle_status NOT IN ('superseded_by_correction','unknown_period')
                    THEN 'expired' ELSE lifecycle_status END AS effective_lifecycle_status
                    FROM notice_lifecycle ORDER BY last_seen_at DESC""",
                    (today,),
                ).fetchall()
            else:
                rows = con.execute(
                    """SELECT *,CASE WHEN end_date IS NOT NULL AND end_date<?
                    AND lifecycle_status NOT IN ('superseded_by_correction','unknown_period')
                    THEN 'expired' ELSE lifecycle_status END AS effective_lifecycle_status
                    FROM notice_lifecycle WHERE lifecycle_status='unknown_period'
                    OR (lifecycle_status='active' AND (end_date IS NULL OR end_date>=?))
                    ORDER BY last_seen_at DESC""",
                    (today, today),
                ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["last_api_rows"] = json.loads(item.pop("last_api_json") or "[]")
            result.append(item)
        return result

    # 실행 이력 목록 조회
    def list_runs(self, limit: int = 100) -> list[dict]:
        with self.connect() as con:
            rows = con.execute(
                """SELECT run_id,created_at,request_params_json,reported_total,fetched_rows,status,summary_json
                FROM api_run ORDER BY created_at DESC,rowid DESC LIMIT ?""",
                (max(1, min(int(limit), 500)),),
            ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["request_params"] = json.loads(item.pop("request_params_json") or "{}")
            item["summary"] = json.loads(item.pop("summary_json") or "{}")
            result.append(item)
        return result

    # 실행별 조회에서 원본 JSON과 해석한 근거를 함께 반환
    def _run_records(self, run_id: str, sql: str, field: str) -> list[dict]:
        with self.connect() as con:
            rows = con.execute(sql, (run_id,)).fetchall()
        return [{**dict(row), field: json.loads(row[field + "_json"] or "{}")} for row in rows]

    # 공고와 문서의 연결 내역 조회
    def mappings_for_run(self, run_id: str) -> list[dict]:
        return self._run_records(
            run_id,
            """SELECT nd.*,d.document_id,d.file_path,d.file_name,d.page_count,d.sha256
                FROM notice_document nd JOIN document d ON d.sha256=nd.sha256
                WHERE nd.run_id=? ORDER BY nd.pblanc_id,d.file_name""",
            "evidence",
        )

    # 정정 전후 비교 결과 조회
    def revision_comparisons_for_run(self, run_id: str) -> list[dict]:
        with self.connect() as con:
            rows = con.execute(
                """SELECT * FROM revision_fact_comparison WHERE run_id=?
                ORDER BY pblanc_id,field_name,comparison_status""",
                (run_id,),
            ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["scope"] = json.loads(item.pop("scope_key") or "{}")
            item["previous_values"] = json.loads(item.pop("previous_values_json") or "[]")
            item["correction_values"] = json.loads(item.pop("correction_values_json") or "[]")
            item["evidence"] = json.loads(item.pop("evidence_json") or "{}")
            result.append(item)
        return result

    # API와 문서의 대조 결과 조회
    def reconciliations_for_run(self, run_id: str) -> list[dict]:
        with self.connect() as con:
            rows = con.execute(
                "SELECT * FROM reconciliation WHERE run_id=? ORDER BY pblanc_id,field_name",
                (run_id,),
            ).fetchall()
            rows.extend(
                json.loads(a[0])
                for a in con.execute(
                    "SELECT row_json FROM derived_archive WHERE source_table=? AND run_id=?",
                    ("reconciliation", run_id),
                )
            )
            rows.sort(
                key=lambda r: tuple(
                    str(r[k] or "") for k in ('pblanc_id', 'field_name', 'reconciliation_id')
                )
            )
        result = []
        for row in rows:
            item = dict(row)
            for key in ("api_value_json", "pdf_value_json", "evidence_json"):
                raw = item.pop(key)
                item[key.removesuffix("_json")] = json.loads(raw) if raw else None
            result.append(item)
        return result

    # 실행 중 발생한 오류와 경고 조회
    def issues_for_run(self, run_id: str) -> list[dict]:
        return self._run_records(
            run_id,
            "SELECT * FROM pipeline_issue WHERE run_id=? ORDER BY severity DESC,created_at,entity_type",
            "details",
        )

    # 다운로드 시도 내역 조회
    def downloads_for_run(self, run_id: str) -> list[dict]:
        return self._run_records(
            run_id,
            "SELECT * FROM download_observation WHERE run_id=? ORDER BY file_name,download_id",
            "evidence",
        )

    # 복구 가능한 다운로드 기록 조회
    def recoverable_downloads_for_run(self, run_id: str) -> list[dict]:
        with self.connect() as con:
            rows = con.execute(
                """SELECT d.*,a.candidate_role,a.revision_type,a.evidence_json AS attachment_evidence,
                doc.document_id,doc.file_path,doc.page_count,doc.byte_size
                FROM download_observation d JOIN document doc ON doc.sha256=d.sha256
                LEFT JOIN attachment_observation a ON a.observation_id=d.observation_id
                WHERE d.run_id=? AND d.status IN ('valid_pdf','reused_cached_pdf','saved_parse_only')
                  AND d.pblanc_id IS NOT NULL ORDER BY d.file_name,d.pblanc_id""",
                (run_id,),
            ).fetchall()
        return [
            {**dict(r), "attachment_evidence": json.loads(r["attachment_evidence"] or "{}")}
            for r in rows
        ]

    # 로컬에서 복원할 수 있는 자료 집계
    def recovery_summary(self, run_id: str) -> dict:
        with self.connect() as con:

            # 대상 레코드 수 계산
            def count(sql):
                return int(con.execute(sql, (run_id,)).fetchone()[0] or 0)
            parsed_pages = con.execute(
                """SELECT COUNT(*) FROM parsed_page p WHERE p.status='parsed'
                AND p.sha256 IN (SELECT sha256 FROM download_observation WHERE run_id=?
                UNION SELECT sha256 FROM notice_document WHERE run_id=?)""",
                (run_id, run_id),
            ).fetchone()[0]
            return {
                "api_rows": count("SELECT COUNT(*) FROM api_row WHERE run_id=?"),
                "pages_inspected": count("SELECT COUNT(*) FROM page_inspection WHERE run_id=?"),
                "mapped_pdfs": count(
                    "SELECT COUNT(DISTINCT sha256) FROM notice_document WHERE run_id=?"
                ),
                "downloaded_pdfs": count("""SELECT COUNT(DISTINCT sha256) FROM download_observation
                    WHERE run_id=? AND sha256 IS NOT NULL"""),
                "canonical_offers": count("SELECT COUNT(*) FROM canonical_offer WHERE run_id=?"),
                "saved_parse_pages": int(parsed_pages),
            }

    # 메타데이터 검토용 행 구성
    def metadata_review_rows_for_run(self, run_id: str) -> list[dict]:
        api_rows = [item for item in self.rows_for_run(run_id) if item.get("row_status") == "valid"]
        rows_by_notice: dict[str, list[dict]] = {}
        for item in api_rows:
            rows_by_notice.setdefault(str(item.get("pblanc_id") or ""), []).append(item)
        mapping_lookup = {
            (str(x["pblanc_id"]), str(x["sha256"])): x for x in self.mappings_for_run(run_id)
        }
        reconciliations = self.reconciliations_for_run(run_id)
        rec_lookup: dict[tuple[str, str, str, str], list[dict]] = {}
        for item in reconciliations:
            key = (
                str(item.get("pblanc_id") or ""),
                str(item.get("sha256") or ""),
                str(item.get("option_id") or ""),
                str(item.get("field_name") or ""),
            )
            rec_lookup.setdefault(key, []).append(item)
        matches = {
            (
                str(x.get("pblanc_id") or ""),
                str(x.get("sha256") or ""),
                str(x.get("option_id") or ""),
                str(x.get("row_id") or ""),
            ): x
            for x in self.api_pdf_option_matches_for_run(run_id)
        }
        result = []
        for candidate in self.metadata_candidates_for_run(run_id):
            source_type = str(candidate.get("source_type") or "")
            if source_type not in {"pdf_option", "pdf_global", "api_pdf_confirmed"}:
                continue
            pid = str(candidate.get("pblanc_id") or "")
            digest = str(candidate.get("sha256") or "")
            option_id = str(candidate.get("option_id") or "")
            linked_row_id = str(candidate.get("row_id") or "")
            mapped_rows = (
                [x for x in rows_by_notice.get(pid, []) if x.get("row_id") == linked_row_id]
                if source_type == "api_pdf_confirmed" and linked_row_id
                else rows_by_notice.get(pid, [])
            )
            mapping = mapping_lookup.get((pid, digest), {})
            metadata = candidate.get("metadata") or {}
            for field_name, values in metadata.items():
                pdf_values = [
                    v for v in values if v.get("source") == "pdf" and v.get("value") is not None
                ]
                if not pdf_values:
                    continue
                api_values = []
                for row in mapped_rows:
                    if field_name not in row["row"] or row["row"].get(field_name) is None:
                        continue
                    api_values.append(
                        {
                            "row_index": row.get("row_index"),
                            "row_id": row.get("row_id"),
                            "houseSn": row["row"].get("houseSn"),
                            "value": row["row"].get(field_name),
                        }
                    )
                comparison_items = rec_lookup.get((pid, digest, option_id, str(field_name)), [])
                if not comparison_items:
                    comparison_items = rec_lookup.get((pid, digest, "", str(field_name)), [])
                confirmed_matches = [
                    matches.get((pid, digest, option_id, str(row.get("row_id") or "")))
                    for row in mapped_rows
                ]
                has_confirmed_mapping = any(
                    x and x.get("status") == "confirmed" for x in confirmed_matches
                )
                distinct_api = {
                    json.dumps(x["value"], ensure_ascii=False, sort_keys=True, default=str)
                    for x in api_values
                }
                for pdf_value in pdf_values:
                    if comparison_items:
                        for comparison in comparison_items:
                            result.append(
                                {
                                    "pblanc_id": pid,
                                    "display_name": candidate.get("display_name"),
                                    "candidate_id": candidate.get("candidate_id"),
                                    "source_type": source_type,
                                    "api_row_id": linked_row_id or None,
                                    "houseSn": (
                                        api_values[0].get("houseSn")
                                        if linked_row_id and api_values
                                        else None
                                    ),
                                    "field_name": field_name,
                                    "api_values": api_values,
                                    "pdf_value": pdf_value.get("value"),
                                    "pdf_unit": pdf_value.get("unit"),
                                    "pdf_condition": pdf_value.get("condition"),
                                    "pdf_subject": pdf_value.get("subject"),
                                    "file_name": candidate.get("file_name")
                                    or mapping.get("file_name"),
                                    "sha256": digest,
                                    "source_page": pdf_value.get("source_page")
                                    or candidate.get("source_page"),
                                    "option_id": option_id or None,
                                    "mapping_status": candidate.get("mapping_status"),
                                    "link_status": candidate.get("link_status")
                                    or mapping.get("link_status"),
                                    "comparison_status": comparison.get("status"),
                                    "comparison_reason": (comparison.get("evidence") or {}).get(
                                        "reason"
                                    ),
                                    "confidence_status": pdf_value.get("confidence_status"),
                                    "evidence": comparison.get("evidence") or {},
                                }
                            )
                    else:
                        if not api_values:
                            status = "pdf_only_no_api_field_value"
                            reason = "이 PDF 값에 대응하는 비어있지 않은 API 원본 필드가 없습니다."
                        elif has_confirmed_mapping:
                            status = "row_option_link_confirmed_value_review"
                            reason = "API 행과 PDF 선택지 연결은 확인됐지만, 이 필드값 비교 결과는 별도로 확정되지 않았습니다."
                        elif len(distinct_api) > 1:
                            status = "api_rows_vary_row_link_unconfirmed"
                            reason = "같은 공고의 API 행 값이 서로 달라 어느 행의 값인지 특정하지 않았습니다."
                        else:
                            status = "unconfirmed_value_review"
                            reason = "값·단위·적용 선택지를 안전하게 자동 대조할 조건이 부족해 원문 확인이 필요합니다."
                        result.append(
                            {
                                "pblanc_id": pid,
                                "display_name": candidate.get("display_name"),
                                "candidate_id": candidate.get("candidate_id"),
                                "source_type": source_type,
                                "api_row_id": linked_row_id or None,
                                "houseSn": (
                                    api_values[0].get("houseSn")
                                    if linked_row_id and api_values
                                    else None
                                ),
                                "field_name": field_name,
                                "api_values": api_values,
                                "pdf_value": pdf_value.get("value"),
                                "pdf_unit": pdf_value.get("unit"),
                                "pdf_condition": pdf_value.get("condition"),
                                "pdf_subject": pdf_value.get("subject"),
                                "file_name": candidate.get("file_name") or mapping.get("file_name"),
                                "sha256": digest,
                                "source_page": pdf_value.get("source_page")
                                or candidate.get("source_page"),
                                "option_id": option_id or None,
                                "mapping_status": candidate.get("mapping_status"),
                                "link_status": candidate.get("link_status")
                                or mapping.get("link_status"),
                                "comparison_status": status,
                                "comparison_reason": reason,
                                "confidence_status": pdf_value.get("confidence_status"),
                                "evidence": {},
                            }
                        )
        return result

    # 문서 ID로 파일 정보 조회
    def document_for_id(self, document_id: str) -> dict | None:
        with self.connect() as con:
            row = con.execute(
                "SELECT * FROM document WHERE document_id=?", (document_id,)
            ).fetchone()
        return dict(row) if row else None

    # saved_api_rows 한 건은 원본을 담은 "row"에 row_id, row_index, 상태를 붙인 기록입니다.
    def rows_for_run(self, run_id: str) -> list[dict]:
        with self.connect() as con:
            db_records = con.execute(
                """SELECT row_id,pblanc_id,house_sn,raw_json,row_index,row_status,row_sha256,change_type,
                exact_duplicate_count,composite_duplicate_count,composite_variant_count FROM api_row WHERE run_id=? ORDER BY row_index""",
                (run_id,),
            ).fetchall()
        return [{**dict(record), "row": json.loads(record["raw_json"])} for record in db_records]

    # 실행 시 사용한 조회 조건 확인
    def run_params(self, run_id: str) -> dict:
        with self.connect() as con:
            row = con.execute(
                "SELECT request_params_json FROM api_run WHERE run_id=?", (run_id,)
            ).fetchone()
        return json.loads(row[0]) if row else {}

    # 저장된 파싱 페이지 조회
    def cached_pages(
        self, sha256: str, parser_name: str, model_name: str, prompt_fingerprint: str
    ) -> dict[int, dict]:
        with self.connect() as con:
            rows = con.execute(
                """SELECT page_number,structured_json FROM parsed_page
                WHERE sha256=? AND parser_name=? AND model_name=? AND prompt_fingerprint=? AND status='parsed'""",
                (sha256, parser_name, model_name, prompt_fingerprint),
            ).fetchall()
        return _valid_saved_pages(rows, parser_name)

    # 최근 파서 버전의 페이지 묶음 조회
    def latest_parsed_page_set(self, sha256: str, page_count: int) -> dict | None:
        with self.connect() as con:
            versions = con.execute(
                """SELECT parser_name,model_name,prompt_fingerprint,
                COUNT(*) AS page_total,MAX(rowid) AS latest FROM parsed_page
                WHERE sha256=? AND status='parsed' AND structured_json IS NOT NULL
                AND page_number BETWEEN 1 AND ?
                GROUP BY parser_name,model_name,prompt_fingerprint
                ORDER BY (COUNT(*)=?) DESC,(parser_name='gemini_structured_page_v1') DESC,MAX(rowid) DESC""",
                (sha256, page_count, page_count),
            ).fetchall()
            best = None
            for version in versions:
                rows = con.execute(
                    """SELECT page_number,structured_json FROM parsed_page
                    WHERE sha256=? AND parser_name=? AND model_name=? AND prompt_fingerprint=?
                    AND status='parsed' AND page_number BETWEEN 1 AND ? ORDER BY page_number""",
                    (sha256, version[0], version[1], version[2], page_count),
                ).fetchall()
                pages = _valid_saved_pages(rows, version[0])
                if pages and (not best or len(pages) > len(best["pages"])):
                    best = {
                        "parser_name": version[0],
                        "model_name": version[1],
                        "prompt_fingerprint": version[2],
                        "pages": pages,
                    }
                if len(pages) == page_count:
                    break
        return best

    # 모든 페이지가 갖춰진 최근 파싱 결과 조회
    def latest_complete_parsed_pages(self, sha256: str, page_count: int) -> list[dict]:
        page_count = max(0, int(page_count or 0))
        if page_count < 1:
            return []
        with self.connect() as con:
            versions = con.execute(
                """SELECT parser_name,model_name,prompt_fingerprint,MAX(rowid) AS last_row
                FROM parsed_page WHERE sha256=? GROUP BY parser_name,model_name,prompt_fingerprint
                ORDER BY last_row DESC""",
                (sha256,),
            ).fetchall()
            for version in versions:
                rows = con.execute(
                    """SELECT page_number,structured_json FROM parsed_page
                    WHERE sha256=? AND parser_name=? AND model_name=? AND prompt_fingerprint=? AND status='parsed'
                    ORDER BY page_number""",
                    (sha256, version[0], version[1], version[2]),
                ).fetchall()
                pages = _valid_saved_pages(rows, version[0])
                if set(pages) == set(range(1, page_count + 1)):
                    return [pages[n] for n in range(1, page_count + 1)]
        return []

    # 해시로 등록 문서 조회
    def get_document(self, sha256: str) -> dict | None:
        with self.connect() as con:
            row = con.execute("SELECT * FROM document WHERE sha256=?", (sha256,)).fetchone()
        return dict(row) if row else None

    # 재사용 가능한 첨부파일 목록 조회
    def cached_attachments(self) -> dict[str, dict]:
        with self.connect() as con:
            rows = con.execute(
                """SELECT c.*,d.document_id,d.file_path,d.file_name AS stored_file_name
                FROM attachment_cache c JOIN document d ON d.sha256=c.sha256"""
            ).fetchall()
        result = {}
        for row in rows:
            item = dict(row)
            item["evidence"] = json.loads(item.pop("evidence_json") or "{}")
            result[str(item["cache_key"])] = item
        return VerifiedAttachmentCache(result)

    # 첨부파일 재사용 정보 저장
    def save_attachment_cache(
        self,
        cache_key: str,
        sha256: str,
        source_page_url: str | None,
        file_url: str | None,
        file_name: str | None,
        candidate_role: str,
        source_type: str,
        page_count: int,
        byte_size: int,
        run_id: str,
        evidence: dict,
    ) -> None:
        with self.connect() as con:
            con.execute(
                """INSERT OR REPLACE INTO attachment_cache
                (cache_key,sha256,source_page_url,file_url,file_name,candidate_role,source_type,page_count,byte_size,last_seen_run,evidence_json)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    cache_key,
                    sha256,
                    source_page_url,
                    file_url,
                    file_name,
                    candidate_role,
                    source_type,
                    page_count,
                    byte_size,
                    run_id,
                    _json(evidence),
                ),
            )

    # 실행의 최종 상태와 보고서 기록
    def finish_run(self, run_id: str, status: str, summary: dict, *, transaction=None) -> None:
        with self.connect() if transaction is None else nullcontext(transaction) as con:
            con.execute(
                "UPDATE api_run SET status=?,summary_json=? WHERE run_id=?",
                (status, _json(summary), run_id),
            )

    # 중복 행을 포함한 API 원본 저장
    def save_api_rows(
        self, run_id: str, api_rows: list[Any], prior_hash_counts: dict[str, int] | None = None
    ) -> list[str]:
        payloads = [_json(api_row) for api_row in api_rows]
        row_hashes = [hashlib.sha256(x.encode("utf-8")).hexdigest() for x in payloads]
        exact_counts: dict[str, int] = {}
        composite_counts: dict[tuple[str, str], int] = {}
        composite_variants: dict[tuple[str, str], set[str]] = {}
        for api_row, digest in zip(api_rows, row_hashes):
            exact_counts[digest] = exact_counts.get(digest, 0) + 1
            if isinstance(api_row, dict) and _text(api_row.get("pblancId")):
                key = (_text(api_row.get("pblancId")) or "", _text(api_row.get("houseSn")) or "")
                composite_counts[key] = composite_counts.get(key, 0) + 1
                composite_variants.setdefault(key, set()).add(digest)
        prior_hash_counts = prior_hash_counts or {}
        seen_current: dict[str, int] = {}
        row_ids = []
        with self.connect() as con:
            for i, (api_row, raw, digest) in enumerate(zip(api_rows, payloads, row_hashes)):
                row_id = f"{run_id}:{i}:{digest[:12]}"
                row_ids.append(row_id)
                obj = api_row if isinstance(api_row, dict) else {}
                pid = _text(obj.get("pblancId"))
                house_sn = _text(obj.get("houseSn"))
                comp = (pid or "", house_sn or "")
                status = "valid" if pid else "missing_pblanc_id"
                previous_count = int(prior_hash_counts.get(digest, 0))
                seen_current[digest] = seen_current.get(digest, 0) + 1
                change_type = (
                    "unchanged"
                    if seen_current[digest] <= previous_count
                    else ("new" if previous_count == 0 else "repeated_in_current_snapshot")
                )
                con.execute(
                    """INSERT OR REPLACE INTO api_row
                    (row_id,run_id,row_index,pblanc_id,house_sn,raw_json,row_sha256,
                     exact_duplicate_count,composite_duplicate_count,composite_variant_count,row_status,change_type)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        row_id,
                        run_id,
                        i,
                        pid,
                        house_sn,
                        raw,
                        digest,
                        exact_counts[digest],
                        composite_counts.get(comp, 1) if pid else 1,
                        len(composite_variants.get(comp, {digest})) if pid else 1,
                        status,
                        change_type,
                    ),
                )
                if not isinstance(api_row, dict):
                    continue
                for field_name, value in api_row.items():
                    normalized_text = _text(value) if not isinstance(value, (dict, list)) else None
                    number = _int_value(value)
                    date = (
                        _date_value(value)
                        if any(token in str(field_name).lower() for token in ("de", "date"))
                        else None
                    )
                    con.execute(
                        """INSERT OR REPLACE INTO api_field
                        (row_id,field_name,raw_value_json,normalized_text,normalized_number,normalized_date,validation_status)
                        VALUES(?,?,?,?,?,?,?)""",
                        (
                            row_id,
                            str(field_name),
                            _json(value),
                            normalized_text,
                            number,
                            date,
                            (
                                "normalized"
                                if number is not None
                                or date is not None
                                or normalized_text is not None
                                else "raw_only"
                            ),
                        ),
                    )
                if pid:
                    con.execute(
                        """INSERT INTO notice(run_id,pblanc_id,display_name,status,before_pblanc_id,row_count)
                        VALUES(?,?,?,?,?,1) ON CONFLICT(run_id,pblanc_id) DO UPDATE SET
                        row_count=notice.row_count+1,
                        display_name=COALESCE(notice.display_name,excluded.display_name),
                        status=COALESCE(notice.status,excluded.status),
                        before_pblanc_id=COALESCE(notice.before_pblanc_id,excluded.before_pblanc_id)""",
                        (
                            run_id,
                            pid,
                            _text(api_row.get("pblancNm")),
                            _text(api_row.get("sttusNm")),
                            _text(api_row.get("beforePblancId")),
                        ),
                    )
                    for field_name in ("url", "pcUrl", "mobileUrl"):
                        url = _text(api_row.get(field_name))
                        if url and url.startswith(("http://", "https://")):
                            con.execute(
                                "INSERT OR IGNORE INTO notice_url(run_id,pblanc_id,row_id,url,source_field) VALUES(?,?,?,?,?)",
                                (run_id, pid, row_id, url, field_name),
                            )
        return row_ids

    # 페이지 조사 결과 저장
    def save_inspection(
        self, run_id: str, url: str, result: dict, status: str, error: str | None = None
    ) -> None:
        with self.connect() as con:
            existing = con.execute(
                "SELECT status,page_title,report_json,error FROM page_inspection WHERE run_id=? AND url=?",
                (run_id, url),
            ).fetchone()
            merged = json.loads(existing["report_json"] or "{}") if existing else {}
            merged.update(result)
            status_rank = {"checked": 0, "checked_with_uncertainty": 1, "failed_or_unconfirmed": 2}
            saved_status = (
                status
                if not existing
                or status_rank.get(status, 1) >= status_rank.get(existing["status"], 0)
                else existing["status"]
            )
            page_title = _text(result.get("page_title")) or (
                existing["page_title"] if existing else None
            )
            saved_error = error or (existing["error"] if existing else None)
            con.execute(
                """INSERT INTO page_inspection
                (run_id,url,status,page_title,report_json,error,inspected_at) VALUES(?,?,?,?,?,?,?)
                ON CONFLICT(run_id,url) DO UPDATE SET status=excluded.status,page_title=excluded.page_title,
                report_json=excluded.report_json,error=excluded.error,inspected_at=excluded.inspected_at""",
                (
                    run_id,
                    url,
                    saved_status,
                    page_title,
                    _json(merged),
                    saved_error,
                    datetime.now(timezone.utc).isoformat(),
                ),
            )

    # 관찰한 첨부파일 정보 저장
    def save_attachment(
        self, run_id: str, pblanc_id: str | None, candidate: dict, status: str = "observed"
    ) -> str:
        evidence = candidate.get("evidence") or candidate
        observation_id = str(
            candidate.get("observation_id")
            or hashlib.sha256(
                f"{run_id}|{pblanc_id}|{candidate.get('source_page')}|{candidate.get('file_url') or candidate.get('url')}|{candidate.get('file_name')}".encode()
            ).hexdigest()[:32]
        )
        with self.connect() as con:
            con.execute(
                """INSERT OR REPLACE INTO attachment_observation
                (observation_id,run_id,pblanc_id,source_page_url,file_url,file_name,label,context_text,
                 candidate_role,revision_type,element_kind,element_index,evidence_json,status)
                 VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    observation_id,
                    run_id,
                    pblanc_id,
                    candidate.get("source_page"),
                    candidate.get("file_url") or candidate.get("url"),
                    candidate.get("file_name") or candidate.get("label"),
                    candidate.get("label"),
                    candidate.get("context_text"),
                    candidate.get("candidate_role", candidate.get("role", "unknown")),
                    candidate.get("revision_type", "ordinary"),
                    candidate.get("element_kind"),
                    candidate.get("element_index"),
                    _json(evidence),
                    status,
                ),
            )
        return observation_id

    # PDF 경로와 문서 정보 등록
    def save_document(
        self,
        sha256: str,
        document_id: str,
        file_path: str,
        file_name: str,
        byte_size: int,
        page_count: int,
        verification_status: str = "valid_pdf",
    ) -> None:
        with self.connect() as con:
            con.execute(
                """INSERT INTO document(sha256,document_id,file_path,file_name,byte_size,page_count,verification_status,first_seen_at)
                VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(sha256) DO UPDATE SET
                file_path=excluded.file_path,file_name=COALESCE(document.file_name,excluded.file_name),
                byte_size=excluded.byte_size,page_count=excluded.page_count,verification_status=excluded.verification_status""",
                (
                    sha256,
                    document_id,
                    file_path,
                    file_name,
                    byte_size,
                    page_count,
                    verification_status,
                    datetime.now(timezone.utc).isoformat(),
                ),
            )

    # 다운로드 결과 기록
    def save_download(
        self,
        run_id: str,
        pblanc_id: str | None,
        observation_id: str | None,
        candidate: dict,
        status: str,
        sha256: str | None = None,
        error: str | None = None,
    ) -> None:
        identity = hashlib.sha256(
            f"{run_id}|{pblanc_id}|{observation_id}|{candidate.get('file_url') or candidate.get('url')}|{status}".encode()
        ).hexdigest()[:32]
        with self.connect() as con:
            con.execute(
                """INSERT OR REPLACE INTO download_observation
                (download_id,run_id,pblanc_id,observation_id,source_page_url,file_url,file_name,sha256,status,error,evidence_json)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    identity,
                    run_id,
                    pblanc_id,
                    observation_id,
                    candidate.get("source_page"),
                    candidate.get("file_url") or candidate.get("url"),
                    candidate.get("file_name") or candidate.get("label"),
                    sha256,
                    status,
                    error,
                    _json(candidate.get("evidence") or {}),
                ),
            )

    # 공고와 문서의 연결 저장
    def save_mapping(
        self,
        run_id: str,
        pblanc_id: str,
        sha256: str,
        role: str,
        revision_type: str,
        revision_scope: str,
        current_status: str,
        link_status: str,
        evidence: dict,
    ) -> None:
        with self.connect() as con:
            con.execute(
                """INSERT OR REPLACE INTO notice_document
                (run_id,pblanc_id,sha256,role,revision_type,revision_scope,current_status,link_status,evidence_json)
                VALUES(?,?,?,?,?,?,?,?,?)""",
                (
                    run_id,
                    pblanc_id,
                    sha256,
                    role,
                    revision_type,
                    revision_scope,
                    current_status,
                    link_status,
                    _json(evidence),
                ),
            )

    # 원공고와 정정본의 관계 기록
    def save_correction_relation(
        self,
        run_id: str,
        pblanc_id: str,
        predecessor_pblanc_id: str | None,
        source_url: str | None,
        correction_url: str | None,
        revision_type: str,
        revision_scope: str,
        current_policy: str,
        evidence: dict,
    ) -> None:
        with self.connect() as con:
            con.execute(
                """INSERT OR REPLACE INTO correction_relation
                (run_id,pblanc_id,predecessor_pblanc_id,source_url,correction_url,revision_type,revision_scope,current_policy,evidence_json)
                VALUES(?,?,?,?,?,?,?,?,?)""",
                (
                    run_id,
                    pblanc_id,
                    predecessor_pblanc_id,
                    source_url,
                    correction_url,
                    revision_type,
                    revision_scope,
                    current_policy,
                    _json(evidence),
                ),
            )

    # 정정본 적용 정책 갱신
    def update_correction_policy(
        self, run_id: str, pblanc_id: str, source_url: str, correction_url: str, current_policy: str
    ) -> None:
        with self.connect() as con:
            con.execute(
                """UPDATE correction_relation SET current_policy=?
                WHERE run_id=? AND pblanc_id=? AND source_url=? AND correction_url=?""",
                (current_policy, run_id, pblanc_id, source_url, correction_url),
            )

    # 분석한 페이지 한 장 저장
    def save_parsed_page(
        self,
        sha256: str,
        page_number: int,
        parser_name: str,
        model_name: str,
        prompt_fingerprint: str,
        status: str,
        structured: dict | None,
        error: str | None = None,
    ) -> None:
        with self.connect() as con:
            con.execute(
                """INSERT OR REPLACE INTO parsed_page
                (sha256,page_number,parser_name,model_name,prompt_fingerprint,status,structured_json,error)
                VALUES(?,?,?,?,?,?,?,?)""",
                (
                    sha256,
                    page_number,
                    parser_name,
                    model_name,
                    prompt_fingerprint,
                    status,
                    _json(structured) if structured is not None else None,
                    error,
                ),
            )

    # 주택 선택지와 해당 항목 저장
    def save_option_and_facts(
        self,
        sha256: str,
        page_number: int,
        element: dict,
        option: dict,
        facts: list[dict],
        mapping_status: str = "unconfirmed",
    ) -> str:
        option_id = str(
            option.get("option_id")
            or "opt:"
            + hashlib.sha256(
                f"{sha256}|{page_number}|{element.get('element_id')}|{option.get('label')}|{_json(option)}".encode()
            ).hexdigest()[:20]
        )
        option_payload = dict(option)
        option_payload["option_id"] = option_id
        with self.connect() as con:
            con.execute(
                """INSERT OR REPLACE INTO pdf_option
                (option_id,sha256,source_page,label,applicability_text,mapping_status,source_element_id,option_json)
                VALUES(?,?,?,?,?,?,?,?)""",
                (
                    option_id,
                    sha256,
                    page_number,
                    _text(option.get("label")),
                    _text(option.get("applicability_text")),
                    mapping_status,
                    _text(element.get("element_id")),
                    _json(option_payload),
                ),
            )
            for index, fact in enumerate(facts):
                fact_id = (
                    "fact:"
                    + hashlib.sha256(f"{option_id}|{index}|{_json(fact)}".encode()).hexdigest()[:24]
                )
                number = _int_value(fact.get("value"))
                con.execute(
                    """INSERT OR REPLACE INTO pdf_fact
                    (fact_id,sha256,option_id,source_page,subject,field_name,raw_value,normalized_number,unit_text,condition_text,
                     confidence_status,source_element_id,fact_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        fact_id,
                        sha256,
                        option_id,
                        page_number,
                        _text(fact.get("subject")),
                        str(fact.get("field_name") or "unknown"),
                        _text(fact.get("value")),
                        number,
                        _text(fact.get("unit")),
                        _text(fact.get("condition")),
                        str(fact.get("confidence_status") or "unconfirmed"),
                        _text(element.get("element_id")),
                        _json(fact),
                    ),
                )
        return option_id

    # 공고 공통 항목 저장
    def save_global_fact(self, sha256: str, page_number: int, element: dict, fact: dict) -> str:
        fact_id = (
            "fact:"
            + hashlib.sha256(
                f"{sha256}|{page_number}|{element.get('element_id')}|global|{_json(fact)}".encode()
            ).hexdigest()[:24]
        )
        with self.connect() as con:
            con.execute(
                """INSERT OR REPLACE INTO pdf_fact
                (fact_id,sha256,option_id,source_page,subject,field_name,raw_value,normalized_number,unit_text,condition_text,
                 confidence_status,source_element_id,fact_json) VALUES(?,?,NULL,?,?,?,?,?,?,?,?,?,?)""",
                (
                    fact_id,
                    sha256,
                    page_number,
                    _text(fact.get("subject")),
                    str(fact.get("field_name") or "unknown"),
                    _text(fact.get("value")),
                    _int_value(fact.get("value")),
                    _text(fact.get("unit")),
                    _text(fact.get("condition")),
                    str(fact.get("confidence_status") or "unconfirmed"),
                    _text(element.get("element_id")),
                    _json(fact),
                ),
            )
        return fact_id

    # 현재 사용 중인 PDF 추출 결과 일괄 교체
    def replace_pdf_facts(self, sha256: str, pages: list[dict]) -> dict[str, int]:
        option_count = 0
        fact_count = 0
        with self.connect() as con:
            fingerprint = hashlib.sha256(_json(pages).encode("utf-8")).hexdigest()
            old = con.execute(
                "SELECT fingerprint FROM extraction_version WHERE sha256=?", (sha256,)
            ).fetchone()
            if old and old[0] == fingerprint:
                return {
                    label: con.execute(
                        f"SELECT count(*) FROM {table} WHERE sha256=?", (sha256,)
                    ).fetchone()[0]
                    for label, table in (("facts", "pdf_fact"), ("options", "pdf_option"))
                }
            con.execute(
                "INSERT OR REPLACE INTO extraction_version VALUES(?,?)", (sha256, fingerprint)
            )
            # 새 추출본 적용 전에 이전 주택 선택지의 참조를 보관합니다.
            for table in ("api_pdf_option_match", "reconciliation", "metadata_candidate"):
                clause = (
                    "sha256=? OR option_id IN (SELECT option_id FROM pdf_option WHERE sha256=?)"
                )
                for old_row in con.execute(
                    f"SELECT * FROM {table} WHERE {clause}", (sha256, sha256)
                ):
                    con.execute(
                        "INSERT OR IGNORE INTO derived_archive VALUES(?,?,?)",
                        (table, old_row["run_id"], _json(dict(old_row))),
                    )
            # 파서 교체 전에 이전 선택지를 참조하는 파생 자료를 정리하고 원본 이력을 유지합니다.
            option_ids = [
                str(row[0])
                for row in con.execute(
                    "SELECT option_id FROM pdf_option WHERE sha256=?", (sha256,)
                ).fetchall()
            ]
            con.execute("DELETE FROM api_pdf_option_match WHERE sha256=?", (sha256,))
            con.execute("DELETE FROM reconciliation WHERE sha256=?", (sha256,))
            con.execute("DELETE FROM metadata_candidate WHERE sha256=?", (sha256,))
            if option_ids:
                con.execute(
                    "DELETE FROM metadata_candidate WHERE option_id IN (SELECT option_id FROM pdf_option WHERE sha256=?)",
                    (sha256,),
                )
            con.execute("DELETE FROM pdf_fact WHERE sha256=?", (sha256,))
            con.execute("DELETE FROM pdf_option WHERE sha256=?", (sha256,))
            for page in pages:
                try:
                    page_number = int(page.get("page_number", 0))
                except (TypeError, ValueError):
                    continue
                for element in page.get("elements", []) or []:
                    element_id = element.get("element_id")
                    for fact in element.get("facts", []) or []:
                        fact_id = (
                            "fact:"
                            + hashlib.sha256(
                                f"{sha256}|{page_number}|{element_id}|global|{_json(fact)}".encode()
                            ).hexdigest()[:24]
                        )
                        con.execute(
                            """INSERT OR REPLACE INTO pdf_fact
                            (fact_id,sha256,option_id,source_page,subject,field_name,raw_value,normalized_number,unit_text,
                             condition_text,confidence_status,source_element_id,fact_json)
                            VALUES(?,?,NULL,?,?,?,?,?,?,?,?,?,?)""",
                            (
                                fact_id,
                                sha256,
                                page_number,
                                _text(fact.get("subject")),
                                str(fact.get("field_name") or "unknown"),
                                _text(fact.get("value")),
                                _int_value(fact.get("value")),
                                _text(fact.get("unit")),
                                _text(fact.get("condition")),
                                str(fact.get("confidence_status") or "unconfirmed"),
                                _text(element_id),
                                _json(fact),
                            ),
                        )
                        fact_count += 1
                    for option in element.get("options", []) or []:
                        option_id = str(
                            option.get("option_id")
                            or "opt:"
                            + hashlib.sha256(
                                f"{sha256}|{page_number}|{element_id}|{option.get('label')}|{_json(option)}".encode()
                            ).hexdigest()[:20]
                        )
                        option_payload = dict(option)
                        option_payload["option_id"] = option_id
                        mapping_status = (
                            "unconfirmed"
                            if not option.get("mapping_evidence")
                            else "evidence_recorded_unmapped"
                        )
                        con.execute(
                            """INSERT OR REPLACE INTO pdf_option
                            (option_id,sha256,source_page,label,applicability_text,mapping_status,source_element_id,option_json)
                            VALUES(?,?,?,?,?,?,?,?)""",
                            (
                                option_id,
                                sha256,
                                page_number,
                                _text(option.get("label")),
                                _text(option.get("applicability_text")),
                                mapping_status,
                                _text(element_id),
                                _json(option_payload),
                            ),
                        )
                        option_count += 1
                        for index, fact in enumerate(option.get("facts", []) or []):
                            fact_id = (
                                "fact:"
                                + hashlib.sha256(
                                    f"{option_id}|{index}|{_json(fact)}".encode()
                                ).hexdigest()[:24]
                            )
                            con.execute(
                                """INSERT OR REPLACE INTO pdf_fact
                                (fact_id,sha256,option_id,source_page,subject,field_name,raw_value,normalized_number,unit_text,
                                 condition_text,confidence_status,source_element_id,fact_json)
                                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                                (
                                    fact_id,
                                    sha256,
                                    option_id,
                                    page_number,
                                    _text(fact.get("subject")),
                                    str(fact.get("field_name") or "unknown"),
                                    _text(fact.get("value")),
                                    _int_value(fact.get("value")),
                                    _text(fact.get("unit")),
                                    _text(fact.get("condition")),
                                    str(fact.get("confidence_status") or "unconfirmed"),
                                    _text(element_id),
                                    _json(fact),
                                ),
                            )
                            fact_count += 1
        return {"options": option_count, "facts": fact_count}

    # 문서 해시로 추출 항목 조회
    def facts_for_sha(self, sha256: str) -> list[dict]:
        with self.connect() as con:
            rows = con.execute(
                """SELECT f.*,o.label AS option_label,o.applicability_text AS option_applicability
                FROM pdf_fact f LEFT JOIN pdf_option o ON o.option_id=f.option_id
                WHERE f.sha256=? ORDER BY f.source_page,f.fact_id""",
                (sha256,),
            ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["fact"] = json.loads(item.pop("fact_json") or "{}")
            result.append(item)
        return result

    # 문서 해시로 주택 선택지 조회
    def options_for_sha(self, sha256: str) -> list[dict]:
        with self.connect() as con:
            rows = con.execute(
                "SELECT * FROM pdf_option WHERE sha256=? ORDER BY source_page,option_id", (sha256,)
            ).fetchall()
        facts_by_option = {}
        for item in self.facts_for_sha(sha256):
            if item.get("option_id"):
                facts_by_option.setdefault(str(item["option_id"]), []).append(item)
        result = []
        for row in rows:
            item = dict(row)
            item["option"] = json.loads(item.pop("option_json") or "{}")
            item["facts"] = facts_by_option.get(str(item["option_id"]), [])
            result.append(item)
        return result

    # API와 PDF 선택지의 대응 정보 저장
    def save_api_pdf_option_match(
        self,
        run_id: str,
        pblanc_id: str,
        row_id: str,
        sha256: str,
        option_id: str,
        status: str,
        model_name: str | None,
        evidence: dict,
    ) -> str:
        match_id = (
            "rowoption:"
            + hashlib.sha256(f"{run_id}|{row_id}|{sha256}|{option_id}".encode()).hexdigest()[:24]
        )
        with self.connect() as con:
            con.execute(
                """INSERT OR REPLACE INTO api_pdf_option_match
                (match_id,run_id,pblanc_id,row_id,sha256,option_id,status,model_name,evidence_json)
                VALUES(?,?,?,?,?,?,?,?,?)""",
                (
                    match_id,
                    run_id,
                    pblanc_id,
                    row_id,
                    sha256,
                    option_id,
                    status,
                    model_name,
                    _json(evidence),
                ),
            )
        return match_id

    # 실행별 API와 PDF 연결 조회
    def api_pdf_option_matches_for_run(self, run_id: str) -> list[dict]:
        with self.connect() as con:
            rows = con.execute(
                "SELECT * FROM api_pdf_option_match WHERE run_id=? ORDER BY pblanc_id,row_id,option_id",
                (run_id,),
            ).fetchall()
            rows.extend(
                json.loads(a[0])
                for a in con.execute(
                    "SELECT row_json FROM derived_archive WHERE source_table=? AND run_id=?",
                    ("api_pdf_option_match", run_id),
                )
            )
            rows.sort(
                key=lambda r: tuple(
                    str(r[k] or "") for k in ('pblanc_id', 'row_id', 'option_id', 'match_id')
                )
            )
        return [{**dict(row), "evidence": json.loads(row["evidence_json"] or "{}")} for row in rows]

    # 페이지 조사 이력 조회
    def inspections_for_run(self, run_id: str) -> list[dict]:
        with self.connect() as con:
            rows = con.execute(
                "SELECT * FROM page_inspection WHERE run_id=? ORDER BY inspected_at,url", (run_id,)
            ).fetchall()
        return [{**dict(row), "report": json.loads(row["report_json"] or "{}")} for row in rows]

    # 재사용할 수 있는 최근 페이지 검사 탐색
    def latest_cached_inspection(self, url: str, exclude_run_id: str | None = None) -> dict | None:
        query = """SELECT p.run_id,p.report_json FROM page_inspection p
            WHERE p.url=? AND p.status='checked'"""
        args = [str(url)]
        if exclude_run_id:
            query += " AND p.run_id<>?"
            args.append(str(exclude_run_id))
        query += " ORDER BY p.inspected_at DESC,p.run_id DESC"
        with self.connect() as con:
            rows = con.execute(query, args).fetchall()
        for row in rows:
            try:
                report = json.loads(row[1] or "{}")
            except (TypeError, json.JSONDecodeError):
                continue
            cache = report.get("page_cache") if isinstance(report, dict) else None
            cache_result = cache.get("result") if isinstance(cache, dict) else None
            cache_input = (
                str(cache_result.get("input_url") or "").strip()
                if isinstance(cache_result, dict)
                else ""
            )
            if (
                isinstance(cache, dict)
                and cache.get("version") == 2
                and cache.get("reusable")
                and cache_input == str(url).strip()
            ):
                return report
            # 이전 검사 결과는 페이지 목록이 온전하고 API 원본까지 일치할 때만 재사용합니다.
            if (
                isinstance(report, dict)
                and report.get("correction_check_status") == "checked"
                and isinstance(report.get("inspected_pages"), list)
                and isinstance(report.get("notice_pdf_candidates"), list)
                and isinstance(report.get("attachments"), list)
            ):
                context_rows = self._api_context_rows_for_page(str(row[0]), str(url))
                if context_rows:
                    report["_legacy_api_context_rows"] = context_rows
                    return report
        return None

    # 해당 페이지의 API 문맥 구성
    def _api_context_rows_for_page(self, run_id: str, url: str) -> list[dict]:
        with self.connect() as con:
            rows = con.execute(
                """SELECT a.raw_json FROM api_row a
                WHERE a.run_id=? AND a.pblanc_id IN (
                    SELECT DISTINCT pblanc_id FROM notice_url
                    WHERE run_id=? AND url=? AND source_field='url'
                ) ORDER BY a.row_index""",
                (run_id, run_id, url),
            ).fetchall()
        result = []
        for row in rows:
            try:
                value = json.loads(row[0] or "{}")
            except (TypeError, json.JSONDecodeError):
                continue
            if isinstance(value, dict):
                result.append(value)
        return result

    # 정정 항목별 비교 결과 기록
    def save_revision_fact_comparison(
        self,
        run_id: str,
        pblanc_id: str,
        previous_sha256: str,
        correction_sha256: str,
        scope_key: str,
        field_name: str,
        previous_values: Any,
        correction_values: Any,
        comparison_status: str,
        evidence: dict,
    ) -> str:
        comparison_id = (
            "revision:"
            + hashlib.sha256(
                f"{run_id}|{pblanc_id}|{previous_sha256}|{correction_sha256}|{scope_key}|{field_name}".encode()
            ).hexdigest()[:24]
        )
        with self.connect() as con:
            con.execute(
                """INSERT OR REPLACE INTO revision_fact_comparison
                (comparison_id,run_id,pblanc_id,previous_sha256,correction_sha256,scope_key,field_name,
                 previous_values_json,correction_values_json,comparison_status,evidence_json)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    comparison_id,
                    run_id,
                    pblanc_id,
                    previous_sha256,
                    correction_sha256,
                    scope_key,
                    field_name,
                    _json(previous_values) if previous_values is not None else None,
                    _json(correction_values) if correction_values is not None else None,
                    comparison_status,
                    _json(evidence),
                ),
            )
        return comparison_id

    # 원문 대조 결과 기록
    def save_reconciliation(
        self,
        run_id: str,
        row_id: str | None,
        pblanc_id: str | None,
        option_id: str | None,
        sha256: str | None,
        field_name: str,
        api_value: Any,
        pdf_value: Any,
        status: str,
        evidence: dict,
    ) -> str:
        rec_id = (
            "rec:"
            + hashlib.sha256(
                f"{run_id}|{row_id}|{option_id}|{field_name}|{_json(api_value)}|{_json(pdf_value)}".encode()
            ).hexdigest()[:24]
        )
        with self.connect() as con:
            con.execute(
                """INSERT OR REPLACE INTO reconciliation
                (reconciliation_id,run_id,row_id,pblanc_id,option_id,sha256,field_name,api_value_json,pdf_value_json,status,evidence_json)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    rec_id,
                    run_id,
                    row_id,
                    pblanc_id,
                    option_id,
                    sha256,
                    field_name,
                    _json(api_value) if api_value is not None else None,
                    _json(pdf_value) if pdf_value is not None else None,
                    status,
                    _json(evidence),
                ),
            )
        return rec_id

    # 검토할 문제 등록
    def add_issue(
        self,
        run_id: str,
        entity_type: str,
        entity_id: str | None,
        details: dict,
        severity: str = "warning",
        status: str = "open",
    ) -> str:
        issue_id = (
            "issue:"
            + hashlib.sha256(
                f"{run_id}|{entity_type}|{entity_id}|{_json(details)}".encode()
            ).hexdigest()[:24]
        )
        with self.connect() as con:
            con.execute(
                """INSERT OR REPLACE INTO pipeline_issue
                (issue_id,run_id,entity_type,entity_id,severity,status,details_json,created_at)
                VALUES(?,?,?,?,?,?,?,?)""",
                (
                    issue_id,
                    run_id,
                    entity_type,
                    entity_id,
                    severity,
                    status,
                    _json(details),
                    datetime.now(timezone.utc).isoformat(),
                ),
            )
        return issue_id

    # 같은 API 행에 검색 조건 적용
    def filter_rows(self, run_id: str, filters: dict | None = None) -> list[dict]:
        filters = filters or {}
        rows = self.rows_for_run(run_id)
        region, district, house_type, supply_type, date_start, date_end = _location_and_dates(filters)
        max_deposit = _int_value(filters.get("max_deposit"))
        min_deposit = _int_value(filters.get("min_deposit"))
        max_rent = _int_value(filters.get("max_monthly_rent"))
        min_rent = _int_value(filters.get("min_monthly_rent"))
        filtered = []
        for item in rows:
            row = item["row"]
            if item["row_status"] != "valid":
                continue
            if region and region not in str(row.get("brtcNm") or ""):
                continue
            if district and district not in str(row.get("signguNm") or ""):
                continue
            if house_type and house_type != str(row.get("houseTyNm") or "").strip():
                continue
            if supply_type and supply_type != str(row.get("suplyTyNm") or "").strip():
                continue
            if max_deposit is not None:
                value = _int_value(row.get("rentGtn"))
                if value is None or value > max_deposit:
                    continue
            if min_deposit is not None:
                value = _int_value(row.get("rentGtn"))
                if value is None or value < min_deposit:
                    continue
            if max_rent is not None:
                value = _int_value(row.get("mtRntchrg"))
                if value is None or value > max_rent:
                    continue
            if min_rent is not None:
                value = _int_value(row.get("mtRntchrg"))
                if value is None or value < min_rent:
                    continue
            if date_start or date_end:
                begin = _date_value(row.get("beginDe"))
                end = _date_value(row.get("endDe"))
                if not begin or not end:
                    continue
                if date_start and end < date_start:
                    continue
                if date_end and begin > date_end:
                    continue
            filtered.append(item)
        return filtered

    # API 행과 PDF 선택지별 검색 후보 구성
    def _build_metadata_candidates_for_run(self, run_id: str) -> list[dict]:
        raw_rows = self.rows_for_run(run_id)
        rows_by_notice = {}
        candidates = []

        # 출처를 유지하며 후보에 값 추가
        def add_value(meta: dict, key: str, value: Any, source: str, **extra) -> None:
            if value is None or str(value).strip() == "":
                return
            meta.setdefault(key, []).append({"value": value, "source": source, **extra})
        for item in raw_rows:
            if item["row_status"] != "valid":
                continue
            pid = str(item.get("pblanc_id") or "")
            row = item["row"]
            rows_by_notice.setdefault(pid, []).append(item)
            meta = {}
            for key in UI_FILTER_API_FIELDS:
                add_value(
                    meta,
                    key,
                    row.get(key),
                    "api",
                    row_id=item["row_id"],
                    raw_value=row.get(key),
                    confidence_status="source_original",
                )
            candidates.append(
                {
                    "candidate_id": "api:" + str(item["row_id"]),
                    "pblanc_id": pid,
                    "source_type": "api_row",
                    "row_id": item["row_id"],
                    "sha256": None,
                    "option_id": None,
                    "option_label": None,
                    "condition": None,
                    "mapping_status": "original_api_row",
                    "metadata": meta,
                    "display_name": row.get("pblancNm"),
                }
            )
        shared_by_notice = {}
        shared_fields = ("brtcNm", "signguNm", "beginDe", "endDe", "houseTyNm")
        for pid, items in rows_by_notice.items():
            shared = {}
            for key in shared_fields:
                vals = [str(item["row"].get(key) or "").strip() for item in items]
                unique = {v for v in vals if v}
                if len(vals) > 0 and all(vals) and len(unique) == 1:
                    shared[key] = [
                        {
                            "value": vals[0],
                            "source": "api_notice_consensus",
                            "confidence_status": "unanimous_api_rows",
                        }
                    ]
            shared_by_notice[pid] = shared
        current_docs = [
            m
            for m in self.mappings_for_run(run_id)
            if m.get("current_status") == "current"
            and m.get("link_status") in {"confirmed", "shared_source"}
        ]
        matches = self.api_pdf_option_matches_for_run(run_id)
        confirmed = {
            (m["pblanc_id"], m["sha256"], m["option_id"], m["row_id"]): m
            for m in matches
            if m.get("status") == "confirmed"
        }
        for mapping in current_docs:
            pid = str(mapping["pblanc_id"])
            digest = str(mapping["sha256"])
            options = self.options_for_sha(digest)
            facts = self.facts_for_sha(digest)
            global_facts = [f for f in facts if not f.get("option_id")]

            # 근거 항목을 저장 형식으로 변환
            def fact_record(f: dict) -> dict:
                return {
                    "value": f.get("raw_value"),
                    "unit": f.get("unit_text"),
                    "condition": f.get("condition_text"),
                    "subject": f.get("subject"),
                    "source": "pdf",
                    "sha256": digest,
                    "source_page": f.get("source_page"),
                    "confidence_status": f.get("confidence_status"),
                    "fact": f.get("fact") or {},
                }

            # 추출 항목을 후보에 추가
            def add_fact(meta: dict, f: dict) -> None:
                key = ui_filter_key(f.get("field_name"))
                if not key:
                    return
                add_value(
                    meta,
                    key,
                    f.get("raw_value"),
                    "pdf",
                    **{k: v for k, v in fact_record(f).items() if k not in {"value", "source"}},
                )
            if options:
                for option in options:
                    option_facts = option.get("facts", [])
                    condition_groups = {}
                    for f in option_facts:
                        key = (
                            str(f.get("subject") or "").strip(),
                            str(f.get("condition_text") or "").strip(),
                        )
                        condition_groups.setdefault(key, []).append(f)
                    if not condition_groups:
                        condition_groups[("", "")] = []
                    for (subject, condition), specific_facts in condition_groups.items():
                        meta = {
                            k: [dict(v) for v in vals]
                            for k, vals in shared_by_notice.get(pid, {}).items()
                        }
                        for f in specific_facts:
                            add_fact(meta, f)
                        candidate = {
                            "candidate_id": f"pdf:{pid}:{digest}:{option['option_id']}:{hashlib.sha256((subject+'|'+condition).encode()).hexdigest()[:8]}",
                            "pblanc_id": pid,
                            "source_type": "pdf_option",
                            "row_id": None,
                            "sha256": digest,
                            "option_id": option["option_id"],
                            "option_label": option.get("label"),
                            "condition": condition or subject or None,
                            "mapping_status": (
                                "shared_url_scope_unconfirmed"
                                if mapping.get("link_status") == "shared_source"
                                else "option_level_unmapped"
                            ),
                            "link_status": mapping.get("link_status"),
                            "metadata": meta,
                            "display_name": mapping.get("display_name") or pid,
                            "file_name": mapping.get("file_name"),
                            "source_page": option.get("source_page"),
                        }
                        candidates.append(candidate)
                        for row_id in rows_by_notice.get(pid, []):
                            match = confirmed.get(
                                (pid, digest, str(option["option_id"]), row_id["row_id"])
                            )
                            if not match:
                                continue
                            api_candidate = next(
                                (
                                    c
                                    for c in candidates
                                    if c.get("row_id") == row_id["row_id"]
                                    and c["source_type"] == "api_row"
                                ),
                                None,
                            )
                            if not api_candidate:
                                continue
                            merged = {
                                k: [dict(v) for v in vals]
                                for k, vals in api_candidate["metadata"].items()
                            }
                            for key, vals in meta.items():
                                merged.setdefault(key, []).extend(
                                    dict(v) for v in vals if v.get("source") == "pdf"
                                )
                            candidates.append(
                                {
                                    **candidate,
                                    "candidate_id": f"mapped:{row_id['row_id']}:{option['option_id']}",
                                    "source_type": "api_pdf_confirmed",
                                    "row_id": row_id["row_id"],
                                    "metadata": merged,
                                    "mapping_status": "confirmed_row_option",
                                    "mapping_evidence": match.get("evidence"),
                                }
                            )
            global_groups = {}
            for f in global_facts:
                key = (
                    str(f.get("subject") or "").strip(),
                    str(f.get("condition_text") or "").strip(),
                )
                global_groups.setdefault(key, []).append(f)
            for (subject, condition), group in global_groups.items():
                meta = {
                    k: [dict(v) for v in vals] for k, vals in shared_by_notice.get(pid, {}).items()
                }
                for f in group:
                    add_fact(meta, f)
                candidates.append(
                    {
                        "candidate_id": f"pdf:{pid}:{digest}:global:{hashlib.sha256((subject+'|'+condition).encode()).hexdigest()[:8]}",
                        "pblanc_id": pid,
                        "source_type": "pdf_global",
                        "row_id": None,
                        "sha256": digest,
                        "option_id": None,
                        "option_label": None,
                        "condition": condition or subject or None,
                        "mapping_status": (
                            "shared_url_scope_unconfirmed"
                            if mapping.get("link_status") == "shared_source"
                            else "notice_level_unmapped"
                        ),
                        "link_status": mapping.get("link_status"),
                        "metadata": meta,
                        "display_name": mapping.get("display_name") or pid,
                        "file_name": mapping.get("file_name"),
                    }
                )
        return candidates

    # 검색용 메타데이터 후보 저장
    def save_metadata_candidates(self, run_id: str, candidates: list[dict]) -> None:
        with self.connect() as con:
            con.execute("DELETE FROM metadata_candidate WHERE run_id=?", (run_id,))
            for candidate in candidates:
                con.execute(
                    """INSERT INTO metadata_candidate
                    (run_id,candidate_id,pblanc_id,source_type,row_id,sha256,option_id,condition_text,
                     mapping_status,link_status,metadata_json,evidence_json,display_name,file_name,source_page)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        run_id,
                        str(candidate.get("candidate_id") or ""),
                        str(candidate.get("pblanc_id") or ""),
                        str(candidate.get("source_type") or "unknown"),
                        candidate.get("row_id"),
                        candidate.get("sha256"),
                        candidate.get("option_id"),
                        candidate.get("condition"),
                        candidate.get("mapping_status"),
                        candidate.get("link_status"),
                        _json(candidate.get("metadata") or {}),
                        _json(candidate.get("mapping_evidence") or {}),
                        candidate.get("display_name"),
                        candidate.get("file_name"),
                        candidate.get("source_page"),
                    ),
                )

    # 기존 근거로 검색 후보 재구성
    def rebuild_metadata_candidates(self, run_id: str) -> list[dict]:
        candidates = self._build_metadata_candidates_for_run(run_id)
        self.save_metadata_candidates(run_id, candidates)
        return candidates

    # 실행별 메타데이터 후보 조회
    def metadata_candidates_for_run(self, run_id: str) -> list[dict]:
        with self.connect() as con:
            rows = con.execute(
                "SELECT * FROM metadata_candidate WHERE run_id=? ORDER BY pblanc_id,source_type,candidate_id",
                (run_id,),
            ).fetchall()
            rows.extend(
                json.loads(a[0])
                for a in con.execute(
                    "SELECT row_json FROM derived_archive WHERE source_table=? AND run_id=?",
                    ("metadata_candidate", run_id),
                )
            )
            rows.sort(
                key=lambda r: tuple(
                    str(r[k] or "") for k in ('pblanc_id', 'source_type', 'candidate_id')
                )
            )
        if not rows:
            return self.rebuild_metadata_candidates(run_id)
        result = []
        for row in rows:
            item = dict(row)
            item["metadata"] = json.loads(item.pop("metadata_json") or "{}")
            item["mapping_evidence"] = json.loads(item.pop("evidence_json") or "{}")
            item["condition"] = item.pop("condition_text")
            result.append(item)
        return result

    # 검색 조건에 맞는 후보 선별
    def filter_metadata_candidates(
        self, run_id: str, filters: dict | None = None, source_mode: str = "both"
    ) -> list[dict]:
        filters = filters or {}
        output = []
        allowed = {
            "both": {"api_row", "pdf_option", "pdf_global", "api_pdf_confirmed"},
            "api": {"api_row"},
            "pdf": {"pdf_option", "pdf_global"},
        }.get(source_mode, {"api_row", "pdf_option", "pdf_global", "api_pdf_confirmed"})
        region, district, house_type, supply_type, date_start, date_end = _location_and_dates(filters)
        min_deposit, max_deposit, min_rent, max_rent, api_unit = _money_filters(filters)

        # 대상 필드의 기록 모으기
        def records(candidate, key):
            values = candidate.get("metadata", {}).get(key, [])
            if source_mode == "pdf":
                return [x for x in values if x.get("source") == "pdf"]
            if source_mode == "api":
                return [x for x in values if x.get("source") in {"api", "api_notice_consensus"}]
            return values

        # 문자 조건의 일치 여부 확인
        def text_matches(candidate, key, wanted, exact=False):
            if not wanted:
                return True
            vals = [
                str(x.get("value") or "").strip()
                for x in records(candidate, key)
                if x.get("value") is not None
            ]
            return any((v == wanted if exact else wanted in v) for v in vals)

        # 날짜 조건 검사
        def date_matches(candidate):
            if not date_start and not date_end:
                return True
            begins = [_date_value(x.get("value")) for x in records(candidate, "beginDe")]
            ends = [_date_value(x.get("value")) for x in records(candidate, "endDe")]
            pairs = [(b, e) for b in begins for e in ends if b and e]
            return any(
                (not date_start or e >= date_start) and (not date_end or b <= date_end)
                for b, e in pairs
            )

        # 금액 구간 추출
        def amount_intervals(candidate, key):
            intervals = []
            for item in records(candidate, key):
                if item.get("source") == "api" or item.get("source") == "api_notice_consensus":
                    if item.get("source") == "api_notice_consensus":
                        continue
                    value = _int_value(item.get("value"))
                    if value is not None:
                        scaled = float(value) / 10000.0 if api_unit == "원" else float(value)
                        intervals.append((scaled, scaled))
                elif item.get("source") == "pdf" and item.get("confidence_status") == "explicit":
                    parsed = _pdf_money_interval_manwon(item.get("value"), item.get("unit"))
                    if parsed is not None:
                        intervals.append(parsed)
            return intervals
        for candidate in self.metadata_candidates_for_run(run_id):
            if candidate.get("source_type") not in allowed:
                continue
            if not text_matches(candidate, "brtcNm", region):
                continue
            if not text_matches(candidate, "signguNm", district):
                continue
            if not text_matches(candidate, "houseTyNm", house_type, exact=True):
                continue
            if not text_matches(candidate, "suplyTyNm", supply_type, exact=True):
                continue
            if not date_matches(candidate):
                continue

            # 금액 범위 조건 확인
            def money_ok(key, minimum, maximum):
                if minimum is None and maximum is None:
                    return True
                intervals = amount_intervals(candidate, key)
                if not intervals:
                    return False
                lower = float(minimum) if minimum is not None else float("-inf")
                upper = float(maximum) if maximum is not None else float("inf")
                return any(hi >= lower and lo <= upper for lo, hi in intervals)
            if not money_ok("rentGtn", min_deposit, max_deposit):
                continue
            if not money_ok("mtRntchrg", min_rent, max_rent):
                continue
            output.append(candidate)
        return output

    # 현재 검색할 문서 ID 조회
    def current_document_ids(self, run_id: str, pblanc_ids: list[str]) -> list[str]:
        if not pblanc_ids:
            return []
        placeholders = ",".join("?" for _ in pblanc_ids)
        with self.connect() as con:
            rows = con.execute(
                f"""SELECT DISTINCT d.document_id FROM notice_document nd
                JOIN document d ON d.sha256=nd.sha256
                WHERE nd.run_id=? AND nd.pblanc_id IN ({placeholders})
                AND nd.current_status='current' AND nd.link_status IN ('confirmed','shared_source')""",
                (run_id, *pblanc_ids),
            ).fetchall()
        return [r[0] for r in rows]

    # 통합 공급조건과 출처 저장
    def save_canonical_offers(self, run_id: str, search_offers: list[dict]) -> None:
        with self.connect() as con:
            con.execute("DELETE FROM canonical_offer WHERE run_id=?", (run_id,))
            for offer in search_offers:
                offer_id = str(offer.get("offer_id") or "")
                if not offer_id:
                    continue
                proposal_payload = offer.get("proposal_json") or {}
                if isinstance(proposal_payload, dict) and isinstance(
                    proposal_payload.get("fields"), list
                ):
                    proposal_payload = {
                        **proposal_payload,
                        "fields": [
                            field
                            for field in proposal_payload["fields"]
                            if isinstance(field, dict)
                            and ui_filter_key(field.get("field_name"), field.get("api_field_name"))
                        ],
                    }
                con.execute(
                    """INSERT INTO canonical_offer
                    (run_id,offer_id,scope_id,proposal_key,operation,status,search_eligible,display_name,
                     applicability_scope,option_label,pblanc_ids_json,decision_confidence,model_name,
                     proposal_json,validation_json)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        run_id,
                        offer_id,
                        str(offer.get("scope_id") or ""),
                        str(offer.get("proposal_key") or ""),
                        str(offer.get("operation") or "unresolved"),
                        str(offer.get("status") or "needs_review"),
                        int(bool(offer.get("search_eligible"))),
                        offer.get("display_name"),
                        str(offer.get("applicability_scope") or "unknown"),
                        offer.get("option_label"),
                        _json(offer.get("pblanc_ids") or []),
                        str(offer.get("decision_confidence") or "low"),
                        offer.get("model_name"),
                        _json(proposal_payload),
                        _json(offer.get("validation_json") or {}),
                    ),
                )
                field_index = 0
                for field in offer.get("fields", []) or []:
                    filter_key = ui_filter_key(field.get("field_name"), field.get("api_field_name"))
                    if not filter_key:
                        # 공고 본문의 의미 검색에는 파싱 자료와 Chroma 청크를 사용합니다.
                        continue
                    field_name = filter_key
                    con.execute(
                        """INSERT INTO canonical_offer_field
                        (run_id,offer_id,field_index,field_name,filter_key,raw_value,unit_text,condition_text,
                         applicability_scope,source_type,source_api_row_id,api_field_name,sha256,page_number,
                         option_id,fact_id,comparison_status,confidence,validation_status,evidence_quote,field_json)
                        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            run_id,
                            offer_id,
                            field_index,
                            field_name,
                            filter_key,
                            field.get("raw_value"),
                            field.get("unit_text"),
                            field.get("condition_text"),
                            str(field.get("applicability_scope") or "unknown"),
                            str(field.get("source_type") or "unknown"),
                            field.get("source_api_row_id"),
                            field.get("api_field_name"),
                            field.get("sha256"),
                            field.get("page_number"),
                            field.get("option_id"),
                            field.get("fact_id"),
                            str(field.get("comparison_status") or "unknown"),
                            str(field.get("confidence") or "ambiguous"),
                            str(field.get("validation_status") or "invalid"),
                            field.get("evidence_quote"),
                            _json(field),
                        ),
                    )
                    field_index += 1
                for index, source in enumerate(offer.get("sources", []) or []):
                    con.execute(
                        """INSERT INTO canonical_offer_source
                        (run_id,offer_id,source_index,source_type,source_ref_id,row_id,sha256,option_id,fact_id,
                         page_number,source_url,evidence_quote,validation_status,source_json)
                        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            run_id,
                            offer_id,
                            index,
                            str(source.get("source_type") or "unknown"),
                            str(source.get("source_ref_id") or ""),
                            source.get("row_id"),
                            source.get("sha256"),
                            source.get("option_id"),
                            source.get("fact_id"),
                            source.get("page_number"),
                            source.get("source_url"),
                            source.get("evidence_quote"),
                            str(source.get("validation_status") or "invalid"),
                            _json(source.get("source_json") or {}),
                        ),
                    )
                for document in offer.get("documents", []) or []:
                    sha = str(document.get("sha256") or "")
                    if not sha:
                        continue
                    doc = con.execute(
                        "SELECT document_id FROM document WHERE sha256=?", (sha,)
                    ).fetchone()
                    if not doc:
                        continue
                    con.execute(
                        """INSERT OR IGNORE INTO canonical_offer_document
                        (run_id,offer_id,document_id,sha256,pblanc_id,relation_status) VALUES(?,?,?,?,?,?)""",
                        (
                            run_id,
                            offer_id,
                            str(doc[0]),
                            sha,
                            document.get("pblanc_id"),
                            str(document.get("relation_status") or "current"),
                        ),
                    )

    # 실행별 통합 공급조건 조회
    def canonical_offers_for_run(self, run_id: str, include_review: bool = True) -> list[dict]:
        with self.connect() as con:
            query = "SELECT * FROM canonical_offer WHERE run_id=?"
            args = [run_id]
            if not include_review:
                query += " AND search_eligible=1 AND status='ready_for_filter'"
            query += " ORDER BY display_name,offer_id"
            saved_offers = [dict(row) for row in con.execute(query, args).fetchall()]
            # 공급조건마다 반복 조회하지 않도록 관련 행을 한 번에 가져옵니다.

            # 관련 기록을 키별로 묶기
            def grouped(table, order):
                result = {}
                for row in con.execute(
                    f"SELECT * FROM {table} WHERE run_id=? ORDER BY offer_id,{order}", (run_id,)
                ):
                    result.setdefault(row["offer_id"], []).append(row)
                return result
            fields_by_offer = grouped("canonical_offer_field", "field_index")
            sources_by_offer = grouped("canonical_offer_source", "source_index")
            docs_by_offer = grouped("canonical_offer_document", "document_id,pblanc_id")
            for offer in saved_offers:
                offer["pblanc_ids"] = json.loads(offer.pop("pblanc_ids_json") or "[]")
                offer["proposal"] = json.loads(offer.pop("proposal_json") or "{}")
                if isinstance(offer["proposal"], dict) and isinstance(
                    offer["proposal"].get("fields"), list
                ):
                    offer["proposal"]["fields"] = [
                        field
                        for field in offer["proposal"]["fields"]
                        if isinstance(field, dict)
                        and ui_filter_key(field.get("field_name"), field.get("api_field_name"))
                    ]
                offer["validation"] = json.loads(offer.pop("validation_json") or "{}")
                offer["search_eligible"] = bool(offer.get("search_eligible"))
                fields = fields_by_offer.get(offer["offer_id"], [])
                offer["fields"] = []
                for row in fields:
                    item = dict(row)
                    field_json = json.loads(item.pop("field_json") or "{}")
                    filter_key = ui_filter_key(item.get("field_name"), item.get("api_field_name"))
                    if not filter_key:
                        # 이전 버전의 본문 항목은 기록에 남기고 화면 필터에서 숨깁니다.
                        continue
                    item["field_name"] = filter_key
                    item["filter_key"] = filter_key
                    offer["fields"].append({**item, "field": field_json})
                sources = sources_by_offer.get(offer["offer_id"], [])
                offer["sources"] = [
                    {**dict(row), "source": json.loads(row["source_json"] or "{}")}
                    for row in sources
                ]
                docs = docs_by_offer.get(offer["offer_id"], [])
                offer["documents"] = [dict(row) for row in docs]
        return saved_offers

    # 실행 간 통합 공급조건 비교
    def compare_canonical_offer_runs(self, previous_run_id: str, current_run_id: str) -> dict:

        # 비교 시점의 공급조건 정리
        def snapshot(run_id: str) -> list[dict]:
            saved_offers = self.canonical_offers_for_run(run_id, include_review=True)
            raw_rows = self.rows_for_run(run_id)
            row_hashes = {
                str(row.get("row_id")): str(row.get("row_sha256") or "") for row in raw_rows
            }
            result = []
            for offer in saved_offers:
                fields = []
                for field in offer.get("fields", []) or []:
                    fields.append(
                        {
                            key: field.get(key)
                            for key in (
                                "filter_key",
                                "raw_value",
                                "unit_text",
                                "condition_text",
                                "applicability_scope",
                                "source_type",
                                "api_field_name",
                                "sha256",
                                "page_number",
                                "option_id",
                                "fact_id",
                                "comparison_status",
                                "confidence",
                                "validation_status",
                                "evidence_quote",
                            )
                        }
                    )
                fields.sort(key=_json)
                source_row_hashes = sorted(
                    {
                        row_hashes.get(str(source.get("row_id")), "")
                        for source in offer.get("sources", []) or []
                        if source.get("row_id")
                    }
                )
                documents = sorted(
                    {
                        str(doc.get("sha256") or "")
                        for doc in offer.get("documents", []) or []
                        if doc.get("sha256")
                    }
                )
                item = {
                    "pblanc_ids": sorted(map(str, offer.get("pblanc_ids", []) or [])),
                    "display_name": offer.get("display_name"),
                    "operation": offer.get("operation"),
                    "applicability_scope": offer.get("applicability_scope"),
                    "option_label": offer.get("option_label"),
                    "status": offer.get("status"),
                    "search_eligible": bool(offer.get("search_eligible")),
                    "source_api_row_hashes": source_row_hashes,
                    "fields": fields,
                    "document_sha256s": documents,
                }
                item["comparison_key"] = hashlib.sha256(_json(item).encode("utf-8")).hexdigest()
                result.append(item)
            return result
        previous = snapshot(str(previous_run_id))
        current = snapshot(str(current_run_id))
        previous_by_key: dict[str, list[dict]] = {}
        current_by_key: dict[str, list[dict]] = {}
        for item in previous:
            previous_by_key.setdefault(item["comparison_key"], []).append(item)
        for item in current:
            current_by_key.setdefault(item["comparison_key"], []).append(item)
        unchanged = 0
        previous_only = []
        current_only = []
        for key in sorted(set(previous_by_key) | set(current_by_key)):
            old_items = previous_by_key.get(key, [])
            new_items = current_by_key.get(key, [])
            shared = min(len(old_items), len(new_items))
            unchanged += shared
            previous_only.extend(old_items[shared:])
            current_only.extend(new_items[shared:])

        # 비교 결과 정렬 기준 구성
        def order(item: dict) -> tuple:
            return (
                tuple(item.get("pblanc_ids", [])),
                str(item.get("display_name") or ""),
                str(item.get("option_label") or ""),
                item["comparison_key"],
            )
        previous_only.sort(key=order)
        current_only.sort(key=order)
        return {
            "previous_run_id": str(previous_run_id),
            "current_run_id": str(current_run_id),
            "previous_offer_count": len(previous),
            "current_offer_count": len(current),
            "unchanged_exact_rows": unchanged,
            "previous_only_candidates": previous_only,
            "current_only_candidates": current_only,
            "matching_rule": "모든 정리 필드·원본 행 내용 해시·PDF SHA·상태가 동일한 행만 동일로 셉니다. 다른 행끼리의 대체 관계는 추측하지 않습니다.",
        }

    # 검증된 공급조건에 필터 적용
    def filter_canonical_offers(
        self, run_id: str, filters: dict | None = None, include_review: bool = False
    ) -> list[dict]:
        filters = filters or {}
        region, district, house_type, supply_type, date_start, date_end = _location_and_dates(filters)
        min_deposit, max_deposit, min_rent, max_rent, api_unit = _money_filters(filters)
        candidates = self.canonical_offers_for_run(run_id, include_review=True)
        output = []

        # 항목별 값 추출
        def values(item, key):
            option_sensitive = {"houseTyNm", "suplyTyNm", "rentGtn", "mtRntchrg"}
            return [
                f
                for f in item["fields"]
                if f.get("filter_key") == key
                and f.get("applicability_scope") != "unknown"
                and not (
                    item.get("operation") == "split"
                    and key in option_sensitive
                    and f.get("source_type") == "api"
                )
            ]
        for item in candidates:
            if not include_review and not (
                item.get("search_eligible") and item.get("status") == "ready_for_filter"
            ):
                continue

            # 문자열 조건 확인
            def text_ok(key, wanted, exact=False):
                if not wanted:
                    return True
                found = []
                for field in values(item, key):
                    if (
                        field.get("validation_status") != "verified"
                        or field.get("applicability_scope") == "unknown"
                    ):
                        continue
                    value = str(field.get("raw_value") or "").strip()
                    if value:
                        found.append(value)
                return any(v == wanted if exact else wanted in v for v in found)
            if not text_ok("brtcNm", region):
                continue
            if not text_ok("signguNm", district):
                continue
            if not text_ok("houseTyNm", house_type, True):
                continue
            if not text_ok("suplyTyNm", supply_type, True):
                continue
            if date_start or date_end:
                begins = [
                    _date_value(f.get("raw_value"))
                    for f in values(item, "beginDe")
                    if f.get("validation_status") == "verified"
                ]
                ends = [
                    _date_value(f.get("raw_value"))
                    for f in values(item, "endDe")
                    if f.get("validation_status") == "verified"
                ]
                pairs = [(b, e) for b in begins for e in ends if b and e]
                if not any(
                    (not date_start or e >= date_start) and (not date_end or b <= date_end)
                    for b, e in pairs
                ):
                    continue

            # 금액 조건 확인
            def amount_ok(key, minimum, maximum):
                if minimum is None and maximum is None:
                    return True
                intervals = []
                for field in values(item, key):
                    if (
                        field.get("validation_status") != "verified"
                        or field.get("applicability_scope") == "unknown"
                    ):
                        continue
                    if field.get("source_type") == "api":
                        number = _int_value(field.get("raw_value"))
                        if number is not None:
                            scaled = float(number) / 10000.0 if api_unit == "원" else float(number)
                            intervals.append((scaled, scaled))
                    elif (
                        field.get("source_type") == "pdf" and field.get("confidence") == "explicit"
                    ):
                        parsed = _pdf_money_interval_manwon(
                            field.get("raw_value"), field.get("unit_text")
                        )
                        if parsed is not None:
                            intervals.append(parsed)
                if not intervals:
                    return False
                lower = float(minimum) if minimum is not None else float("-inf")
                upper = float(maximum) if maximum is not None else float("inf")
                return any(hi >= lower and lo <= upper for lo, hi in intervals)
            if not amount_ok("rentGtn", min_deposit, max_deposit):
                continue
            if not amount_ok("mtRntchrg", min_rent, max_rent):
                continue
            output.append(item)
        return output

    # 공급조건에 연결된 유효 문서 ID 조회
    def current_document_ids_for_offers(self, run_id: str, offer_ids: list[str]) -> list[str]:
        scopes = self.current_documents_by_notice_for_offers(run_id, offer_ids)
        blocked = {did for s in scopes for did in s.get("document_rules", {})}
        return sorted({did for s in scopes for did in s["document_ids"] if did not in blocked})

    # 공고별로 유효한 문서 구분
    def current_documents_by_notice_for_offers(
        self, run_id: str, offer_ids: list[str]
    ) -> list[dict]:
        wanted = set(map(str, offer_ids))
        if not wanted:
            return []
        scopes = {}
        selected = {}
        known = {}
        links = {
            (m["pblanc_id"], m["sha256"]): m
            for m in self.mappings_for_run(run_id)
            if m["current_status"] == "current"
            and m["link_status"] in {"confirmed", "shared_source"}
        }
        for o in self.canonical_offers_for_run(run_id):
            for d in o["documents"]:
                pair = (str(d["pblanc_id"]), d["sha256"])
                opts = {
                    str(x["option_id"])
                    for x in o["fields"] + o["sources"]
                    if x.get("sha256") == d["sha256"] and x.get("option_id")
                }
                known.setdefault(pair, set()).update(opts)
                if (
                    o["offer_id"] in wanted
                    and o["status"] == "ready_for_filter"
                    and o["search_eligible"]
                    and d["relation_status"] == "current"
                    and pair in links
                    and pair[0] in map(str, o["pblanc_ids"])
                    and not any(
                        o["validation"].get(k)
                        for k in ("correction_check_uncertain", "partial_parse", "api_only_review")
                    )
                ):
                    selected.setdefault(pair, set()).update(opts)
            if (
                o["offer_id"] in wanted
                and o["search_eligible"]
                and o["status"] == "ready_for_filter"
            ):
                for pid in map(str, o["pblanc_ids"]):
                    scopes.setdefault(
                        pid,
                        {
                            "pblanc_id": pid,
                            "display_name": o["display_name"] or pid,
                            "document_ids": [],
                            "document_rules": {},
                            "status": "no_current_pdf_mapping",
                        },
                    )
        for (pid, digest), opts in sorted(selected.items()):
            m = links[pid, digest]
            did = m["document_id"]
            rule = {}
            if "allowed_pages" in m["evidence"]:
                rule["allowed_pages"] = m["evidence"]["allowed_pages"]
            if known[pid, digest] - opts or m["link_status"] == "shared_source":
                rule.update(restricted_options=True, option_ids=sorted(opts))
            scopes[pid]["document_ids"].append(did)
            scopes[pid]["status"] = "ready"
            if rule:
                scopes[pid]["document_rules"][did] = rule
        return [scopes[k] for k in sorted(scopes)]

    def current_body_scopes(self, run_id: str, filters: dict, include_archived: bool = False) -> list[dict]:
        """읽기 전용: 기존 확정 임대조건과 별개로 현재 PDF의 공통 본문 검색을 허용."""
        from collections import defaultdict
        from notice_field_search import region_key
        from notice_linkage import linkage_evidence, BODY_FACTS, body_filters_supported
        if not body_filters_supported(filters):
            return []
        rows = defaultdict(list)
        for item in self.rows_for_run(run_id):
            rows[str(item["pblanc_id"])].append(item["row"])
        states = {str(x["pblanc_id"]): x.get("effective_lifecycle_status", x.get("lifecycle_status"))
                  for x in self.list_lifecycle(include_archived=True)}
        mappings = self.mappings_for_run(run_id)
        by_hash = defaultdict(set)
        for m in mappings:
            if m["current_status"] == "current":
                by_hash[m["sha256"]].add(str(m["pblanc_id"]))
        scopes = {}
        with self.connect() as con:
            for m in mappings:
                pid, digest = str(m["pblanc_id"]), m["sha256"]
                if pid not in rows or not any(region_key(r.get("brtcNm")) == region_key(filters["brtcNm"]) for r in rows[pid]):
                    continue
                state = states.get(pid, "unknown_period")
                if state == "superseded_by_correction" or (not include_archived and state not in ("active","unknown_period")):
                    continue
                if m["current_status"] != "current" or m["role"] not in ("main_notice","correction_notice"):
                    continue
                count = int(m.get("page_count") or 0)
                if not count:
                    continue
                # 같은 파서/모델/프롬프트에서 전 페이지가 정상 분석된 문서만 허용.
                complete = con.execute("""SELECT 1 FROM parsed_page WHERE sha256=? AND status='parsed'
                    AND structured_json IS NOT NULL AND page_number BETWEEN 1 AND ?
                    GROUP BY parser_name,model_name,prompt_fingerprint HAVING COUNT(DISTINCT page_number)=? LIMIT 1""",
                    (digest,count,count)).fetchone()
                if not complete:
                    continue
                ev = m.get("evidence") or {}
                pages = set(range(1,count+1))
                if "allowed_pages" in ev:
                    pages &= {x for x in (ev["allowed_pages"] or []) if isinstance(x,int)}
                facts = [dict(x) for x in con.execute("""SELECT source_page, field_name, raw_value, subject, condition_text
                    FROM pdf_fact WHERE sha256=? AND confidence_status='explicit' AND option_id IS NULL""",(digest,))
                    if x["source_page"] in pages]
                if not any(f["field_name"] in BODY_FACTS for f in facts):
                    continue
                proof = linkage_evidence(pid,rows[pid],m,facts,by_hash[digest],set(rows))
                if proof is None:
                    continue
                scope = scopes.setdefault(pid,dict(pblanc_id=pid,display_name=rows[pid][0].get("pblancNm") or pid,
                    document_ids=[],document_rules={},status="ready",body_only=True,linkage=[]))
                did = m["document_id"]
                if did not in scope["document_ids"]:
                    scope["document_ids"].append(did)
                scope["document_rules"][did] = dict(allowed_pages=sorted(pages),restricted_options=True,option_ids=[])
                scope["linkage"].append(dict(file_name=m["file_name"],**proof))
        return [scopes[p] for p in sorted(scopes)]

    # 저장된 공급조건 분석 결과 조회
    def cached_canonicalization(self, fingerprint: str) -> dict | None:
        with self.connect() as con:
            row = con.execute(
                "SELECT * FROM canonical_offer_cache WHERE fingerprint=?", (fingerprint,)
            ).fetchone()
        if not row:
            return None
        item = dict(row)
        item["response"] = json.loads(item.pop("response_json") or "{}")
        item["row_map"] = json.loads(item.pop("row_map_json") or "{}")
        return item

    # 공급조건 분석 결과 재사용 정보 저장
    def save_canonicalization_cache(
        self, fingerprint: str, model_name: str, response: dict, row_map: dict
    ) -> None:
        with self.connect() as con:
            con.execute(
                """INSERT OR REPLACE INTO canonical_offer_cache
                (fingerprint,model_name,response_json,row_map_json,created_at) VALUES(?,?,?,?,?)""",
                (
                    fingerprint,
                    model_name,
                    _json(response),
                    _json(row_map),
                    datetime.now(timezone.utc).isoformat(),
                ),
            )

    # 주택 선택지 및 추출 항목 수 집계
    def option_and_fact_counts(self, run_id: str) -> dict:
        with self.connect() as con:
            docs = con.execute(
                """SELECT DISTINCT sha256 FROM download_observation WHERE run_id=? AND sha256 IS NOT NULL
                AND status IN ('valid_pdf','reused_cached_pdf','saved_parse_only')""",
                (run_id,),
            ).fetchall()
            hashes = [x[0] for x in docs]
            if not hashes:
                return {"pdf_options": 0, "pdf_facts": 0}
            slots = ','.join('?' for _ in hashes)
            options = con.execute(
                f"SELECT COUNT(*) FROM pdf_option WHERE sha256 IN ({slots})", hashes
            ).fetchone()[0]
            facts = con.execute(
                f"SELECT COUNT(*) FROM pdf_fact WHERE sha256 IN ({slots})", hashes
            ).fetchone()[0]
        return {"pdf_options": int(options), "pdf_facts": int(facts)}
