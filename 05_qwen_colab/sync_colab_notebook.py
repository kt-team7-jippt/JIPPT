"""수정한 서비스와 도우미 모듈을 노트북에 다시 포함합니다. 실행하면 셀 출력이 초기화됩니다."""
from __future__ import annotations
import base64
import json
from pathlib import Path
ROOT = Path(__file__).resolve().parent
NOTEBOOK_PATH = ROOT / "main.ipynb"
SERVICE_PATH = ROOT / "notice_pipeline_colab_l4.py"
BEGIN = "SERVICE_SOURCE_BASE64 = \""
END = "\"  # 내장 서비스 코드 끝"
EMBEDDED_CELL = '''# 내장 서비스 코드 시작
SERVICE_SOURCE_BASE64 = ""  # 내장 서비스 코드 끝
import base64
import hashlib
import sys
from pathlib import Path
PROJECT_DIR = Path('/content/project')
PROJECT_DIR.mkdir(parents=True, exist_ok=True)
service_path = PROJECT_DIR / 'notice_pipeline_colab_l4.py'
service_path.write_bytes(base64.b64decode(SERVICE_SOURCE_BASE64, validate=True))
import importlib
HELPERS_BASE64 = {}
for filename, data in HELPERS_BASE64.items():
    (PROJECT_DIR / filename).write_bytes(base64.b64decode(data, validate=True))
    sys.modules.pop(Path(filename).stem, None)
    for cached in (PROJECT_DIR / '__pycache__').glob(Path(filename).stem + '.*.pyc'):
        cached.unlink(missing_ok=True)
importlib.invalidate_caches()
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))
service_hash = hashlib.sha256(service_path.read_bytes()).hexdigest()
print('노트북에 포함된 서비스 파일을 준비했습니다:', service_path.name)
print('파일 크기:', service_path.stat().st_size, 'bytes · SHA256 앞 12자리:', service_hash[:12])
'''
AUTH_CELL = "# 코랩 드라이브 인증 셀\nfrom google.colab import drive\nfrom pathlib import Path\nfrom getpass import getpass\nimport os, time, threading, requests, uuid, secrets\n# 드라이브 인증은 마이홈과 Gemini 키 설정과 별개입니다.\ndrive.mount('/content/drive')\nDRIVE_PROJECT = Path('/content/drive/MyDrive/PublicRentalRAG')\nDRIVE_PROJECT.mkdir(parents=True, exist_ok=True)\nos.environ['NOTICE_CHROMA_PATH'] = str(DRIVE_PROJECT / 'chroma')\nos.environ['COLAB_RUNTIME_ID'] = uuid.uuid4().hex\nos.environ['QWEN_MODEL_ID'] = 'Qwen/Qwen2.5-14B-Instruct'\n# 현재 세션용 토큰을 만들고 마지막 셀에서 연결용으로 표시합니다.\nos.environ['RAG_INDEX_TOKEN'] = secrets.token_urlsafe(32)\n# 기존 ngrok 토큰이 있으면 재사용합니다.\n# 토큰이 없으면 노트북에서 입력값을 가려 받습니다.\n_ngrok_token = ''\nif not _ngrok_token:\n    _ngrok_token = getpass('ngrok 인증 토큰을 붙여넣으세요 (입력 내용은 화면에 표시되지 않습니다): ').strip()\nif not _ngrok_token:\n    raise RuntimeError('Colab 서비스 연결 설정이 누락됐습니다. ngrok 토큰을 입력하세요. 페이지 조사나 Gemini 작업은 시작되지 않았습니다.')\nos.environ['NGROK_AUTHTOKEN'] = _ngrok_token\nCOLAB_RUNTIME_CONFIG_READY = True\nprint('Google Drive 연결 완료 · Chroma 저장 위치:', os.environ['NOTICE_CHROMA_PATH'])\nprint('Colab 서비스 준비 완료 · MyHome/Gemini API 키는 이 노트북에서 입력하지 않습니다.')\n"

