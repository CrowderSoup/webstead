// One message at a time, by mouse or with J, K, A and S.
(() => {
  const inbox = document.querySelector("[data-inbox]");
  if (!inbox) return;
  inbox.classList.add("wb-inbox-live");
  const rows = () => [...inbox.querySelectorAll("[data-message]")].filter((row) => !row.hidden);
  const detail = (row) => document.getElementById(row.dataset.message);
  let current;

  const show = (row, { focus = false } = {}) => {
    inbox.querySelectorAll("[data-detail]").forEach((panel) => panel.classList.remove("wb-shown"));
    current?.removeAttribute("aria-current");
    current = row;
    document.querySelector("[data-inbox-empty]").hidden = Boolean(row);
    inbox.hidden = !row;
    if (!row) return;
    row.setAttribute("aria-current", "true");
    detail(row).classList.add("wb-shown");
    row.scrollIntoView({ block: "nearest" });
    // On a phone the message is below the list.
    if (focus && matchMedia("(max-width: 1000px)").matches) detail(row).scrollIntoView({ block: "start" });
  };

  inbox.addEventListener("click", (event) => {
    const row = event.target.closest("[data-message]");
    if (row) show(row, { focus: true });
  });
  inbox.addEventListener("quick:done", (event) => {
    const row = inbox.querySelector(`[data-message="${event.target.closest("[data-detail]").id}"]`);
    const list = rows();
    const next = list[list.indexOf(row) + 1] || list[list.indexOf(row) - 1];
    row.hidden = true;
    show(next);
  });
  inbox.addEventListener("quick:undone", (event) => {
    const row = inbox.querySelector(`[data-message="${event.target.closest("[data-detail]").id}"]`);
    row.hidden = false;
    show(row);
  });
  document.addEventListener("keydown", (event) => {
    if (!current || event.metaKey || event.ctrlKey || event.altKey) return;
    if (event.target.closest("input, textarea, select, dialog")) return;
    const list = rows();
    const step = { j: 1, k: -1 }[event.key];
    if (step) return show(list[list.indexOf(current) + step] || current);
    const action = { a: "approve", s: "spam" }[event.key];
    detail(current).querySelector(`button[value="${action}"]`)?.click();
  });

  const linked = location.hash && inbox.querySelector(`[data-message="${CSS.escape(location.hash.slice(1))}"]`);
  show(linked || rows()[0], { focus: Boolean(linked) });
})();
