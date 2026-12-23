"""PC의 개인 설정만 읽습니다. 이 파일은 Colab 노트북에 포함되지 않습니다."""
import hashlib
import re
from pathlib import Path
import os

DOTENV = Path(__file__).resolve().parents[1] / ".env"
KEYS = ("MYHOME_API_KEY", "GEMINI_API_KEY", "COLAB_INDEX_URL", "RAG_INDEX_TOKEN")


def private_settings(st):
    if os.getenv("TEAM2_USE_DOTENV") != "1" or not DOTENV.is_file():
        return {}
    st.session_state.setdefault("use_local_env", True)
    if not st.checkbox("이 PC의 .env 사용", key="use_local_env"):
        return {}
    from team_settings import settings
    try:
        values = settings(DOTENV)
        values.update(COLAB_INDEX_URL=values["COLAB_API_URL"], RAG_INDEX_TOKEN=values["COLAB_BEARER_TOKEN"])
    except (OSError, UnicodeError):
        st.warning(".env를 읽지 못했습니다. 파일 권한과 UTF-8 저장 형식을 확인하세요.")
        return {}
    saved = {k: (values.get(k) or "").strip() for k in KEYS}
    saved["RAG_INDEX_TOKEN"] = saved["RAG_INDEX_TOKEN"].removeprefix("Bearer ").strip()
    labels = ("마이홈", "Gemini", "Colab 주소", "토큰")
    st.caption("파일에서 확인한 설정 · " + (", ".join(l for k, l in zip(KEYS, labels) if saved[k]) or "없음"))
    st.caption("입력칸은 비워 두면 파일 값을 씁니다. 주소와 토큰은 한 쌍으로 입력하세요.")
    return saved


def resolve(st, saved, api_key, gemini_key, url, token):
    # 수동 주소에 예전 파일의 토큰을 붙이거나 그 반대로 섞지 않습니다.
    saved_url = saved.get("COLAB_INDEX_URL", "").rstrip("/")
    if not url and not token:
        url, token = saved_url, saved.get("RAG_INDEX_TOKEN", "")
    if url and not token or token and not url:
        st.caption("Colab 주소와 토큰을 둘 다 입력하거나 둘 다 비워 주세요.")
    if url and not re.fullmatch(r"https://[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)+", url):
        st.warning("내 Colab에서 표시한 https 주소를 확인하세요. 경로와 토큰을 주소에 포함하지 마세요.")
        return api_key, gemini_key, "", ""
    if url:
        st.caption("Colab 연결 대상 · " + url)
    allow = True
    if url and url != saved_url and (saved.get("MYHOME_API_KEY") or saved.get("GEMINI_API_KEY")):
        key = "allow_file_keys_" + hashlib.sha256(url.encode()).hexdigest()[:16]
        allow = st.checkbox("내 Colab 주소를 확인했습니다. 이 주소에서 .env API 키 사용", key=key)
    if allow:
        api_key = api_key or saved.get("MYHOME_API_KEY", "")
        gemini_key = gemini_key or saved.get("GEMINI_API_KEY", "")
    return api_key, gemini_key, url, token
