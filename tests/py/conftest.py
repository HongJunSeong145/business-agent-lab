import csv
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
DEMO = ROOT / "data" / "demo"


@pytest.fixture(scope="session")
def manifest():
    """데모 자료의 정답 메타데이터 (data/demo/manifest.csv)"""
    with open(DEMO / "manifest.csv", encoding="utf-8") as f:
        return [dict(r, path=DEMO / r["output"]) for r in csv.DictReader(f)]
