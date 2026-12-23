// The writer, for posts and pages. A post nobody can see yet saves itself while you type.
// Without this script the page is an ordinary form.
(() => {
  const form = document.getElementById("writer");
  const page = JSON.parse(document.getElementById("writer-data").textContent);
  const $ = (selector) => document.querySelector(selector);
  const field = (name) => form.elements[name];
  const toast = (entry) => window.siteAdminToasts.push([entry]);
  const label = $("[data-saved]");
  const body = field("content");
  const title = field("title");
  const slug = field("slug");
  const AUTOSAVE_AFTER = 1500;
  const RETRY_AFTER = 10000;

  // Text boxes as tall as their text
  const fit = (box) => {
    if (CSS.supports("field-sizing", "content")) return;
    box.style.height = "auto";
    box.style.height = `${box.scrollHeight}px`;
  };
  [title, body].forEach((box) => {
    fit(box);
    box.addEventListener("input", () => fit(box));
  });
  title.placeholder = "Title";
  title.addEventListener("keydown", (event) => {
    if (event.key !== "Enter") return;
    event.preventDefault();
    body.focus();
  });

  // Put text at the cursor in a way that Ctrl+Z understands
  const insert = (box, text) => {
    box.focus();
    if (!document.execCommand("insertText", false, text)) {
      box.setRangeText(text, box.selectionStart, box.selectionEnd, "end");
      box.dispatchEvent(new Event("input", { bubbles: true }));
    }
  };

  // Saving
  let edits = 0;
  let savedEdits = 0;
  let paused = false; // someone else changed it, so wait for a decision
  let timer;
  let running = Promise.resolve();
  let leaving = false;
  const canAutosave = () => page.isPost && ["new", "draft", "scheduled"].includes(page.status) && !paused;
  const isEmpty = () =>
    !title.value.trim() && !body.value.trim() && !photos.length &&
    !["like_of", "repost_of", "in_reply_to", "bookmark_of", "checkin_name", "event_location"].some((name) => field(name)?.value.trim());

  const changed = () => {
    edits += 1;
    clearTimeout(timer);
    if (canAutosave()) {
      if (page.status === "new" && isEmpty()) return;
      label.textContent = "Saving…";
      timer = setTimeout(() => save({ auto: true }), AUTOSAVE_AFTER);
    } else if (page.status !== "deleted") {
      label.textContent = "Not saved yet";
    }
  };

  const showProblems = (errors) => {
    const box = $("[data-problems]");
    box.replaceChildren(
      ...Object.values(errors).flat().map((text) => Object.assign(document.createElement("p"), { textContent: text })),
    );
    box.hidden = !box.children.length;
    if (box.hidden) return;
    const first = Object.keys(errors).map((name) => field(name)).find((input) => input?.focus && input.type !== "hidden");
    box.scrollIntoView({ block: "center" });
    first?.focus({ preventScroll: true });
  };

  const collect = (action, auto) => {
    const data = new FormData(form);
    data.set("csrfmiddlewaretoken", document.body.dataset.csrf);
    data.set("version", page.version);
    if (action) data.set("publishing_action", action);
    if (auto) {
      data.set("autosave", "1");
      data.delete("gpx_file");
    }
    if (page.isPost && page.slugFollows) data.set("slug_follows", "1");
    data.delete("photos"); // uploaded already
    photos.forEach((photo, position) => {
      Object.entries({ ids: photo.id, alts: photo.alt, captions: photo.caption, positions: position }).forEach(
        ([name, value]) => data.append(`${photo.kind}_${name}`, value),
      );
    });
    removed.forEach((id) => data.append("existing_remove_ids", id));
    return data;
  };

  const took = (answer) => {
    page.version = answer.version;
    if (page.status === "new") page.status = page.isPost ? "draft" : "page";
    form.action = answer.edit_url;
    if (location.pathname !== answer.edit_url) history.replaceState(null, "", answer.edit_url);
    if (document.activeElement !== slug) slug.value = answer.slug;
    const kept = new Set(answer.photos.map((photo) => photo.id));
    photos.forEach((photo) => {
      if (kept.has(photo.id)) photo.kind = "existing";
    });
    removed.forEach((id) => kept.has(id) || removed.delete(id));
    if (!page.isPost) return;
    page.previewUrl = answer.preview_url;
    const link = $("[data-preview-url]");
    if (link) link.value = answer.preview_url;
    $("[data-more]").hidden = false;
    $("[data-history]").href = answer.history_url;
    document.getElementById("writer-trash").action = answer.trash_url;
  };

  const send = async ({ action = "", auto = false }) => {
    clearTimeout(timer);
    const at = edits;
    label.textContent = "Saving…";
    let response;
    let answer;
    try {
      response = await fetch(form.getAttribute("action") || location.pathname, {
        method: "POST",
        body: collect(action, auto),
        headers: { Accept: "application/json" },
      });
      if (!(response.headers.get("Content-Type") || "").includes("application/json")) throw new Error(response.status);
      answer = await response.json();
    } catch {
      label.textContent = "Not saved";
      if (auto) timer = setTimeout(() => save({ auto: true }), RETRY_AFTER);
      else toast({ level: "error", text: "That didn't save. Check your connection and try again. Your text is still here." });
      return null;
    }
    if (answer.changed) {
      paused = true;
      page.version = answer.version;
    }
    if (answer.live) page.status = "published";
    if (!response.ok) {
      label.textContent = "Not saved yet";
      if (answer.errors && !auto) showProblems(answer.errors);
      else if (answer.errors) label.title = answer.text;
      else toast({ level: answer.level || "warning", text: answer.text });
      return null;
    }
    paused = false;
    savedEdits = at;
    showProblems({});
    took(answer);
    label.textContent = edits === at ? "Saved just now" : "Saving…";
    if (edits !== at && canAutosave()) timer = setTimeout(() => save({ auto: true }), AUTOSAVE_AFTER);
    if (answer.go) {
      leaving = true;
      location.assign(answer.go);
    } else if (!auto) {
      toast({ level: "success", text: answer.text });
    }
    return answer;
  };
  // One at a time, in order
  const save = (options) => {
    running = running.then(() => (options.auto && edits === savedEdits && page.status !== "new" ? null : send(options)));
    return running;
  };

  form.addEventListener("input", changed);
  form.addEventListener("change", (event) => event.target.matches("[data-photo-files], [data-inline-images]") || changed());
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const buttons = [...form.elements].filter((element) => element.type === "submit");
    const action = event.submitter?.value || (page.status === "new" || page.status === "draft" ? "draft" : "save");
    document.querySelectorAll("dialog[open]").forEach((dialog) => dialog.close());
    buttons.forEach((button) => (button.disabled = true));
    await uploading;
    await save({ action: page.isPost ? action : "" });
    if (!leaving) buttons.forEach((button) => (button.disabled = false));
  });
  addEventListener("beforeunload", (event) => {
    if (!leaving && edits !== savedEdits && page.status !== "deleted" && !(page.status === "new" && isEmpty())) event.preventDefault();
  });
  document.addEventListener("visibilitychange", () => {
    if (document.hidden && canAutosave() && edits !== savedEdits && !isEmpty()) save({ auto: true });
  });
  document.addEventListener("keydown", (event) => {
    if (!(event.ctrlKey || event.metaKey) || event.altKey) return;
    if (event.key === "s") {
      event.preventDefault();
      if (page.status === "deleted") return;
      save(canAutosave() ? { auto: true } : { action: page.isPost ? "save" : "" });
    }
    if (event.target !== body) return;
    const format = { b: "bold", i: "italic" }[event.key];
    if (!format) return;
    event.preventDefault();
    formats[format]();
  });
  // Moving it to the trash means leaving, whatever isn't saved.
  document.querySelectorAll("form:not(#writer)").forEach((other) => other.addEventListener("submit", (event) => {
    if (!event.defaultPrevented) leaving = true;
  }));

  // The address follows the title until someone types their own
  const asSlug = (text) =>
    text.normalize("NFKD").toLowerCase().replace(/[^a-z0-9\s_-]/g, "").trim().replace(/[\s-]+/g, "-").slice(0, 200).replace(/^-+|-+$/g, "");
  title.addEventListener("input", () => {
    if (page.slugFollows) slug.value = asSlug(title.value);
  });
  slug.addEventListener("input", () => (page.slugFollows = !slug.value.trim() && page.status !== "published"));

  // Photos
  const photos = page.photos;
  const removed = new Set();
  const cards = $("[data-photo-cards]");
  const files = $("[data-photo-files]");
  let uploading = Promise.resolve();

  const post = async (url, fields) => {
    const data = new FormData();
    data.set("csrfmiddlewaretoken", document.body.dataset.csrf);
    Object.entries(fields).forEach(([name, value]) => data.set(name, value));
    const response = await fetch(url, { method: "POST", body: data });
    const answer = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(answer.error || "The upload didn't work. Try again.");
    return answer;
  };
  const make = (tag, properties = {}, ...children) => {
    const element = Object.assign(document.createElement(tag), properties);
    element.append(...children);
    return element;
  };
  const drawPhotos = () => {
    cards.replaceChildren(
      ...photos.map((photo, index) => {
        const input = (name, placeholder) => {
          const box = make("input", { type: "text", value: photo[name], placeholder, maxLength: name === "alt" ? 255 : 2000 });
          box.setAttribute("aria-label", `${placeholder} (photo ${index + 1})`);
          box.addEventListener("input", () => (photo[name] = box.value));
          return box;
        };
        const button = (text, press, disabled = false) => {
          const element = make("button", { type: "button", className: "wb-link", textContent: text, disabled });
          element.addEventListener("click", press);
          return element;
        };
        const move = (step) => () => {
          photos.splice(index + step, 0, ...photos.splice(index, 1));
          drawPhotos();
          changed();
        };
        const remove = async () => {
          await running;
          photos.splice(photos.indexOf(photo), 1);
          if (photo.kind === "existing") removed.add(photo.id);
          else post(page.deleteUrl, { id: photo.id }).catch(() => {});
          drawPhotos();
          showKind();
          changed();
        };
        return make("li", {},
          make("img", { src: photo.url, alt: "" }),
          make("div", { className: "wb-stack" },
            input("alt", "Describe it"),
            input("caption", "Caption, if you like"),
            make("div", { className: "wb-bar" },
              button("← Earlier", move(-1), index === 0),
              button("Later →", move(1), index === photos.length - 1),
              make("span", { className: "wb-space" }),
              button("Remove", remove))));
      }),
    );
  };
  const images = (list) => [...(list || [])].filter((file) => file.type.startsWith("image/"));
  const upload = (list, use) => {
    if (!list.length) return;
    label.textContent = "Uploading…";
    uploading = uploading.then(async () => {
      for (const file of list) {
        try {
          use(await post(page.uploadUrl, { photo: file }));
          changed();
        } catch (error) {
          toast({ level: "error", text: `${file.name}: ${error.message}` });
        }
      }
    });
  };
  const attach = (list) =>
    upload(list, (asset) => {
      photos.push({ kind: "uploaded", id: asset.id, url: asset.url, alt: "", caption: "" });
      drawPhotos();
      showKind();
    });
  const inline = (list) =>
    upload(list, (asset) => {
      const midLine = body.selectionStart && body.value[body.selectionStart - 1] !== "\n";
      insert(body, `${midLine ? "\n\n" : ""}![](${asset.url})\n`);
      // Leave the cursor where the description goes.
      const at = body.value.lastIndexOf(`![](${asset.url})`) + 2;
      body.setSelectionRange(at, at);
      toast({ level: "info", text: "Added. Describe it between the brackets." });
    });
  files.addEventListener("change", () => {
    attach(images(files.files));
    files.value = "";
  });
  const drop = $("[data-drop]");
  [[drop, attach], [body, (list) => (usesPhotos() ? attach(list) : inline(list))]].forEach(([target, use]) => {
    target.addEventListener("dragover", (event) => {
      if (![...event.dataTransfer.types].includes("Files")) return;
      event.preventDefault();
      target.classList.add("wb-over");
    });
    target.addEventListener("dragleave", () => target.classList.remove("wb-over"));
    target.addEventListener("drop", (event) => {
      target.classList.remove("wb-over");
      const list = images(event.dataTransfer.files);
      if (!list.length) return;
      event.preventDefault();
      use(list);
    });
  });
  body.addEventListener("paste", (event) => {
    const list = images(event.clipboardData.files);
    if (!list.length) return;
    event.preventDefault();
    if (usesPhotos()) attach(list);
    else inline(list);
  });

  // Formatting
  const wrap = (mark, empty) => () => {
    const chosen = body.value.slice(body.selectionStart, body.selectionEnd);
    insert(body, `${mark}${chosen || empty}${mark}`);
    if (!chosen) body.setSelectionRange(body.selectionEnd - mark.length - empty.length, body.selectionEnd - mark.length);
  };
  const prefix = (mark) => () => {
    const from = body.value.lastIndexOf("\n", body.selectionStart - 1) + 1;
    const next = body.value.indexOf("\n", body.selectionEnd);
    const to = next === -1 ? body.value.length : next;
    const lines = body.value.slice(from, to).split("\n");
    const on = lines.every((line) => line.startsWith(mark));
    body.setSelectionRange(from, to);
    insert(body, lines.map((line) => (on ? line.slice(mark.length) : mark + line)).join("\n"));
  };
  const inlineFiles = $("[data-inline-images]");
  const formats = {
    bold: wrap("**", "bold"),
    italic: wrap("*", "italic"),
    code: wrap("`", "code"),
    heading: prefix("## "),
    list: prefix("- "),
    quote: prefix("> "),
    link: () => {
      const chosen = body.value.slice(body.selectionStart, body.selectionEnd) || "text";
      insert(body, `[${chosen}](https://)`);
      body.setSelectionRange(body.selectionEnd - 9, body.selectionEnd - 1);
    },
    image: () => inlineFiles.click(),
  };
  inlineFiles.addEventListener("change", () => {
    inline(images(inlineFiles.files));
    inlineFiles.value = "";
  });
  $("[data-tools]").hidden = false;
  $("[data-tools]").addEventListener("mousedown", (event) => event.preventDefault()); // keep the selection
  $("[data-tools]").addEventListener("click", (event) => formats[event.target.closest("[data-md]")?.dataset.md]?.());

  // What each kind of post asks for
  // Three kinds are buttons and the rest are in a menu, so a hidden field holds the choice.
  const more = $("[data-kind]");
  const kind = more && Object.assign(document.createElement("input"), { type: "hidden", name: "kind", value: more.value });
  if (kind) {
    more.removeAttribute("name");
    more.querySelectorAll(":scope > option").forEach((option) => option.remove());
    more.prepend(new Option("More…", ""));
    more.after(kind);
    more.addEventListener("change", () => more.value && setKind(more.value));
  }
  const setKind = (value) => {
    kind.value = value;
    kind.dispatchEvent(new Event("change", { bubbles: true }));
  };
  const PHOTO_KINDS = ["photo", "activity", "checkin"];
  const TITLED = ["article", "event", "release", "digest", "bookmark", "activity", "photo"];
  const HINTS = {
    article: "Start anywhere.", note: "Say something.", photo: "Add a caption if you like.", activity: "How was it?",
    event: "What's happening?", release: "What's new?", digest: "What happened?", reply: "Write your reply.",
    checkin: "Anything to say about it?",
  };
  const usesPhotos = () => !page.isPost || PHOTO_KINDS.includes(kind.value);
  const showKind = () => {
    if (!page.isPost) {
      body.placeholder = "Start anywhere.";
      return;
    }
    const now = kind.value;
    document.querySelectorAll("[data-kind-value]").forEach((chip) => chip.setAttribute("aria-pressed", chip.dataset.kindValue === now));
    more.value = $(`[data-kind-value="${now}"]`) ? "" : now;
    more.toggleAttribute("data-other", Boolean(more.value));
    document.querySelectorAll("[data-for]").forEach((part) => (part.hidden = !part.dataset.for.split(" ").includes(now)));
    $("[data-title]").hidden = !TITLED.includes(now) && !title.value.trim();
    title.placeholder = ["article", "event", "release", "digest"].includes(now) ? "Title" : "Title, if you like";
    $("[data-photos]").hidden = !usesPhotos() && !photos.length;
    form.classList.toggle("wb-short", now !== "article");
    body.placeholder = HINTS[now] || "Add a comment if you like.";
    const goes = page.placements[now];
    const pills = [make("span", { className: `wb-pill${goes.main ? " wb-go" : ""}`, textContent: goes.label })];
    const project = page.projects[field("project")?.value];
    if (project?.public) pills.push(make("span", { className: "wb-pill", textContent: `${project.name}'s page` }));
    $("[data-goes-to]").replaceChildren(...pills);
    if (now === "checkin") startMap();
    [title, body].forEach(fit);
  };

  // The page someone is answering, liking or saving
  const LINKS = { like: "like_of", repost: "repost_of", reply: "in_reply_to", rsvp: "in_reply_to", bookmark: "bookmark_of" };
  let looked = "";
  const lookUp = async () => {
    const url = field(LINKS[kind.value])?.value.trim() || "";
    const box = $("[data-linked]");
    if (url === looked) return;
    looked = url;
    box.hidden = true;
    if (!/^https?:\/\/\S+\.\S+/.test(url)) return;
    try {
      const found = await (await fetch(`${page.linkUrl}?url=${encodeURIComponent(url)}`)).json();
      if (looked !== url || !(found.title || found.excerpt)) return;
      box.replaceChildren(make("b", { textContent: found.title || found.excerpt }), found.author ? ` by ${found.author}` : "");
      box.hidden = false;
      if (kind.value === "bookmark" && found.title && !title.value.trim()) {
        title.value = found.title;
        title.dispatchEvent(new Event("input", { bubbles: true }));
      }
    } catch {
      looked = "";
    }
  };

  // Commits to write about
  const material = $("[data-material]");
  const addToEnd = (lines) => {
    const text = body.value.trimEnd();
    const inList = /(^|\n)- [^\n]*$/.test(text);
    body.setSelectionRange(text.length, body.value.length);
    insert(body, `${text ? (inList ? "\n" : "\n\n") : ""}${lines.join("\n")}`);
  };
  let asked = 0;
  const showCommits = async () => {
    if (!material) return;
    const ask = ++asked;
    const project = field("project").value;
    material.hidden = true;
    if (!project) return;
    const query = new URLSearchParams({ project, week: page.week });
    const found = await (await fetch(`${page.commitsUrl}?${query}`)).json().catch(() => ({ commits: [] }));
    if (ask !== asked || !found.commits.length) return;
    $("[data-material-label]").textContent = `${page.projects[project].name}: ${found.label}`;
    $("[data-commits]").replaceChildren(
      ...found.commits.map((commit) => {
        const add = make("button", { type: "button", className: "wb-link", textContent: "＋" });
        add.setAttribute("aria-label", `Add “${commit.subject}”`);
        add.dataset.markdown = commit.markdown;
        add.addEventListener("click", () => {
          addToEnd([commit.markdown]);
          add.disabled = true;
        });
        return make("li", {}, add, make("span", { textContent: commit.subject }));
      }),
    );
    material.hidden = false;
  };
  $("[data-add-all]")?.addEventListener("click", () => {
    const buttons = [...document.querySelectorAll("[data-commits] button:enabled")];
    if (buttons.length) addToEnd(buttons.map((button) => button.dataset.markdown));
    buttons.forEach((button) => (button.disabled = true));
  });

  // Where a check-in is
  let map;
  const LEAFLET = "https://unpkg.com/leaflet@1.9.4/dist/leaflet";
  const startMap = () => {
    if (map !== undefined) return map?.invalidateSize();
    map = null;
    const script = (tag, properties) => document.head.append(make(tag, { crossOrigin: "anonymous", ...properties }));
    script("link", { rel: "stylesheet", href: `${LEAFLET}.css`, integrity: "sha384-sHL9NAb7lN7rfvG5lfHpm643Xkcjzp4jFvuavGOndn6pjVqS6ny56CAt3nsEVT4H" });
    script("script", { src: `${LEAFLET}.js`, integrity: "sha384-cxOPjt7s7Iz04uaHJceBmS+qpjv2JkIHNVcuOrM+YHwZOmJGBXI00mdUXEq65HTH", onload: drawMap });
  };
  const latitude = field("checkin_latitude");
  const longitude = field("checkin_longitude");
  const setPlace = (lat, lng, name) => {
    latitude.value = Number(lat).toFixed(6);
    longitude.value = Number(lng).toFixed(6);
    if (name) field("checkin_name").value = name;
    latitude.dispatchEvent(new Event("change", { bubbles: true }));
  };
  let marker;
  const showPlace = async (zoom) => {
    const [lat, lng] = [parseFloat(latitude.value), parseFloat(longitude.value)];
    if (Number.isNaN(lat) || Number.isNaN(lng)) return;
    if (map) {
      marker = marker ? marker.setLatLng([lat, lng]) : window.L.marker([lat, lng]).addTo(map);
      map.setView([lat, lng], Math.max(map.getZoom(), zoom || 14));
    }
    const box = $("[data-places]");
    const { places } = await (await fetch(`${page.placesUrl}?lat=${lat}&lng=${lng}`)).json().catch(() => ({ places: [] }));
    box.hidden = !places.length;
    box.replaceChildren(
      ...places.map((place) => {
        const chip = make("button", { type: "button", className: "wb-chip", textContent: place.name });
        chip.addEventListener("click", () => setPlace(place.latitude, place.longitude, place.name));
        return chip;
      }),
    );
  };
  const drawMap = () => {
    map = window.L.map($("[data-map]")).setView([40, -100], 3);
    window.L.tileLayer("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png", { attribution: "&copy; OpenStreetMap contributors", maxZoom: 19 }).addTo(map);
    map.on("click", (event) => setPlace(event.latlng.lat, event.latlng.lng));
    showPlace();
  };
  if (latitude) {
    [latitude, longitude].forEach((input) => input.addEventListener("change", () => showPlace()));
    const locate = $("[data-locate]");
    locate.hidden = !navigator.geolocation;
    locate.addEventListener("click", () => {
      locate.disabled = true;
      navigator.geolocation.getCurrentPosition(
        ({ coords }) => {
          locate.disabled = false;
          setPlace(coords.latitude, coords.longitude);
        },
        () => {
          locate.disabled = false;
          toast({ level: "error", text: "Your browser didn't share your location." });
        },
        { enableHighAccuracy: true, timeout: 10000 },
      );
    });
  }

  if (page.isPost) {
    document.querySelectorAll("[data-kind-value]").forEach((chip) =>
      chip.addEventListener("click", () => setKind(chip.dataset.kindValue)),
    );
    kind.addEventListener("change", () => {
      showKind();
      lookUp();
    });
    Object.values(LINKS).forEach((name) => field(name).addEventListener("change", lookUp));
    field("project")?.addEventListener("change", () => {
      page.week = "";
      showKind();
      showCommits();
    });
    showCommits();
    lookUp();

    const preview = $("[data-preview]");
    if (preview) {
      preview.hidden = false;
      preview.addEventListener("click", async () => {
        if (page.status === "new" && isEmpty()) return toast({ level: "info", text: "Write something first." });
        const tab = window.open("", "_blank"); // now, or it counts as a pop-up
        await uploading;
        await save({ auto: true });
        if (page.previewUrl && edits === savedEdits) tab.location = page.previewUrl;
        else tab.close();
      });
      $("[data-preview-url]").addEventListener("focus", (event) => event.target.select());
    }
    const schedule = document.getElementById("schedule");
    if (schedule) {
      const when = schedule.querySelector("input");
      let before;
      $('[data-open="schedule"]')?.addEventListener("click", () => {
        before = when.value;
        schedule.showModal();
      });
      const cancel = () => (when.value = before);
      schedule.querySelector("[data-close]").addEventListener("click", () => {
        cancel();
        schedule.close();
      });
      schedule.addEventListener("cancel", cancel);
    }
  }
  drawPhotos();
  showKind();
  body.setSelectionRange(body.value.length, body.value.length); // carry on where it ends
  if (page.status === "new") (page.isPost && $("[data-title]").hidden ? body : title).focus();
})();
