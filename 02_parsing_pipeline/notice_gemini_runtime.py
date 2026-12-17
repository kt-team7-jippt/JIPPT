"""Gemini 연결을 만들고 API 실패 유형을 구분합니다."""
import re

# 시간 제한을 설정한 Gemini 연결 생성
def create_gemini_client(api_key, timeout_seconds=120):
    from google import genai
    from google.genai import types
    return genai.Client(
        api_key=api_key,
        http_options=types.HttpOptions(
            timeout=int(timeout_seconds * 1000), retry_options=types.HttpRetryOptions(attempts=1)
        ),
    )

# 서비스 오류 유형 판별
def service_error_kind(exc):
    text = f"{type(exc).__name__}: {exc}"
    if re.search(
        r"\b(?:400|401|403|404)\b|UNAUTHENTICATED|PERMISSION_DENIED|INVALID_ARGUMENT", text, re.I
    ):
        return "permanent"
    if re.search(
        r"\b(?:408|429|500|502|503|504)\b|RESOURCE_EXHAUSTED|UNAVAILABLE|"
        r"timeout|timed out|connectionerror|connecterror|disconnect",
        text,
        re.I,
    ):
        return "transient"
    return None

# 서비스 실패 상태 기록
def record_service_failure(state, exc):
    kind = service_error_kind(exc)
    if kind:
        state["last_error_kind"] = kind
        state["last_error_type"] = type(exc).__name__
    if kind == "permanent":
        state["blocked"] = True
    elif kind == "transient":
        state["consecutive"] = int(state.get("consecutive", 0)) + 1
        if state["consecutive"] >= 2:
            state["blocked"] = True
    else:
        state["consecutive"] = 0
    return bool(state.get("blocked"))
