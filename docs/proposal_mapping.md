# 프로포절 · 과제 요건 · 구현 위치 · 확인 방법 대응표

> 상태: 초안 (2026-12-13). 프로포절 PDF(`docs/proposal/project-2-proposal.pdf`)와 과제 공지 PDF가 아직 저장소에 없어, 작업 요청서 §1의 요약을 출처로 썼다. PDF를 받으면 문구와 쪽 번호를 대조해 고친다.
> 구현 위치는 계획(`docs/plan.md`) 기준의 예정 경로이며, 구현하면서 실제 경로로 갱신한다.

## A. 프로포절 항목

| # | 프로포절 항목 | 과제 요건 연결 | 구현 위치(예정) | 확인 방법 |
|---|---|---|---|---|
| P1 | 증상 (a) 추천이 업로드 자료와 맞지 않음 → 관련 부분을 찾아 추천 | 평균 이상, 검증 | `kgb/retrieval/` (분할·BM25·임베딩·RRF), `kgb/groups.py` | AC2: `python -m eval.run` Recall@10·nDCG@10, P1 기준선 대비 |
| P2 | 증상 (b) 일반론 → 근거 없으면 지어내지 않음 | 에이전트, 평균 이상 | `kgb/agent/guards.py` (근거 충분성 차단), `abstain`·`request_missing_info` 도구 | AC3: 답 없는 질의 세트 abstain 비율 + 답 있는 질의의 오거부율 |
| P3 | 파일을 내용 단위로 나눠 저장 | 작동하는 프로젝트 | `kgb/ingest/parse_*.py`, `kgb/ingest/chunk.py` | pytest: 문서 유형별 분할 결과·메타데이터·원문 위치 |
| P4 | 답변마다 어느 자료의 어느 부분을 참고했는지 표시 | 검증, 문서화 | 근거 카드 `kgb/web/templates/_evidence_card.html`, 인용 검증 `kgb/agent/grounding.py` | AC1: pytest(인용 문자열이 원문 위치에 실제로 있는지) + Playwright(클릭 시 원문 하이라이트) |
| P5 | ① 다음 할 일 추천 | 에이전트 | `extract_tasks`, `update_task_board`, `recommend` 도구 | AC4 시나리오(회의록 업로드 → 할 일 추출 제안) |
| P6 | ② 참고 레퍼런스 짚어 주기 | 에이전트 | `search_references`, `recommend` | AC1·AC2 |
| P7 | 하나의 데이터를 공유하는 구조(노트북·휴대폰) | 작동하는 프로젝트, 배포 URL | FastAPI 단일 API + 단일 DB, 반응형 + PWA | AC5: Playwright 데스크톱 1440px에서 업로드 → 같은 계정 390px에서 확인 |
| P8 | Python 전환 | 작업 과정·성찰 | 새 Python 앱(`kgb/`). P1 TS 코드는 태그로 보존 | 저장소 구조, 커밋 히스토리 |
| P9 | Figma 설계 검토 | 작업 과정 | `docs/design/` (피그마 캡처 ↔ 구현 스크린샷 비교) | 스크린샷 비교표 (우선순위 3) |
| P10 | Playwright로 기능·디자인 점검 | 검증 | `tests/e2e_py/` 또는 `tests/e2e/` (Python Playwright) | E2E 통과 기록, `tests/screenshots/` |
| P11 | Group Partitioning으로 자료·업무를 성격별로 묶기 | 평균 이상(수업 내용 적용) | `kgb/groups.py` — **해석에 의한 구현** (아래 C) | 그룹 적용 전/후 지표 비교(AC2 표의 별도 행), 업무 보드 부서·단계별 묶음 |
| P12 | "보관 도구" → "근거를 갖고 판단을 돕는 업무 파트너" | 목적·범위 | 에이전트 작업 기록 패널(decision trace) | 영상 시연, AC4 |

## B. 과제 공지 요건