# 최신 서비스와 도우미 코드를 두 노트북에 반영
def main() -> None:
    notebook = json.loads(NOTEBOOK_PATH.read_text(encoding="utf-8"))
    deps = (ROOT.parent / "config/requirements-colab.txt").read_text(encoding="utf-8").splitlines()
    installs = [
        c
        for c in notebook["cells"]
        if c["cell_type"] == "code" and "".join(c["source"]).startswith("%pip ")
    ]
    if len(installs) != 1:
        raise SystemExit("패키지 설치 셀이 정확히 하나 있어야 합니다.")
    installs[0]["source"] = [
        "%pip -q install " + " ".join("'" + x + "'" for x in deps if x) + " sentencepiece\n"
    ]
    service_b64 = base64.b64encode(SERVICE_PATH.read_bytes()).decode("ascii")
    replacement = f'{BEGIN}{service_b64}{END}'
    installs[0]["source"].append("!python -m playwright install --with-deps chromium --only-shell\n")
    auth_cells = []
    for cell in notebook.get("cells", []):
        if cell.get("cell_type") != "code":
            continue
        source = "".join(cell.get("source", []))
        if "코랩 드라이브 인증 셀" in source or "def _try_read_colab_secret" in source:
            auth_cells.append(cell)
    if len(auth_cells) != 1:
        raise SystemExit(f"Colab 드라이브 인증 셀이 하나 필요합니다. 발견한 셀 수는 {len(auth_cells)}개입니다.")
    auth_cells[0]["source"] = AUTH_CELL.splitlines(keepends=True)+[
        "os.environ['ZPT_DRIVE_PROJECT']=str(DRIVE_PROJECT)\n"]
    matches = []
    legacy_cells = []
    for cell in notebook.get("cells", []):
        if cell.get("cell_type") != "code":
            continue
        source = "".join(cell.get("source", []))
        if "내장 서비스 코드 시작" in source:
            matches.append(cell)
        elif "service_name = 'notice_pipeline_colab_l4.py'" in source:
            legacy_cells.append(cell)
    if not matches and len(legacy_cells) == 1:
        matches = legacy_cells
        matches[0]["source"] = EMBEDDED_CELL.splitlines(keepends=True)
    if len(matches) != 1:
        raise SystemExit(f"서비스 준비 셀이 하나 필요합니다. 발견한 셀 수는 {len(matches)}개입니다.")
    cell = matches[0]
    bundle = [p for folder in ("01_collection","02_parsing_pipeline","03_storage","04_search")
              for p in (ROOT.parent/folder).glob("*.py")]
    bundle += [ROOT.parent/"03_storage/schema.sql",ROOT.parent/"04_search/region_codes.json",
            ROOT/"drive_storage.py",ROOT/"notice_cloud.py",ROOT/"cloud_assets.py",ROOT/"lh_batch.py",ROOT.parent/"06_ui/notice_extra.py",ROOT.parent/"06_ui/map_geometry.py",
            ROOT.parent/"06_ui/notice_review.py",ROOT.parent/"07_debug/check_pdf.py"]
    helpers={p.name:base64.b64encode(p.read_bytes()).decode("ascii") for p in sorted(bundle)}
    source = EMBEDDED_CELL.replace("HELPERS_BASE64 = {}", "HELPERS_BASE64 = " + repr(helpers))
    first = source.index("SERVICE_SOURCE_BASE64 = \"")
    last = source.index(END, first) + len(END)
    source = source[:first] + replacement + source[last:]
    cell["source"] = source.splitlines(keepends=True)
    for cell in notebook["cells"]:
        if cell["cell_type"] == "code":
            cell.update(outputs=[], execution_count=None)
    NOTEBOOK_PATH.write_text(
        json.dumps(notebook, ensure_ascii=False, indent=1) + "\n",
        encoding="utf-8",
    )
    browser_path = ROOT / "single_url_pdf_test.ipynb"
    if not browser_path.is_file():
        print("main.ipynb 갱신 완료")
        return
    browser = json.loads(browser_path.read_text(encoding="utf-8"))
    scripts = {
        name: base64.b64encode((ROOT.parent / "01_collection" / name).read_bytes()).decode("ascii")
        for name in ("notice_browser.py", "notice_versions.py", "collection_control.py")
    }
    count = 0
    for cell in browser["cells"]:
        if cell["cell_type"] == "code":
            cell.update(outputs=[], execution_count=None)
            for i, line in enumerate(cell["source"]):
                if line.startswith("BROWSER_BASE64 = "):
                    cell["source"][i] = "BROWSER_BASE64 = " + repr(scripts) + "\n"
                    count += 1
    if count != 1:
        raise SystemExit("브라우저 코드가 포함된 셀이 하나 있어야 합니다.")
    browser_path.write_text(
        json.dumps(browser, ensure_ascii=False, indent=1) + "\n", encoding="utf-8"
    )
    print(
        f"{SERVICE_PATH.name}의 변경 내용을 노트북에 반영했습니다. Base64 인코딩 후 {len(service_b64)}자입니다."
    )
if __name__ == "__main__":
    main()
