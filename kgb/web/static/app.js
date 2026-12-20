// KGB_Agent 화면 동작: 피드백 버튼, 전화번호 보기, 제출 중 표시, 근거 위치로 스크롤, 서비스 워커 등록
document.addEventListener("click", async (ev) => {
  const btn = ev.target.closest(".fb .chip");
  if (!btn) return;
  const box = btn.closest(".fb");
  const body = new URLSearchParams({ run_id: box.dataset.run, item_index: box.dataset.item, kind: btn.dataset.kind });
  const res = await fetch("/feedback", { method: "POST", body });
  if (res.ok) {
    box.querySelectorAll(".chip").forEach((c) => c.classList.toggle("on", c === btn));
  }
});

// 연락처: 가린 전화번호를 누르면 전체 번호(전화 걸기 링크)로 바꾼다
document.addEventListener("click", (ev) => {
  const b = ev.target.closest("button.reveal");
  if (!b) return;
  const a = document.createElement("a");
  a.href = "tel:" + b.dataset.phone.replace(/[^0-9+]/g, "");
  a.textContent = b.dataset.phone;
  b.replaceWith(a);
});

// 제출 중 표시: 누른 버튼에만. 다른 곳으로 보내는 버튼(메모 남기기)은 에이전트를 부르지 않으므로 '찾는 중'이라 하지 않는다.
// 메모는 빈 글로 보낼 수 없다 (에이전트에게 묻기는 비워도 됨) → 오류 화면으로 넘어가지 않고 그 자리에서 알린다
document.querySelectorAll("form[data-busy]").forEach((f) => {
  f.addEventListener("submit", (ev) => {
    const b = ev.submitter || f.querySelector("button");
    const ta = f.querySelector("textarea");
    if (b && b.hasAttribute("formaction") && ta && !ta.value.trim()) {
      ev.preventDefault();
      ta.setCustomValidity("메모를 적어 주세요.");
      ta.reportValidity();
      ta.addEventListener("input", () => ta.setCustomValidity(""), { once: true });
      return;
    }
    if (b) {
      if (b.name) {                                // 눌린 버튼의 name=value 는 disabled 로 빠지므로 숨은 칸으로 함께 보낸다
        const h = document.createElement("input");
        h.type = "hidden"; h.name = b.name; h.value = b.value; f.appendChild(h);
      }
      b.disabled = true; b.textContent = b.hasAttribute("formaction") ? "남기는 중…" : (b.dataset.busy || f.dataset.busy);
    }
  });
});

// 홈 달력: 날짜 칸을 누르면(또는 Enter) 그날 할 일 목록을 아래에 보여 준다 — 폰에서는 칸이 작아 점만 보이므로
function pickDay(td) {
  const wrap = td.closest(".ncal-wrap");
  wrap.querySelectorAll(".ncal td.sel").forEach((x) => x.classList.remove("sel"));
  td.classList.add("sel");
  let shown = false;
  wrap.querySelectorAll(".ncal-day").forEach((d) => {
    const on = d.dataset.date === td.dataset.date;
    d.hidden = !on; shown = shown || on;
  });
  const empty = wrap.querySelector(".ncal-day.empty");
  if (empty) empty.hidden = shown;
}
document.addEventListener("click", (ev) => {
  const td = ev.target.closest(".ncal td[data-date]");
  if (td && !ev.target.closest("a")) pickDay(td);
});
document.addEventListener("keydown", (ev) => {
  const td = ev.target.closest && ev.target.closest(".ncal td[data-date]");
  if (td && (ev.key === "Enter" || ev.key === " ")) { ev.preventDefault(); pickDay(td); }
});

const hl = document.getElementById("hl");
if (hl) hl.scrollIntoView({ block: "center" });

if ("serviceWorker" in navigator) {
  navigator.serviceWorker.register("/sw.js").catch(() => {});
}

// 에이전트 초안 복사
document.querySelectorAll("[data-copy]").forEach((b) => b.addEventListener("click", async () => {
  const el = document.getElementById(b.dataset.copy);
  try { await navigator.clipboard.writeText(el.textContent); b.textContent = "복사됨"; }
  catch { const r = document.createRange(); r.selectNodeContents(el); getSelection().removeAllRanges(); getSelection().addRange(r); }
}));

// 카드뉴스 → PNG (1080×1080). 화면의 카드 내용(data-card)을 캔버스에 그려 장마다 내려받는다. 외부 라이브러리 없이
function cnWrap(ctx, text, max) {
  const out = []; let line = "";
  for (const ch of String(text)) {
    if (ctx.measureText(line + ch).width > max && line) { out.push(line); line = ch.trim() ? ch : ""; }
    else line += ch;
  }
  if (line) out.push(line);
  return out;
}
function cnDraw(card, no, total) {
  const S = 1080, P = 96, cv = document.createElement("canvas"); cv.width = cv.height = S;
  const ctx = cv.getContext("2d"), cover = no === 1;
  const font = '-apple-system, "Apple SD Gothic Neo", "Pretendard", "Noto Sans KR", "Malgun Gothic", sans-serif';
  ctx.fillStyle = cover ? "#862633" : "#ffffff"; ctx.fillRect(0, 0, S, S);
  if (!cover) { ctx.fillStyle = "#862633"; ctx.fillRect(0, 0, S, 18); }
  ctx.fillStyle = cover ? "rgba(255,255,255,.75)" : "#b39256"; ctx.font = `600 34px ${font}`;
  ctx.fillText(`${no} / ${total}`, P, P + 10);
  let y = cover ? 360 : 230;
  ctx.fillStyle = cover ? "#ffffff" : "#862633"; ctx.font = `800 ${cover ? 76 : 62}px ${font}`;
  for (const l of cnWrap(ctx, card.title || "", S - P * 2)) { ctx.fillText(l, P, y); y += cover ? 96 : 80; }
  y += 30; ctx.fillStyle = cover ? "#ffffff" : "#1d1d1f"; ctx.font = `500 42px ${font}`;
  for (const para of card.lines || []) {
    for (const l of cnWrap(ctx, para, S - P * 2)) { if (y > S - 150) break; ctx.fillText(l, P, y); y += 60; }
    y += 14;
  }
  ctx.fillStyle = cover ? "rgba(255,255,255,.8)" : "#6e6e73"; ctx.font = `600 30px ${font}`;
  ctx.fillText("석원경상관 학생회", P, S - P + 20);
  return cv;
}
document.querySelectorAll("[data-cn-png]").forEach((b) => b.addEventListener("click", () => {
  const box = b.previousElementSibling, name = (b.dataset.cnPng || "카드뉴스").slice(0, 40);
  box.querySelectorAll("[data-card]").forEach((fig, i) => {
    const cv = cnDraw(JSON.parse(fig.dataset.card), +fig.dataset.no, +fig.dataset.total);
    setTimeout(() => cv.toBlob((blob) => {
      const a = document.createElement("a"); a.href = URL.createObjectURL(blob);
      a.download = `${name}_${String(i + 1).padStart(2, "0")}.png`; document.body.appendChild(a); a.click(); a.remove();
      setTimeout(() => URL.revokeObjectURL(a.href), 4000);
    }, "image/png"), i * 350);
  });
  b.textContent = "내려받는 중…"; setTimeout(() => { b.textContent = "카드 이미지 다시 받기"; }, 1500);
}));
