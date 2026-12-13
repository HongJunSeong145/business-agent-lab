# KGB_Agent 2.0 계획서 (1단계 산출물, 승인 대기)

- 작성 2026-12-13 · 마감 2026-12-20 23:59 KST · 목표 동결 12/19 12:00
- 근거: `docs/diagnosis.md`(원인 가설·파일럿 수치), `docs/proposal_mapping.md`

## 1. 방향 한 줄

P1의 Next.js 앱을 Python으로 전부 옮기지 않는다. **추천·판단에 필요한 부분만 Python으로 새로 만들고**(자료 업로드 → 분할·그룹 → 에이전트 → 근거 카드 → 업무 보드), P1 코드는 `project1-baseline` 태그로 보존한다.

## 2. 구조

```
kgb/                      # Python 패키지 (FastAPI 앱)
  config.py               # 환경변수 읽기
  db.py, models.py        # SQLAlchemy 2.0. 로컬 SQLite, 배포 Postgres
  ingest/                 # ① 파싱(pdf/docx/xlsx/hwpx/txt) ② 내용 단위 분할 + 메타데이터
  groups.py               # ③ Group Partitioning (자료 그룹·업무 그룹)
  retrieval/              # ④ BM25(kiwipiepy) + 임베딩 + RRF, ⑤ 재정렬(여유 시)
  agent/
    loop.py               # 관찰 → 행동 선택 → 실행 → 기록 (150줄 내외 목표)
    tools.py              # 행동 8개 = 작은 함수 8개
    guards.py             # ⑥ 코드 차단 규칙 (근거 미달 시 recommend 금지, 반복 금지, 최대 6단계)
    grounding.py          # 인용 ↔ 원문 위치 대조 (P1 grounding.ts 이식)
    llm.py                # Anthropic tool calling 래퍼 + 테스트용 가짜 LLM
  web/                    # FastAPI 라우트 + Jinja2 템플릿 + htmx, PWA manifest·service worker
data/demo/                # 가상 데모 자료 (가짜 사업·인물)
eval/                     # python -m eval.run, 평가 세트 CSV, 결과
tests/py/                 # pytest (P1의 tests/ 와 분리)
tests/e2e_py/             # Playwright (Python)
```

선택 이유는 `docs/decisions.md`에 적는다. 요점: 프런트 빌드 도구(Node) 없이 Python과 HTML만 읽으면 전체를 이해할 수 있게 한다. 벡터 DB 대신 numpy 코사인(자료 수백~수천 조각 규모).

## 3. 에이전트 설계

```
run_agent(trigger, workspace) :
  obs = observe(workspace, trigger)                 # 새 파일·파싱 결과, 보드 상태, 질문, 직전 결과
  for step in 1..6:
      choice = llm.choose_tool(objective, obs, trace) # tool calling, 이유(reason) 필수 인자
      choice = guards.check(choice, obs, trace)       # 위반 시 다른 행동으로 바꾸고 '차단 사유'를 기록
      result = tools[choice.name](**choice.args)
      trace.append(obs_summary, choice, reason, result, blocked_by)
      obs = obs.updated_with(result)
      if choice.name in {recommend, abstain, request_missing_info}: break
  else: 강제 종료 → abstain("단계 한도 초과")
```

- 진입: 파일 업로드(선제적) / 사용자 질문
- 차단 규칙(코드): ① 근거 점수 < 기준이면 `recommend` 금지 ② 같은 행동·같은 인자 반복 금지 ③ `update_task_board`는 '제안'으로만 저장(사용자 승인 후 반영) ④ `recommend`의 모든 문장에 인용이 있고 인용이 원문에 실제로 있어야 함
- 근거 점수: 상위 조각의 재정렬 점수 + 질의 핵심어 포함 여부 + 그룹 일치. 기준값은 평가 세트의 dev 분할에서 정하고 test 분할로 측정(과적합 방지)
- `check_consistency`가 이 도메인의 차별점: 기획안 예산 합계 ↔ 정산 xlsx 합계, 회의 결정 기한 ↔ 보드 기한, 교비 사용 규칙(P1 규칙 엔진의 기준 재사용)
- decision trace는 DB 테이블 `agent_steps`에 저장하고 화면 "에이전트 작업 기록" 패널에 표시

