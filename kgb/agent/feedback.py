"""
사용자 피드백을 다음 실행에 반영하는 규칙

하는 일: 이전 추천 항목에 사람들이 남긴 피드백(이미 했음 · 관련 없음 · 👍 · 👎)을 이번 실행에서 쓸 수 있게 정리하고,
    추천 항목 가운데 다시 권하면 안 되는 것을 걸러 낸다.
    - 이미 했음(done): 어느 화면에서든 같은 항목을 다시 권하지 않는다 (끝난 일은 끝난 일).
    - 관련 없음(irrelevant): 같은 맥락에서만 뺀다 (같은 업무 / 같은 사업의 질문 / 같은 파일).
      다른 업무에서는 관련이 있을 수 있으므로 다시 나올 수 있다.
    - 👍 / 👎: 항목을 빼지 않고 관찰에 개수만 알린다 (한두 번의 👎로 근거 있는 경고를 숨기지 않기 위해).
    '같은 항목'은 문장이 같거나(공백 무시), 근거(조각 id + 인용) 묶음이 똑같은 것이다.
    LLM 정책은 문장을 바꿔 쓰므로 근거 묶음으로도 맞춘다.
입력: 피드백 기록 [{kind, text, evidence: [[chunk_id, quote], ...], context}], 이번 트리거
출력: FeedbackView — keep(items) 로 거른 항목, dropped(뺀 항목 문장), summary()(관찰에 넣을 한 줄)
"""
from __future__ import annotations

from dataclasses import dataclass, field

KINDS = ("up", "down", "done", "irrelevant")
KIND_KO = {"done": "이미 했음", "irrelevant": "관련 없음", "up": "도움됨", "down": "아님"}


def norm(text: str) -> str:
    return " ".join((text or "").split())[:300]


def context_key(trigger: dict) -> str:
    """'관련 없음'이 적용되는 범위"""
    t = trigger or {}
    if t.get("type") == "task":
        return f"task:{t.get('task_id')}"
    if t.get("type") == "upload":
        return f"file:{t.get('file')}"
    return f"question:{t.get('project') or ''}"


def _ev_key(evidence) -> frozenset:
    out = set()
    for e in evidence or []:
        cid, quote = (e.get("chunk_id"), e.get("quote")) if isinstance(e, dict) else (e[0], e[1])
        out.add((cid, norm(quote)))
    return frozenset(out)


@dataclass
class FeedbackView:
    context: str
    suppress: dict = field(default_factory=dict)        # 문장 → 이유(kind)
    suppress_ev: dict = field(default_factory=dict)     # 근거 묶음 → 이유(kind)
    counts: dict = field(default_factory=dict)          # 이 맥락에서의 kind별 개수
    dropped: list = field(default_factory=list)         # 이번 실행에서 실제로 뺀 항목 문장

    def reason(self, item: dict) -> str | None:
        k = self.suppress.get(norm(item.get("text", "")))
        if k:
            return k
        ev = _ev_key(item.get("evidence"))
        return self.suppress_ev.get(ev) if ev else None

    def keep(self, items: list[dict]) -> list[dict]:
        out = []
        for it in items:
            if self.reason(it):
                if norm(it.get("text", "")) not in self.dropped:
                    self.dropped.append(norm(it.get("text", "")))
            else:
                out.append(it)
        return out

    def summary(self) -> str:
        if not (self.suppress or self.counts):
            return ""
        parts = [f"{KIND_KO[k]} {self.counts[k]}" for k in ("done", "irrelevant", "up", "down") if self.counts.get(k)]
        line = "이전 피드백(이 맥락): " + (" · ".join(parts) if parts else "없음")
        if self.suppress:
            names = list(self.suppress)[:5]
            line += f" — 다시 권하지 않을 항목 {len(self.suppress)}개: " + "; ".join(f'"{n[:60]}"' for n in names)
        return line


def view(records: list[dict], trigger: dict) -> FeedbackView:
    ctx = context_key(trigger)
    v = FeedbackView(ctx)
    for r in records:
        kind = r.get("kind")
        if kind not in KINDS:
            continue
        same = r.get("context") == ctx
        if same:
            v.counts[kind] = v.counts.get(kind, 0) + 1
        if kind == "done" or (kind == "irrelevant" and same):
            v.suppress[norm(r.get("text", ""))] = kind
            ev = _ev_key(r.get("evidence"))
            if ev:
                v.suppress_ev[ev] = kind
    return v
