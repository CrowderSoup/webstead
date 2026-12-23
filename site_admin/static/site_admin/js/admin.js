// On every admin page: CSRF for htmx, messages, the command palette and shortcuts.
(() => {
  document.body.addEventListener("htmx:configRequest", (event) => {
    event.detail.headers["X-CSRFToken"] = document.body.dataset.csrf;
  });

  // Messages
  const stack = document.getElementById("site-admin-toast-stack");
  const pushToast = ({ level = "info", text = "" }) => {
    if (!text) return;
    const toast = document.createElement("div");
    toast.className = "wb-toast";
    toast.dataset.level = level.split(" ").pop();
    const close = document.createElement("button");
    close.type = "button";
    close.textContent = "Dismiss";
    close.addEventListener("click", () => toast.remove());
    toast.append(text, close);
    stack.append(toast);
    // Problems stay until they are read.
    if (!["error", "warning"].includes(toast.dataset.level)) setTimeout(() => toast.remove(), 5000);
  };
  const pushMessages = (payload) => {
    const entries = Array.isArray(payload) ? payload : payload?.value || payload?.messages || [];
    entries.forEach(pushToast);
  };
  window.siteAdminToasts = { push: pushMessages };
  document.body.addEventListener("site_admin:messages", (event) => pushMessages(event.detail));
  pushMessages(JSON.parse(document.getElementById("site-admin-messages-data").textContent));

  // Find or do
  const palette = document.getElementById("admin-palette");
  const input = palette.querySelector("input");
  const list = palette.querySelector("ul");
  const destinations = JSON.parse(document.getElementById("admin-destinations").textContent);
  let selected = 0;
  let timer;
  let latest = 0;

  const select = (index) => {
    const rows = [...list.querySelectorAll("[role=option]")];
    if (!rows.length) return input.removeAttribute("aria-activedescendant");
    selected = (index + rows.length) % rows.length;
    rows.forEach((row, i) => row.setAttribute("aria-selected", i === selected));
    rows[selected].scrollIntoView({ block: "nearest" });
    input.setAttribute("aria-activedescendant", rows[selected].id);
  };
  const draw = (items, waiting) => {
    list.replaceChildren(
      ...items.map((item, i) => {
        const row = document.createElement("li");
        row.id = `admin-palette-${i}`;
        row.setAttribute("role", "option");
        const link = document.createElement("a");
        link.href = item.url;
        link.tabIndex = -1;
        const hint = document.createElement("span");
        hint.textContent = item.hint;
        link.append(item.label, hint);
        row.append(link);
        return row;
      }),
    );
    if (!items.length) {
      const empty = document.createElement("li");
      empty.className = "wb-empty";
      empty.textContent = waiting ? "Looking…" : "Nothing by that name.";
      list.append(empty);
    }
    select(0);
  };
  const search = () => {
    clearTimeout(timer);
    const query = input.value.trim().toLowerCase();
    const request = ++latest;
    const places = destinations.filter((item) => `${item.label} ${item.hint}`.toLowerCase().includes(query));
    draw(places, query.length > 1);
    if (query.length < 2) return;
    timer = setTimeout(async () => {
      let results = [];
      try {
        const response = await fetch(`${palette.dataset.findUrl}?q=${encodeURIComponent(query)}`);
        if (response.ok) results = (await response.json()).results;
      } catch {
        // Offline: the places above still work.
      }
      if (request !== latest) return;
      const kept = selected;
      draw([...places, ...results]);
      if (places.length) select(kept);
    }, 150);
  };
  const open = () => {
    if (palette.open) return;
    input.value = "";
    search();
    palette.showModal();
    // On a phone this is the menu, so don't cover it with a keyboard.
    if (matchMedia("(pointer: coarse)").matches) palette.querySelector("[data-palette-close]").focus();
    else input.focus();
  };

  input.addEventListener("input", search);
  input.addEventListener("keydown", (event) => {
    if (event.key === "ArrowDown") select(selected + 1);
    else if (event.key === "ArrowUp") select(selected - 1);
    else if (event.key === "Enter") list.querySelector("[aria-selected=true] a")?.click();
    else return;
    event.preventDefault();
  });
  palette.addEventListener("click", (event) => {
    if (event.target === palette || event.target.closest("[data-palette-close]")) palette.close();
  });
  document.addEventListener("click", (event) => {
    if (event.target.closest("[data-palette-open]")) open();
  });
  if (/Mac|iPhone|iPad/.test(navigator.platform)) {
    document.querySelectorAll("[data-palette-key]").forEach((key) => (key.textContent = "⌘K"));
  }

  document.addEventListener("keydown", (event) => {
    if ((event.metaKey || event.ctrlKey) && !event.shiftKey && !event.altKey && event.key.toLowerCase() === "k") {
      // In the Markdown editor this makes a link.
      if (event.target.closest(".CodeMirror")) return;
      event.preventDefault();
      if (palette.open) palette.close();
      else open();
      return;
    }
    const typing = event.target.closest("input, textarea, select, [contenteditable], .CodeMirror");
    if (event.key !== "c" || typing || palette.open || event.metaKey || event.ctrlKey || event.altKey) return;
    location.href = document.body.dataset.writeUrl;
  });

  // Dates that start as now
  document.querySelectorAll("input[data-default-now]").forEach((field) => {
    if (field.value) return;
    const now = new Date();
    field.value = new Date(now - now.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
  });
})();
