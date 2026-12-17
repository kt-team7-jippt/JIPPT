"""패키지 설치 상태와 Chromium 실행 파일을 확인합니다."""
from pathlib import Path
import hashlib
import subprocess
import sys
from importlib import import_module

# 가상환경의 의존성과 브라우저 설치 상태 확인
def main():
    root = Path(__file__).resolve().parent
    ready = Path(sys.prefix) / ".runtime_ready"
    digest = hashlib.sha256((root.parent / "config/requirements.txt").read_bytes()).hexdigest()
    if "--installed" not in sys.argv and (
        not ready.exists() or ready.read_bytes() != digest.encode()
    ):
        return 1
    if subprocess.call([sys.executable, "-m", "pip", "check"]):
        return 1
    for package in (
        "streamlit",
        "google.genai",
        "pymupdf",
        "chromadb",
        "torch",
        "sentence_transformers",
    ):
        import_module(package)
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        if not Path(pw.chromium.executable_path).is_file():
            print("브라우저 재확인 미설치 · python start.py browser 로 설치할 수 있습니다.")
    if "--installed" in sys.argv:
        if sys.prefix == sys.base_prefix:
            raise RuntimeError("Run this check inside the project venv.")
        ready.write_bytes(digest.encode())
    return 0
if __name__ == "__main__":
    sys.exit(main())
