# AI 사용 기록 (README "사용한 AI 시스템·기여·검증" 재료)

| 날짜 | Claude Code가 만든 것·바꾼 것 | 사용자가 검증할 방법 |
|---|---|---|
| 12-13 | `docs/diagnosis.md`(원인 가설), `docs/proposal_mapping.md`, `docs/plan.md`, `docs/decisions.md` 초안 | 가설마다 적힌 파일·행을 직접 열어 확인 |
| 12-13 | `eval/pilot/p1_baseline_pilot.py`: P1 문맥 선택 로직의 Python 이식 + 파일럿 측정 | `python3 eval/pilot/p1_baseline_pilot.py` 재실행. 질의 10개의 정답 라벨(`QUERIES`)을 원문과 대조. `p1_a5()`를 `lib/services/references.ts` `meetingForTask`와 비교 |
| 12-13 | P1 문서 경로 이동(`docs/project1/`), 주석 속 경로 수정 | `git show 8df1eb5 --stat` (코드 동작 변경 없음) |
| 12-14 | P1 코드 `project1/` 이동, `render.yaml` `rootDir` | `cd project1 && pnpm install && pnpm --filter @kgb/rules test && pnpm typecheck` (Claude 실행 결과: 커버리지 100%, 타입 검사 통과, 단위 테스트 135개 통과) |
| 12-14 | 데모 자료 원본 15개 + `data/demo/build_demo.py` | 원본 md를 직접 읽고 사실관계(날짜·금액)가 서로 맞는지, 심어 둔 불일치가 의도대로인지 확인 |
| 12-14 | `kgb/ingest/parse.py`, `kgb/ingest/chunk.py` | `pytest -q` (20개). 조각 확인: 아래 `docs/notes/run.md`의 "조각 보기" 명령 |
| 12-14 | `kgb/retrieval/*`(BM25·LSA·RRF·사전), `eval/run.py`, `eval/queries.csv`·`scenarios.json` 초안(라벨은 사용자 검토 전) | `python -m eval.run --section retrieval`. 정답 라벨은 `eval/queries.csv`의 gold 발췌를 원문에서 찾아 확인 |
| 12-14 | `kgb/groups.py` 사업 배정·그룹 검색 | `pytest tests/py/test_groups.py`. 배정 결과를 `manifest.csv`의 사업 열과 비교 |
| 12-14 | `kgb/agent/*` 루프·도구·차단 규칙·정합성 점검·정책, `eval/run_agent.py` | `python -m eval.run --section agent`의 결정 기록을 읽고 각 지적이 원문·세칙과 맞는지 확인(특히 품의 기한 계산, 10% 기준). 세칙 조항 해석이 학생회 실제 규정과 다르면 `checks.py` 상단 상수 수정 |
| 12-14 | `kgb/web/*`(FastAPI·템플릿·PWA·시드), `tests/py/test_web.py`, `tests/py/test_no_secrets.py` | `pytest -q`. 직접 실행(`docs/notes/run.md` "웹 실행")해서 업로드·근거 클릭·승인을 눌러 보기. 휴대폰으로 같은 계정 로그인 |
| 12-14 | `tests/e2e/test_e2e.py`(Playwright), 스크린숏 | `python -m pytest tests/e2e -q`. `tests/screenshots/keep/` 의 그림이 실제 화면과 같은지 |
| 12-14 | 인용을 원문 기준으로(`Chunk.source`, `cite()`), '행사 뒤 마감' 규칙 수정 | 근거 카드 인용을 원문 화면의 하이라이트와 글자 단위로 비교. 데모 날짜 11/18 에 "뭐부터?"를 물어 제안 기한이 오늘 이후인지 |
| 12-14 | `docs/acceptance_results.md`, `docs/notes/demo_script.md` 초안 | 숫자를 `eval/results/latest.md` 와 대조. 시연 순서는 직접 한 번 따라 해 보고 고치기 |
| 12-14 | 업무 트리거(`kgb/agent/loop.py`·`policy.py`·`checks.py`의 `task_source`·`findings_for_task`), 국서·업무 화면(`kgb/web/templates/dept*.html`·`task.html`, `service.py`), 시드 보드 | 데모 국서 화면에서 업무를 몇 개 골라 "이 업무가 나온 곳"이 정말 그 업무의 출처인지 원문과 대조. 단계 분류(`groups.py` `_STAGE_RULES`)가 학생회 실무 감각과 맞는지. W01–W07 기대가 합리적인지 |
| 12-14 | 달력(`service.calendar_data`, `doc_events`, `calendar.html`), 인적사항·연락처(`kgb/web/contacts.py`, `Contact` 표, 홈 맨 아래), 같은 제안 함께 처리(`proposal_key`) | 달력의 행사일·정산 기한이 실제 일정과 맞는지(원문 링크로 확인). 연락처 구분(학생회 내부·학교·외부·제휴업체)과 칸(학번 없음)이 실제 쓰임에 맞는지. 시연 녹화 때 실제 연락처가 나오지 않는지 |
| 12-14 | 함께 일하기(`kgb/web/collab.py`, 체크리스트·활동 표, 홈 '오늘'·업무 페이지 스레드 템플릿), 업무 관찰의 진행 상황(`loop.py`), 끝낸 항목 제외(`policy.py`), 칸 추가 이주(`db.py`) | `docs/notes/features.md` 를 보며 직접 한 바퀴: 이름·국서 → 새 업무 → 체크리스트 → 메모 → 에이전트에게 묻기 → 체크리스트로 → 승인. 국서원이 실제로 쓸 순서인지, 소식 문구가 자연스러운지 |
| 12-15 | 피드백 반영(`kgb/agent/feedback.py`, 관찰·recommend·차단 규칙·규칙 정책 연결, 업무 스레드 버튼), 자체 사용 점검 수정(app.py 오류 화면·/docs, task.html 스레드, app.js 메모, style.css 폰), `checks.check_board` 사업 범위, 같은 제안 한 줄(`collab.pending_proposals`) | 업무 페이지에서 항목에 '관련 없음'을 누르고 다시 묻기 → 그 항목이 빠지고 "다시 넣지 않았습니다" 문구가 보이는지. '이미 했음'의 범위(어디서든)가 실제 쓰임에 맞는지. 폰으로 업무 페이지·홈을 열어 누르기 편한지 |