## 4. 인수 기준 수치 목표 (제안)

파일럿: P1 Recall@10 0.30, 포함률 0.60 / 단순 BM25 0.85. 데모 자료가 커지면 단순 방법의 수치는 내려갈 것으로 예상한다.

| AC | 원안 | 제안 (강화한 부분 굵게) |
|---|---|---|
| AC1 | 추천 100%에 근거, 클릭 시 이동 | 추천 100%에 근거 + **인용 문자열이 표시된 위치의 원문에 실제로 있음 100%** + Playwright 클릭 이동 |
| AC2 | P1보다 높고 Recall@10 ≥ 0.80 | 유지. nDCG@10 ≥ 0.60 추가. **평가 세트는 검색기 튜닝 전에 동결하고(커밋 해시 기록) test 분할로 보고** |
| AC3 | 답 없는 질의 90% 이상 abstain/request | 유지 + **답 있는 질의의 오거부율 ≤ 15%** 병기 (항상 거부해서 통과하는 것 방지) |
| AC4 | 시나리오 10개 중 8개 이상 | 유지. LLM이 매번 다를 수 있어 **3회 반복, 평균과 최저 모두 보고**. 기대값 = 반드시 거쳐야 할 행동 + 종료 행동 |
| AC5 | 데스크톱 업로드 → 390px 모바일에서 보임 | 유지 (배포 URL에서도 1회 수동 확인) |

## 5. 일정 (하루 하나씩 `main`에 병합)

| 날짜 | 작업 | 끝났다는 기준 |
|---|---|---|
| 12/13(오늘) | 1단계 진단·계획 | 이 문서 승인 |
| 12/14 | Python 골격, `.gitignore` 보강, 데모 자료 초안(사업 4개 × 회의록·기획안·정산, 약 25파일), 파싱·분할 | pytest 분할·메타데이터 통과 |
| 12/15 | 평가 세트 CSV(답 있음 30, 답 없음 10, 시나리오 10) → **사용자 검토 후 동결**, BM25·임베딩·RRF, `eval.run` | P1 기준선 vs BM25/Dense/Hybrid 첫 표 |
| 12/16 | 에이전트 루프·도구 8개·차단 규칙·trace, 근거 충분성 | AC3·AC4 첫 측정 |
| 12/17 | Group Partitioning, 웹 UI(반응형·PWA, 근거 카드, 작업 기록 패널) | AC1·AC2(+그룹) 측정 |
| 12/18 | Playwright E2E, 배포, 버그 수정 | AC5, 배포 URL |
| 12/19 오전 | 최종 측정, `docs/acceptance_results.md`, 데모 시나리오 | 동결 |

밀리면 자르는 순서: 재정렬 → 피그마 비교 → 피드백 가중치 → 배포(로컬 + 데모 영상으로 대체) → HWPX 파싱. 에이전트 루프·근거 표시·일반론 차단·평가 스크립트·기본 UI는 자르지 않는다.

## 6. 위험과 대응

| 위험 | 대응 |
|---|---|
| 이 클라우드 세션의 네트워크가 `api.anthropic.com`·임베딩 API·Hugging Face를 허용하지 않음 → 여기서 실제 LLM으로 AC3·AC4를 잴 수 없음 | 승인 후 해당 호스트 허용·키 등록을 요청. 안 되면 사용자 PC에서 `python -m eval.run --live` 실행, 저장소에는 집계만 |
| 평가 세트를 만든 쪽(Claude)이 검색기도 만듦 → 결과가 좋게 나올 편향 | 사용자 라벨 검토, 튜닝 전 동결, dev/test 분할, 실패 사례를 결과에 그대로 남김 |
| LLM 응답이 실행마다 다름 | 3회 반복 보고, 차단 규칙은 코드로 결정적 |
| 무료 호스팅: 메모리 512MB, 디스크 휘발 | 임베딩은 API 방식(로컬 모델 미탑재), DB는 외부 Postgres |
| 6일 안에 Python 재작성 | P1 기능 전체 이식은 하지 않음(§1). 매일 동작하는 상태로 병합 |
| HWP 파싱 | HWPX만 직접, HWP는 PDF 변환 안내(범위 제외 항목) |

## 7. 승인 전에 정해 주셔야 할 것

질문 목록은 대화 메시지에 함께 정리했다.
