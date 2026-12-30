/* Funny mode, see funny.css. Nothing here changes what a button does, or gets in its way. */
(() => {
  const root = document.documentElement, calm = matchMedia("(prefers-reduced-motion: reduce)");
  /** Whether this effect is on, and may be seen right now. */
  const on = (effect) => (root.dataset.funny || "").split(" ").includes(effect) && !calm.matches && !document.hidden;
  const any = (list) => list[Math.floor(Math.random() * list.length)];
  const between = (a, b) => a + Math.random() * (b - a);

  // colours that swap: main buttons and menu icons. White can be read on all of the first ones
  const SOLID = ["#15803d", "#0f766e", "#2563eb", "#7c3aed", "#be185d", "#b91c1c", "#c2410c", "#a16207", "#86198f", "#4338ca"];
  const BRIGHT = ["#e11d48", "#ea580c", "#ca8a04", "#16a34a", "#0891b2", "#3b82f6", "#8b5cf6", "#db2777"];
  const colours = document.head.appendChild(document.createElement("style"));
  let last = "";
  function swap() {
    if (on("colors")) {
      const choosing = document.querySelector("#theme");       // there they need to see the real ones
      last = any(SOLID.filter((c) => c !== last));
      colours.textContent = choosing ? "" : `html[data-funny~=colors] { --solid: ${last} !important; --on-solid: #fff !important; --solid-hover: color-mix(in srgb, ${last} 80%, #000) !important; --accent: ${any(BRIGHT)} !important; }`;
      document.querySelectorAll(".side nav .icon").forEach((i) => { i.style.color = any(BRIGHT); });
    }
  }
  setInterval(swap, 7000);

  // bits of block flying off
  function burst(x, y, n, things) {
    for (let i = 0; i < n; i++) {
      const bit = document.createElement("i"), angle = between(-Math.PI, 0), far = between(40, 150);
      bit.className = "fun-bit";
      bit.setAttribute("aria-hidden", "true");
      if (things) bit.textContent = any(things); else bit.style.background = any(["#8b5a2b", "#6b4423", "#5d9c3a", "#7cbd52", "#9ca3af", "#22d3ee"]);
      bit.style.left = `${x - 5}px`;
      bit.style.top = `${y - 5}px`;
      document.body.append(bit);
      const dx = Math.cos(angle) * far, dy = Math.sin(angle) * far;
      bit.animate([{ transform: "none" }, { transform: `translate(${dx}px, ${dy}px) rotate(${between(-300, 300)}deg)`, offset: .45, easing: "ease-in" },
        { transform: `translate(${dx * 1.5}px, ${innerHeight - y + 40}px) rotate(${between(-900, 900)}deg)` }], { duration: between(800, 1400), easing: "ease-out" })
        .finished.catch(() => {}).then(() => bit.remove());
    }
  }

  document.addEventListener("click", (ev) => {
    const btn = ev.target.closest?.(".btn");
    if (btn && on("blocks")) burst(ev.clientX || btn.getBoundingClientRect().left + 20, ev.clientY || btn.getBoundingClientRect().top + 10, 9);
    if (ev.target.closest?.("[data-theme-toggle]") && on("roll")) {
      const page = document.querySelector(".shell");          // around the middle of what is on screen
      if (page) page.style.transformOrigin = `50% ${scrollY + innerHeight / 2}px`;
      root.classList.add("fun-roll");
      setTimeout(() => root.classList.remove("fun-roll"), 1000);
    }
  });
  document.addEventListener("submit", (ev) => {
    const btn = ev.submitter;
    if (!on("spin") || !btn?.classList.contains("btn")) return;
    btn.classList.add("fun-go");
    setTimeout(() => btn.classList.remove("fun-go"), 550);
  });

  // good news
  const toasts = document.querySelector(".toasts");
  const cheer = (t) => {
    if (on("cheer") && t.matches?.(".toast:not(.error, .offer)")) setTimeout(() => {
      const at = t.getBoundingClientRect();
      if (at.width) burst(at.left + at.width / 2, at.top, 14, ["🎉", "💎", "⭐", "🧱", "🥕", "🍞", "🐟"]);
    }, 500);
  };
  if (toasts) {
    new MutationObserver((changes) => changes.forEach((c) => c.addedNodes.forEach(cheer))).observe(toasts, { childList: true });
    toasts.querySelectorAll(".toast").forEach(cheer);
  }

  // somebody walks by now and then, and can be poked
  const MOBS = { "🐔": "🥚", "🐷": "🥓", "🐑": "🧶", "🐄": "🥛", "🐢": "🌱", "🐸": "💚", "🦆": "🪶", "🐝": "🍯" };
  function visit() {
    if (on("animals") && !document.querySelector("dialog[open], .fun-mob")) {
      const [who, gift] = any(Object.entries(MOBS)), mob = document.createElement("button"), body = document.createElement("span");
      mob.type = "button";
      mob.tabIndex = -1;                         // not in the way of the keyboard, or of screen readers
      mob.setAttribute("aria-hidden", "true");
      mob.className = "fun-mob";
      body.textContent = who;
      mob.append(body);
      mob.addEventListener("click", () => {
        const at = mob.getBoundingClientRect();
        mob.classList.remove("hop");
        void mob.offsetWidth;                    // so that it hops again
        mob.classList.add("hop");
        setTimeout(() => mob.classList.remove("hop"), 700);
        burst(at.left + at.width / 2, at.top, 6, [gift]);
      });
      document.body.append(mob);
      mob.animate([{ transform: `translateX(${innerWidth}px)` }, { transform: "translateX(-60px)" }], { duration: Math.max(9000, innerWidth * 11) })
        .finished.catch(() => {}).then(() => mob.remove());
    }
    setTimeout(visit, between(45_000, 100_000));
  }
  setTimeout(visit, 8000);

  // on the settings pages: try it out before saving
  const form = document.querySelector("#theme");
  if (form?.fun) {
    const ticks = [...form.fun], box = form.querySelector("[type=checkbox][name=funny]");
    const sync = (ev) => {
      if (ev.target === box && box.checked && !ticks.some((t) => t.checked)) ticks.forEach((t) => { t.checked = true; });
      if (!["fun", "funny", "fun_look"].includes(ev.target.name)) return;
      const how = form.querySelector("[name=fun_look]:checked"), chosen = ticks.filter((t) => t.checked).map((t) => t.value).join(" ");
      root.dataset.funny = box ? (box.checked ? chosen : "") : how.value === "own" ? chosen : how.dataset.effects || "";
      if (on("colors")) swap(); else document.querySelectorAll(".side nav .icon").forEach((i) => { i.style.color = ""; });
    };
    form.addEventListener("change", sync);
  }
  swap();
})();
