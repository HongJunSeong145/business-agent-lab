# 설계 결정 기록 (Final Capstone)

> Project 1의 결정 기록은 `project1/docs/DECISIONS.md`. 형식: 무엇을 / 왜 / 대안. "(제안)"은 승인 전.

| 날짜 | 결정 | 이유 | 대안 |
|---|---|---|---|
| 12-13 | P1 기준 시점을 `project1-baseline` 태그(`2cf4826`)로 고정 | 채점 대상(이후 작업) 구분 | 브랜치로 보존 — 움직일 수 있어 태그가 안전 |
| 12-13 | P1 문서를 `docs/project1/`로 이동 (12-14에 `project1/docs/`로 다시 이동) | 새 `docs/decisions.md`와 `docs/DECISIONS.md`가 대소문자 무시 파일시스템에서 충돌 | 새 문서 이름을 다르게 — 요청한 경로와 어긋남 |
| 12-13 | P1 기준선을 TS 실행이 아니라 문맥 선택 로직의 Python 이식으로 측정 | P1 실행에는 Postgres·LLM 키가 필요하고, 측정하려는 것은 "어떤 근거가 LLM에 전달되는가"라는 결정적 로직 | P1을 그대로 실행 — LLM 출력까지 섞여 검색 품질만 따로 볼 수 없음 |
| 12-13 | (제안) P1 기능 전체가 아니라 추천·판단 경로만 Python으로 새로 작성 | 6일 일정, 사용자가 읽고 고칠 수 있는 규모 | 전체 이식 — 일정상 불가 / TS 유지 + Python 사이드카 — 두 언어를 모두 이해해야 함 |
| 12-13 | (제안) FastAPI + Jinja2 + htmx, Node 빌드 없음 | 한 언어로 전체를 읽을 수 있음, PWA는 manifest + service worker로 충분 | React — 빌드 도구·TS 재도입 |
| 12-13 | (제안) 벡터 DB 없이 numpy 코사인 | 조각 수천 개 이하, 의존성 최소 | pgvector·FAISS — 이 규모에서는 이득 없음 |
| 12-14 | P1 코드 전체를 `project1/`로 이동 (사용자 승인), `render.yaml`은 루트에 두고 P1 서비스에 `rootDir: project1` | 루트를 Python 2.0이 쓰게 하고, P1은 그대로 실행 가능하게 보존. 블루프린트 하나에 2.0 서비스도 추가 예정 | P1을 루트에 두고 Python을 하위 폴더에 — 제출물의 중심이 2.0인데 구조가 뒤바뀜 |
