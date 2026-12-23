"""notice_pipeline에서 호출하는 PDF 입출력 및 파일 검증 함수."""
from __future__ import annotations
import hashlib, re, uuid
from pathlib import Path
from contextlib import closing
from urllib.parse import urlparse, unquote

# 직접 주소로 PDF 다운로드
def fetch_pdf_bytes(url: str, session=None) -> tuple[bytes, dict]:
    import requests
    s = session or requests.Session()
    try:
        parsed = urlparse(url)
        if parsed.scheme not in ("https", "http") or not parsed.hostname:
            raise ValueError("invalid_http_url")
        r = s.get(
            url, timeout=(15, 60), headers={"User-Agent": "Mozilla/5.0 public-rental-research"}
        )
        r.raise_for_status()
        data = r.content
        content_type = str(r.headers.get("Content-Type", ""))
        if not data.startswith(b"%PDF-"):
            preview = data[:160].decode("utf-8", errors="replace").replace("\n", " ")
            return b"", {
                "verification": "failed",
                "error": "response_not_pdf",
                "http_status": r.status_code,
                "content_type": content_type,
                "final_url": r.url,
                "body_preview": preview,
            }
        import fitz
        with closing(fitz.open(stream=data, filetype="pdf")) as doc:
            if doc.page_count < 1:
                raise ValueError("zero_page_pdf")
            pages = doc.page_count
        digest = hashlib.sha256(data).hexdigest()
        return data, {
            "sha256": digest,
            "page_count": pages,
            "verification": "valid_pdf",
            "byte_size": len(data),
            "content_type": content_type,
            "http_status": r.status_code,
            "final_url": r.url,
        }
    except Exception as exc:
        return b"", {"verification": "failed", "error": f"{type(exc).__name__}: {exc}"}

# PDF의 페이지별 텍스트 추출
def parse_pdf_pages(pdf_bytes: bytes) -> list[dict]:
    import fitz
    with closing(fitz.open(stream=pdf_bytes, filetype="pdf")) as doc:
        pages = []
        for i, page in enumerate(doc):
            text = page.get_text("text")
            pages.append({"page_number": i + 1, "text": text, "has_text": bool(text.strip())})
        return pages

# 임시 파일 작성 후 완성본으로 교체
def _atomic_write(path: Path, content: bytes) -> None:
    temp = path.with_name("." + uuid.uuid4().hex + ".pending")
    try:
        temp.write_bytes(content)
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)

# 안전한 PDF 저장 파일명 생성
def _safe_pdf_name(value: str) -> str:
    name = Path(unquote(str(value or "notice.pdf"))).name
    name = re.sub(r"[^0-9A-Za-z가-힣._() -]+", "_", name).strip(" .") or "notice.pdf"
    if not name.lower().endswith(".pdf"):
        name += ".pdf"
    return name[:156] + ".pdf" if len(name) > 160 else name

# 파일의 실제 해시와 기록값 비교
def _file_has_sha256(path: str | Path, expected: str) -> bool:
    try:
        digest = hashlib.sha256()
        with Path(path).open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
        return digest.hexdigest() == str(expected)
    except OSError:
        return False

# JSON 저장이 가능한 값으로 변환
def _json_safe(value):
    if isinstance(value, bytes):
        return "<바이너리 데이터 생략>"
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items() if k != "_content"}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    return value

