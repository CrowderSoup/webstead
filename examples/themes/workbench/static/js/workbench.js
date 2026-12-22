/* Enhancements only: every page works without this file. */
(() => {
  const root = document.documentElement;

  // Light or dark. base.html applies the remembered choice before the first paint.
  document.querySelector(".theme-toggle")?.addEventListener("click", () => {
    const now = root.dataset.theme || (matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light");
    root.dataset.theme = now === "dark" ? "light" : "dark";
    try { localStorage.setItem("wb-theme", root.dataset.theme); } catch { /* storage is off */ }
  });

  // On a phone the menu scrolls sideways: start where this page's link shows.
  const here = document.querySelector(".site-nav [aria-current]");
  if (here) {
    const list = here.closest("ul");
    list.scrollLeft = here.offsetLeft - list.offsetLeft - (list.clientWidth - here.offsetWidth) / 2;
  }

  // Family chips: show the matching [data-family] elements of the list they control.
  // On the homepage the first chip shows the picked cards, [data-lead].
  document.querySelectorAll("[data-family-filter]").forEach((bar) => {
    const items = document.querySelectorAll(`#${bar.dataset.familyFilter} [data-family]`);
    bar.addEventListener("click", (event) => {
      const chip = event.target.closest("button");
      if (!chip) return;
      bar.querySelectorAll("button").forEach((other) => other.setAttribute("aria-pressed", String(other === chip)));
      const { show } = chip.dataset;
      items.forEach((item) => {
        item.hidden = show === "lead" ? !("lead" in item.dataset) : show !== "all" && item.dataset.family !== show;
      });
    });
  });

  // Event times in the visitor's own time zone.
  const format = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short" });
  document.querySelectorAll("time.js-local[datetime]").forEach((time) => {
    const date = new Date(time.dateTime);
    if (Number.isNaN(date.getTime()) || !time.dateTime.includes("T")) return;
    time.title = time.dateTime;
    time.textContent = format.format(date);
  });

  // Where a check-in was. Leaflet is only loaded on pages with a map.
  addEventListener("DOMContentLoaded", () => {
    document.querySelectorAll("[data-checkin-map]").forEach((element) => {
      const place = [Number.parseFloat(element.dataset.lat), Number.parseFloat(element.dataset.lng)];
      if (!window.L || !place.every(Number.isFinite)) return;
      element.hidden = false;
      const map = L.map(element, { scrollWheelZoom: false }).setView(place, 14);
      L.tileLayer("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png", {
        attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors',
        maxZoom: 19,
      }).addTo(map);
      L.circleMarker(place, { radius: 8, weight: 3, color: "#fff", fillColor: "#ff5a1f", fillOpacity: 1 }).addTo(map);
    });
  });
})();
