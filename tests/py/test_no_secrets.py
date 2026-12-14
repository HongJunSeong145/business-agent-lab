"""저장소에 비밀이 들어가지 않았는지: git 이 추적하는 텍스트 파일에서 API 키·비밀 키 모양과 .env·DB 파일을 찾는다."""
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
KEY_PATTERNS = [
    re.compile(r"sk-ant-[A-Za-z0-9_-]{20,}"),            # Anthropic
    re.compile(r"sk-[A-Za-z0-9]{32,}"),                   # OpenAI 형식
    re.compile(r"AKIA[0-9A-Z]{16}"),                      # AWS
    re.compile(r"gh[pousr]_[A-Za-z0-9]{30,}"),            # GitHub
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"(?i)(api[_-]?key|secret[_-]?key|password)\s*[:=]\s*['\"][^'\"\s]{12,}['\"]"),
    re.compile(r"(비밀번호|암호|password)\s*[:：]\s*[A-Za-z0-9!@#$%^&*]{6,}\s*$", re.I | re.M),   # 문서에 적힌 비밀번호
]
# 테스트 전용 가짜 자격 증명(격리된 테스트 DB 에서만 쓰임)은 제외
SKIP_DIRS = ("project1/tests/",)
TEXT = {".py", ".md", ".txt", ".toml", ".yaml", ".yml", ".json", ".js", ".ts", ".tsx", ".html", ".css", ".csv", ".example", ".env"}


def tracked():
    out = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True).stdout
    return [ROOT / p for p in out.splitlines()]


def test_no_env_or_db_files_tracked():
    bad = [p.name for p in tracked() if p.name == ".env" or p.suffix in {".sqlite", ".sqlite3", ".db", ".pem", ".key"}]
    assert not bad, bad


def test_no_key_shaped_strings():
    hits = []
    for p in tracked():
        rel = p.relative_to(ROOT).as_posix()
        if rel.startswith(SKIP_DIRS) or p.suffix not in TEXT or not p.exists() or p.stat().st_size > 2_000_000:
            continue
        text = p.read_text(encoding="utf-8", errors="ignore")
        hits += [f"{p.relative_to(ROOT)}: {m.group(0).strip()[:10]}…" for pat in KEY_PATTERNS for m in pat.finditer(text)]
    assert not hits, hits
