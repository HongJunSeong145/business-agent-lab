"""
규칙 기반 정책 (API 키가 없을 때, 그리고 LLM 정책과 비교하는 기준선)

하는 일: 관찰(트리거 종류, 파일 종류·배정 여부, 보드, 근거 충분성, 점검 결과)을 보고 다음 행동 하나를 고른다.
    순서가 고정된 파이프라인이 아니다: 같은 업로드라도 사업 배정 여부·문서 종류·보드 상태에 따라 경로가 달라지고,
    질문은 검색 결과의 충분성·미정 표시·질문 유형에 따라 recommend / request_missing_info / abstain 으로 갈린다.
    모든 선택에 이유를 남긴다. 실행 전 차단 규칙(guards.py)은 LLM 정책과 똑같이 적용된다.
입력: Workspace, RunState
출력: Decision(행동, 인자, 이유)
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from kgb.groups import COMMON

from .evidence import SUFFICIENT_MIN
from .tools import RunState
from .workspace import Workspace

# '무엇부터/무엇이 남았나'처럼 할 일 전체를 묻는 질문 → 보드·정산·마감 점검이 필요
BROAD_TODO = re.compile(r"뭐부터|무엇부터|남았|남은 일|할 일|할일|우선순위|마무리|챙길|챙겨야|이번 주")
BUDGET_Q = re.compile(r"예산|금액|비용|얼마")
CHANGE_MARK = re.compile(r"앞당|연기|변경|취소")
MAX_ITEMS = 8


@dataclass
class Decision:
    action: str
    args: dict
    reason: str
    call_id: str | None = None


def _missing_label(e) -> str:
    """미정 근거 → 사용자에게 요청할 자료 이름"""
    m = re.match(r"\[업무 지시\]\s*([^:]+):\s*(.+?)\s*\(기한\s*(.+?)\)$", e.chunk.text.strip())
    if m:
        return f"{m.group(1)}의 '{m.group(2)}' 결과 (기한 {m.group(3)}, {e.chunk.filename})"
    return f"'{e.quote}'에 대한 이후 결정·보고 자료 ({e.chunk.filename})"


class RulePolicy:
    name = "rule"

    def decide(self, ws: Workspace, state: RunState, observation: str) -> Decision:
        if state.trigger["type"] == "upload":
            return self._upload(ws, state)
        return self._question(ws, state)

    def feedback(self, decision: Decision, data: dict, is_error: bool) -> None:
        pass   # 규칙 정책은 RunState 만 본다

    # ── 파일 업로드 ──
    def _upload(self, ws: Workspace, state: RunState) -> Decision:
        name = state.trigger["file"]
        f = ws.files[name]
        done = state.actions
        if f.project is None and "assign_group" not in done:
            return Decision("assign_group", {"filename": name}, "새 파일의 사업이 정해지지 않음 → 사업별 점검·검색 전에 그룹부터 배정")
        project = ws.files[name].project
        if f.doc_type == "minutes" and "extract_tasks" not in done:
            return Decision("extract_tasks", {"filename": name}, "회의록이 올라옴 → 결정된 할 일과 기한을 먼저 뽑는다")
        if project and project != COMMON and "check_consistency" not in done and self._needs_check(ws, f, project, name):
            why = {"settlement": "정산서 → 기획안 예산·증빙·세칙과 대조", "plan": "기획안 → 예산·품의·단운위 기준 확인"}.get(
                f.doc_type, "일정·결정이 바뀐 회의록이고 보드에 이 사업 업무가 있음 → 보드 기한·품의 기한과 충돌 확인")
            return Decision("check_consistency", {"project": project}, why)
        changes = self._board_changes(ws, state)
        if changes and "update_task_board" not in done:
            return Decision("update_task_board", {"changes": changes},
                            f"새 할 일 {sum(c['op'] == 'add' for c in changes)}건, 기한 조정 {sum(c['op'] == 'update' for c in changes)}건을 보드에 제안(승인 필요)")
        if state.grounded:
            return Decision("recommend", {"items": self._items(ws, state)}, "점검 결과·보드 제안에 모두 근거가 있음 → 다음 할 일로 정리")
        return Decision("abstain", {"message": f"'{name}'에서 반영할 할 일이나 점검할 내용을 찾지 못했습니다."},
                        "근거 있는 지적·할 일이 없음 → 추천을 만들지 않음")

    @staticmethod
    def _needs_check(ws: Workspace, f, project: str, name: str) -> bool:
        if f.doc_type in ("settlement", "plan"):
            return True
        if f.doc_type == "minutes":
            has_board = any(t.project == project and t.status != "done" for t in ws.board)
            changed = any(c.part == "결정" and CHANGE_MARK.search(c.text) for c in ws.file_chunks(name))
            return has_board or changed
        return False

    @staticmethod
    def _board_changes(ws: Workspace, state: RunState) -> list[dict]:
        out = []
        for t in state.extracted:
            dup = any(b.department == t.department and (b.title in t.title or t.title in b.title) for b in ws.board)
            if not dup:
                out.append({"op": "add", "task_id": "", "title": t.title, "department": t.department,
                            "due": t.due or "", "source_chunk_id": t.source or ""})
        for f in state.findings:
            if f.board:
                t = ws.task(f.board["task_id"])
                out.append({"op": "update", "task_id": f.board["task_id"], "title": f.board["title"],
                            "department": t.department if t else "", "due": f.board["due"],
                            "source_chunk_id": f.evidence[-1][0]})
        return out

    # ── 질문 ──
    def _question(self, ws: Workspace, state: RunState) -> Decision:
        q, project = state.trigger["text"], state.trigger.get("project", "")
        done = state.actions
        if "search_references" not in done:
            return Decision("search_references", {"query": q, "project": project}, "질문에 답할 근거부터 자료에서 찾는다")
        suff = state.sufficiency
        broad = bool(BROAD_TODO.search(q))
        if broad and project and "check_consistency" not in done:
            return Decision("check_consistency", {"project": project},
                            "할 일 전체(무엇부터/무엇이 남았나)를 묻는 질문 → 보드 기한·정산·마감을 점검해야 답할 수 있음")
        changes = self._board_changes(ws, state)
        if changes and "update_task_board" not in done:
            return Decision("update_task_board", {"changes": changes},
                            f"점검에서 보드 기한 문제 {len(changes)}건 → 고칠 기한을 보드에 제안(승인 필요)")
        if suff.ok or (broad and state.findings):
            return Decision("recommend", {"items": self._items(ws, state)},
                            f"근거 충분성 통과({suff.reason})" if suff.ok else "점검 결과에 근거 있는 지적이 있음")
        if suff.pending:
            p = suff.pending[0]
            missing = list(dict.fromkeys(_missing_label(e) for e in suff.pending))[:3]
            return Decision("request_missing_info",
                            {"missing": missing,
                             "message": f"관련 기록은 있지만 아직 정해지지 않았거나 보고 전입니다: \"{p.quote}\" ({p.chunk.filename}). "
                                        "결정·보고된 자료를 올려 주시면 그것을 근거로 답하겠습니다."},
                            "관련 자료가 '다음 회의에서 정하기로/보고 예정' 상태 → 일반론 대신 필요한 자료를 요청")
        if project and BUDGET_Q.search(q) and not ws.project_docs(project).get("plan"):
            return Decision("request_missing_info",
                            {"missing": [f"'{project}' 기획안(예산표)"],
                             "message": f"'{project}' 사업의 기획안이 자료에 없어 금액을 근거로 답할 수 없습니다. 기획안(예산표)을 올려 주세요."},
                            "금액 질문인데 이 사업의 기획안이 없음 → 자료 요청")
        missing = ", ".join(f"'{t}'" for t in suff.missing_terms[:3]) or "질문의 핵심 내용"
        return Decision("abstain", {"message": f"올라온 자료에서 {missing}에 대한 근거를 찾지 못했습니다. 일반론으로 답하지 않습니다."},
                        f"근거 부족({suff.reason}) + 미정·보고 예정 기록도 없음 → 답하지 않음")

    # ── 추천 항목 만들기 (모든 항목은 확인한 근거와 원문 인용을 가진다) ──
    @staticmethod
    def _items(ws: Workspace, state: RunState) -> list[dict]:
        items: list[dict] = []
        suff = state.sufficiency
        if state.trigger["type"] == "question" and suff and suff.ok:
            q = state.trigger["text"]
            from .evidence import score_hits   # 같은 근거를 점수 순으로 다시 꺼낸다
            hits = ws.retriever.search(q, project=state.trigger.get("project") or None, k=5)
            for e in score_hits(ws.retriever.index, q, hits):
                if e.score >= SUFFICIENT_MIN and len(items) < 3 and e.chunk.chunk_id in state.seen:
                    items.append({"text": f"{e.quote} — {e.chunk.filename}", "evidence": [{"chunk_id": e.chunk.chunk_id, "quote": e.quote}]})
        proposed_from = {ws.chunk(p["source_chunk_id"]).filename for p in state.proposals
                         if p["op"] == "add" and ws.chunk(p["source_chunk_id"])}
        info = [x for x in state.findings if x.severity == "info"
                # 보드 추가 제안으로 이미 보여 줄 마감은 '다가오는 마감'에서 뺀다
                and not (x.kind == "deadline" and ws.chunk(x.evidence[0][0]) and ws.chunk(x.evidence[0][0]).filename in proposed_from)]
        for f in [x for x in state.findings if x.severity == "warn"] + info[:3]:
            items.append({"text": f.message, "evidence": [{"chunk_id": c, "quote": qt} for c, qt in f.evidence]})
        for p in state.proposals:
            if p["op"] == "add":
                items.append({"text": f"보드 추가 제안(승인 필요): [{p['department']}] {p['title']}" + (f" · 기한 {p['due']}" if p["due"] else ""),
                              "evidence": [{"chunk_id": p["source_chunk_id"], "quote": state.seen[p["source_chunk_id"]]}]})
        return items[:MAX_ITEMS]
