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

document.querySelectorAll("form[data-busy]").forEach((f) => {
  f.addEventListener("submit", () => {
    const b = f.querySelector("button");
    if (b) { b.disabled = true; b.textContent = f.dataset.busy; }
  });
});

const hl = document.getElementById("hl");
if (hl) hl.scrollIntoView({ block: "center" });

if ("serviceWorker" in navigator) {
  navigator.serviceWorker.register("/sw.js").catch(() => {});
}
