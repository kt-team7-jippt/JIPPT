"""개인 런타임에 연결된 세션 전용 클라이언트. 파일이나 인증 정보를 디스크에 기록하지 않습니다."""

import time, re, json
import requests

TASKS = {
    "status": "Colab 상태 확인 · notice_cloud.py → Cloud.call",
    "probe": "마이홈 API 점검 · myhome_api.py → probe_myhome",
    "start": "작업 시작 요청 · notice_cloud.py → Cloud.run",
    "backup": "백업 재시도 · drive_storage.py → DriveStorage.backup",
    "map": "지도 준비 · map_geometry.py → prepare_province_geometry",
    "geometry": "지도 조회 · map_geometry.py → load_province_geometry",
    "review": "검토 기록 저장 · notice_review.py → save_review",
    "pdf": "PDF 한 건 검사 · check_pdf.py → check_one",
    "audit": "감사 기록 조회 · notice_cloud.py → Cloud.call",
}


class RemoteRegistry:
    def __init__(self, url, token, progress=None):
        if not re.fullmatch(r"https://[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)+", url):
            raise ValueError("Colab에서 검증한 https 서비스 주소만 입력하세요.")
        if not re.fullmatch(r"[a-zA-Z0-9_-]{20,128}", token):
            raise ValueError("마지막 셀의 Bearer 토큰만 입력하세요.")
        self.url = url
        self.headers = {"Authorization": "Bearer " + token, "ngrok-skip-browser-warning": "1"}
        self.cache = {}
        self.progress = progress

    def call(self, name, body=None):
        if self.progress is None:
            return self._send(name, body)
        label = TASKS.get(name, "저장 기록 조회 · notice_registry.py → " + name)
        with self.progress.wait(label):
            return self._send(name, body)

    def _send(self, name, body):
        try:
            r = requests.post(
                self.url + "/v1/drive/" + name,
                json=body or {},
                headers=self.headers,
                timeout=(8, 1800 if name=="lh_refresh" else 110),
                allow_redirects=False,
            )
            if r.status_code == 401:
                raise RuntimeError("Bearer 토큰이 현재 Colab 세션과 다릅니다.")
            if r.status_code == 404:
                raise RuntimeError("새 배포본의 main.ipynb와 서비스 주소를 확인하세요.")
            if r.status_code != 200:
                detail = r.json().get("detail")
                raise RuntimeError(
                    detail if isinstance(detail, str) else f"Colab HTTP {r.status_code}"
                )
            return r.json()
        except (requests.RequestException, ValueError):
            raise RuntimeError(
                "Colab 응답 확인 실패 · 세션과 터널을 확인하고 재연결하세요. 진행 중인 작업은 중복 실행하지 마세요."
            ) from None

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)

        def read(*args, **kwargs):
            payload = json.loads(json.dumps(dict(args=args, kwargs=kwargs), default=list))
            key = (name, json.dumps(payload, sort_keys=True))
            if name in ("list_runs", "latest_run_id", "latest_run_id_for_scope"):
                return self.call(name, payload)
            if key not in self.cache:
                self.cache[key] = self.call(name, payload)
            elif self.progress is not None:
                self.progress.record("PC 캐시 · colab_client.py → " + name)
            return self.cache[key]

        return read

    def save_remote_review(self, *args):
        self.call("review", dict(args=args))
        self.cache.clear()

    def update(self, opts, callback):
        job = self.call("start", opts)["id"]
        prev = None
        while True:
            state = self.call("status")
            if state.get("id") != job:
                raise RuntimeError("Colab 작업이 변경됐습니다. 저장된 실행을 확인하세요.")
            event = state.get("event")
            if event and event != prev:
                callback(event)
                prev = event
            if state["status"] != "running":
                self.cache.clear()
                if state["status"] == "failed":
                    raise RuntimeError(state["error"])
                return state["summary"], state["api_stats"]
            time.sleep(2)
