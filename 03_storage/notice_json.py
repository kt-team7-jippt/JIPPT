"""저장과 검색에서 같은 입력을 일관된 JSON으로 표현합니다."""
import json

# 한글을 유지하고 키 순서를 맞춰 저장값과 비교 지문을 안정적으로 생성
def stable_json(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