| 요건 | 대응 | 확인 |
|---|---|---|
| 관찰 기반으로 스스로 다음 행동 선택 | `kgb/agent/loop.py`: 매 단계 관찰 요약 → LLM 도구 선택(이유 포함) → 코드 차단 규칙 → 실행 → 기록 | AC4 + decision trace 화면 |
| 인수 기준 3~5개, 확인 가능한 결과 | AC1~AC5, 각 확인 명령어 | `docs/acceptance_results.md` |
| 공개 저장소, 개발 과정이 히스토리에 드러남 | 작게 자주 커밋, 단계별 `main` 병합 | git log |
| README 1,500단어 이내 (사용자 작성) | 재료만 제공: `docs/notes/worklog.md`, `docs/notes/ai_usage.md`, 실행 명령어 | 사용자 |
| 자격 증명·개인정보·의존성·산출물·영상 커밋 금지 | `.gitignore` 보강, `.env.example`만, 가상 데모 데이터만 | pytest `test_no_secrets` + 히스토리 점검 기록 |
| Raw agent output 금지 | Claude는 README를 쓰지 않음 | — |
| 평균 이상 | 학생회 도메인 판단(예산↔정산 불일치, 회의 결정↔보드 불일치, 교비 규칙)을 도구로 구현 + 측정된 개선 | `check_consistency` 시나리오, AC2·AC3 수치 |
| 10~20분 영상 | `docs/notes/demo_script.md` | 사용자 |

## C. Group Partitioning — 해석에 의한 구현

`docs/course/`에 강의 자료가 없어 작업 요청서 §6-③의 해석을 따른다. 강의 자료를 받으면 정의를 대조해 이 절을 고친다.

- **자료 그룹** = 사업 × 문서 성격(회의록·기획안·정산·기타). 사업 배정은 메타데이터(파일명, 본문의 사업명)를 먼저 보고, 없으면 기존 그룹과의 유사도로 정함
- **업무 그룹** = 부서(기획·재정·사무·홍보·집행) × 진행 단계(기획·준비·집행·정산)
- **쓰이는 곳** (실제로 쓰이지 않으면 구현하지 않은 것으로 본다)
  1. 검색 범위 좁히기: 현재 사업 그룹을 먼저 검색하고, 근거가 부족하면 같은 문서 성격의 다른 사업 그룹으로 넓힘 (증상 a2·a3 대응)
  2. 국서별 업무 공간(`/depts/{국서}`): 사업 → 진행 단계별 묶음 (`task_group`, `task_stage`). 단계는 업무 제목 낱말 규칙, 기본값 '준비' — 판단이 단순한 것은 한계로 둠
  3. 다양성 조정: 상위 결과가 한 그룹에 몰리지 않게 조정
- **측정**: AC2 표에 "Hybrid"와 "Hybrid + 그룹" 행을 따로 둔다. 그룹이 지표를 낮추면 그대로 보고한다

## D. 구현 상태 (12-15 기준, 프로포절 대비)

| 항목 | 상태 | 비고 |
|---|---|---|
| P1–P8, P10–P12 | 구현 | 수치는 `docs/acceptance_results.md`. AC3(답 있는 질의 잘못 차단 9/30)은 기준 미달 그대로 보고 |
| 사용자 피드백 반영 (👍·👎·이미 했음·관련 없음) | 구현 (12-15) | 이전에는 저장만 하고 에이전트가 읽지 않았음. 이제 관찰에 들어가고, '이미 했음'·같은 맥락의 '관련 없음'은 다시 권하지 않음 (`kgb/agent/feedback.py`) |
| P9 Figma 설계 검토 | 미구현 | 이 환경에 Figma 연결이 없고 figma.com 접속이 막혀 있음. 피그마 화면을 PNG 로 내보내 주면 `docs/design/` 에 구현 스크린숏과 나란히 비교표를 만든다 |
| Claude 정책 측정 (`--live`) | 미측정 | API 키 필요. 규칙 정책 수치만 있음 |
| 2.0 배포 URL | 배포됨 (12-16) | https://kgb-agent-2.onrender.com — Render 별도 서비스 kgb-agent-2 + 별도 무료 DB kgb2-db, 작업 브랜치에서 자동 배포. P1(kgb-agent)은 그대로 |
