"use strict";
/* The map of a server's world. One picture ("tile") is 512 x 512 pixels: on level 0 a pixel
   is a block, and each further level shows twice as many blocks per pixel. */
(() => {
  const root = $("[data-map]"), base = root.dataset.map, canvas = $("canvas", root), pen = canvas.getContext("2d");
  const where = $(".where", root), empty = $(".empty-map", root), progress = $("[data-progress]", root);
  const TILE = 512, LEVELS = 6, MOST = 400, CLOSEST = 32, FARTHEST = 1 / 64;
  const pictures = new Map();              // "level/x,z" -> {v, img}, the least recently seen first
  let world = null, queued = false, placed = false;       // placed: by the visitor, or the address
  const people = new Map();                // name -> where they are, and where they are drawn
  let chosen = null, following = false, gliding = 0, pointing = false;
  let x = 0, z = 0, scale = 2;             // the block in the middle, and screen pixels per block

  const clamp = (n, low, high) => Math.min(high, Math.max(low, n));

  // ---- the address remembers the place, so it can be shared
  function fromAddress() {
    const m = location.hash.match(/^#(-?\d{1,8}),(-?\d{1,8}),([\d.]{1,8})$/);
    if (m) { x = +m[1]; z = +m[2]; scale = clamp(+m[3] || 2, FARTHEST, CLOSEST); }
    return !!m;
  }
  let writing;
  function toAddress() {
    clearTimeout(writing);
    writing = setTimeout(() => history.replaceState(null, "", `#${Math.round(x)},${Math.round(z)},${+scale.toPrecision(3)}`), 400);
  }

  // ---- pictures
  function picture(level, key, load) {
    const id = `${level}/${key}`, v = world.tiles[level]?.[key];
    if (v === undefined) return null;
    let have = pictures.get(id);
    if (have) { pictures.delete(id); pictures.set(id, have); }
    if (load && have?.wanted !== v) {
      have ??= {};
      have.wanted = v;                     // the old picture stays until the new one is here
      pictures.set(id, have);
      const img = new Image();
      img.onload = () => { if (have.wanted === v) { have.img = img; draw(); } };
      img.onerror = () => setTimeout(() => { if (have.wanted === v) have.wanted = null; draw(); }, 5000);
      img.src = `${base}/tiles/${level}/${key.replace(",", "_")}.png?v=${v}`;
    }
    return have?.img ?? null;
  }

  function draw() {
    if (!queued) { queued = true; requestAnimationFrame(paint); }
  }
  function paint() {
    queued = false;
    const dpr = window.devicePixelRatio || 1, w = Math.round(canvas.clientWidth * dpr), h = Math.round(canvas.clientHeight * dpr);
    if (canvas.width !== w || canvas.height !== h) { canvas.width = w; canvas.height = h; }
    pen.clearRect(0, 0, w, h);
    if (!world) return;
    const s = scale * dpr, level = clamp(Math.floor(Math.log2(1 / s) + 0.3), 0, LEVELS - 1), size = TILE << level;
    pen.imageSmoothingEnabled = s * (1 << level) < 1.5;
    pen.imageSmoothingQuality = "high";
    const px = (bx) => Math.round((bx - x) * s + w / 2), pz = (bz) => Math.round((bz - z) * s + h / 2);
    const west = Math.floor((x - w / 2 / s) / size), east = Math.floor((x + w / 2 / s) / size);
    const north = Math.floor((z - h / 2 / s) / size), south = Math.floor((z + h / 2 / s) / size);
    for (let tz = north; tz <= south; tz++) for (let tx = west; tx <= east; tx++) {
      if (world.tiles[level]?.[`${tx},${tz}`] === undefined) continue;
      const left = px(tx * size), top = pz(tz * size), wide = px((tx + 1) * size) - left, high = pz((tz + 1) * size) - top;
      const img = picture(level, `${tx},${tz}`, true);
      if (img) { pen.drawImage(img, left, top, wide, high); continue; }
      for (let up = 1; level + up < LEVELS; up++) {       // meanwhile a part of a coarser one
        const rough = picture(level + up, `${tx >> up},${tz >> up}`, false), part = TILE >> up;
        if (!rough) continue;
        pen.drawImage(rough, (tx & (1 << up) - 1) * part, (tz & (1 << up) - 1) * part, part, part, left, top, wide, high);
        break;
      }
    }
    while (pictures.size > MOST) pictures.delete(pictures.keys().next().value);
    if (empty.hidden) spawn(px, pz, dpr);
    for (const p of people.values()) if (p.here) person(p, px(p.sx), pz(p.sz), dpr);
  }
  function label(text, left, top, dpr) {
    pen.font = `600 ${13 * dpr}px Geist, system-ui, sans-serif`;
    pen.textBaseline = "middle";
    pen.lineJoin = "round"; pen.lineWidth = 4 * dpr; pen.strokeStyle = "#18181b"; pen.fillStyle = "#fff";   // an outline, to be readable on snow too
    pen.strokeText(text, left, top);
    pen.fillText(text, left, top);
  }
  function person(p, left, top, dpr) {
    const on = p.name === chosen, r = (on ? 8 : 6) * dpr;
    pen.beginPath();
    pen.arc(left, top, r, 0, 7);
    pen.fillStyle = "#2563eb"; pen.fill();
    pen.lineWidth = (on ? 3 : 2) * dpr; pen.strokeStyle = "#fff"; pen.stroke();
    label(on ? `${p.name}, Y ${Math.floor(p.y)}` : p.name, left + r + 5 * dpr, top, dpr);
  }
  function spawn(px, pz, dpr) {
    const [sx, sz] = world.spawn, r = 5 * dpr;
    pen.beginPath();
    pen.arc(px(sx + 0.5), pz(sz + 0.5), r, 0, 7);
    pen.fillStyle = "#fff"; pen.fill();
    pen.lineWidth = 2 * dpr; pen.strokeStyle = "#18181b"; pen.stroke();
    label("Spawn", px(sx + 0.5) + r + 5 * dpr, pz(sz + 0.5), dpr);
  }

  // ---- biomes, for the box with the coordinates: only of the region the pointer rests on
  const biomes = new Map();                // "x,z" -> {v, at: the name of each of 128 x 128 cells}
  let resting, pointed = null;
  const words = (id) => { const t = id.split(/[:/]/).pop().replace(/_/g, " "); return t.replace(/(^| )[a-z]/g, (c) => c.toUpperCase()); };
  function biome(bx, bz) {
    const key = `${Math.floor(bx / TILE)},${Math.floor(bz / TILE)}`, v = world?.tiles[0]?.[key];
    clearTimeout(resting);
    if (v === undefined) return "";
    const have = biomes.get(key);
    if (have?.v !== v) resting = setTimeout(() => fetchBiomes(key, v), 120);
    const name = have?.at?.[(Math.floor(bz / 4) & 127) * 128 + (Math.floor(bx / 4) & 127)];
    return name ? words(name) : "";
  }
  async function fetchBiomes(key, v) {
    const have = biomes.get(key) ?? {};
    have.v = v;                            // also if it fails: not again until the map changes
    biomes.set(key, have);
    if (biomes.size > 200) biomes.delete(biomes.keys().next().value);
    try {
      const { names, runs } = await api(`${base}/biomes/${key.replace(",", "_")}.json?v=${v}`), at = [];
      for (let i = 0; i < runs.length; i += 2) for (let n = runs[i + 1]; n > 0; n--) at.push(names[runs[i]]);
      have.at = at;
      if (pointed) say(...pointed);
    } catch { /* not read yet */ }
  }

  // ---- moving about
  function say(cx, cy) {
    pointed = [cx, cy];
    const box = canvas.getBoundingClientRect();
    const bx = Math.floor(x + (cx - box.width / 2) / scale), bz = Math.floor(z + (cy - box.height / 2) / scale);
    const name = biome(bx, bz);
    where.replaceChildren(`X ${bx}, Z ${bz}`, ...(name ? [el("span", {}, name)] : []));
    where.hidden = false;
  }
  const middle = () => say(canvas.clientWidth / 2, canvas.clientHeight / 2);
  function zoom(by, cx = canvas.clientWidth / 2, cy = canvas.clientHeight / 2) {
    const dx = cx - canvas.clientWidth / 2, dy = cy - canvas.clientHeight / 2, next = clamp(scale * by, FARTHEST, CLOSEST);
    if (!following) { x += dx / scale - dx / next; z += dy / scale - dy / next; }     // what is under the pointer stays there
    scale = next;
    moved(following);
  }
  function moved(along = false) {          // along: with a player, not by hand
    placed = true;
    if (!along) following = false;
    x = clamp(x, -3e7, 3e7); z = clamp(z, -3e7, 3e7);
    toAddress();
    draw();
  }
  function home() { [x, z] = world?.spawn ?? [0, 0]; scale = 2; moved(); middle(); }

  const held = new Map();                  // pointers that are down: a finger each, or the mouse
  const at = (ev) => { const box = canvas.getBoundingClientRect(); return [ev.clientX - box.left, ev.clientY - box.top]; };
  canvas.addEventListener("pointerdown", (ev) => {
    if (ev.button) return;
    canvas.setPointerCapture(ev.pointerId);
    held.set(ev.pointerId, at(ev));
    canvas.classList.add("held");
  });
  canvas.addEventListener("pointermove", (ev) => {
    const now = at(ev), before = held.get(ev.pointerId);
    if (before) {
      const other = [...held].find(([id]) => id !== ev.pointerId)?.[1];
      if (other && held.size === 2) {
        const far = (p) => Math.max(10, Math.hypot(p[0] - other[0], p[1] - other[1]));
        const mid = (p) => [(p[0] + other[0]) / 2, (p[1] + other[1]) / 2], a = mid(before), b = mid(now);
        x -= (b[0] - a[0]) / scale; z -= (b[1] - a[1]) / scale;
        zoom(far(now) / far(before), ...b);
      } else if (!other) {
        x -= (now[0] - before[0]) / scale; z -= (now[1] - before[1]) / scale;
        moved();
      }
      held.set(ev.pointerId, now);
    }
    pointing = ev.pointerType === "mouse";
    if (pointing) say(...now); else middle();
  });
  canvas.addEventListener("pointerleave", () => { pointing = false; });
  for (const kind of ["pointerup", "pointercancel"]) canvas.addEventListener(kind, (ev) => {
    held.delete(ev.pointerId);
    if (!held.size) canvas.classList.remove("held");
  });
  canvas.addEventListener("wheel", (ev) => {
    ev.preventDefault();
    const lines = ev.deltaMode === 1 ? 30 : ev.deltaMode === 2 ? 300 : 1;
    zoom(2 ** (-clamp(ev.deltaY * lines, -240, 240) / (ev.ctrlKey ? 60 : 200)), ...at(ev));
    say(...at(ev));
  }, { passive: false });
  canvas.addEventListener("dblclick", (ev) => zoom(ev.shiftKey ? 0.5 : 2, ...at(ev)));
  canvas.addEventListener("keydown", (ev) => {
    if (ev.ctrlKey || ev.metaKey || ev.altKey) return;
    const step = 120 / scale, go = { ArrowLeft: [-step, 0], ArrowRight: [step, 0], ArrowUp: [0, -step], ArrowDown: [0, step] }[ev.key];
    if (go) { x += go[0]; z += go[1]; moved(); }
    else if (ev.key === "+" || ev.key === "=") zoom(2);
    else if (ev.key === "-") zoom(0.5);
    else if (ev.key === "Home") home();
    else return;
    ev.preventDefault();
    middle();
  });
  $$("[data-zoom]", root).forEach((b) => b.addEventListener("click", () => {
    if (b.dataset.zoom === "home") home(); else { zoom(b.dataset.zoom === "in" ? 2 : 0.5); middle(); }
  }));
  new ResizeObserver(draw).observe(canvas);
  window.addEventListener("hashchange", () => { if (fromAddress()) draw(); });
  // On a phone the panel would cover much of the map.
  if (matchMedia("(max-width: 640px)").matches) $(".about details", root).open = false;

  // ---- who is where, on a live map
  const crowd = $(".people", root), calm = matchMedia("(prefers-reduced-motion: reduce)").matches, EVERY = 2000;
  const ELSEWHERE = { "minecraft:the_nether": "In the Nether", "minecraft:the_end": "In the End", "?": "In another world" };
  function choose(name) {
    chosen = name === chosen ? null : name;
    following = !!chosen;
    const p = people.get(chosen);
    if (p?.here) { scale = Math.max(scale, 2); [x, z] = [p.sx, p.sz]; moved(true); middle(); }
    list();
    draw();
  }
  function list() {
    const rows = [...people.values()].sort((a, b) => a.name.localeCompare(b.name)), ul = $("ul", crowd);
    $("[data-count]", crowd).textContent = rows.length || "";
    const old = new Map([...ul.children].map((li) => [li.dataset.name, li]));     // kept, so that the keyboard stays where it is
    rows.forEach((p, i) => {
      const li = old.get(p.name) ?? el("li", { "data-name": p.name }, el("button", { type: "button", onclick: () => choose(p.name) }, el("b", {}, p.name), el("small", {})));
      old.delete(p.name);
      $("button", li).setAttribute("aria-pressed", p.name === chosen);
      const at = `X ${Math.floor(p.x)}, Y ${Math.floor(p.y)}, Z ${Math.floor(p.z)}`;
      $("small", li).textContent = p.here ? at : ELSEWHERE[p.world] ?? `In ${words(p.world)}`;
      if (ul.children[i] !== li) ul.insertBefore(li, ul.children[i] ?? null);
    });
    old.forEach((li) => li.remove());
  }
  function glide(t) {                      // from where they were to where they are, until the next answer
    let busy = false;
    for (const p of people.values()) {
      const part = calm ? 1 : clamp((t - p.since) / EVERY, 0, 1);
      p.sx = p.fx + (p.x - p.fx) * part; p.sz = p.fz + (p.z - p.fz) * part;
      busy ||= part < 1;
    }
    const p = following && people.get(chosen);
    if (p?.here && !held.size) { [x, z] = [p.sx, p.sz]; moved(true); if (!pointing) middle(); }
    draw();
    gliding = busy && requestAnimationFrame(glide);
  }
  async function track() {
    let next = EVERY;
    if (!document.hidden) try {
      const got = await api(`${base}/live.json`), t = performance.now(), there = new Set(), note = $("[data-say]", crowd);
      for (const p of got.players) {
        there.add(p.name);
        const was = people.get(p.name), here = p.world === "minecraft:overworld";
        const near = was?.here && here && Math.hypot(was.sx - p.x, was.sz - p.z) < 150;        // else they teleported
        people.set(p.name, { ...p, here, since: t, fx: near ? was.sx : p.x, fz: near ? was.sz : p.z, sx: near ? was.sx : p.x, sz: near ? was.sz : p.z });
      }
      for (const name of people.keys()) if (!there.has(name)) people.delete(name);
      note.hidden = !!got.players.length;
      note.textContent = { live: "Nobody is playing right now.", off: "The server is offline.", late: `Positions are shown late. The first ones appear in ${got.left > 90 ? `${Math.ceil(got.left / 60)} minutes` : `${got.left} seconds`}.`,
        unable: "This server can't tell where its players are.", restart: "Players appear here after the server's next restart." }[got.state] ?? "Waiting for the server…";
      if (["off", "restart", "unable"].includes(got.state)) next = 10000;
      list();
      if (!gliding) gliding = requestAnimationFrame(glide);
    } catch { next = 8000; }
    setTimeout(track, next);
  }
  if (crowd) {
    if (matchMedia("(max-width: 640px)").matches) $("details", crowd).open = false;
    track();
  }

  // ---- what there is, again every minute, or sooner while it is being drawn
  placed = fromAddress();
  async function look() {
    let next = 5000;
    try {
      const got = await api(`${base}/map.json`), first = !world;
      world = got;
      if (!placed) [x, z] = got.spawn;
      if (first || !placed) middle();
      const none = !Object.keys(got.tiles[0] ?? {}).length;
      empty.hidden = !none;
      $("p", empty).textContent = got.total === null || got.left ? "The map is being drawn. It appears here by itself." : "Nothing has been explored yet.";
      progress.hidden = !got.left || none;
      progress.textContent = `Still being drawn: ${got.total - got.left} of ${got.total} areas are done.`;
      const online = $("[data-online]", root);
      if (online && "online" in got) {
        online.dataset.tone = got.online ? "ok" : "off";
        $("span", online).textContent = got.online ? "Online" : "Offline";
        $("[data-players]", root).textContent = got.players ? `${got.players.online} of ${got.players.max} playing` : "";
      }
      if (got.total !== null && !got.left && !none) next = 60000;
      draw();
    } catch {
      if (!world) { empty.hidden = false; $("p", empty).textContent = "The map can't be loaded right now. Trying again."; }
      next = 15000;
    }
    setTimeout(look, next);
  }
  look();
})();
