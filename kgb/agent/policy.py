"""
규칙 기반 정책 (API 키가 없을 때, 그리고 LLM 정책과 비교하는 기준선)

하는 일: 관찰(트리거 종류, 파일 종류·배정 여부, 보드, 근거 충분성, 점검 결과)을 보고 다음 행동 하나를 고른다.
    순서가 고정된 파이프라인이 아니다: 같은 업로드라도 사업 배정 여부·문서 종류·보드 상태에 따라 경로가 달라지고,
    업무 도움 요청은 요청 문구·업무 기한·점검 결과에 따라 기한 점검·보드 제안 여부와 끝맺음이 달라지며,
    질문은 검색 결과의 충분성·미정 표시·질문 유형에 따라 recommend / request_missing_info / abstain 으로 갈린다.
    모든 선택에 이유를 남긴다. 실행 전 차단 규칙(guards.py)은 LLM 정책과 똑같이 적용된다.
입력: Workspace, RunState
출력: Decision(행동, 인자, 이유)
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from kgb.groups import COMMON

from .checks import findings_for_task
from .evidence import SUFFICIENT_MIN
from .tools import RunState, is_make
from .workspace import Workspace

# '무엇부터/무엇이 남았나'처럼 할 일 전체를 묻는 질문 → 보드·정산·마감 점검이 필요
BROAD_TODO = re.compile(r"뭐부터|무엇부터|남았|남은 일|할 일|할일|우선순위|마무리|챙길|챙겨야|이번 주")
BUDGET_Q = re.compile(r"예산|금액|비용|얼마")
# 업무 안에서의 요청 중 기한·우선순위를 묻는 것 → 행사일·품의·정산 기한 점검이 필요
DEADLINE_Q = re.compile(r"언제|기한|마감|며칠|늦|급해|서둘")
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
            d = self._upload(ws, state)
        elif is_make(state.trigger):
            d = Decision("abstain", {"message": "초안 제작은 Claude 연결(ANTHROPIC_API_KEY)이 있어야 합니다. 지금은 근거 찾기만 할 수 있어요 — "
                                                "'근거 묻기'를 눌러 주세요."},
                         "규칙 정책은 글을 지어 쓰지 않음 → 제작 요청은 정직하게 불가를 알림")
        elif state.trigger["type"] == "task":
            d = self._task(ws, state)
        else:
            d = self._question(ws, state)
        if d.action == "recommend" and not d.args["items"] and state.feedback.dropped:
            # 찾은 항목이 모두 '이미 했음'·'관련 없음'으로 표시됨 → 같은 말을 되풀이하지 않고 그렇다고 알린다
            n = len(state.feedback.dropped)
            return Decision("abstain", {"message": f"찾은 항목 {n}개가 모두 이전에 '이미 했음' 또는 '관련 없음'으로 표시돼 새로 권할 것이 없습니다. "
                                                   "다른 것을 물어보시거나 새 자료를 올려 주세요."},
                            f"근거 있는 항목 {n}개를 찾았지만 모두 이전 피드백으로 빠짐 → 되풀이하지 않고 종료")
        last = state.steps[-1] if state.steps else None
        if last and last["status"] == "blocked" and last["action"] == d.action:
            # 방금 차단된 행동을 또 고르지 않는다: 차단 이유를 그대로 남기고 끝낸다
            return Decision("abstain", {"message": f"근거 확인에서 막혀 답하지 않습니다: {last['result']}"},
                            f"직전 '{d.action}'이 차단됨 → 같은 행동을 반복하지 않고 종료")
        return d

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
        if suff.ok or (broad and any(not f.same_as_board for f in state.findings)):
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

    # ── 업무 도움 요청 (국서별 업무 공간의 업무 화면) ──
    def _task(self, ws: Workspace, state: RunState) -> Decision:
        t = ws.task(state.trigger["task_id"])
        if t is None:
            return Decision("abstain", {"message": "요청한 업무가 보드에 없습니다."}, "트리거의 업무를 보드에서 찾지 못함")
        text = (state.trigger.get("text") or "").strip()
        project = t.project if t.project and t.project != COMMON else ""
        done = state.actions
        if "search_references" not in done:
            # 요청 문구가 있으면 그 문구만으로 근거를 판정한다: 업무 제목을 섞으면 출처 조각이 늘 걸려 '답 없음'을 가린다
            return Decision("search_references", {"query": text or t.title, "project": project},
                            f"업무 안의 요청 \"{text}\" → 그 요청의 근거부터 찾는다" if text
                            else "업무 제목으로 관련 결정·기획안 일정·세칙·전 기수 자료를 찾는다")
        if project and "check_consistency" not in done and (not text or DEADLINE_Q.search(text) or BROAD_TODO.search(text)):
            return Decision("check_consistency", {"project": project},
                            "이 업무의 기한이 행사일·품의·정산 기한과 맞는지, 업무 주제(정산·품의·구입 등)에 걸린 점검 사항이 있는지 확인")
        changes = [c for c in self._board_changes(ws, state) if c["op"] == "update" and c["task_id"] == t.id]
        if changes and "update_task_board" not in done:
            return Decision("update_task_board", {"changes": changes}, "이 업무의 기한을 고쳐야 함 → 보드에 기한 조정 제안(승인 필요)")
        suff = state.sufficiency
        mine = findings_for_task(state.findings, t.title)
        if not text:
            # 요청 문구가 없으면 제목은 '질문'이 아니다: 답 형태(금액·날짜) 검사나 '보고 예정' 판정을 하지 않는다.
            # ('학생회비 잔액 보고' 업무에 "잔액 보고 결과를 올려 달라"고 답하던 문제 — 그 보고를 할 사람이 이 업무 담당)
            items = self._task_items(ws, state, t, text)
            if items or state.feedback.dropped:
                return Decision("recommend", {"items": items},
                                f"업무의 출처·관련 자료·점검 결과로 정리 (이 업무에 걸린 점검 {len(mine)}건)")
            return Decision("abstain", {"message": f"'{t.title}'의 출처나 관련 자료를 올라온 자료에서 찾지 못했습니다."},
                            "업무 출처·관련 자료·점검 결과 모두 없음 → 지어내지 않음")
        if suff.ok or mine:
            return Decision("recommend", {"items": self._task_items(ws, state, t, text)},
                            ("요청에 답할 근거 충분" if text else "업무의 출처·관련 자료 근거 충분") + (f", 이 업무에 걸린 점검 {len(mine)}건" if mine else "")
                            if suff.ok else f"근거 판정은 부족하지만 이 업무에 걸린 점검 결과 {len(mine)}건이 있음")
        if suff.pending:
            p = suff.pending[0]
            return Decision("request_missing_info",
                            {"missing": list(dict.fromkeys(_missing_label(e) for e in suff.pending))[:3],
                             "message": f"관련 기록은 있지만 아직 정해지지 않았거나 보고 전입니다: \"{p.quote}\" ({p.chunk.filename}). "
                                        "결정·보고된 자료를 올려 주시면 그것을 근거로 답하겠습니다."},
                            "관련 자료가 미정·보고 예정 상태 → 필요한 자료를 요청")
        missing = ", ".join(f"'{x}'" for x in suff.missing_terms[:3]) or "요청 내용"
        return Decision("abstain", {"message": f"올라온 자료에서 {missing}에 대한 근거를 찾지 못했습니다. 일반론으로 답하지 않습니다."},
                        f"근거 부족({suff.reason}) + 이 업무에 걸린 점검 결과도 없음 → 답하지 않음")

    @staticmethod
    def _task_items(ws: Workspace, state: RunState, t, text: str) -> list[dict]:
        """업무 화면용 추천: 이 업무에 걸린 경고 → 업무가 나온 곳 → 참고 자료(근거 기준 이상) → 참고 점검 결과"""
        from .evidence import score_hits
        mine = findings_for_task(state.findings, t.title)
        items = [{"text": f.message, "evidence": [{"chunk_id": c, "quote": q} for c, q in f.evidence]}
                 for f in mine if f.severity == "warn"]
        src = state.task_source
        refs = []
        if not text or (state.sufficiency and state.sufficiency.ok):   # 요청 문구가 있으면 그 요청의 근거 판정을 통과해야 함
            q = text or t.title
            hits = ws.retriever.search(q, project=t.project or None, k=8)
            for e in score_hits(ws.retriever.index, q, hits):
                cid = e.chunk.chunk_id
                if e.score >= SUFFICIENT_MIN and cid != src and cid in state.seen and len(refs) < 3:
                    refs.append({"text": f"참고: {e.quote} — {e.chunk.filename} · {e.chunk.location_label()}",
                                 "evidence": [{"chunk_id": cid, "quote": e.quote}]})
        info = [{"text": f.message, "evidence": [{"chunk_id": c, "quote": q} for c, q in f.evidence]}
                for f in mine if f.severity == "info"]
        cited = {e["chunk_id"] for it in items + info for e in it["evidence"]}   # 마감 점검이 같은 줄을 인용하면 그쪽이 더 많이 알려 줌
        source = ([{"text": f"이 업무가 나온 곳: {state.seen[src]} — {ws.chunk(src).filename}",
                    "evidence": [{"chunk_id": src, "quote": state.seen[src]}]}]
                  if src and src not in cited else [])          # 다른 항목의 근거로 이미 보이면 되풀이하지 않음
        if text and DEADLINE_Q.search(text):
            items += info + refs + source   # 기한을 물으면 계산한 마감(예: 행사 후 14일 → 12/04)이 답
        elif text:
            items += refs + source + info   # 요청에 대한 근거가 먼저
        else:
            items += source + refs + info
        # 체크리스트에서 이미 끝낸 일은 다시 권하지 않는다 (모두 끝났으면 그대로 보여 줌 — 빈 답 대신)
        done = {" ".join(c["text"].split()) for c in (state.trigger.get("context") or {}).get("checklist", []) if c["done"]}
        left = [it for it in items if " ".join(it["text"].split())[:300] not in done]
        return state.feedback.keep(left or items)[:MAX_ITEMS]   # 피드백으로 뺀 것은 '모두 끝났을 때'도 다시 보이지 않음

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
        info = [x for x in state.findings if x.severity == "info" and not x.same_as_board   # 보드에 이미 있는 마감은 되풀이 안 함
                # 보드 추가 제안으로 이미 보여 줄 마감은 '다가오는 마감'에서 뺀다
                and not (x.kind == "deadline" and ws.chunk(x.evidence[0][0]) and ws.chunk(x.evidence[0][0]).filename in proposed_from)]
        for f in [x for x in state.findings if x.severity == "warn"] + info[:3]:
            items.append({"text": f.message, "evidence": [{"chunk_id": c, "quote": qt} for c, qt in f.evidence]})
        for p in state.proposals:
            if p["op"] == "add":
                items.append({"text": f"보드 추가 제안(승인 필요): [{p['department']}] {p['title']}" + (f" · 기한 {p['due']}" if p["due"] else ""),
                              "evidence": [{"chunk_id": p["source_chunk_id"], "quote": state.seen[p["source_chunk_id"]]}]})
        return state.feedback.keep(items)[:MAX_ITEMS]
