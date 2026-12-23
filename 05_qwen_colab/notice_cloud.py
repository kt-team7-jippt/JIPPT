"""인증된 개인 Colab 세션의 조회·갱신·백업 작업."""

import json, threading, time, os, uuid, re, sys
from pathlib import Path
from fastapi import Depends, HTTPException
from myhome_api import fetch_myhome_api, unpack_api_payload, probe_myhome, MyHomeError
from notice_pipeline import run_pipeline
from error_location import error_location
from notice_review import save_review
from map_geometry import prepare_province_geometry, load_province_geometry
from check_pdf import check_one
from collection_control import CollectionStopped, stop_signal, check_stop, resumable

READS = set("""list_runs recovery_summary rows_for_run latest_run_id_for_scope
api_snapshot_delta_for_run latest_run_id compare_canonical_offer_runs gemini_usage_for_run
revision_comparisons_for_run reconciliations_for_run api_pdf_option_matches_for_run list_lifecycle
canonical_offers_for_run inspections_for_run downloads_for_run issues_for_run
current_documents_by_notice_for_offers current_body_scopes document_for_id mappings_for_run last_review facts_for_sha""".split())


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

    def status(self):
        # 서버 시계로 계산해 PC와 Colab의 시각이 달라도 대기 시간이 바뀌지 않습니다.
        with self.control:
            result = dict(self.state, can_stop=True, backup_error=self.backup_error,
                          version=self.store.baseline, detailed_progress=True)
        now = result.pop("_end", None) or time.monotonic()
        started = result.pop("_start", now)
        changed = result.pop("_changed", started)
        result["elapsed"] = round(max(0, now - started), 1)
        result["since_event"] = round(max(0, now - changed), 1)
        return result

    def run(self, args):
        state = self.state
        token = stop_signal.set(self.signal)
        start = time.monotonic()
        state["_start"] = start

        def progress(event):
            # 페이지 검증과 Drive 저장 전에 사용량이 먼저 도착한다.
            if event.get("stage") == "gemini_usage":
                state["api_calls"] = event.get("api_calls", 0)
                return
            item = {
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
            now = time.monotonic()
            stage = item["stage"]
            detail = event.get("detail") or {}
            source = detail.get("source") or event.get("source") or "notice_cloud.py · Cloud.run"
            # 실제로 도달한 위치만 기록합니다. 분기 예측과 요청 인자는 기록하지 않습니다.
            location = (stage, detail.get("phase", ""), event.get("step_name", ""), source)
            with self.control:
                path = state.get("code_path", [])
                if not path or path[-1] != location:
                    state["code_path"] = path[-39:] + [location]
                # 짧은 단계도 다음 화면 갱신 때 볼 수 있게 종류별 최근 50건만 보관합니다.
                # 이전 상태를 읽는 중인 요청에 영향을 주지 않도록 새 목록으로 교체합니다.
                if stage in ("api", "parsing") and detail:
                    item["detail"] = detail
                    history = state.get("history", {})
                    entry = dict(seconds=round(now-start, 2), message=item["message"][:220], **detail)
                    state["history"] = {**history, stage: history.get(stage, [])[-49:] + [entry]}
                state.update(event=item, _changed=now)
            # 이미 받은 유료 응답은 검증과 캐시 저장을 마친 다음 중지합니다.
            if stage == "parsing" and detail.get("phase") in ("validate", "writing"):
                return
            if stage not in ("complete", "register"):
                check_stop()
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
                saved_run = next((r for r in self.store.registry.list_runs() if r["run_id"] == resume), None)
                if not saved_run or not resumable(saved_run) or recovery:
                    raise MyHomeError("이어서 처리할 중단 기록을 다시 선택하세요.")
                api_rows = [saved_api_row["row"] for saved_api_row in self.store.registry.rows_for_run(resume)]
                if len(api_rows) != saved_run["fetched_rows"]:
                    raise MyHomeError("저장된 목록이 불완전합니다. 전체 업데이트로 다시 조회하세요.")
                params = {"source": "saved_snapshot", "resume_of": resume}
                count = None
            elif recovery:
                api_rows = [saved_api_row["row"] for saved_api_row in self.store.registry.rows_for_run(recovery)]
                params = {"source": "saved_snapshot", "recovery_of": recovery}
                count = None
            elif args.get("payload") is not None:
                api_rows, count = unpack_api_payload(args["payload"])
                params = {"source": "uploaded_json"}
            else:
                progress(dict(stage="api", message="마이홈 공고 목록 조회 중"))
                api_rows, stats = fetch_myhome_api(args.get("api_key", ""), progress_callback=progress)
                params = {}
                count = stats["reported_total"]
            if resume or recovery:
                progress(dict(stage="api", message=f"저장 목록 {len(api_rows):,}행 재사용 · 마이홈 호출 생략",
                              current=len(api_rows), total=len(api_rows),
                              detail=dict(phase="reuse", rows=len(api_rows),
                                          source=f"notice_cloud.py:{sys._getframe().f_lineno} · Cloud.run")))
            if not api_rows:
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
                api_rows,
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
            if not recovery and result.get("run_id") and hasattr(self.store,"project"):
                from lh_batch import batch
                self.checkpoint()
                try:
                    summary["lh_supplements"]=batch(self.store,result["run_id"],progress)
                except Exception as exc:
                    summary["lh_error"]=type(exc).__name__
            final = dict(status="done", summary=summary, api_stats=stats)
        except CollectionStopped:
            final = {"status": "stopped"}
        except MyHomeError as exc:
            final["error"] = str(exc)
        except Exception as exc:
            final["error"] = (
                f"{error_location(exc)} · Colab 처리 실패. 최근 진행 단계와 저장된 실행 기록을 확인하세요."
            )
        finally:
            stop_signal.reset(token)
            state.update(saving=True, _changed=time.monotonic())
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
                state.update(final, saving=False, _end=time.monotonic())
                self.lock.release()

    def call(self, name, body):
        reg = self.store.registry
        root = self.store.root
        args = body.get("args", [])
        if name == "status":
            return self.status()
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
            if name == "lh_read":
                from lh_batch import read
                return {p:read(self.store,args[0],p) for p in args[1]}
            if name == "lh_refresh":
                from lh_batch import refresh
                return refresh(self.store,args[0],args[1],reg.rows_for_run(args[0]),bool(body.get("failed_only")))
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
