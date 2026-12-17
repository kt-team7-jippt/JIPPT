"""인증된 개인 Colab 세션의 조회·갱신·백업 작업."""

import json, threading, time, os, uuid, re
from pathlib import Path
from fastapi import Depends, HTTPException
from myhome_api import fetch_myhome_api, unpack_api_payload, probe_myhome, MyHomeError
from notice_pipeline import run_pipeline
from notice_review import save_review
from map_geometry import prepare_province_geometry, load_province_geometry
from check_pdf import check_one
from collection_control import CollectionStopped, stop_signal, check_stop, resumable

READS = set("""list_runs recovery_summary rows_for_run latest_run_id_for_scope
api_snapshot_delta_for_run latest_run_id compare_canonical_offer_runs gemini_usage_for_run
revision_comparisons_for_run reconciliations_for_run api_pdf_option_matches_for_run list_lifecycle
canonical_offers_for_run inspections_for_run downloads_for_run issues_for_run
current_documents_by_notice_for_offers document_for_id mappings_for_run last_review""".split())


class Cloud:
    def __init__(self, store):
        self.store = store
        self.lock = threading.Lock()
        self.control = threading.Lock()
        self.signal = threading.Event()
        self.state = {"status": "idle"}
        self.backup_error = False

    def checkpoint(self):
        try:
            self.store.backup()
            self.backup_error = False
        except Exception:
            self.backup_error = True
            raise

    def run(self, args):
        state = self.state
        token = stop_signal.set(self.signal)
        start = time.monotonic()

        def progress(event):
            # Usage arrives before the page has been validated and written to Drive.
            if event.get("stage") == "gemini_usage":
                state["api_calls"] = event.get("api_calls", 0)
                return
            if event.get("stage") not in ("complete", "register"):
                check_stop()
            state["event"] = {
                k: event[k]
                for k in (
                    "stage",
                    "current",
                    "total",
                    "message",
                    "run_id",
                    "api_calls",
                    "estimated_cost_usd",
                    "input_tokens",
                    "output_tokens",
                )
                if k in event
            }
            if (
                event.get("run_id")
                and time.monotonic() - self.store.last > 180
                and not self.backup_error
            ):
                self.checkpoint()

        started = False
        final = {"status": "failed", "error": "수집이 중단됐습니다. Drive와 API 상태를 확인하세요."}
        try:
            recovery = args.get("recovery_run_id")
            stats = None
            resume = args.get("resume_id")
            if resume:
                row = next((r for r in self.store.registry.list_runs() if r["run_id"] == resume), None)
                if not row or not resumable(row) or recovery:
                    raise MyHomeError("이어서 처리할 중단 기록을 다시 선택하세요.")
                rows = [x["row"] for x in self.store.registry.rows_for_run(resume)]
                if len(rows) != row["fetched_rows"]:
                    raise MyHomeError("저장된 목록이 불완전합니다. 전체 업데이트로 다시 조회하세요.")
                params = {"source": "saved_snapshot", "resume_of": resume}
                count = None
            elif recovery:
                rows = [x["row"] for x in self.store.registry.rows_for_run(recovery)]
                params = {"source": "saved_snapshot", "recovery_of": recovery}
                count = None
            elif args.get("payload") is not None:
                rows, count = unpack_api_payload(args["payload"])
                params = {"source": "uploaded_json"}
            else:
                progress(dict(stage="api", message="마이홈 공고 목록 조회 중"))
                rows, stats = fetch_myhome_api(args.get("api_key", ""), progress_callback=progress)
                params = {}
                count = stats["reported_total"]
            if not rows:
                raise MyHomeError("조회된 공고가 없습니다. 기존 기록은 유지됩니다.")
            opts = {
                k: args[k]
                for k in (
                    "gemini_api_key",
                    "gemini_model",
                    "browser_model",
                    "recovery_run_id",
                    "recovery_index",
                    "max_new_pdf_pages",
                    "use_gemini_page_fallback",
                    "allow_targeted_reconciliation",
                    "gemini_price_config",
                    "force_refresh_attachments",
                )
                if k in args
            }
            for key in ("gemini_model", "browser_model"):
                if key in opts and not re.fullmatch(
                    r"(?:models/)?[A-Za-z0-9._-]{1,100}", opts[key]
                ):
                    raise MyHomeError("모델 이름을 확인하세요.")
            check_stop()
            started = True
            elapsed = time.monotonic() - start
            result = run_pipeline(
                rows,
                str(self.store.root),
                registry_path=str(self.store.db),
                api_request_params=params,
                expected_api_rows=count,
                api_snapshot_complete=bool(stats and stats.get("snapshot_complete")),
                colab_index_url="http://127.0.0.1:8001",
                colab_index_token=os.environ["RAG_INDEX_TOKEN"],
                pre_pipeline_elapsed_seconds=elapsed,
                pre_pipeline_stage_durations={"api": elapsed},
                progress_callback=progress,
                **opts,
            )
            summary = {
                k: result.get(k)
                for k in (
                    "run_id",
                    "totals",
                    "snapshot_delta",
                    "timing",
                    "gemini_page_service",
                    "page_failures",
                    "chroma",
                )
            }
            final = dict(status="done", summary=summary, api_stats=stats)
        except CollectionStopped:
            final = {"status": "stopped"}
        except MyHomeError as exc:
            final["error"] = str(exc)
        except Exception as exc:
            final["error"] = (
                f"{type(exc).__name__} · Colab 처리 실패. 최근 진행 단계와 저장된 실행 기록을 확인하세요."
            )
        finally:
            stop_signal.reset(token)
            state["saving"] = True
            if started or final["status"] == "stopped":
                try:
                    self.checkpoint()
                except Exception:
                    final = dict(
                        status="failed",
                        error="Drive 백업 실패 · Colab을 종료하지 말고 연결과 중복 실행을 확인한 후 백업을 다시 시도하세요.",
                    )
            args.clear()
            with self.control:
                state.update(final, saving=False)
                self.lock.release()

    def call(self, name, body):
        reg = self.store.registry
        root = self.store.root
        args = body.get("args", [])
        if name == "status":
            return dict(self.state, can_stop=True, backup_error=self.backup_error, version=self.store.baseline)
        if name == "stop":
            with self.control:
                if not body.get("id") or self.state.get("id") != body["id"]:
                    raise HTTPException(409, "작업이 변경되었습니다. 상태를 새로 확인하세요.")
                if self.state["status"] == "running" and not self.state.get("saving"):
                    self.signal.set()
                    self.state["stop_requested"] = True
                return {"status": self.state["status"]}
        if name == "start":
            if self.backup_error or not self.lock.acquire(False):
                raise HTTPException(409, "진행 중인 작업 또는 백업 오류를 확인하세요.")
            with self.control:
                self.signal = threading.Event()
                self.state = {"status": "running", "id": uuid.uuid4().hex}
            threading.Thread(target=self.run, args=(body,), daemon=True).start()
            return {"id": self.state["id"]}
        if name == "probe":
            return probe_myhome(body.get("api_key", ""))
        if name in READS:
            return getattr(reg, name)(*args, **body.get("kwargs", {}))
        if name == "audit":
            run = args[0]
            if not re.fullmatch(r"[a-zA-Z0-9._-]{1,150}", run):
                raise ValueError
            for path in (
                root / "audit_runs" / f"audit_report_{run}.json",
                root / "audit_report.json",
            ):
                if path.is_file():
                    obj = json.loads(path.read_text(encoding="utf-8"))
                    if obj.get("run_id") == run:
                        return obj
            return {}
        if name == "geometry":
            return load_province_geometry(root / "province_geometry.json")
        if not self.lock.acquire(False):
            raise HTTPException(409, "수집이 진행 중입니다.")
        try:
            if name == "pdf":
                folder, n = check_one(args[0], root)
                return [
                    [x["file_name"], x["page_count"]]
                    for x in json.loads((folder / "audit.json").read_text(encoding="utf-8"))[
                        "attachments"
                    ]
                ]
            if name == "map":
                prepare_province_geometry(root / "province_geometry.json")
                return True
            if name == "review":
                save_review(reg, *args)
            if name in ("review", "backup"):
                self.checkpoint()
                return True
            raise HTTPException(404, "지원하지 않는 작업입니다.")
        finally:
            self.lock.release()


def install(app, require_token, store):
    cloud = Cloud(store)

    @app.post("/v1/drive/{name}", dependencies=[Depends(require_token)])
    def request(name: str, body: dict):
        try:
            return cloud.call(name, body)
        except HTTPException:
            raise
        except MyHomeError as exc:
            raise HTTPException(400, str(exc)) from None
        except Exception as exc:
            raise HTTPException(
                500, f"{name} · {type(exc).__name__} · Drive 연결과 요청 내용을 확인하세요."
            ) from None

    return cloud
