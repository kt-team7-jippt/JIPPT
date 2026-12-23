"""중지 요청은 해당 Colab 작업에만 적용한다. 쓰기 작업이 끝날 때까지 기다린다."""
from contextvars import ContextVar


class CollectionStopped(BaseException):
    """KeyboardInterrupt처럼 요청 단위의 except Exception 처리를 통과해 상위 중지 처리로 전달된다."""


stop_signal = ContextVar("collection_stop", default=None)


def check_stop():
    signal = stop_signal.get()
    if signal is not None and signal.is_set():
        raise CollectionStopped()


def resumable(row):
    """페이지 처리 한도에 도달해 정상 종료한 경우에도 기존 목록에서만 이어서 처리한다."""
    summary = row.get("summary") or {}
    pages = summary.get("pdf_page_requests") or {}
    return bool(row.get("fetched_rows") and (
        row.get("status") in ("interrupted", "failed", "started")
        or pages.get("deferred") or pages.get("blocked") or summary.get("unconfirmed_pages")
    ))
