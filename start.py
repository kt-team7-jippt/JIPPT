"""실제 서비스는 개인 Colab과 Drive만 사용합니다."""
import argparse
import hashlib
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parent
VERSION = sys.version_info[:2]


def check_files():
    for line in (ROOT / "SHA256SUMS.txt").read_text(encoding="utf-8").splitlines():
        digest, name = line.split("  ", 1)
        file = ROOT / name
        if not file.is_file() or hashlib.sha256(file.read_bytes()).hexdigest() != digest:
            raise RuntimeError(f"배포본과 다른 파일 {name} · 직접 수정한 경우 정상입니다.")
    print("배포본 파일 확인 완료")


def prepare(test=False):
    if VERSION not in ((3, 11), (3, 12)) or sys.maxsize <= 2**32:
        raise RuntimeError("64비트 Python 3.11 또는 3.12를 사용하세요.")
    base = Path(os.getenv("LOCALAPPDATA") or Path.home() / ".local/share") / "ZPT"
    folder = base / ("JIPPT-Simple-venv%d%d" % VERSION)
    exe = folder / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    print(f"[1/3] Python 환경 확인 · start.py → prepare · {folder}", flush=True)
    if not exe.is_file() or not (folder / "pyvenv.cfg").is_file():
        print("프로젝트 전용 Python을 준비합니다.", flush=True)
        subprocess.run([sys.executable, "-m", "venv", str(folder)], check=True)
    req = ROOT / "config" / ("requirements-test.txt" if test else "requirements-lite.txt")
    print(f"[2/3] 패키지 확인 · start.py → prepare · {req.name}", flush=True)
    marker = folder / (".drive_tests" if test else ".drive_ui")
    digest = hashlib.sha256(b"".join(f.read_bytes() for f in sorted(req.parent.glob("requirements*.txt")))).digest()
    modules = "import streamlit, streamlit_folium, pymupdf, google.genai, shapely, requests, dotenv"
    if test:
        modules += ", chromadb, fastapi, playwright"
    if (not marker.exists() or marker.read_bytes() != digest or
            subprocess.call([str(exe), "-c", modules], cwd=ROOT)):
        print("실행에 필요한 패키지를 준비합니다.", flush=True)
        subprocess.run([str(exe), "-m", "pip", "install", "-r", str(req)], cwd=ROOT, check=True)
        subprocess.run([str(exe), "-m", "pip", "check"], cwd=ROOT, check=True)
        subprocess.run([str(exe), "-c", modules], cwd=ROOT, check=True)
        marker.write_bytes(digest)
    return str(exe)


def environment():
    env = os.environ.copy()
    for key in ("MYHOME_API_KEY", "GEMINI_API_KEY", "RAG_INDEX_TOKEN", "COLAB_INDEX_URL",
                "NOTICE_DATA_DIR", "ZPT_CLOUD", "ZPT_LITE"):
        env.pop(key, None)
    env["PYTHONPATH"] = os.pathsep.join([str(ROOT)] + [str(p) for p in sorted(ROOT.glob("0?_*")) if p.is_dir()])
    env["STREAMLIT_BROWSER_GATHER_USAGE_STATS"] = "false"
    env["TEAM2_USE_DOTENV"] = "0"
    return env


# 실제 공고 검색 화면을 열고, 개인 설정이 있으면 앱에서 자동으로 연결한다.
def launch(*args):
    file = "06_ui/notice_pipeline_app.py"
    port = 8511
    env = environment()
    create_settings_if_missing()
    env["TEAM2_USE_DOTENV"] = "1"
    env["STREAMLIT_SERVER_HEADLESS"] = "true"
    exe = prepare()
    print(f"[3/3] 화면 시작 · start.py → launch · {ROOT / file} · http://127.0.0.1:{port} · 종료는 Ctrl+C", flush=True)
    cmd = [exe, "-m", "streamlit", "run", file, "--server.address=127.0.0.1",
           f"--server.port={port}", "--server.runOnSave=true", "--server.fileWatcherType=poll"]
    # 첫 실행 이메일 입력을 생략하고 서버가 준비되면 한 번만 브라우저를 연다.
    import webbrowser
    import time
    from urllib.request import urlopen
    url = f"http://127.0.0.1:{port}"
    with subprocess.Popen(cmd + list(args), cwd=ROOT, env=env) as server:
        try:
            for _ in range(120):
                if server.poll() is not None:
                    return server.returncode
                time.sleep(0.25)
                try:
                    with urlopen(url + "/_stcore/health", timeout=1) as response:
                        if response.read().strip() != b"ok":
                            continue
                except OSError:
                    continue
                if not webbrowser.open(url):
                    print("브라우저에서 직접 열어 주세요.", url, flush=True)
                break
            return server.wait()
        except KeyboardInterrupt:
            if server.poll() is None:
                server.terminate()
            return 130


def create_settings_if_missing():
    path = ROOT / ".env"
    if path.exists():
        return
    template = (ROOT / "config/env.template").read_bytes()
    try:
        with path.open("xb") as blank:
            blank.write(template)
    except FileExistsError:
        return
    print("개인 설정 파일을 만들었습니다.", path, flush=True)


# 실행 위치와 상관없이 같은 프로젝트의 파일을 실행한다.
def main():
    parser = argparse.ArgumentParser(description="JIPPT 실행 · 기본값은 앱")
    parser.add_argument("command", nargs="?", choices=("app","check","test","debug","sync","verify","browser","init"), default="app")
    parser.add_argument("args", nargs=argparse.REMAINDER)
    opt = parser.parse_args()
    command = opt.command
    if command == "check":
        check_files()
        return 0
    if command == "init":
        create_settings_if_missing()
        print("개인 설정 위치", ROOT / ".env")
        return 0
    if command == "browser":
        return subprocess.call([prepare(test=True), "-m", "playwright", "install", "chromium"], cwd=ROOT)
    if command == "app":
        return launch(*opt.args)
    if command == "sync":
        return subprocess.call([sys.executable, "05_qwen_colab/sync_colab_notebook.py"], cwd=ROOT)
    env = environment()
    if command == "test":
        env.update(JIPPT_TEST="1", PYTHONPATH=str(ROOT/"tests/guard")+os.pathsep+env["PYTHONPATH"])
        return subprocess.call([prepare(test=True), "tests/run_offline.py"], cwd=ROOT, env=env)
    if command == "verify":
        return subprocess.call([sys.executable, "07_debug/verify_db.py", *opt.args], cwd=ROOT, env=env)
    create_settings_if_missing()
    return subprocess.call([prepare(test=True), "07_debug/debug.py", *opt.args], cwd=ROOT, env=env)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130)
    except (RuntimeError, OSError, subprocess.CalledProcessError) as exc:
        raise SystemExit(f"실행을 중단했습니다. {exc}")
