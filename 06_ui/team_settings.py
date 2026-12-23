"""앱과 디버거에서 같은 프로젝트 루트의 개인 설정만 읽는다."""
import os
from pathlib import Path
from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[1]
KEYS = ("MYHOME_API_KEY", "GEMINI_API_KEY", "COLAB_API_URL", "COLAB_BEARER_TOKEN", "DEBUG_DB_PATH")


def settings(path=None):
    # 테스트 중 실제 사용자 키를 불러오지 않는다. OS 환경변수가 파일보다 우선한다.
    values = {} if path is None and os.getenv("JIPPT_TEST") else dotenv_values(
        path or ROOT / ".env", encoding="utf-8-sig", interpolate=False
    )
    cfg = {k: (os.environ.get(k, values.get(k)) or "").strip() for k in KEYS}
    # 주소와 토큰은 같은 설정 출처의 한 쌍만 사용한다.
    for src in (os.environ, values):
        for url, token in (("COLAB_INDEX_URL","RAG_INDEX_TOKEN"), ("COLAB_API_URL","COLAB_BEARER_TOKEN")):
            if src.get(url) or src.get(token):
                cfg["COLAB_API_URL"] = (src.get(url) or "").strip()
                cfg["COLAB_BEARER_TOKEN"] = (src.get(token) or "").strip().removeprefix("Bearer ").strip()
                return cfg
    return cfg


def seed_session(state, values):
    # 사용자가 직접 변경하거나 지운 값은 Rerun 시 유지한다.
    for widget, name in zip(("zpt_myhome", "zpt_gemini", "zpt_colab", "zpt_token"), KEYS):
        state.setdefault(widget, values.get(name, ""))
