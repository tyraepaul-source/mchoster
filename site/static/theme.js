// Loaded in <head> so the page never flashes in the wrong theme.
(() => {
  let saved = null;
  try { saved = localStorage.getItem("theme"); } catch {}
  document.documentElement.dataset.theme = ["light", "dim", "dark"].includes(saved) ? saved
    : matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
})();
