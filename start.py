"""실행 모드를 선택하고 가상환경을 준비합니다."""

from __future__ import annotations
import argparse
import hashlib
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parent
VERSION = sys.version_info[:2]
BASE = "config/requirements-test.txt"
FULL = "config/requirements.txt"


# 배포 파일 누락 및 해시 변경 확인
def inventory(mode):
    manifest = ROOT / "SHA256SUMS.txt"
    if not manifest.is_file():
        raise RuntimeError("SHA256SUMS.txt가 없습니다. 팀 공유 ZIP 전체를 다시 압축 해제하세요.")
    missing, changed = [], []
    for line in manifest.read_text(encoding="utf-8").splitlines():
        digest, name = line.split("  ", 1)
        file = ROOT / name
        if not file.is_file():
            missing.append(name)
        elif mode == "check" and hashlib.sha256(file.read_bytes()).hexdigest() != digest:
            changed.append(name)
    if missing:
        print("누락된 파일", ", ".join(missing), flush=True)
        required = [
            name
            for name in missing
            if name.endswith((".py", ".ipynb", ".json", ".sql"))
            or name.startswith("config/requirements")
        ]
        if mode == "check" or required:
            raise RuntimeError("팀 공유 ZIP을 승인된 공유 위치에서 다시 받고 전부 압축 해제하세요.")
    if changed:
        raise RuntimeError(
            "배포본과 다른 파일이 있습니다. 직접 수정한 내용인지 확인하세요. " + ", ".join(changed)
        )
    if mode == "check":
        print("OK  파일 목록과 SHA-256 일치. 설치와 API 요청은 실행하지 않았습니다.")


# 운영체제별 가상환경 실행 경로 계산
def venv_python(folder):
    return folder / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


# 프로젝트 폴더에서 하위 명령 실행
def invoke(exe, *args, check=True, env=None):
    return subprocess.run([str(exe), *args], cwd=ROOT, check=check, env=env).returncode


# 모드에 맞는 가상환경과 패키지 준비
def prepare(mode):
    # 프로젝트 환경을 이전 버전과 데이터 폴더에서 분리합니다.
    base = Path(os.getenv("LOCALAPPDATA") or Path.home() / ".local/share") / "ZPT"
    folder = base / ("Team2-venv%d%d" % VERSION)
    folder.parent.mkdir(parents=True, exist_ok=True)
    exe = venv_python(folder)
    if not exe.is_file() or not (folder / "pyvenv.cfg").is_file():
        print("프로젝트 전용 Python 가상환경을 준비합니다.", flush=True)
        invoke(sys.executable, "-m", "venv", str(folder))
    invoke(
        exe,
        "-c",
        "import sys; sys.exit(0 if sys.prefix!=sys.base_prefix and sys.version_info[:2]==%r else 1)"
        % (VERSION,),
    )
    if invoke(exe, "-m", "pip", "--version", check=False):
        invoke(exe, "-m", "ensurepip", "--upgrade")
    if mode == "browser":
        invoke(exe, "-m", "pip", "install", "playwright>=1.48,<2")
        invoke(exe, "-m", "playwright", "install", "chromium")
        return exe
    if mode == "pdf-test":
        if invoke(
            exe,
            "-c",
            "from importlib.util import find_spec; import sys; sys.exit(not all(map(find_spec, ['requests','pymupdf'])))",
            check=False,
        ):
            invoke(exe, "-m", "pip", "install", "-r", "config/requirements-pdf.txt")
        return exe
    if mode == "lite":
        requirements = "config/requirements-lite.txt"
        marker = folder / ".lite_ready"
        digest = hashlib.sha256((ROOT / requirements).read_bytes()).digest()
        if (
            not marker.is_file()
            or marker.read_bytes() != digest
            or invoke(
                exe,
                "-c",
                "import streamlit, streamlit_folium, pymupdf, google.genai, shapely, requests",
                check=False,
            )
        ):
            print(
                "화면과 문서 처리 패키지를 준비합니다. 로컬 AI 모델은 설치하지 않습니다.",
                flush=True,
            )
            invoke(exe, "-m", "pip", "install", "-r", requirements)
            invoke(exe, "-m", "pip", "check")
            marker.write_bytes(digest)
        return exe
    if mode == "app":
        env_file = FULL
        marker = folder / ".runtime_ready"
        cmd = ["07_checks/check_runtime.py"]
    else:
        env_file = BASE
        marker = folder / ".team_test_ready"
        cmd = [
            "-c",
            "import streamlit, pymupdf, google.genai, chromadb, fastapi, playwright, httpx, shapely, folium",
        ]
    checksum = hashlib.sha256((ROOT / env_file).read_bytes()).hexdigest().encode()
    if marker.is_file() and marker.read_bytes() == checksum:
        if not invoke(exe, *cmd, check=False):
            if mode == "app" or not invoke(exe, "-m", "pip", "check", check=False):
                return exe
    marker.unlink(missing_ok=True)
    print("필요한 패키지를 설치합니다. 완료될 때까지 이 창을 열어 두세요.", flush=True)
    invoke(exe, "-m", "pip", "install", "-r", env_file)
    if mode == "app":
        if invoke(exe, "-m", "playwright", "install", "chromium", check=False):
            print(
                "Chromium 설치 실패 · C 직접 수집은 계속 사용할 수 있습니다. B 재확인은 python start.py browser 로 설치 후 사용하세요.",
                flush=True,
            )
        invoke(exe, *cmd, "--installed")
    else:
        invoke(exe, "-m", "pip", "check")
        invoke(exe, *cmd)
        marker.write_bytes(checksum)
    return exe


