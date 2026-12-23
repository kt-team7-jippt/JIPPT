# 집피티 메타데이터 v2 · 2026-12-19

이 문서가 이전 v1 안내보다 우선한다. PDF 중심 지도/공고 선택 UI, Gemini 표 분석, PDF 출처 검증, SQLite 스키마와 기존 Qwen 근거 답변 구조는 유지한다.

## 변경사항
- 기존 7개 주제에 계약·재계약, 유의사항·제한사항, 개인정보·기타 안내 추가.
- field_topics: 구체적인 필드 별칭을 복수 주제로 연결한다.
- fact_topics: 필드명뿐 아니라 raw_value, subject, condition_text 안의 구체적 문맥 단서를 함께 이용한다. 불확실한 일반 항목명과 숫자만으로 단정하지 않는다.
- SQLite에서 질문과 맞는 허용 문서/페이지/선택지의 기존 explicit 팩트를 힌트로 활용한다. 추출값이 원문에서 검증됐다는 뜻은 아니다.
- Chroma 새 색인에는 topic_version=topics-v2와 10개 주제 플래그를 보존한다. 기존/미분류 청크도 기본 벡터 검색에 남는다. 기존 scope, 페이지/선택지, 정정본 검증을 유지한다.
- PC와 Colab 검색 protocol을 topics-v2로 맞춘다. 새로운 main.ipynb를 반드시 사용한다. 같은 범위 내에서 검색 후보를 병합하며 잘못된 분류가 다른 공고를 호출할 권한을 부여하지 않는다.

## 동일 DB 사본 읽기 전용 비교
백업 SQLite의 pdf_fact 중 confidence_status=explicit인 2,513행. v1(단일 필드명), v2(복수 주제 + 맥락) 비교, 별도 정답 라벨 검증 없음.
- 분류 가능: 2,090 -> 2,503 (83.17% -> 99.60%)
- 미분류: 423 -> 10 (16.83% -> 0.40%)
- 개선된 행: 413, 기존 분류 손실: 0, 복수 주제 535행.
- 미분류 10건: retention_period 9건(보유 대상/문맥 필드에 명시되지 않아 일반 임대기간 등으로 오인하지 않도록 보류), ai_service_duration 1건(AI 아파트 부가서비스 기간, 임대기간이 아님). 원문 자체에는 더 상세한 설명이 있을 수 있다.
- 자세한 집계: metadata_topic_audit_result.json. 재현: python 07_debug/metadata_topic_audit.py /path/to/notice_registry.sqlite3
- 이 수치는 주제 부여 가능 비율이며 분류의 정답 정확도, RAG Hit@k, 답변 정확도, 파싱 성공률이 아니다. 운영 DB 및 Chroma 변경 없음. Gemini 호출 0회.

## 실행
1. ZIP을 새 폴더에 압축 해제. 진행 중인 수집/백업 확인 후 기존 Colab을 종료하고 새 05_qwen_colab/main.ipynb 실행.
2. 새 주소와 토큰을 PC .env에 설정한다. 기존 Google Drive PublicRentalRAG 사용.
3. Windows py -3.12 start.py, Mac python3.12 start.py.
4. 저장된 실행 복구에서 Gemini 추가 대조 옵션을 끄고 저장된 PDF로 Chroma 색인 갱신을 켜서 기존 파싱본으로 새 주제 색인을 생성한다. 기존 운영 DB에 새 실행 기록을 만드는 작업이므로 사용자가 실행할 때만 변경된다. 임베딩 시간이 걸릴 수 있으며 미파싱 자료는 복구되지 않는다.
5. 전국 재수집은 필수가 아니다. 이전 색인만으로도 기존 범위의 벡터 검색/SQLite 페이지 힌트는 가능하지만 v2 주제 태그 검색 효과를 모두 얻으려면 색인 갱신이 필요하다.

## 검증 범위
메타데이터와 검색 단위 테스트 15/15, 기존 PDF 범위 테스트 6/6. 미분류 필드, 질문의 주제 탐지 실패, 복수 라벨, 근거 범위 제한 및 보완 검색 실패 시 기본 검색 유지 검증. 실제 Colab/Chroma/Qwen으로 답변 정확도와 지연시간을 별도로 검증해야 한다.
