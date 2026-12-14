# 실행 명령어 (README 재료)

## 설치 (Python 3.11 이상)
```bash
python -m venv .venv
```
```bash
source .venv/bin/activate
```
```bash
pip install -e ".[dev]"
```

## 테스트
```bash
pytest -q
```

## 데모 자료 다시 만들기 (원본 md를 고쳤을 때만, PDF에는 Chromium 필요)
```bash
CHROME_PATH=/path/to/chrome python data/demo/build_demo.py
```

## 파일 하나의 조각 보기
```bash
python -c "from kgb.ingest.parse import parse_file; from kgb.ingest.chunk import chunk_document; [print(c.part, '|', c.location_label(), '|', c.text[:80].replace(chr(10), ' / ')) for c in chunk_document(parse_file('data/demo/files/제12차_정기회의록_20261027.pdf'))]"
```

## Project 1 기준선 파일럿
```bash
python eval/pilot/p1_baseline_pilot.py
```

## 웹 실행 (로컬, SQLite)
계정과 가상 데모 자료 넣기. 비밀번호를 비워 두면 무작위로 만들어 한 번 보여 줌. 시연에서 직접 올릴 제14차 회의록·꿀잠키트 정산서는 빠져 있음
```bash
KGB_TODAY=2026-11-18 python -m kgb.web.seed --demo
```
서버
```bash
KGB_TODAY=2026-11-18 uvicorn kgb.web.app:app --reload
```
브라우저에서 http://127.0.0.1:8000 (휴대폰은 같은 와이파이에서 `--host 0.0.0.0` 으로 띄우고 PC 의 IP 로 접속)

데모 자료를 처음 상태로 되돌리기 (계정은 유지)
```bash
KGB_TODAY=2026-11-18 python -m kgb.web.seed --demo --reset
```

## 평가
전체 (규칙 정책, 키 필요 없음) → `eval/results/latest.md`
```bash
python -m eval.run
```
한 부분만: `--section retrieval` · `agent` · `task`(업무 도움 시나리오, 참고용)
```bash
python -m eval.run --section task
```
Claude 정책으로 AC3·AC4 (키가 있는 PC 에서, 3회 반복). 결과의 집계 표만 `docs/acceptance_results.md` 에 옮김
```bash
ANTHROPIC_API_KEY=... python -m eval.run --live --repeat 3
```

## 브라우저 E2E (Playwright)
처음 한 번 브라우저 설치
```bash
python -m playwright install chromium
```
```bash
python -m pytest tests/e2e -q
```
스크린숏은 `tests/screenshots/` (커밋하지 않음). 결과 문서에 쓰는 것만 `tests/screenshots/keep/` 에 복사
