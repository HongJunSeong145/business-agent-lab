# AI 사용 기록 (README "사용한 AI 시스템·기여·검증" 재료)

| 날짜 | Claude Code가 만든 것·바꾼 것 | 사용자가 검증할 방법 |
|---|---|---|
| 12-13 | `docs/diagnosis.md`(원인 가설), `docs/proposal_mapping.md`, `docs/plan.md`, `docs/decisions.md` 초안 | 가설마다 적힌 파일·행을 직접 열어 확인 |
| 12-13 | `eval/pilot/p1_baseline_pilot.py`: P1 문맥 선택 로직의 Python 이식 + 파일럿 측정 | `python3 eval/pilot/p1_baseline_pilot.py` 재실행. 질의 10개의 정답 라벨(`QUERIES`)을 원문과 대조. `p1_a5()`를 `lib/services/references.ts` `meetingForTask`와 비교 |
| 12-13 | P1 문서 경로 이동(`docs/project1/`), 주석 속 경로 수정 | `git show 8df1eb5 --stat` (코드 동작 변경 없음) |
