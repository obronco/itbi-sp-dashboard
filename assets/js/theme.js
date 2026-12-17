// Run before the first paint so a saved choice also applies to the loading screen.
(() => {
  const key = "itbi.tema";
  const system = matchMedia("(prefers-color-scheme: dark)");
  let mode;
  function apply(value) {
    mode = ["dark", "light"].includes(value) ? value : "system";
    const selector = document.getElementById("theme");
    if (selector) selector.value = mode;
    const resolved = mode === "system" ? (system.matches ? "dark" : "light") : mode;
    const root = document.documentElement;
    if (root.dataset.theme === resolved) return;
    root.dataset.theme = resolved;
    window.dispatchEvent(new Event("themechange"));
  }
  function restore() {
    try {
      apply(localStorage.getItem(key));
    } catch {
      apply("system");
    }
  }
  restore();
  system.addEventListener("change", () => apply(mode));
  window.addEventListener("storage", (event) => {
    if (event.key === key || event.key === null) restore();
  });
  document.addEventListener("DOMContentLoaded", () => {
    const selector = document.getElementById("theme");
    selector.value = mode;
    selector.addEventListener("change", () => {
      apply(selector.value);
      try {
        localStorage.setItem(key, mode);
      } catch {
        // The current tab can still switch themes when storage is disabled.
      }
    });
  });
})();
