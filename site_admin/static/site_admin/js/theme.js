// Runs in <head>, before the page is drawn, so dark mode doesn't flash.
(() => {
  const key = "admin-theme";
  const system = window.matchMedia("(prefers-color-scheme: dark)");
  const isDark = () => (localStorage.getItem(key) || (system.matches ? "dark" : "light")) === "dark";
  const apply = () => {
    document.documentElement.classList.toggle("admin-theme-dark", isDark());
    document.querySelectorAll("[data-admin-theme-toggle]").forEach((button) => {
      button.textContent = isDark() ? "Light mode" : "Dark mode";
    });
  };
  apply();
  document.addEventListener("DOMContentLoaded", apply);
  system.addEventListener("change", apply);
  document.addEventListener("click", (event) => {
    if (!event.target.closest("[data-admin-theme-toggle]")) return;
    localStorage.setItem(key, isDark() ? "light" : "dark");
    apply();
  });
})();