# 실행 옵션을 해석해 앱·데모·검사 시작
def main(args=None):
    parser = argparse.ArgumentParser(description="PublicRentalRAG 팀 공유용 실행 도구")
    parser.add_argument(
        "mode",
        choices=("app", "demo", "test", "check", "setup", "pdf-test", "browser"),
        default="app",
        nargs="?",
        help="app 실사용(기본값), demo 체험, test 자동 테스트, check 압축 해제 결과 확인",
    )
    parser.add_argument(
        "--data-dir", type=Path, help="기존 notice_registry.sqlite3가 들어 있는 run_output 경로"
    )
    parser.add_argument("--drive-root", type=Path, help="Google Drive 데스크톱 내 드라이브 경로")
    parser.add_argument("--import-data", type=Path, help="setup으로 기존 run_output을 한 번 복사")
    parser.add_argument("--url", help="pdf-test에서 확인할 LH 공고 URL")
    parser.add_argument("--local-ai", action="store_true", help="PC에서 임베딩과 Chroma까지 사용")
    opts = parser.parse_args(args)
    if opts.local_ai and opts.mode != "app":
        parser.error("--local-ai는 앱 실행용입니다.")
    if opts.import_data and opts.mode != "setup":
        parser.error("--import-data는 setup에서만 지원합니다.")
    if opts.url and opts.mode != "pdf-test":
        parser.error("--url은 pdf-test에서만 지원합니다.")
    if opts.data_dir and opts.drive_root:
        parser.error("--drive-root 및 --data-dir 중 하나만 선택하세요.")
    if opts.data_dir is not None and opts.mode != "app":
        parser.error("--data-dir 옵션은 실사용 모드에서만 사용합니다.")
    inventory(opts.mode)
    if opts.mode == "check":
        return 0
    if VERSION not in ((3, 11), (3, 12)) or sys.maxsize <= 2**32:
        raise RuntimeError(
            "64비트 Python 3.11을 권장합니다. py -3.11 start.py 로 다시 실행하세요. 3.12도 지원합니다."
        )
    env = os.environ.copy()
    # 하위 모듈도 같은 경로를 찾도록 자식 프로세스에 프로젝트 검색 경로를 전달합니다.
    folders = [
        "01_collection",
        "02_parsing_pipeline",
        "03_storage",
        "04_search",
        "05_qwen_colab",
        "06_ui",
        "07_checks",
    ]
    paths = [str(ROOT / folder) for folder in folders] + [str(ROOT)]
    if env.get("PYTHONPATH"):
        paths.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = os.pathsep.join(paths)
    cloud = opts.mode == "app" and not (opts.data_dir or opts.drive_root or opts.local_ai)
    env["ZPT_CLOUD"] = "1" if cloud else "0"
    if cloud or (opts.mode == "pdf-test" and not opts.drive_root):
        env.pop("NOTICE_DATA_DIR", None)
    elif opts.data_dir is not None:
        selected = opts.data_dir.expanduser().resolve()
        db = selected / "notice_registry.sqlite3"
        valid_db = False
        if db.is_file() and db.stat().st_size >= 100:
            with db.open("rb") as handle:
                valid_db = handle.read(16) == b"SQLite format 3\x00"
        if not valid_db:
            raise RuntimeError(
                "기존 SQLite 파일을 확인할 수 없습니다. run_output 경로와 동기화 상태를 확인하세요."
            )
        env["NOTICE_DATA_DIR"] = str(selected)
    elif opts.mode in ("app", "setup", "pdf-test"):
        from drive_store import drive_root, setup_data

        if opts.drive_root or opts.mode == "setup":
            selected = setup_data(drive_root(opts.drive_root), opts.import_data)
            if opts.mode == "setup":
                print("준비 완료", selected, "· 다음 실행에도 --drive-root 옵션을 입력하세요.")
                return 0
        else:
            selected = Path.home() / "PublicRentalRAG" / "run_output"
        env["NOTICE_DATA_DIR"] = str(selected)
    for key in (
        "GEMINI_API_KEY",
        "MYHOME_API_KEY",
        "COLAB_INDEX_URL",
        "RAG_INDEX_TOKEN",
        "ZPT_DRIVE_MODE",
    ):
        env.pop(key, None)
    env["ZPT_LITE"] = "1" if opts.mode == "app" and not opts.local_ai else "0"
    if opts.mode in ("demo", "test"):
        for key in (
            "NOTICE_DATA_DIR",
            "GEMINI_API_KEY",
            "MYHOME_API_KEY",
            "COLAB_INDEX_URL",
            "RAG_INDEX_TOKEN",
        ):
            env.pop(key, None)
    env["STREAMLIT_BROWSER_GATHER_USAGE_STATS"] = "false"
    exe = prepare("lite" if env["ZPT_LITE"] == "1" else opts.mode)
    if opts.mode == "browser":
        return 0
    commands = {
        "pdf-test": ["07_checks/check_pdf.py", *([opts.url] if opts.url else [])],
        "app": [
            "-m",
            "streamlit",
            "run",
            "06_ui/notice_pipeline_app.py",
            "--server.address",
            "127.0.0.1",
        ],
        "demo": ["06_ui/demo.py"],
        "test": ["-m", "unittest", "discover", "-s", "tests", "-v"],
    }
    print("PublicRentalRAG", opts.mode, flush=True)
    return invoke(exe, *commands[opts.mode], check=False, env=env)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130)
    except (RuntimeError, OSError, subprocess.CalledProcessError) as exc:
        print("실행을 중단했습니다.", exc, file=sys.stderr)
        print(
            "바로 위 오류와 README.md를 확인하세요. 데이터를 삭제할 필요가 없습니다.",
            file=sys.stderr,
        )
        raise SystemExit(1)
