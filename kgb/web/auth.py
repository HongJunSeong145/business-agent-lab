"""
로그인: 비밀번호 해시(PBKDF2)와 서명된 세션 쿠키 (표준 라이브러리만)

하는 일: 비밀번호를 소금+반복 해시로 저장하고, 로그인한 사용자 이름을 HMAC 서명 쿠키에 담는다.
입력: KGB_SECRET_KEY (환경 변수, 없으면 실행마다 새로 만든 임시 키 → 재시작하면 다시 로그인)
출력: hash_password, verify_password, make_cookie, read_cookie
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets
import time

COOKIE = "kgb_session"
MAX_AGE = 60 * 60 * 24 * 14
_SECRET = (os.environ.get("KGB_SECRET_KEY") or secrets.token_hex(32)).encode()


def hash_password(pw: str) -> str:
    salt = secrets.token_hex(16)
    h = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt.encode(), 200_000).hex()
    return f"pbkdf2${salt}${h}"


def verify_password(pw: str, stored: str) -> bool:
    try:
        _, salt, h = stored.split("$")
    except ValueError:
        return False
    return hmac.compare_digest(hashlib.pbkdf2_hmac("sha256", pw.encode(), salt.encode(), 200_000).hex(), h)


def make_cookie(username: str) -> str:
    body = base64.urlsafe_b64encode(f"{username}|{int(time.time())}".encode()).decode()
    sig = hmac.new(_SECRET, body.encode(), hashlib.sha256).hexdigest()
    return f"{body}.{sig}"


def read_cookie(value: str | None) -> str | None:
    if not value or "." not in value:
        return None
    body, sig = value.rsplit(".", 1)
    if not hmac.compare_digest(hmac.new(_SECRET, body.encode(), hashlib.sha256).hexdigest(), sig):
        return None
    try:
        username, ts = base64.urlsafe_b64decode(body.encode()).decode().rsplit("|", 1)
    except Exception:
        return None
    return username if time.time() - int(ts) < MAX_AGE else None
