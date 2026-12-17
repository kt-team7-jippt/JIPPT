"""Keep cancellation local to one Colab worker. Never interrupt a write in progress."""
from contextvars import ContextVar


class CollectionStopped(BaseException):
    """Cross request-level except Exception handlers, like KeyboardInterrupt."""


stop_signal = ContextVar("collection_stop", default=None)


def check_stop():
    signal = stop_signal.get()
    if signal is not None and signal.is_set():
        raise CollectionStopped()


def resumable(row):
    """Continue only from an existing list, even when a page budget ended normally."""
    summary = row.get("summary") or {}
    pages = summary.get("pdf_page_requests") or {}
    return bool(row.get("fetched_rows") and (
        row.get("status") in ("interrupted", "failed", "started")
        or pages.get("deferred") or pages.get("blocked") or summary.get("unconfirmed_pages")
    ))
