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
