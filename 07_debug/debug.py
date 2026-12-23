"""터미널과 VS Code에서 같은 원본 모듈을 사용한다."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for folder in sorted(ROOT.glob("0[1-7]_*")):
    sys.path.insert(0, str(folder))

if __name__ == "__main__":
    try:
        from diagnostics import main
    except ModuleNotFoundError as exc:
        sys.exit(f"{exc.name} 설치 필요 · python start.py debug 로 실행하세요.")
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        print("진단 종료")
