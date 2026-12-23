"""화면, Colab, 디버거에서 예외가 발생한 코드 위치만 표시한다."""
from pathlib import Path
import traceback

# 호출 순서대로 프로젝트 파일만 남긴다. 키, 입력값, 예외 본문은 출력하지 않는다.
def error_location(exc):
    here = Path(__file__).resolve().parent
    folders = {here}
    if here.name == "02_parsing_pipeline":
        folders.update(here.parent.glob("0?_*"))
        folders.add(here.parent)
    frames = [f"{Path(f.filename).name}:{f.lineno} → {f.name}()"
              for f in traceback.extract_tb(exc.__traceback__)
              if Path(f.filename).resolve().parent in folders]
    return type(exc).__name__ + " · " + (" → ".join(frames[-4:]) or "외부 모듈")
