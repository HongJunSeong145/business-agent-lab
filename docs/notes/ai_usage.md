# AI 사용 기록 (README "사용한 AI 시스템·기여·검증" 재료)

| 날짜 | Claude Code가 만든 것·바꾼 것 | 사용자가 검증할 방법 |
|---|---|---|
| 12-13 | `docs/diagnosis.md`(원인 가설), `docs/proposal_mapping.md`, `docs/plan.md`, `docs/decisions.md` 초안 | 가설마다 적힌 파일·행을 직접 열어 확인 |
| 12-13 | `eval/pilot/p1_baseline_pilot.py`: P1 문맥 선택 로직의 Python 이식 + 파일럿 측정 | `python3 eval/pilot/p1_baseline_pilot.py` 재실행. 질의 10개의 정답 라벨(`QUERIES`)을 원문과 대조. `p1_a5()`를 `lib/services/references.ts` `meetingForTask`와 비교 |
| 12-13 | P1 문서 경로 이동(`docs/project1/`), 주석 속 경로 수정 | `git show 8df1eb5 --stat` (코드 동작 변경 없음) |
| 12-14 | P1 코드 `project1/` 이동, `render.yaml` `rootDir` | `cd project1 && pnpm install && pnpm --filter @kgb/rules test && pnpm typecheck` (Claude 실행 결과: 커버리지 100%, 타입 검사 통과, 단위 테스트 135개 통과) |
| 12-14 | 데모 자료 원본 15개 + `data/demo/build_demo.py` | 원본 md를 직접 읽고 사실관계(날짜·금액)가 서로 맞는지, 심어 둔 불일치가 의도대로인지 확인 |
| 12-14 | `kgb/ingest/parse.py`, `kgb/ingest/chunk.py` | `pytest -q` (20개). 조각 확인: 아래 `docs/notes/run.md`의 "조각 보기" 명령 |
