// On every admin page: CSRF for htmx, messages, the command palette and shortcuts.
(() => {
  document.body.addEventListener("htmx:configRequest", (event) => {
    event.detail.headers["X-CSRFToken"] = document.body.dataset.csrf;
  });

  // Messages
  const stack = document.getElementById("site-admin-toast-stack");
  const pushToast = ({ level = "info", text = "", link, undo }) => {
    if (!text) return;
    const toast = document.createElement("div");
    toast.className = "wb-toast";
    toast.dataset.level = level.split(" ").pop();
    const close = document.createElement("button");
    close.type = "button";
    close.textContent = "Dismiss";
    close.addEventListener("click", () => toast.remove());
    toast.append(text);
    if (link) {
      const anchor = document.createElement("a");
      anchor.href = link.url;
      anchor.textContent = link.label;
      toast.append(anchor);
    }
    if (undo) {
      const button = document.createElement("button");
      button.type = "button";
      button.textContent = "Undo";
      button.addEventListener("click", () => {
        toast.remove();
        undo();
      });
      toast.append(button);
    }
    toast.append(close);
    stack.append(toast);
    // Problems stay until they are read.
    if (!["error", "warning"].includes(toast.dataset.level)) setTimeout(() => toast.remove(), undo || link ? 9000 : 5000);
  };
  const pushMessages = (payload) => {
    const entries = Array.isArray(payload) ? payload : payload?.value || payload?.messages || [];
    entries.forEach(pushToast);
  };
  window.siteAdminToasts = { push: pushMessages };
  document.body.addEventListener("site_admin:messages", (event) => pushMessages(event.detail));
  pushMessages(JSON.parse(document.getElementById("site-admin-messages-data").textContent));

  // Small actions: a form marked data-quick is sent in the background. Its row goes
  // away, and comes back with Undo. "quick:done" and "quick:undone" let a page do more.
  const send = async (url, data) => {
    data.set("csrfmiddlewaretoken", document.body.dataset.csrf);
    const response = await fetch(url, { method: "POST", body: data, headers: { Accept: "application/json" } });
    const type = response.headers.get("Content-Type") || "";
    if (!type.includes("application/json")) throw new Error(`Status ${response.status}`);
    return { ok: response.ok, ...(await response.json()) };
  };
  const countWaiting = (answer) => {
    if (answer.waiting === undefined) return;
    document.querySelectorAll("[data-waiting]").forEach((count) => {
      count.textContent = answer.waiting;
      if (count.hasAttribute("data-waiting-badge")) count.hidden = !answer.waiting;
    });
  };
  const showEmpty = (list) => {
    const empty = list?.querySelector("[data-empty]");
    if (empty) empty.hidden = [...list.querySelectorAll(".wb-row")].some((row) => !row.hidden);
  };
  // A form with data-refresh="#card" gets that part of the page again, as it is now.
  const refresh = async (selector) => {
    if (!selector) return;
    const page = new DOMParser().parseFromString(await (await fetch(location.href)).text(), "text/html");
    const [old, fresh] = [document.querySelector(selector), page.querySelector(selector)];
    if (!old || !fresh) return location.reload();
    const { name } = old.contains(document.activeElement) ? document.activeElement : {};
    old.replaceWith(fresh);
    fresh.querySelectorAll("[data-sort]").forEach(sortable);
    if (name) fresh.querySelector(`input[name="${name}"]:not([type=hidden])`)?.focus();
  };
  const broken = () => pushToast({ level: "error", text: "That didn't go through. Check your connection and try again." });
  document.addEventListener("submit", async (event) => {
    const form = event.target.closest("form[data-quick]");
    if (!form || event.defaultPrevented) return;
    event.preventDefault();
    if (form.dataset.busy) return;
    form.dataset.busy = "1";
    const row = form.closest("[data-row]");
    const tell = (name, answer) => form.dispatchEvent(new CustomEvent(name, { bubbles: true, detail: answer }));
    try {
      const answer = await send(form.getAttribute("action") || location.href, new FormData(form, event.submitter));
      if (!answer.ok) {
        tell("quick:failed", answer);
        return pushToast(answer);
      }
      const { undo } = answer;
      const stays = "keep" in form.dataset;
      if (row && !stays) row.hidden = true;
      if ("quickReset" in form.dataset) form.reset();
      showEmpty(row?.closest("[data-list]"));
      countWaiting(answer);
      tell("quick:done", answer);
      refresh(form.dataset.refresh);
      pushToast({
        ...answer,
        undo: undo && (async () => {
          const fields = new FormData();
          Object.entries(undo.fields).forEach(([name, value]) => fields.set(name, value));
          try {
            const back = await send(undo.url, fields);
            if (!back.ok) return pushToast(back);
            if (row) row.hidden = false;
            showEmpty(row?.closest("[data-list]"));
            countWaiting(back);
            tell("quick:undone", back);
            refresh(form.dataset.refresh);
          } catch {
            broken();
          }
        }),
      });
    } catch {
      tell("quick:failed");
      broken();
    } finally {
      delete form.dataset.busy;
    }
  });

  // A switch saves itself, and goes back if that fails
  document.addEventListener("change", (event) => event.target.matches("[data-switch]") && event.target.form.requestSubmit());
  document.addEventListener("quick:failed", (event) => {
    const box = event.target.querySelector("[data-switch]");
    if (box) box.checked = !box.checked;
  });

  // Long forms: a bar to save with once something changed, and a warning before losing it
  document.querySelectorAll("form[data-dirty]").forEach((form) => {
    const bar = form.querySelector("[data-dirty-bar]");
    let dirty = Boolean(document.querySelector(".wb-problems"));
    const show = () => bar && (bar.hidden = !dirty);
    // Fields can also sit outside the form and name it
    const touch = (event) => {
      if (event.target.form !== form) return;
      dirty = true;
      show();
    };
    document.addEventListener("input", touch);
    document.addEventListener("change", touch);
    form.querySelector("[data-discard]")?.addEventListener("click", () => (dirty = false));
    form.addEventListener("submit", () => (dirty = false));
    window.addEventListener("beforeunload", (event) => dirty && event.preventDefault());
    show();
  });

  // A list put in order by dragging its handles, or with the arrow keys on one
  const sortable = (list) => {
    let held = null;
    let before = "";
    const rows = () => [...list.querySelectorAll("[data-sort-id]")];
    const order = () => rows().map((row) => row.dataset.sortId).join(",");
    const save = async () => {
      if (order() === before) return;
      const data = new FormData();
      data.set("order", order());
      try {
        pushToast(await send(list.dataset.sort, data));
      } catch {
        broken();
      }
    };
    list.addEventListener("pointerdown", (event) => {
      const handle = event.target.closest("[data-handle]");
      if (!handle) return;
      event.preventDefault();
      handle.focus();
      held = handle.closest("[data-sort-id]");
      before = order();
      held.classList.add("wb-held");
    });
    document.addEventListener("pointermove", (event) => {
      if (!held) return;
      const over = rows().find((row) => {
        const box = row.getBoundingClientRect();
        return !row.hidden && event.clientY >= box.top && event.clientY < box.bottom;
      });
      if (!over || over === held) return;
      const all = rows();
      over[all.indexOf(over) > all.indexOf(held) ? "after" : "before"](held);
    });
    const drop = () => {
      if (!held) return;
      held.classList.remove("wb-held");
      held = null;
      save();
    };
    document.addEventListener("pointerup", drop);
    document.addEventListener("pointercancel", drop);
    list.addEventListener("keydown", (event) => {
      const row = event.target.closest("[data-handle]") && event.target.closest("[data-sort-id]");
      if (!row || !["ArrowUp", "ArrowDown"].includes(event.key)) return;
      event.preventDefault();
      before = order();
      const shown = rows().filter((other) => !other.hidden);
      const next = shown[shown.indexOf(row) + (event.key === "ArrowUp" ? -1 : 1)];
      if (!next) return;
      next[event.key === "ArrowUp" ? "before" : "after"](row);
      event.target.focus();
      save();
    });
  };
  document.querySelectorAll("[data-sort]").forEach(sortable);

  // Picking an address from the list fills in what to call it
  document.addEventListener("change", (event) => {
    const { names } = event.target.dataset;
    const other = names && event.target.form.elements[names];
    const option = other && !other.value && [...event.target.list.options].find((entry) => entry.value === event.target.value);
    if (option) other.value = option.textContent;
  });

  // Chips that show only some of a list
  document.querySelectorAll("[data-pick]").forEach((chip) =>
    chip.addEventListener("click", () => {
      chip.parentElement.querySelectorAll("[data-pick]").forEach((other) => other.setAttribute("aria-pressed", other === chip));
      document.querySelectorAll("[data-group]").forEach((row) => {
        row.hidden = Boolean(chip.dataset.pick) && row.dataset.group !== chip.dataset.pick;
      });
    }),
  );

  // Photos on a quick note each get a description
  document.querySelectorAll("[data-photo-input]").forEach((photos) => {
    const list = photos.form.querySelector("[data-photo-list]");
    const draw = () => {
      list.querySelectorAll("img").forEach((image) => URL.revokeObjectURL(image.src));
      list.hidden = !photos.files.length;
      list.replaceChildren(
        ...[...photos.files].map((file) => {
          const label = document.createElement("label");
          const image = document.createElement("img");
          image.src = URL.createObjectURL(file);
          image.alt = "";
          const description = document.createElement("input");
          description.name = "alts";
          description.placeholder = "Describe it for people who can't see it";
          description.setAttribute("aria-label", `Description of ${file.name}`);
          label.append(image, description);
          return label;
        }),
      );
    };
    photos.addEventListener("change", draw);
    photos.form.addEventListener("reset", () => setTimeout(draw));
  });

  // Picking several rows of a list: what to do with them shows once there are some
  document.querySelectorAll("[data-bulk]").forEach((bulk) => {
    const boxes = () => [...bulk.elements].filter((element) => element.type === "checkbox" && !element.closest("tr")?.hidden);
    const all = document.querySelector("[data-bulk-all]");
    const count = () => {
      const picked = boxes().filter((box) => box.checked).length;
      bulk.querySelector("[data-bulk-bar]").hidden = !picked;
      bulk.querySelector("[data-bulk-count]").textContent = `${picked} picked`;
      all.checked = picked > 0 && picked === boxes().length;
      all.indeterminate = picked > 0 && !all.checked;
    };
    all.addEventListener("change", () => {
      boxes().forEach((box) => (box.checked = all.checked));
      count();
    });
    document.addEventListener("change", (event) => event.target.form === bulk && count());
    count();
  });

  // Files dropped anywhere on the media page
  document.querySelectorAll("form[data-upload]").forEach((form) => {
    const files = form.querySelector("input[type=file]");
    const upload = async (list) => {
      if (!list.length || form.dataset.busy) return;
      form.dataset.busy = "1";
      form.querySelector("span").textContent = "Uploading…";
      const data = new FormData();
      [...list].forEach((file) => data.append("files", file));
      try {
        const answer = await send(form.getAttribute("action"), data);
        if (!answer.ok) throw new Error(answer.text);
        location.assign(location.pathname);
      } catch {
        broken();
        delete form.dataset.busy;
        form.querySelector("span").textContent = "Drop files here, or click to choose them";
      }
    };
    files.addEventListener("change", () => upload(files.files));
    const hasFiles = (event) => [...(event.dataTransfer?.types || [])].includes("Files");
    document.addEventListener("dragover", (event) => {
      if (!hasFiles(event)) return;
      event.preventDefault();
      form.querySelector("label").classList.add("wb-over");
    });
    document.addEventListener("drop", (event) => {
      if (!hasFiles(event)) return;
      event.preventDefault();
      upload(event.dataTransfer.files);
    });
  });

  document.addEventListener("click", async (event) => {
    const button = event.target.closest("[data-copy], [data-copy-text]");
    if (!button) return;
    try {
      await navigator.clipboard.writeText(button.dataset.copyText || new URL(button.dataset.copy, location.origin).href);
      pushToast({ level: "success", text: "Copied." });
    } catch {
      pushToast({ level: "error", text: "Your browser didn't allow copying." });
    }
  });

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
