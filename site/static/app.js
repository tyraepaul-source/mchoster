"use strict";
const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];
const CSRF = $('meta[name="csrf"]').content;

/** el("button", {class: "btn", onclick}, "text", child...) */
function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(props)) {
    if (v == null || v === false) continue;
    if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
    else node.setAttribute(k, v === true ? "" : v);
  }
  node.append(...children.filter((c) => c != null));
  return node;
}

const ICONS = $("svg use").getAttribute("href").split("#")[0];
function icon(name) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("class", "icon");
  svg.setAttribute("aria-hidden", "true");
  const use = document.createElementNS("http://www.w3.org/2000/svg", "use");
  use.setAttribute("href", `${ICONS}#${name}`);
  svg.append(use);
  return svg;
}

/** Fetch JSON; throws an Error with a message fit to show. */
async function api(path, { method = "GET", body } = {}) {
  let resp;
  try {
    resp = await fetch(path, { method, body, headers: method === "GET" ? {} : { "X-CSRF-Token": CSRF } });
  } catch {
    throw new Error("The site can't be reached. Check your connection.");
  }
  if (resp.status === 401) { location.reload(); return new Promise(() => {}); }
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) throw Object.assign(new Error(data.error || `Something went wrong (${resp.status}).`), { status: resp.status });
  return data;
}

/** Send a piece of a file. A short break in the connection is no reason to give up. */
async function piece(url, blob, stopped = () => false) {
  for (let tries = 0; ; tries++) {
    try { return await api(url, { method: "PUT", body: blob }); }
    catch (e) {
      if (tries === 6 || stopped() || (e.status >= 400 && e.status < 500)) throw e;
      await new Promise((r) => setTimeout(r, 1000 * 2 ** tries));
    }
  }
}
/** "1 GB of 6 GB, about 5m left" */
/** Upload a file to a server's folder. Large ones go in pieces: no proxy lets many GB through at once. */
async function sendFile(path, f, say = () => {}, stopped = () => false) {
  const url = (what) => `/api/servers/${SID}/${what}?${new URLSearchParams({ path })}`, body = new FormData();
  const whole = () => { const b = new FormData(); b.append("file", f, "file"); return api(url("file"), { method: "POST", body: b }); };
  if (f.size <= 32 << 20) return whole();
  const at = url("file/piece");
  body.append("size", f.size);
  const up = await api(at, { method: "POST", body });
  if (!up.id) return whole();
  const began = Date.now();
  say(0, began);
  try {
    for (let got = 0, done = false; !done;) {
      ({ got, done } = await piece(`${at}&id=${up.id}&at=${got}`, f.slice(got, got + up.piece), stopped));
      if (stopped() && !done) throw new Error("Cancelled.");
      say(got, began);
    }
  } catch (e) {
    api(`${at}&id=${up.id}`, { method: "DELETE" }).catch(() => {});
    throw e;
  }
}
function progress(got, size, began) {
  const speed = got / (Date.now() - began) * 1000, left = speed && got < size ? (size - got) / speed : 0;
  return `${bytes(got)} of ${bytes(size)}${left > 60 ? `, about ${duration(left)} left` : ""}`;
}

function toast(text, bad = false) {
  const t = el("div", { class: "toast" + (bad ? " error" : ""), role: bad ? "alert" : "status" },
    icon(bad ? "circle-alert" : "circle-check"), el("span", {}, text));
  addToast(t);
  $(".toasts").append(t);
}
function addToast(t) {
  t.append(el("button", { type: "button", "aria-label": "Dismiss", onclick: () => t.remove() }, icon("x")));
  if (!t.classList.contains("error")) setTimeout(() => t.remove(), 6000);
}
$$(".toast:not(.offer)").forEach(addToast);
// A new version stays on screen until it is dismissed, once per version and browser.
$$(".toast.offer").forEach((t) => {
  let seen;
  try { seen = localStorage.getItem("update-seen"); } catch {}
  if (seen === t.dataset.version) return;
  t.append(el("button", { type: "button", "aria-label": "Not now", onclick: () => {
    try { localStorage.setItem("update-seen", t.dataset.version); } catch {}
    t.remove();
  } }, icon("x")));
  t.hidden = false;
});

/** Run fn every ms while the tab is visible, never overlapping itself. */
function every(ms, fn) {
  let timer;
  const tick = async () => {
    clearTimeout(timer);
    if (document.hidden) return;
    try { await fn(); } catch { /* the next tick tries again */ }
    clearTimeout(timer);
    timer = setTimeout(tick, ms);
  };
  document.addEventListener("visibilitychange", tick);
  tick();
  return tick;
}

const bytes = (n) => {
  if (n == null) return "";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let i = 0;
  while (n >= 1024 && i < 4) { n /= 1024; i++; }
  return `${i && n < 10 ? n.toFixed(1) : Math.round(n)} ${units[i]}`;
};
function duration(sec) {
  if (sec < 60) return "under a minute";
  const d = Math.floor(sec / 86400), h = Math.floor(sec / 3600) % 24, m = Math.floor(sec / 60) % 60;
  return d ? `${d}d ${h}h` : h ? `${h}h ${m}m` : `${m}m`;
}

/* ---- page furniture ---- */
$$("time[data-ago]").forEach((t) => {
  const date = new Date(t.dataset.ago.replace(" ", "T") + "Z");
  const sec = (Date.now() - date) / 1000;
  t.title = date.toLocaleString();
  t.textContent = sec < 60 ? "just now" : sec < 86400 * 14 ? `${duration(sec).split(" ")[0]} ago` : date.toLocaleDateString();
});
document.addEventListener("click", (ev) => {
  const t = ev.target.closest("[data-open], [data-close], [data-copy], [data-theme-set], [data-menu], [data-action]");
  if (!t) return;
  if (t.dataset.open) $("#" + t.dataset.open).showModal();
  else if ("close" in t.dataset) t.closest("dialog").close();
  else if (t.dataset.copy) copy(t);
  else if (t.dataset.themeSet) {
    document.documentElement.dataset.theme = t.dataset.themeSet;
    try { localStorage.setItem("theme", t.dataset.themeSet); } catch {}
    markTheme();
  } else if ("menu" in t.dataset) {
    t.setAttribute("aria-expanded", t.closest(".side").classList.toggle("open"));
  } else if (t.dataset.action) act(t);
});
const markTheme = () => $$("[data-theme-set]").forEach((b) => b.setAttribute("aria-pressed", b.dataset.themeSet === document.documentElement.dataset.theme));
markTheme();
$$("dialog").forEach((d) => d.addEventListener("mousedown", (ev) => { if (ev.target === d) d.close(); }));
async function copy(btn) {
  const text = btn.dataset.copy;
  try {
    await navigator.clipboard.writeText(text);
  } catch { // the clipboard API needs https, and a homelab often has none
    const area = el("textarea", { style: "position:fixed;opacity:0" });
    area.value = text;
    document.body.append(area);
    area.select();
    document.execCommand("copy");
    area.remove();
  }
  const use = $("use", btn);
  use.setAttribute("href", `${ICONS}#check`);
  setTimeout(() => use.setAttribute("href", `${ICONS}#copy`), 1500);
}
$$("[data-must-match]").forEach((input) => {
  const btn = $("button[type=submit]", input.form);
  btn.disabled = true;
  input.addEventListener("input", () => { btn.disabled = input.value.trim() !== input.dataset.mustMatch; });
});
$$("form").forEach((f) => f.addEventListener("submit", (ev) => {
  const btn = ev.submitter;
  // No double submits. Deferred so later handlers get to cancel first.
  setTimeout(() => { if (btn && f.method === "post" && !ev.defaultPrevented) btn.disabled = true; });
}));
window.addEventListener("pageshow", (ev) => { if (ev.persisted) location.reload(); });

/* ---- live server state: fills [data-f] inside [data-server] ---- */
/** The pack fixer's own button, under Mods. */
function fixable() {
  const btn = $("#run-fix"), status = $("#server")?.dataset.status;
  if (!btn) return;
  btn.disabled = !["stopped", "crashed"].includes(status);
  btn.title = status === "running" ? "Stop the server first" : "";
}
/** A change the pack fixer proposes. */
const question = $("#question");
let asked = null;
function drawQuestion(q) {
  if (!question || (q?.id ?? null) === asked) return;
  asked = q?.id ?? null;
  question.hidden = !q;
  if (!q) return;
  const many = q.items.length > 1, yes = $("[data-yes]", question);
  const one = many || q.items[0].name === q.text ? null : q.items[0];
  $("h2", question).textContent = many ? q.text : one ? `${q.text}: ${one.name}?` : `${q.text}?`;
  $("p", question).textContent = one?.why ? `${q.why} This one is ${one.why}.` : q.why;
  $("[data-items]", question).replaceChildren(...(many ? q.items.map((i) => el("label", { class: "check" }, el("input", { type: "checkbox", value: i.key, checked: true }),
    el("span", {}, i.name, i.why ? el("small", {}, i.why) : ""))) : []));
  $("[data-items]", question).hidden = !many;
  $("[data-no]", question).textContent = many ? "Skip all" : "Skip";
  const label = () => { const n = $$("input:checked", question).length; yes.textContent = many ? `Do it for ${n} of ${q.items.length}` : "Do it"; yes.disabled = many && !n; };
  $("[data-items]", question).onchange = label;
  const send = async (accept) => {
    const body = new FormData();
    body.append("question", q.id);
    accept.forEach((k) => body.append("accept", k));
    $$("button", question).forEach((b) => { b.disabled = true; });
    try { await api(`/api/servers/${SID}/fix/answer`, { method: "POST", body }); question.hidden = true; } catch (e) { toast(e.message, true); asked = null; }
    $$("button", question).forEach((b) => { b.disabled = false; });
    setTimeout(refresh, 1500);
  };
  yes.onclick = () => send(many ? $$("input:checked", question).map((i) => i.value) : q.items.map((i) => i.key));
  $("[data-no]", question).onclick = () => send([]);
  $("[data-auto]", question).onclick = () => fixMode(false);
  label();
  if ($("#fix-mode") && question.getBoundingClientRect().bottom < 0) question.scrollIntoView({ behavior: "smooth", block: "center" });
}
const FIX_MODE = { false: "It makes the changes by itself. You can see and undo them.", true: "It proposes each change and waits until you accept or skip it." };
function drawFixMode(ask) {
  const box = $("#fix-mode");
  if (!box) return;
  $$("button", box).forEach((b) => b.setAttribute("aria-pressed", !!b.dataset.ask === ask));
  $(".hint", box).textContent = FIX_MODE[ask];
}
async function fixMode(ask) {
  const body = new FormData();
  if (ask) body.append("ask", "1");
  try { show(await api(`/api/servers/${SID}/fix/mode`, { method: "POST", body })); } catch (e) { toast(e.message, true); }
}
$$("#fix-mode button").forEach((b) => b.addEventListener("click", () => fixMode(!!b.dataset.ask)));
let forceSoon;
function show(live) {
  if ($("#server")?.dataset.server === String(live.id)) {
    drawQuestion(live.question);
    drawFixMode(live.ask);
  }
  if (live.patience > 0) {           // the next look would come seconds after it can be forced
    clearTimeout(forceSoon);
    forceSoon = setTimeout(() => refresh(), live.patience * 1000 + 300);
  }
  $$(`[data-server="${live.id}"]`).forEach((root) => {
    root.dataset.status = live.status;
    // Linked, unlinked or moved elsewhere: the rest of the page has changed too.
    if ("link" in root.dataset && root.dataset.link !== String(live.link?.other ?? "") && !$("dialog[open]")) location.reload();
    for (const n of $$("[data-f]", root)) {
      const f = n.dataset.f;
      if (f === "status") {
        n.dataset.tone = live.tone;
        $("span:last-child", n).textContent = live.label;
      } else if (f === "players") {
        n.textContent = live.players ? `${live.players.online} / ${live.players.max}` : "–";
        n.title = (live.players?.names || []).join(", ");
      } else if (f === "cpu") n.textContent = live.cpu == null ? "–" : `${live.cpu}%`;
      else if (f === "mem") n.textContent = live.mem == null ? "–" : `${live.mem}%`;
      else if (f === "mem_bytes" || f === "disk_bytes") n.textContent = live[f] == null ? "–" : bytes(live[f]);
      else if (f === "uptime") n.textContent = live.status === "running" && live.started_at
        ? duration((Date.now() - new Date(live.started_at)) / 1000) : "–";
      else if (f === "phase") {
        n.hidden = !live.phase;
        $("span", n).textContent = live.phase || "";
      } else if (f === "error") {
        n.hidden = !live.error;
        $("span", n).textContent = live.error || "";
      } else if (f === "asleep") n.hidden = !live.asleep;
      else if (f === "job") {
        n.hidden = !live.job;
        $("span", n).textContent = live.job ? live.job.text + (live.job.pct == null ? "…" : `, ${live.job.pct}%`) : "";
      } else if (f === "crash") {
        const ago = live.crash && Date.now() / 1000 - live.crash.at;
        n.hidden = !live.crash || ago > 86400;
        $("span", n).textContent = live.crash ? `This server crashed ${duration(ago)} ago and was started again. ${live.crash.why}` : "";
      } else if (f === "waiting") {
        n.hidden = !live.waiting || !live.can.restart;
        $("span", n).textContent = live.waiting ? `Restart the server to apply: ${live.waiting.text}.` : "";
      } else if (f === "players_next") {
        const max = live.waiting?.max_players;
        n.textContent = max && live.players && String(live.players.max) !== max ? `${max} after a restart` : "";
      } else if (f === "backup_error") {
        n.hidden = !live.backup_error;
        $("span", n).textContent = live.backup_error || "";
      } else if (f === "synced") n.textContent = linkText(live);
      else if (f === "can") n.hidden = !n.dataset.can.split(" ").some((c) => live.can[c]);
      else if (f === "command") n.disabled = !live.can.command;
    }
  });
  fixable();
}
function linkText({ link }) {
  if (!link) return "";
  const at = link.synced && duration(Date.now() / 1000 - link.synced);
  const state = at ? `Up to date as of ${at === "under a minute" ? "just now" : at + " ago"}` : "Not complete yet";
  return link.error ? `${state}. ${link.error}` : state;
}
let refresh = () => {};
if ($("table[data-live]")) {
  refresh = every(4000, async () => {
    const { servers } = await api("/api/servers");
    servers.forEach(show);
    summary(servers);
    filter();
  });
}
function summary(list) {
  const n = $("#summary");
  if (!n) return;
  const running = list.filter((s) => s.status === "running").length;
  const wrong = list.filter((s) => s.tone === "bad").length;
  const players = list.reduce((a, s) => a + (s.players?.online || 0), 0);
  n.textContent = `${running} of ${list.length} running, ${players} ${players === 1 ? "player" : "players"} online`
    + (wrong ? `, ${wrong} ${wrong === 1 ? "needs" : "need"} attention` : "");
}
async function act(btn) {
  const { action, id } = btn.dataset;
  btn.disabled = true;
  try {
    show(await api(`/api/servers/${id}/${action}`, { method: "POST" }));
    refresh();
  } catch (e) { toast(e.message, true); }
  btn.disabled = false;
  fixable();
}

/* ---- filters on the servers page ---- */
const filters = $("#filters");
function filter() {
  if (!filters) return;
  const q = filters.q.value.trim().toLowerCase(), hoster = filters.hoster?.value, status = filters.status.value;
  let shown = 0;
  $$("tr[data-server]").forEach((tr) => {
    const tone = $("[data-f=status]", tr).dataset.tone;
    const ok = (!q || tr.dataset.search.includes(q)) && (!hoster || tr.dataset.hoster === hoster)
      && (!status || tone === status);
    tr.hidden = !ok;
    shown += ok;
  });
  $("#no-match").hidden = shown > 0;
}
filters?.addEventListener("input", filter);
filters?.addEventListener("submit", (ev) => ev.preventDefault());

/* ---- one server ---- */
const detail = $("#server");
const SID = detail?.dataset.server;
if (detail && !$("#console") && !$("#backups tbody")) refresh = every(4000, async () => show(await api(`/api/servers/${SID}`)));

const con = $("#console");
if (con) {
  const out = $("pre", con), form = $("form", con), input = $("input", form);
  let last = null;
  refresh = every(2000, async () => {
    let data;
    try { data = await api(`/api/servers/${SID}/console`); } catch (e) {
      if (last === null) out.textContent = e.message;
      return;
    }
    show(data.live);
    const text = data.lines.join("\n");
    if (text === last) return;
    last = text;
    const stick = out.scrollHeight - out.scrollTop - out.clientHeight < 40;
    if (!text) { out.replaceChildren(el("span", { class: "dim" }, ["missing", "unreachable"].includes(data.live.status) ? "No console output is available right now." : "Nothing here yet. Output appears when the server starts.")); return; }
    out.replaceChildren(...data.lines.map((line) => {
      const cls = /\bERROR\b|Exception|\bFATAL\b/.test(line) ? "err" : /\bWARN(ING)?\b/.test(line) ? "warn"
        : line.startsWith("[mchoster]") ? "own" : null;
      return el("span", { class: cls }, line + "\n");
    }));
    if (stick) out.scrollTop = out.scrollHeight;
  });
  out.scrollTop = out.scrollHeight;
  const history = [];
  let at = 0;
  form.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const cmd = input.value.trim().replace(/^\//, "");
    if (!cmd) return;
    const body = new FormData();
    body.append("command", cmd);
    try {
      await api(`/api/servers/${SID}/console`, { method: "POST", body });
      history.push(cmd); at = history.length;
      input.value = "";
      out.scrollTop = out.scrollHeight;
      setTimeout(refresh, 400);
    } catch (e) { toast(e.message, true); }
  });
  input.addEventListener("keydown", (ev) => {
    if (ev.key !== "ArrowUp" && ev.key !== "ArrowDown") return;
    ev.preventDefault();
    at = Math.max(0, Math.min(history.length, at + (ev.key === "ArrowUp" ? -1 : 1)));
    input.value = history[at] || "";
  });
}

/* ---- files ---- */
const files = $("#files");
if (files) {
  const EDITABLE = /\.(properties|json5?|ya?ml|toml|txt|cfg|conf|ini|log|mcmeta|mcfunction|snbt|js|zs|csv|md)$/i;
  const url = (path, kind = "file") => `/api/servers/${SID}/${kind}?path=${encodeURIComponent(path)}`;
  const join = (name) => (cwd ? `${cwd}/${name}` : name);
  let cwd = decodeURIComponent(location.hash.slice(1));
  // name: entry, of what is ticked in the folder that is open
  const picked = new Map(), bar = $("[data-picked]", files), pickAll = $("#pick-all");
  let listed = [], lastTick = -1, working = false;

  async function open(path, push = true) {
    try {
      const { entries } = await api(url(path, "files"));
      if (path !== cwd) picked.clear();
      cwd = path;
      if (push) window.history.pushState(null, "", path ? "#" + encodeURIComponent(path) : location.pathname);
      render(entries);
    } catch (e) {
      toast(e.message, true);
      if (path && !push) open("", false);
    }
  }
  function render(entries) {
    const parts = cwd ? cwd.split("/") : [];
    const crumb = (label, path) => el("button", { type: "button", onclick: () => open(path) }, label);
    $(".crumbs").replaceChildren(crumb("Server files", ""), ...parts.flatMap((p, i) =>
      [icon("chevron-right"), crumb(p, parts.slice(0, i + 1).join("/"))]));
    listed = entries;
    lastTick = -1;
    for (const name of [...picked.keys()]) {
      const now = entries.find((f) => f.name === name);
      if (now) picked.set(name, now); else picked.delete(name);
    }
    $("tbody", files).replaceChildren(...entries.map((f, i) => {
      const path = join(f.name), edit = EDITABLE.test(f.name) && f.size < 1 << 20;
      const name = f.dir || edit
        ? el("button", { type: "button", class: "open", onclick: () => (f.dir ? open(path) : editFile(path, f.protected)) }, icon(f.dir ? "folder" : "file"), f.name)
        : el("a", { class: "open", href: url(path) }, icon("file"), f.name);
      const tick = el("input", { type: "checkbox", "aria-label": `Select ${f.name}`, onclick: (ev) => pick(i, ev.shiftKey) });
      return el("tr", {}, el("td", { class: "tick" }, tick), el("td", { class: "full" }, name),
        el("td", { class: "num soft nowrap" }, f.dir ? "Folder" : bytes(f.size)),
        el("td", { class: "soft nowrap" }, new Date(f.mtime * 1000).toLocaleString([], { dateStyle: "medium", timeStyle: "short" })),
        el("td", { class: "end" }, el("div", { class: "row tight" },
          f.managed ?? f.protected ? el("span", { class: "badge", title: f.protected ? "Managed by mchoster. It can be unlocked in Settings" : "Unlocked in Settings. The server may not start without it" }, f.protected ? "Managed" : "Unlocked") : null,
          f.dir ? el("button", { type: "button", class: "btn ghost sm icon-only", "aria-label": `Download ${f.name} as .zip`, title: "Download as .zip", onclick: () => getFolder(path, f) }, icon("download"))
            : el("a", { class: "btn ghost sm icon-only", href: url(path), "aria-label": `Download ${f.name}`, title: "Download" }, icon("download")),
          el("button", { type: "button", class: "btn ghost sm icon-only", "aria-label": `More for ${f.name}`, "aria-haspopup": "menu", title: "More", onclick: (ev) => openMenu(ev.currentTarget, path, f) }, icon("ellipsis")))));
    }));
    $("#no-files").hidden = entries.length > 0;
    showPicked();
  }

  /* ticking files, to do something with several at once */
  function pick(i, range) {
    const on = !picked.has(listed[i].name);
    const [from, to] = range && lastTick >= 0 ? [Math.min(i, lastTick), Math.max(i, lastTick)] : [i, i];
    for (const f of listed.slice(from, to + 1)) { if (on) picked.set(f.name, f); else picked.delete(f.name); }
    lastTick = i;
    showPicked();
  }
  function showPicked() {
    const n = picked.size, all = [...picked.values()];
    $$("tbody .tick input", files).forEach((box, i) => {
      box.checked = picked.has(listed[i].name);
      box.closest("tr").toggleAttribute("data-ticked", box.checked);
    });
    pickAll.checked = n > 0 && n === listed.length;
    pickAll.indeterminate = n > 0 && n < listed.length;
    pickAll.disabled = !listed.length;
    bar.hidden = !n;
    $("[data-unpicked]", files).hidden = n > 0;
    $("b", bar).textContent = `${n} selected`;
    const locked = all.some((f) => f.protected);
    $$("[data-do]", bar).forEach((b) => {
      const no = locked && ["move", "delete"].includes(b.dataset.do);
      b.disabled = working || no;
      b.title = no ? "Files managed by mchoster can't be moved or deleted. Unlock them in Settings, or untick them" : b.dataset.do === "clear" ? "Select nothing" : "";
    });
  }
  pickAll.addEventListener("click", () => {
    if (picked.size === listed.length) picked.clear(); else listed.forEach((f) => picked.set(f.name, f));
    showPicked();
  });
  bar.addEventListener("click", (ev) => {
    const what = ev.target.closest("[data-do]")?.dataset.do, all = [...picked.values()], one = all.length === 1 && all[0];
    if (!what) return;
    if (what === "clear") { picked.clear(); showPicked(); }
    else if (what === "download") {
      if (one?.dir) getFolder(join(one.name), one);
      else if (one) location.href = url(join(one.name));
      else getFolder(cwd, { name: `${all.length} items` }, all.map((f) => f.name));
    } else if (one) ({ copy: askCopy, move: askMove, delete: askDelete })[what](join(one.name), one);
    else if (what === "delete") askDelete(all.map((f) => join(f.name)));
    else askPlace(what === "copy" ? "copy" : "rename", all.map((f) => join(f.name)), { name: `${all.length} items` }, "");
  });
  /** One after the other. What failed stays ticked, so it can be tried again. */
  async function each(paths, fn, doing, done) {
    if (working) return;
    working = true;
    showPicked();
    let ok = 0, why = "";
    for (const path of paths) {
      $("b", bar).textContent = `${doing} ${ok + 1} of ${paths.length}`;
      try { await fn(path); ok++; picked.delete(path.split("/").pop()); } catch (e) { why ||= `${path.split("/").pop()}: ${e.message}`; }
    }
    working = false;
    if (ok) toast(`${ok} ${ok === 1 ? "item" : "items"} ${done}.`);
    if (why) toast(`${paths.length - ok} not ${done}. ${why}`, true);
    open(cwd, false);
  }

  const editor = $("#editor"), area = $("textarea", editor);
  let editing = null, original = "";
  async function editFile(path, readonly) {
    try {
      const resp = await fetch(url(path));
      if (!resp.ok) throw new Error((await resp.json()).error);
      area.value = original = await resp.text();
    } catch (e) { return toast(e.message, true); }
    original = area.value;
    editing = path;
    area.readOnly = readonly;
    $("h2", editor).textContent = path;
    $("[data-save]", editor).hidden = readonly;
    editor.showModal();
    area.setSelectionRange(0, 0);
    area.scrollTop = 0;
  }
  const mayClose = () => area.value === original || confirm("Close without saving your changes?");
  editor.addEventListener("cancel", (ev) => { if (!mayClose()) ev.preventDefault(); });
  $("[data-cancel]", editor).addEventListener("click", () => { if (mayClose()) editor.close(); });
  $("[data-save]", editor).addEventListener("click", async () => {
    try {
      await send(editing, new Blob([area.value]));
      original = area.value;
      editor.close();
      toast(`${editing} saved. Most changes need a restart.`);
      open(cwd, false);
    } catch (e) { toast(e.message, true); }
  });

  // a folder as a .zip: made on the hoster first, then downloaded
  let zipping = false;
  async function getFolder(path, f, names) {
    if (zipping) return toast("Another download is being zipped. Wait until its download starts.", true);
    zipping = true;
    try {
      const body = new FormData();
      if (Array.isArray(names)) body.append("names", JSON.stringify(names));
      const result = (await api(url(path, "folder-zip"), { method: "POST", body })).path ?? path, at = url(result, "folder-zip");
      toast(`Zipping ${f.name}. The download starts by itself, so keep this page open.`);
      refresh();
      for (let wait = 700; ; wait = 2000) {
        await new Promise((r) => setTimeout(r, wait));
        const s = await api(at);
        if (s.state === "ready") break;
        if (s.state !== "working") throw new Error(s.error ? `Not downloaded: ${s.error}` : "Another download took its place. Try again.");
      }
      location.href = `/servers/${SID}/folder-zip?path=${encodeURIComponent(result)}`;
    } catch (e) { toast(e.message, true); }
    zipping = false;
  }

  // rename, copy, move, delete
  const menu = $("#file-menu");
  let menuFor = null, menuAt = 0;
  function closeMenu(back) {
    if (menu.hidden) return;
    menu.hidden = true;
    if (back) menuFor?.focus();
  }
  function openMenu(btn, path, f) {
    if (!menu.hidden && menuFor === btn) return closeMenu();
    const entry = (name, label, fn, cls) => el("button", { type: "button", role: "menuitem", class: cls, onclick: () => { closeMenu(); fn(path, f); } }, icon(name), label);
    menu.replaceChildren(...[f.dir ? entry("download", "Download as .zip", getFolder) : null, /\.(zip|mcworld)$/i.test(f.name) ? entry("archive", "Unzip", askUnzip) : null, f.protected ? null : entry("pencil", "Rename", askRename), entry("copy", "Copy", askCopy),
      f.protected ? null : entry("folder-input", "Move", askMove), f.protected ? null : entry("trash-2", "Delete", askDelete, "bad")].filter(Boolean));
    menuFor = btn;
    menuAt = scrollY;
    menu.hidden = false;
    const at = btn.getBoundingClientRect(), up = at.bottom + menu.offsetHeight + 8 > innerHeight;
    menu.style.left = `${Math.max(8, at.right - menu.offsetWidth)}px`;
    menu.style.top = `${up ? at.top - menu.offsetHeight - 4 : at.bottom + 4}px`;
    menu.firstChild.focus({ preventScroll: true });
  }
  document.addEventListener("pointerdown", (ev) => { if (!menu.contains(ev.target) && !menuFor?.contains(ev.target)) closeMenu(); });
  window.addEventListener("scroll", () => { if (Math.abs(scrollY - menuAt) > 24) closeMenu(); }, { passive: true });
  menu.addEventListener("keydown", (ev) => {
    const all = $$("button", menu), at = all.indexOf(document.activeElement);
    if (ev.key === "Escape" || ev.key === "Tab") { ev.preventDefault(); closeMenu(true); }
    else if (ev.key === "ArrowDown" || ev.key === "ArrowUp") { ev.preventDefault(); all[(at + (ev.key === "ArrowDown" ? 1 : all.length - 1)) % all.length].focus(); }
  });

  const NAME = (text) => { if (/[/\\]/.test(text)) throw new Error("A name can't contain / or \\."); return text.trim(); };
  function relocate(action, path, to) {
    const body = new FormData();
    body.append("to", to);
    return api(url(path, `file/${action}`), { method: "POST", body });
  }
  /** Run a dialog's action; it stays open with a message if that fails. */
  function onSubmit(form, fn) {
    form.addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const btn = $("button.primary", form);
      btn.disabled = true;
      try { const goesOn = await fn(); form.closest("dialog").close(); if (!goesOn) open(cwd, false); } catch (e) { toast(e.message, true); }
      btn.disabled = false;
    });
  }
  const selectName = (input, f) => {
    const dot = f.dir ? -1 : input.value.lastIndexOf(".");
    input.focus();
    input.setSelectionRange(0, dot > 0 ? dot : input.value.length);
  };

  const ren = $("#rename-file"), renForm = $("form", ren);
  let renaming = null;
  function askRename(path, f) {
    renaming = path;
    nameField.value = f.name;
    ren.showModal();
    selectName(nameField, f);
  }
  const nameField = $("[name=name]", renForm);
  onSubmit(renForm, async () => {
    const name = NAME(nameField.value);
    if (name !== renaming.split("/").pop()) await relocate("rename", renaming, join(name));
  });

  const place = $("#place-file"), placeForm = $("form", place), placeName = $("[name=name]", placeForm);
  let placing = null, target = "";
  async function browse(path) {
    let entries;
    try { ({ entries } = await api(url(path, "files"))); } catch (e) { return toast(e.message, true); }
    target = path;
    const parts = path ? path.split("/") : [];
    const crumb = (label, to) => el("button", { type: "button", onclick: () => browse(to) }, label);
    $(".crumbs", place).replaceChildren(crumb("Server files", ""), ...parts.flatMap((p, i) => [icon("chevron-right"), crumb(p, parts.slice(0, i + 1).join("/"))]));
    const inside = entries.filter((e) => e.dir && !e.protected && ![placing.path].flat().includes(path ? `${path}/${e.name}` : e.name));
    $(".folders", place).replaceChildren(...(inside.length ? inside.map((e) => el("button", { type: "button", onclick: () => browse(path ? `${path}/${e.name}` : e.name) }, icon("folder"), e.name))
      : [el("p", { class: "soft" }, "No folders in here.")]));
  }
  function askPlace(action, path, f, name) {
    placing = { action, path };
    $("h2", place).textContent = `${action === "copy" ? "Copy" : "Move"} ${f.name}`;
    $("button.primary", place).textContent = action === "copy" ? "Copy here" : "Move here";
    const several = Array.isArray(path);
    $("[data-one]", place).hidden = placeName.disabled = several;
    placeName.value = name;
    browse(cwd);
    place.showModal();
    if (!several) selectName(placeName, f);
  }
  const copyName = (f) => {
    const dot = f.dir ? -1 : f.name.lastIndexOf(".");
    return dot > 0 ? `${f.name.slice(0, dot)} copy${f.name.slice(dot)}` : `${f.name} copy`;
  };
  const askCopy = (path, f) => askPlace("copy", path, f, copyName(f));
  const askMove = (path, f) => askPlace("rename", path, f, f.name);
  onSubmit(placeForm, async () => {
    if (Array.isArray(placing.path)) {
      const { action, path: paths } = placing, to = target, copying = action === "copy", chosen = new Map(picked);
      if (to === cwd && !copying) throw new Error("They are in this folder already. Choose another one.");
      const name = (path) => (to === cwd ? copyName(chosen.get(path.split("/").pop())) : path.split("/").pop());
      each(paths, (path) => relocate(action, path, to ? `${to}/${name(path)}` : name(path)), copying ? "Copying" : "Moving", copying ? "copied" : "moved");
      return true;
    }
    const name = NAME(placeName.value);
    await relocate(placing.action, placing.path, target ? `${target}/${name}` : name);
    toast(placing.action === "copy" ? "Copied." : "Moved.");
  });

  // unzip, next to the .zip
  const unz = $("#unzip-file"), unzForm = $("form", unz);
  let inZip = null;
  const some = (names) => `${names.slice(0, 3).map((n) => `“${n}”`).join(", ")}${names.length > 3 ? ` and ${names.length - 3} more` : ""}`;
  async function askUnzip(path, f) {
    try { inZip = { path, ...(await api(url(path, "unzip"))) }; } catch (e) { return toast(e.message, true); }
    $("h2", unz).textContent = `Unzip ${f.name}?`;
    $("header p", unz).textContent = `${inZip.world ? "There is a world in it. " : ""}${inZip.files} ${inZip.files === 1 ? "file" : "files"}, ${bytes(inZip.size)} unpacked.`;
    unzForm.reset();
    unzForm.folder.value = inZip.folder;
    unzForm.here.checked = inZip.here;
    $(".check small", unz).textContent = `Puts ${some(inZip.inside)} right here`;
    clashes();
    unz.showModal();
  }
  function clashes() {
    const here = unzForm.here.checked, name = unzForm.folder.value.trim();
    const clash = here ? inZip.clash : listed.some((f) => f.name === name) ? [name] : [];
    $("[data-folder]", unz).hidden = unzForm.folder.disabled = here;
    $("[data-folder] small", unz).textContent = !inZip.world ? "" : name === inZip.level ? "This is the folder your server plays" : `Your server plays the folder “${inZip.level}”, so it won't use this one`;
    $("[data-clash]", unz).hidden = !clash.length;
    unzForm.replace.required = clash.length > 0;
    if (!clash.length) unzForm.replace.checked = false;
    $("[data-clash] span", unz).textContent = `Replace ${some(clash)}. What is there now will be gone for good, so make a backup first if you may want it back. The server has to be stopped.`;
  }
  unzForm.addEventListener("input", clashes);
  onSubmit(unzForm, async () => {
    if (!unzForm.here.checked) NAME(unzForm.folder.value);
    const { path } = inZip, name = path.split("/").pop();
    await api(url(path, "unzip"), { method: "POST", body: new FormData(unzForm) });
    toast(`Unzipping ${name}.`);
    refresh();
    (async () => {
      try {
        for (let wait = 500; ; wait = 1500) {
          await new Promise((r) => setTimeout(r, wait));
          const s = await api(`/api/servers/${SID}/unzip`);
          if (s.working) continue;
          if (s.error) throw new Error(`Not unzipped: ${s.error}`);
          toast(`${name} is unzipped.`);
          return open(cwd, false);
        }
      } catch (e) { toast(e.message, true); }
    })();
    return true;
  });

  const del = $("#delete-file");
  let doomed = null;
  function askDelete(path, f) {
    doomed = path;
    $("h2", del).textContent = Array.isArray(path) ? `Delete ${path.length} items?` : "Delete this?";
    $("p", del).textContent = Array.isArray(path) ? `${path.slice(0, 5).map((p) => p.split("/").pop()).join(", ")}${path.length > 5 ? ` and ${path.length - 5} more` : ""} will be gone for good, with everything in the folders among them.`
      : f.dir ? `The folder "${path}" and everything in it will be gone for good.` : `"${path}" will be gone for good.`;
    del.showModal();
  }
  $("[data-confirm]", del).addEventListener("click", async () => {
    del.close();
    if (Array.isArray(doomed)) return each(doomed, (path) => api(url(path), { method: "DELETE" }), "Deleting", "deleted");
    try { await api(url(doomed), { method: "DELETE" }); open(cwd, false); } catch (e) { toast(e.message, true); }
  });

  function send(path, blob) {
    const body = new FormData();
    body.append("file", blob, "file");
    return api(url(path), { method: "POST", body });
  }
  const sending = $("[data-uploading]");
  let stopped = false;
  $("button", sending).addEventListener("click", () => { stopped = true; $("button", sending).disabled = true; });
  window.addEventListener("beforeunload", (ev) => { if (!sending.hidden) ev.preventDefault(); });
  async function sendOne(path, f) {
    stopped = $("button", sending).disabled = false;
    try {
      await sendFile(path, f, (got, began) => {
        $("span", sending).textContent = `Uploading ${f.name}: ${progress(got, f.size, began)}`;
        $(".bar i", sending).style.width = `${100 * got / f.size}%`;
        sending.hidden = false;
      }, () => stopped);
    } finally { sending.hidden = true; }
  }
  async function upload(list) {
    const btn = $("[data-upload]"), folder = cwd;          // they may look into others meanwhile
    if (btn.disabled) return toast("Wait until the other upload is done.", true);
    btn.classList.add("working"); btn.disabled = true;
    let done = 0;
    for (const f of list) {
      const path = folder ? `${folder}/${f.name}` : f.name;
      try { await sendOne(path, f); done++; } catch (e) { toast(`${f.name}: ${e.message}`, true); }
    }
    btn.classList.remove("working"); btn.disabled = false;
    if (done) toast(done === 1 ? `${list[0].name} uploaded.` : `${done} files uploaded.`);
    open(cwd, false);
  }
  const picker = $("#pick-files");
  $("[data-upload]").addEventListener("click", () => picker.click());
  picker.addEventListener("change", () => { upload([...picker.files]); picker.value = ""; });
  files.addEventListener("dragover", (ev) => { ev.preventDefault(); files.classList.add("dropping"); });
  files.addEventListener("dragleave", () => files.classList.remove("dropping"));
  files.addEventListener("drop", (ev) => {
    ev.preventDefault();
    files.classList.remove("dropping");
    if (ev.dataTransfer.files.length) upload([...ev.dataTransfer.files]);
  });
  const folder = $("#new-folder form");
  folder.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    try {
      await api(url(join(folder.folder.value.trim()), "folder"), { method: "POST" });
      folder.reset(); folder.closest("dialog").close(); open(cwd, false);
    } catch (e) { toast(e.message, true); }
  });
  window.addEventListener("popstate", () => open(decodeURIComponent(location.hash.slice(1)), false));
  open(cwd, false);
}

/* ---- backups ---- */
const backupTable = $("#backups tbody");
if (backupTable) {
  const url = (b) => `/api/servers/${SID}/backup?${new URLSearchParams({ place: b.place, name: b.name })}`;
  const empty = $("#no-backups"), back = $("#restore"), del = $("#delete-backup");
  const when = (at) => new Date(at * 1000).toLocaleString([], { dateStyle: "medium", timeStyle: "short" });
  let chosen = null, seen = "";
  const make = async (b, btn) => {
    btn.disabled = true;
    const body = new FormData();
    body.append("place", b.place); body.append("name", b.name);
    try { location.href = (await api(`/api/servers/${SID}/backup-server`, { method: "POST", body })).url; }
    catch (e) { toast(e.message, true); btn.disabled = false; }
  };
  const ask = (dialog, b, text) => { chosen = b; $("p", dialog).textContent = text; dialog.showModal(); };
  refresh = every(3000, async () => {
    const data = await api(`/api/servers/${SID}/backups`);
    show(data.live);
    const text = JSON.stringify([data.backups, data.error, data.live.can.backup]);
    if (text === seen) return;
    seen = text;
    empty.hidden = data.backups.length > 0;
    if (!empty.textContent.includes("older version")) empty.textContent = data.error || "No backups yet.";
    backupTable.replaceChildren(...data.backups.map((b) => el("tr", {},
      el("td", { class: "full" }, el("b", {}, when(b.at)), el("small", {}, b.kind === "manual" ? "Made by hand" : "Automatic")),
      el("td", { "data-label": "Where" }, b.place === "site" ? "Site's machine" : "Server"),
      el("td", { "data-label": "Size", class: "num nowrap" }, bytes(b.size)),
      el("td", { class: "end" }, el("div", { class: "row tight" },
        data.live.can.backup ? el("button", { type: "button", class: "btn sm", onclick: () => ask(back, b, `The server's files are replaced by the ones from ${when(b.at)}.`) }, "Go back to this") : null,
        backupTable.closest("table").hasAttribute("data-make") ? el("button", { type: "button", class: "btn sm", title: "Make another server from this backup", onclick: (ev) => make(b, ev.currentTarget) }, icon("plus"), "New server") : null,
        el("a", { class: "btn ghost sm icon-only", href: url(b), "aria-label": "Download", title: "Download" }, icon("download")),
        el("button", { type: "button", class: "btn ghost sm icon-only", "aria-label": "Delete", title: "Delete", onclick: () => ask(del, b, `The one from ${when(b.at)} will be gone for good.`) }, icon("trash-2")))))));
  });
  const run = async (dialog, fn) => {
    dialog?.close();
    try { await fn(); } catch (e) { toast(e.message, true); }
    refresh();
  };
  $("#backup-now").addEventListener("click", () => run(null, () => api(`/api/servers/${SID}/backups`, { method: "POST" })));
  $("[data-confirm]", back).addEventListener("click", () => run(back, () => {
    const body = new FormData();
    body.append("place", chosen.place);
    body.append("name", chosen.name);
    return api(`/api/servers/${SID}/restore`, { method: "POST", body });
  }));
  $("[data-confirm]", del).addEventListener("click", () => run(del, () => api(url(chosen), { method: "DELETE" })));
}

/* ---- export ---- */
const exporting = $("#export-server");
if (exporting) {
  const form = $("form", exporting), link = $("#exported");
  every(4000, async () => {
    const { export: ready, live } = await api(`/api/servers/${SID}/backups`);
    link.hidden = !ready || live.job?.kind === "export";
    if (ready) $("span", link).textContent = `Download the one from ${new Date(ready.at * 1000).toLocaleTimeString([], { timeStyle: "short" })} (${bytes(ready.size)})`;
    if (!exporting.open) $("[data-running]", exporting).hidden = live.status !== "running";
  });
  form.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const btn = $("button.primary", form);
    btn.disabled = true;
    try {
      await api(`/api/servers/${SID}/export`, { method: "POST", body: new FormData(form) });
      toast("Exporting. The download shows up under Export when it is ready.");
      exporting.close();
      refresh();
    } catch (e) { toast(e.message, true); }
    btn.disabled = false;
  });
}

/* ---- finding one of many settings ---- */
$$("[data-filter]").forEach((box) => {
  const q = $("input[type=search]", box);
  q?.addEventListener("input", () => {
    const words = q.value.trim().toLowerCase();
    $$("[data-find]", box).forEach((n) => { n.hidden = words !== "" && !n.dataset.find.includes(words); });
  });
  q?.addEventListener("keydown", (ev) => { if (ev.key === "Enter") ev.preventDefault(); });
  // A value that isn't allowed would stop the form from saving without a word if it is out of sight.
  box.closest("form").addEventListener("invalid", (ev) => {
    if (!box.contains(ev.target)) return;
    box.open = true;
    if (q?.value) { q.value = ""; q.dispatchEvent(new Event("input")); }
  }, true);
});

/* ---- choosing a colour: the browsers' own windows for it close too early on some systems ---- */
document.addEventListener("click", (ev) => {
  const input = ev.target.closest?.("input[type=color]");
  if (!input) return;
  ev.preventDefault();
  pickColour(input);
});
let closePicker = () => {};
function pickColour(input) {
  closePicker();
  let [h, s, v] = hsv(input.value);
  const dot = el("i"), shade = el("div", { class: "shade", tabindex: "0", role: "group", "aria-label": "Shade. Use the arrow keys to change it" }, dot);
  const hue = el("input", { type: "range", min: "0", max: "360", "aria-label": "Color" }), code = el("input", { type: "text", maxlength: "7", spellcheck: "false", "aria-label": "Color code" });
  const box = el("div", { class: "colour-picker", role: "dialog", "aria-label": input.getAttribute("aria-label") || "Color" }, shade, hue, code);
  function draw() {
    box.style.setProperty("--hue", h);
    dot.style.left = `${s * 100}%`; dot.style.top = `${(1 - v) * 100}%`; dot.style.background = input.value;
    hue.value = h;
    if (document.activeElement !== code) code.value = input.value;
  }
  function set() {
    input.value = hex(h, s, v);
    input.dispatchEvent(new Event("input", { bubbles: true }));
    draw();
  }
  const clamp = (n) => Math.min(1, Math.max(0, n));
  const at = (ev) => { const r = shade.getBoundingClientRect(); s = clamp((ev.clientX - r.left) / r.width); v = clamp(1 - (ev.clientY - r.top) / r.height); set(); };
  shade.addEventListener("pointerdown", (ev) => { shade.setPointerCapture(ev.pointerId); at(ev); });
  shade.addEventListener("pointermove", (ev) => { if (shade.hasPointerCapture(ev.pointerId)) at(ev); });
  shade.addEventListener("keydown", (ev) => {
    const step = { ArrowLeft: [-.02, 0], ArrowRight: [.02, 0], ArrowUp: [0, .02], ArrowDown: [0, -.02] }[ev.key];
    if (!step) return;
    ev.preventDefault();
    s = clamp(s + step[0]); v = clamp(v + step[1]); set();
  });
  // Not the form's business: it only hears about the field itself.
  hue.addEventListener("input", (ev) => { ev.stopPropagation(); h = +hue.value; set(); });
  code.addEventListener("input", (ev) => {
    ev.stopPropagation();
    const m = code.value.trim().toLowerCase().match(/^#?([0-9a-f]{6}|[0-9a-f]{3})$/);
    if (!m) return;
    [h, s, v] = hsv(`#${m[1].length === 3 ? m[1].replace(/./g, "$&$&") : m[1]}`); set();
  });
  const outside = (ev) => { if (!box.contains(ev.target)) closePicker(); };
  const keys = (ev) => {
    if (ev.key !== "Escape" && !(ev.key === "Enter" && box.contains(ev.target))) return;
    ev.preventDefault();
    closePicker(); input.focus();
  };
  closePicker = () => { box.remove(); document.removeEventListener("pointerdown", outside, true); document.removeEventListener("keydown", keys, true); closePicker = () => {}; };
  document.addEventListener("pointerdown", outside, true);
  document.addEventListener("keydown", keys, true);
  document.body.append(box);
  draw();
  const r = input.getBoundingClientRect(), under = r.bottom + 6 + box.offsetHeight <= innerHeight;
  box.style.left = `${scrollX + Math.max(8, Math.min(r.left, document.documentElement.clientWidth - box.offsetWidth - 8))}px`;
  box.style.top = `${scrollY + (under ? r.bottom + 6 : Math.max(8, r.top - 6 - box.offsetHeight))}px`;
  shade.focus({ preventScroll: true });
}
function hsv(c) {
  const [r, g, b] = [1, 3, 5].map((i) => parseInt(c.slice(i, i + 2), 16) / 255), top = Math.max(r, g, b), d = top - Math.min(r, g, b);
  const h = !d ? 0 : top === r ? (g - b) / d % 6 : top === g ? (b - r) / d + 2 : (r - g) / d + 4;
  return [Math.round(h * 60 + 360) % 360, top ? d / top : 0, top];
}
function hex(h, s, v) {
  const part = (n) => { const k = (n + h / 60) % 6; return Math.round(255 * (v - v * s * Math.max(0, Math.min(k, 4 - k, 1)))).toString(16).padStart(2, "0"); };
  return `#${part(5)}${part(3)}${part(1)}`;
}

/* ---- colours: try them out before saving ---- */
const themeForm = $("#theme");
if (themeForm) {
  const root = document.documentElement, on = themeForm.accent_on, own = themeForm.accent, warning = $("#theme-warning");
  const rgb = (c) => [1, 3, 5].map((i) => parseInt(c.slice(i, i + 2), 16) / 255).map((c) => (c <= .04045 ? c / 12.92 : ((c + .055) / 1.055) ** 2.4));
  const light = (c) => { const [r, g, b] = rgb(c); return .2126 * r + .7152 * g + .0722 * b; };
  const contrast = (a, b) => { const [x, y] = [light(a), light(b)].sort((p, q) => p - q); return (y + .05) / (x + .05); };
  const field = (look, name) => themeForm[`${look}_${name}`];
  const touched = { now: false }, LOOKS = ["light", "dim", "dark"], UNDER = ["bg", "side", "raised", "hover"], save = $("footer .btn.primary", themeForm);
  const label = (look, name) => field(look, name).getAttribute("aria-label").split(",")[0];
  /** Text that can't be read any more on what was just changed becomes light or dark by itself. */
  function readable(look) {
    const worst = (c) => Math.min(...UNDER.map((n) => contrast(c, field(look, n).value)));
    if (worst(field(look, "text").value) >= 3) return;
    const from = LOOKS.filter((l) => l !== "dim").find((l) => worst(field(l, "text").dataset.default) >= 3);
    if (from) for (const n of ["text", "soft", "faint"]) field(look, n).value = field(from, n).dataset.default;
  }
  function preview() {
    const look = LOOKS.includes(root.dataset.theme) ? root.dataset.theme : "light";
    const names = $$(`[name^="${look}_"]`, themeForm).map((i) => i.name.slice(look.length + 1));
    if (touched.now) {
      for (const n of names) root.style.setProperty(`--${n}`, field(look, n).value);
      const solid = field(look, "solid").value;
      root.style.setProperty("--on-solid", contrast("#ffffff", solid) >= contrast("#09090b", solid) ? "#ffffff" : "#09090b");
      root.style.setProperty("--solid-hover", `color-mix(in srgb, ${solid} 84%, ${look === "light" ? "#000" : "#fff"})`);
      root.style.setProperty("--accent", on.checked ? own.value : "var(--text)");
    }
    $$("[data-accent]", themeForm).forEach((b) => b.setAttribute("aria-pressed", on.checked ? b.dataset.accent === own.value : b.dataset.accent === ""));
    $(".swatch.own", themeForm).classList.toggle("on", on.checked && !$(`[data-accent="${own.value}"]`, themeForm));
    const under = (l, least) => UNDER.filter((n) => contrast(field(l, "text").value, field(l, n).value) < least);
    const no = LOOKS.find((l) => under(l, 3).length), hard = no || LOOKS.find((l) => under(l, 4.5).length);
    warning.hidden = !hard;
    if (hard) $("span", warning).textContent = no ? `Not ready to save: in the ${no} look, text can't be read on ${under(no, 3).map((n) => `“${label(no, n)}”`).join(", ")}. Make those colors all light or all dark, or change “Text”.`
      : `Text in the ${hard} look is hard to read with these colors.`;
    save.disabled = !!no && !field("light", "text").matches(":disabled");
  }
  function accent(value) {
    const before = on.checked ? own.value : null;
    for (const look of LOOKS) {
      const solid = field(look, "solid");
      if (solid.value === (before ?? solid.dataset.default) || solid.value === solid.dataset.default) solid.value = value || solid.dataset.default;
    }
    on.checked = value !== "";
    if (value) own.value = value;
  }
  let last = own.value;
  $$("[data-accent]", themeForm).forEach((b) => b.addEventListener("click", () => { touched.now = true; accent(b.dataset.accent); last = own.value; preview(); }));
  themeForm.addEventListener("input", (ev) => {
    if (ev.target.name === "look" && ev.target.value === "site") {      // on one's own page: seen after saving
      touched.now = false;
      save.disabled = false;
      return root.removeAttribute("style");
    }
    if (ev.target.type !== "color" && ev.target.name !== "look") return;
    touched.now = true;
    if (ev.target === own) {
      const value = own.value;
      own.value = last;
      accent(value);
      last = value;
    }
    const [, look, name] = ev.target.name.match(/^(light|dim|dark)_(.+)$/) || [];
    if (UNDER.includes(name)) readable(look);
    preview();
  });
  new MutationObserver(preview).observe(root, { attributeFilter: ["data-theme"] });
  preview();
}

/* ---- mods ---- */
let drawMods = () => {}, newerMods = {}, askMod = () => {}, modsBusy = true;
/** The button that updates one mod, or a link if only a person can download it. */
function updateFor(m) {
  const up = m.enabled && newerMods[m.file];
  if (!up) return null;
  if (up.manual) return up.page ? el("a", { class: "btn sm", href: up.page, target: "_blank", rel: "noreferrer", title: `${up.to} can only be downloaded by hand, from CurseForge` }, "Get update") : null;
  return el("button", { type: "button", class: "btn sm", disabled: modsBusy, title: `${up.from} → ${up.to}`, onclick: () => askMod(m.file) }, icon("download"), "Update");
}
const modsCard = $("#mods");
if (modsCard) {
  const list = $("#mods-list"), empty = $("#mods-empty"), find = $("#mods-search");
  let mods = [], seen = "", waiting = [];
  drawMods = draw;

  // the pack's mods that only a person can download
  const byHand = $("#by-hand"), adding = $("#add-mods"), sending = $("[data-sending]", adding);
  function drawWaiting() {
    byHand.hidden = !waiting.length;
    $("h2", byHand).textContent = `${waiting.length} ${waiting.length === 1 ? "mod is" : "mods are"} missing from this pack`;
    $("ul", byHand).replaceChildren(...waiting.map((w) => el("li", {}, w.page ? el("a", { class: "link", href: w.page, target: "_blank", rel: "noreferrer" }, w.name) : w.name, el("small", { class: "faint", style: "display:block;overflow-wrap:anywhere" }, w.file))));
  }
  async function send(list, box) {
    const jars = list.filter((f) => f.name.toLowerCase().endsWith(".jar"));
    const wanted = new Set(waiting.map((w) => w.file.toLowerCase())), mine = box === byHand ? jars.filter((f) => wanted.has(f.name.toLowerCase())) : jars;
    if (!mine.length) return toast(box === byHand && jars.length ? "None of those are missing. If you renamed one, upload it under Add mods." : "Choose .jar files.", true);
    const btns = [$("[data-upload]", byHand), $("[data-upload]", adding)];
    btns.forEach((b) => { b.disabled = true; });
    let done = 0;
    for (const [i, f] of mine.entries()) {
      const say = (got, began) => { $("span", sending).textContent = `Uploading ${i + 1} of ${mine.length}: ${f.name}${began ? `, ${progress(got, f.size, began)}` : ""}`; };
      sending.hidden = false;
      say(0);
      try { await sendFile(`mods/${f.name}`, f, say); done++; } catch (e) { toast(`${f.name}: ${e.message}`, true); }
    }
    sending.hidden = true;
    btns.forEach((b) => { b.disabled = false; });
    if (done) toast(`${done === 1 ? mine[0].name : `${done} mods`} uploaded.${box === byHand ? " Press Fix pack to put back the mods that were waiting for them." : after()}`);
    await load();
  }
  const after = () => ($("#server").dataset.status === "running" ? " Restart the server to apply it." : "");
  for (const box of [byHand, adding]) {
    const file = $("input[type=file]", box);
    $("[data-upload]", box).addEventListener("click", () => file.click());
    file.addEventListener("change", () => { const list = [...file.files]; file.value = ""; send(list, box); });
  }

  // adding single mods
  const results = $("[data-results]", adding), q = $("[data-search]", adding);
  let from = adding.dataset.from, found = [], turn = 0, timer, busy = null;
  const line = (text) => el("div", { class: "pack soft", style: "cursor:default" }, text);
  const where = () => ({ modrinth: "Modrinth", curseforge: "CurseForge" })[from];
  function drawFound() {
    results.replaceChildren(...found.map((p) => el("div", { class: "pack", style: "cursor:default" }, p.icon ? el("img", { src: p.icon, alt: "", loading: "lazy" }) : el("span", { class: "ph" }),
      el("div", {}, p.page ? el("a", { class: "name", href: p.page, target: "_blank", rel: "noreferrer" }, p.name) : el("span", { class: "name" }, p.name), el("small", {}, p.shut && !p.have ? `Only by hand: download it on CurseForge, then upload it here. ${p.summary}` : p.summary)),
      p.shut && !p.have && p.page ? el("a", { class: "btn sm", href: p.page, target: "_blank", rel: "noreferrer" }, icon("external-link"), "Open") :
        el("button", { type: "button", class: "btn sm", disabled: p.have || p.shut || busy !== null, onclick: () => add(p) }, p.have ? "Installed" : busy === p.id ? "Installing…" : "Install"))));
    if (!found.length) results.replaceChildren(line(`Nothing found on ${where()} for this version.`));
  }
  async function search() {
    const mine = ++turn;
    try {
      const data = await api(`/api/servers/${SID}/mods/search?${new URLSearchParams({ q: q.value, from })}`);
      if (mine !== turn) return;
      found = data.found;
      drawFound();
    } catch (e) { if (mine === turn) { found = []; results.replaceChildren(line(e.message)); } }
  }
  async function add(p) {
    busy = p.id;
    drawFound();
    const body = new FormData();
    body.append("project", p.id); body.append("from", from);
    try {
      const { installed, missing, there } = await api(`/api/servers/${SID}/mods/install`, { method: "POST", body }), others = installed.filter((n) => n !== p.name);
      p.have = true;
      toast(there ? `The server already has ${p.name}.` : `${p.name} is installed${others.length ? `, with ${others.join(", ")}` : ""}.${after()}`);
      if (missing.length) toast(`It also needs ${missing.map((m) => m.name).join(", ")}, which can't be installed from here. Download that yourself and upload it.`, true);
    } catch (e) { toast(e.message, true); }
    busy = null;
    drawFound();
    load();
  }
  $$("button[data-from]", adding).forEach((b) => b.addEventListener("click", () => {
    if (from === b.dataset.from) return;
    from = b.dataset.from;
    $$("button[data-from]", adding).forEach((x) => x.setAttribute("aria-pressed", x === b));
    results.replaceChildren(line("Searching…"));
    search();
    const body = new FormData();
    body.append("from", from);
    api(`/api/servers/${SID}/mods/source`, { method: "POST", body }).catch((e) => toast(e.message, true));
  }));
  q.addEventListener("input", () => { clearTimeout(timer); timer = setTimeout(search, 400); });
  results.replaceChildren(line("Searching…"));
  search();
  function draw() {
    const q = find.value.trim().toLowerCase();
    const rows = mods.filter((m) => !q || `${m.name} ${m.file}`.toLowerCase().includes(q));
    const off = mods.filter((m) => !m.enabled).length;
    $("#mods-title").textContent = `${mods.length - off} mods` + (off ? `, ${off} off` : "");
    list.replaceChildren(...rows.map((m) => el("tr", { class: m.enabled ? null : "off-mod" },
      el("td", { class: "full" }, el("b", {}, m.name), el("small", {}, m.enabled ? m.file : `Off: ${m.reason || "switched off"}`)),
      el("td", { class: "soft" }, m.version.startsWith("$") ? "" : m.version.slice(0, 40)),
      el("td", { class: "num soft nowrap" }, bytes(m.size)),
      el("td", { class: "end" }, el("div", { class: "row tight" }, updateFor(m),
        el("button", { type: "button", class: "btn sm", onclick: (ev) => toggle(m, ev.currentTarget) }, m.enabled ? "Turn off" : "Turn on"),
        el("a", { class: "btn ghost sm icon-only", href: `/api/servers/${SID}/file?` + new URLSearchParams({ path: `${m.enabled ? "mods" : "mods-disabled"}/${m.file}` }), title: "Download", "aria-label": `Download ${m.name}` }, icon("download")))))));
    empty.hidden = rows.length > 0;
    empty.textContent = mods.length ? "No mods match." : "This server has no mods yet. Add some above.";
  }
  async function toggle(m, btn) {
    btn.disabled = true;
    const body = new FormData();
    body.append("file", m.file);
    if (!m.enabled) body.append("enabled", "1");
    try {
      await api(`/api/servers/${SID}/mods`, { method: "POST", body });
      toast(`${m.name} is ${m.enabled ? "off" : "on"}. This applies the next time the server starts.`);
      load();
    } catch (e) { toast(e.message, true); btn.disabled = false; }
  }
  async function load() {
    let data;
    try { data = await api(`/api/servers/${SID}/mods`); } catch (e) {
      if (!mods.length) empty.textContent = e.message;
      return;
    }
    const text = JSON.stringify(data);
    if (text === seen) return;
    seen = text;
    mods = data.mods;
    waiting = data.by_hand || [];
    draw();
    drawWaiting();
    const r = data.report?.state ? data.report : null;
    $("#fix-report").hidden = !r;
    if (!r) return;
    const note = $("#fix-summary"), busy = r.state === "running";
    note.className = "note" + (r.state === "stuck" ? " bad" : "");
    note.replaceChildren(busy ? el("i", { class: "dot", "data-tone": "busy", style: "margin-top:7px" }) : icon(r.state === "fixed" ? "circle-check" : "circle-alert"),
      el("span", {}, busy && asked ? "It waits for your answer, at the top of this page." : busy ? "Working on it. Each test start can take several minutes, and you can leave this page." : r.summary));
    const steps = $(".steps");
    steps.replaceChildren(...r.steps.map((t) => el("li", {}, t)));
    steps.scrollTop = steps.scrollHeight;
    $("#fix-players").hidden = !mods.some((m) => !m.enabled && m.reason && !/client-only|game client|second copy|by hand|CurseForge/.test(m.reason));
  }
  find.addEventListener("input", draw);
  every(5000, async () => {
    fixable();
    await load();
  });
}

/* ---- newer versions of the pack and its mods ---- */
const packCard = $("#pack");
if (packCard) {
  const url = `/api/servers/${SID}/pack`, dialog = $("#pack-update"), form = $("form", dialog), go = $(".btn.primary", form);
  const rows = { pack: $("[data-row=pack]", packCard), mods: $("[data-row=mods]", packCard) }, line = $("[data-status]", packCard);
  const some = (names, n = 5) => names.slice(0, n).join(", ") + (names.length > n ? ` and ${names.length - n} more` : "");
  const count = (n) => `${n} mod${n === 1 ? "" : "s"}`;
  let can = null, what = "mods", round = 0, updating = false;

  function draw() {
    const { versions = [], mods = [] } = can, ready = mods.filter((m) => !m.manual), byHand = mods.filter((m) => m.manual);
    rows.pack.hidden = !versions.length;
    if (versions.length) {
      $("b", rows.pack).textContent = `${versions[0].name} is available`;
      $("span", rows.pack).textContent = "The pack's authors chose these mods to work together, so this is the safest way to update.";
    }
    rows.mods.hidden = !ready.length;
    $("b", rows.mods).textContent = `${count(ready.length)} ${ready.length === 1 ? "has" : "have"} a newer version`;
    $("span", rows.mods).textContent = some(ready.map((m) => m.name));
    const text = [];
    if (can.left) text.push(`Checking which mods these are, ${can.left} to go. This is only slow the first time.`);
    else if (can.problem) text.push(can.problem);
    else if (!versions.length && !mods.length) text.push("Everything is up to date.");
    if (!can.left && !versions.length && can.other?.length) text.push(`Newer versions of the pack are for Minecraft ${some(can.other.slice(-3))}. You can move to them under Modpack above.`);
    const nodes = [text.join(" ")];
    if (byHand.length) {
      nodes.push(nodes[0] ? " " : "", "Only on CurseForge's own site: ");
      byHand.slice(0, 15).forEach((m, i) => nodes.push(i ? ", " : "", m.page ? el("a", { class: "link", href: m.page, target: "_blank", rel: "noreferrer" }, m.name) : m.name));
      nodes.push(byHand.length > 15 ? ` and ${byHand.length - 15} more.` : ".");
    }
    if (can.unknown?.length) nodes.push(` Not found on Modrinth${can.curseforge ? " or CurseForge" : ""}, so never updated: ${some(can.unknown)}.`);
    line.replaceChildren(...nodes);
    line.hidden = !line.textContent.trim();
    const last = $("[data-last]", packCard);
    last.hidden = !can.last;
    if (can.last) {
      last.className = "note" + (can.last.ok ? "" : " bad");
      last.replaceChildren(icon(can.last.ok ? "circle-check" : "circle-alert"), el("div", {}, `${can.last.ok ? "" : "Not updated: "}${can.last.text}`,
        can.last.notes.length ? el("ul", { style: "padding-left:18px;margin-top:4px" }, ...can.last.notes.map((n) => el("li", {}, n))) : null));
    }
    if (can.blocked) line.replaceChildren(can.blocked);
    newerMods = can.blocked ? {} : Object.fromEntries(mods.map((m) => [m.replaces, m]));
    drawMods();
  }
  askMod = (file) => ask("mods", file);
  async function look() {
    const mine = ++round;
    let got;
    try { got = await api(url); } catch (e) { if (mine === round) { line.hidden = false; line.textContent = e.message; } return; }
    if (mine !== round) return;
    can = got;
    draw();
    if (can.left) setTimeout(look, 3000);
  }
  const boxes = () => $$("[name=mod]", form);
  function sync() {
    const all = boxes(), on = all.filter((b) => b.checked).length;
    $("[data-count]", form).textContent = `${on} of ${count(all.length)}`;
    $("[data-all]", form).checked = on === all.length;
    $("[data-all]", form).indeterminate = on > 0 && on < all.length;
    go.disabled = what === "mods" && !on;
  }
  function ask(kind, only) {
    what = kind;
    const listed = can.mods.filter((m) => !m.manual && (!only || m.replaces === only));
    $("h2", dialog).textContent = kind === "pack" ? "Update the modpack?" : only ? `Update ${listed[0].name}?` : "Update mods?";
    $("[data-all]", form).closest("label").hidden = !!only;
    $("[data-version]", form).hidden = kind !== "pack";
    $("[data-mods]", form).hidden = kind !== "mods";
    $("[data-backup]", form).hidden = !can.backup;
    form.backup.checked = !only;           // one by one, they would soon take every place for backups
    form.version.replaceChildren(...can.versions.map((v) => el("option", { value: v.id }, v.name + (v.steady ? "" : " (test version)"))));
    form.version.value = (can.versions.find((v) => v.steady) || can.versions[0])?.id ?? "";
    $(".pick-mods", form).replaceChildren(...listed.map((m) => el("label", { class: "check" },
      el("input", { type: "checkbox", name: "mod", value: m.replaces, checked: !!only || !m.refused }),
      el("span", {}, m.name, el("small", {}, m.refused ? `Last time, ${m.refused}` : `${m.from} → ${m.to}`)))));
    sync();
    dialog.showModal();
  }
  $("button", rows.pack).addEventListener("click", () => ask("pack"));
  $("button", rows.mods).addEventListener("click", () => ask("mods"));
  form.addEventListener("change", (ev) => {
    if ("all" in ev.target.dataset) boxes().forEach((b) => { b.checked = ev.target.checked; });
    sync();
  });
  async function send(form, dialog, body, btn, text) {
    const label = btn.textContent;
    btn.disabled = true;
    btn.textContent = text;
    try {
      await api(url, { method: "POST", body });
      dialog.close();
      updating = true;
      toast("Updating. This can take several minutes, and you can leave this page.");
      refresh();
    } catch (e) { toast(e.message, true); }
    btn.textContent = label;
    btn.disabled = false;
  }
  form.addEventListener("submit", (ev) => {
    ev.preventDefault();
    const body = new FormData(form);
    body.delete(what === "pack" ? "mod" : "version");
    send(form, dialog, body, go, "Looking them up…");
  });
  const upload = $("#new-version");
  if (upload) {
    const f = $("form", upload);
    f.addEventListener("submit", (ev) => {
      ev.preventDefault();
      send(f, upload, new FormData(f), $(".btn.primary", f), "Uploading…");
    });
    $("[data-open=new-version]", packCard).addEventListener("click", () => {
      $("[data-backup]", f).hidden = !can?.backup;
      $("[data-source]", f).hidden = !["curseforge", "modrinth"].includes(can?.source);
    });
  }
  let quiet = 0;
  every(3000, async () => {
    const live = await api(`/api/servers/${SID}`), busy = !!live.job || !["running", "stopped", "crashed"].includes(live.status);
    $$("[data-busy]", packCard).forEach((b) => { b.disabled = busy || !can || !!can.blocked; });
    if (modsBusy !== busy) { modsBusy = busy; drawMods(); }
    if (live.job?.kind === "pack") { updating = true; quiet = 0; }
    else if (updating && ++quiet > 1) { location.reload(); }       // name and version at the top change too
  });
  look();
}

/* ---- which modpack a server runs, and moving to another ---- */
const modpackCard = $("#modpack");
if (modpackCard) setTimeout(() => {                      // after packPicker below exists
  const url = `/api/servers/${SID}/modpack`, dialog = $("#switch-pack"), form = $("form", dialog), go = $(".btn.primary", form);
  const { mc, loader } = modpackCard.dataset, NAMES = { fabric: "Fabric", forge: "Forge", neoforge: "NeoForge" };
  const line = $("[data-status]", modpackCard), list = $("[data-versions] select", modpackCard), change = $("[data-versions] button", modpackCard);
  const other = $("[data-other]", modpackCard), nowRow = $("[data-now]", modpackCard), guessRow = $("[data-guess]", modpackCard);
  const picker = packPicker($("#pack-picker"), () => effects(), true);
  let can = null, fixed = null, busy = true, updating = false, quiet = 0;       // fixed: another version of the same pack

  const nums = (v) => (v.match(/\d+/g) || []).map(Number);
  const compare = (a, b) => { const [x, y] = [nums(a), nums(b)]; for (let i = 0; i < 4; i++) if ((x[i] || 0) !== (y[i] || 0)) return (x[i] || 0) - (y[i] || 0); return 0; };
  const label = (v) => `${v.name} (Minecraft ${v.mc}${v.loader ? ", " + v.loader : ""})${v.steady ? "" : ", test version"}`;

  async function load() {
    try { can = await api(url); } catch (e) { line.textContent = e.message; return; }
    const { now, guess, versions } = can, open = !can.blocked;
    nowRow.hidden = !now;
    if (now) {
      $("[data-icon]", nowRow).replaceWith(now.icon ? el("img", { src: now.icon, alt: "", width: 40, height: 40, style: "border-radius:8px", "data-icon": "" }) : el("span", { "data-icon": "", hidden: true }));
      $("b", nowRow).replaceChildren(now.page ? el("a", { class: "link", href: now.page, target: "_blank", rel: "noreferrer" }, now.name) : now.name || "An uploaded modpack");
      const from = { modrinth: "from Modrinth", curseforge: "from CurseForge" }[now.source] || "uploaded";
      $("span.soft", nowRow).textContent = [now.version_name && `Version ${now.version_name}`, from, `Minecraft ${mc}`, NAMES[loader]].filter(Boolean).join(", ");
    }
    guessRow.hidden = !guess || !open;
    if (guess) {
      $("span", guessRow).replaceChildren(guess.sure ? "This is " : "This looks like ", guess.page ? el("a", { class: "link", href: guess.page, target: "_blank", rel: "noreferrer" }, guess.name) : guess.name,
        guess.version_name ? ` ${guess.version_name}` : "", ` from ${guess.source === "modrinth" ? "Modrinth" : "CurseForge"}. `,
        guess.version ? "Is that right? Then you can move to its other versions here." : "Tell mchoster which version it is, to move to others.");
      $(".btn.primary", guessRow).textContent = guess.version ? "Yes, that's it" : "Choose the version";
    }
    const at = versions.findIndex((v) => v.id === now?.version);
    $("[data-versions]", modpackCard).hidden = !versions.length;
    list.replaceChildren(...(at < 0 && now ? [el("option", { value: "" }, `${now.version_name || "Now"} (no longer offered)`)] : []),
      ...versions.map((v, i) => el("option", { value: v.id }, label(v) + (i === at ? " - now" : ""))));
    if (at >= 0) list.value = now.version;
    const newer = at < 0 ? [] : versions.slice(0, at).filter((v) => v.steady);
    line.textContent = can.blocked || can.problem || (at > 0 && newer.length ? `${newer.length} newer version${newer.length === 1 ? "" : "s"}. The newest is ${newer[0].name}.`
      : at >= 0 ? "This is the newest version." : now || guess ? "" : "mchoster doesn't know which modpack this is, if any. Choose it to move to other versions of it, or switch to a new one.");
    line.hidden = !line.textContent;
    other.lastChild.textContent = now ? "Switch to another modpack" : "Choose a modpack";
    buttons();
  }
  function buttons() {
    const off = busy || !can || !!can.blocked;
    other.disabled = off;
    $$("button", guessRow).forEach((b) => { b.disabled = off; });
    change.disabled = off || !list.value || list.value === can.now?.version;
  }
  list.addEventListener("change", buttons);

  /** What the choice means for this server, as far as it is known before the download. */
  function effects() {
    const upload = !fixed && picker.source() === "upload", v = fixed || (upload ? null : picker.version());
    const same = !!fixed || !!v && can.now?.source === picker.source() && can.now?.project === picker.project.value;
    const games = v?.games || [], to = !v || !games.length || games.includes(mc) ? null : games.reduce((a, b) => (compare(a, b) > 0 ? a : b));
    const moves = v?.loaders.length && !v.loaders.includes(loader) ? v.loaders[0] : null, back = to && compare(to, mc) < 0;
    const order = can.versions.map((x) => x.id), older = same && order.indexOf(v.id) > order.indexOf(can.now?.version) && order.includes(can.now?.version);
    const texts = [], ready = !!v || upload;
    if (back) texts.push([true, `This is for Minecraft ${to}. Your world was played on ${mc}, and worlds can't go back to an older version, so it needs a new one.`]);
    else if (to) texts.push([true, `Your world is upgraded from Minecraft ${mc} to ${to} the next time it starts. Without a backup there is no way back.`]);
    if (ready && (!same || moves) && !back) texts.push([true, "Your world was made with other mods. Blocks, items and creatures the new modpack doesn't have disappear from it for good, and new land won't match the old. A new world is the safe choice."]);
    else if (older && !back) texts.push([true, "This version is older. If it lacks mods or blocks your world already uses, those disappear from it for good."]);
    if (upload) texts.push([false, "If the file is for an older Minecraft version than your world, only a new world works. You are told before anything changes."]);
    if (ready && (!same || to || moves)) texts.push([false, `Mods you added yourself are turned off${moves ? `, because it runs on ${NAMES[moves]} instead of ${NAMES[loader]}` : ""}. Settings you changed are kept in the folder “before-update”.`]);
    if (ready) texts.push([false, "Players need the new modpack too. Afterwards you can download it for them on the Mods tab."]);
    $("[data-effects]", form).replaceChildren(...texts.map(([bad, text]) => el("div", { class: "note" + (bad ? " bad" : "") }, icon("circle-alert"), el("span", {}, text))));
    const [keep, fresh] = form.world, ask = ready && (!same || to || moves || older);
    $("[data-world]", form).hidden = !ask;
    keep.disabled = !!back;
    $("small", keep.parentElement).textContent = back ? "Not possible with this version" : "With everything that was built";
    const state = `${same}|${back}|${upload}|${moves}`;
    if (form.dataset.state !== state) {                   // a different pack: they have to think about it once
      form.dataset.state = state;
      keep.checked = same && !back && !moves;
      fresh.checked = !!back;
    }
    $("[data-is]", form).hidden = !!fixed || !v || same && v.id === can.now?.version || !!to || !!moves;
    go.disabled = !ready;
  }
  function open(version) {
    fixed = version;
    form.backup.checked = true;
    form.world.forEach((r) => { r.checked = false; });
    if (picker.project.value) picker.unchoose();
    delete form.dataset.state;
    $("#pack-picker").hidden = !!version;
    $("h2", dialog).textContent = version ? `Change to ${version.name}?` : can.now ? "Switch to another modpack" : "Choose a modpack";
    go.textContent = version ? "Change version" : "Switch";
    $("[data-backup]", form).hidden = !can.backup;
    if (!version) picker.start();
    effects();
    dialog.showModal();
  }
  change.addEventListener("click", () => open(can.versions.find((v) => v.id === list.value)));
  other.addEventListener("click", () => open(null));
  form.addEventListener("change", (ev) => { if (ev.target.name !== "world" && ev.target.name !== "backup") effects(); });

  async function send(body, btn, done) {
    btn.disabled = true;
    try { await api(url, { method: "POST", body }); done(); } catch (e) { toast(e.message, true); }
    btn.disabled = false;
  }
  function remember(source, project, version, btn) {
    const body = new FormData();
    Object.entries({ is: 1, pack_source: source, pack_project: project, pack_version: version }).forEach(([k, v]) => body.append(k, v));
    return send(body, btn, () => { toast("Good to know."); location.reload(); });
  }
  $(".btn.primary", guessRow).addEventListener("click", (ev) => {
    const g = can.guess;
    if (g.version) return remember(g.source, g.project, g.version, ev.currentTarget);
    open(null);
    $(`[name=pack_source][value=${g.source}]`, form).click();
    picker.choose({ id: g.project, name: g.name, icon: g.icon, summary: "Choose the version this server runs, then “Just remember it”", downloads: null });
  });
  $(".btn.ghost", guessRow).addEventListener("click", () => { guessRow.hidden = true; });
  $("[data-is] button", form).addEventListener("click", (ev) => remember(picker.source(), picker.project.value, picker.packVersion.value, ev.currentTarget));
  form.addEventListener("submit", (ev) => {
    ev.preventDefault();
    const world = $("[data-world]", form);
    if (!world.hidden && !$("[name=world]:checked", world)) return toast("Choose what happens to the world first.", true);
    if (!fixed && picker.source() === "upload" && !form.pack_file.files.length) return toast("Choose the pack's file first.", true);
    const body = new FormData(form);
    if (world.hidden) body.set("world", "keep");
    if (fixed) { body.set("pack_source", can.now.source); body.set("pack_project", can.now.project); body.set("pack_version", fixed.id); }
    if (fixed || picker.source() !== "upload") body.delete("pack_file");
    send(body, go, () => {
      dialog.close();
      updating = true;
      toast("On its way. This can take several minutes, and you can leave this page.");
      refresh();
    });
  });
  every(3000, async () => {
    const live = await api(`/api/servers/${SID}`);
    busy = !!live.job || !["running", "stopped", "crashed"].includes(live.status);
    buttons();
    if (live.status === "eula") { line.textContent = "Accept Minecraft's terms above and let the server start once. Then you can switch."; line.hidden = false; }
    if (live.job?.kind === "pack") { updating = true; quiet = 0; }
    else if (updating && ++quiet > 1) location.reload();      // says how it went
  });
  load();
});

/* ---- the pack players install: on the Mods tab, and on a server's public page ---- */
async function playersPack(btn, info, get) {
  const label = [...btn.childNodes];
  btn.disabled = true;
  try {
    for (;;) {
      const s = await api(info);
      if (s.state === "ready") break;
      if (s.state === "error") throw new Error(s.error || "The modpack can't be made right now. Try again later.");
      btn.replaceChildren(icon("package"), "Preparing it…");
      await new Promise((r) => setTimeout(r, 2500));
    }
    location.href = get;
  } catch (e) { toast(e.message, true); }
  btn.replaceChildren(...label);
  btn.disabled = false;
}
$$("[data-players-pack]").forEach((box) => {
  const at = box.dataset.playersPack;
  $("button", box).addEventListener("click", (ev) => playersPack(ev.currentTarget, `${at}.json`, at));
});
const playersCard = $("#players-pack");
if (playersCard) {
  const url = `/api/servers/${SID}/players-pack`, how = $("[data-how]", playersCard), [usual, other] = $$("button", playersCard);
  const about = { modrinth: "Import the file in the Modrinth App, Prism Launcher or ATLauncher.", curseforge: "In the CurseForge app, choose Create Custom Profile, then Import. Prism Launcher and ATLauncher can import it too." };
  $$("button", playersCard).forEach((b) => b.addEventListener("click", () => {
    const q = b.dataset.kind ? `?kind=${b.dataset.kind}` : "";
    playersPack(b, url + q, `/servers/${SID}/players-pack${q}`);
  }));
  api(url).then((s) => {
    other.hidden = s.full;
    if (!s.full) usual.dataset.kind = "modrinth";
    how.textContent = s.full ? `${about[s.kind]} Settings files you changed on the server are not in it.`
      : "Made from the mods on the server, so extras only players use, such as a minimap, are not in it. The first one is for the Modrinth App and Prism Launcher.";
  }).catch((e) => { how.textContent = e.message; });
}

$("#server-pack button")?.addEventListener("click", async (ev) => {
  const btn = ev.currentTarget, url = `/api/servers/${SID}/server-pack`;
  btn.disabled = true;
  try {
    await api(url, { method: "POST" });
    await playersPack(btn, url, `/servers/${SID}/server-pack`);
  } catch (e) { toast(e.message, true); btn.disabled = false; }
});

/* ---- between Paper and Folia ---- */
const software = $("#software");
if (software) {
  const url = `/api/servers/${SID}/software`, open = $("button", software), why = $("[data-why]", software);
  const dialog = $("#move-software"), form = $("form", dialog), go = $(".btn.primary", form);
  const NAMES = { paper: "Paper", folia: "Folia" };
  let can = null;
  const some = (names) => names.slice(0, 12).join(", ") + (names.length > 12 ? ` and ${names.length - 12} more` : "");
  const note = (bad, title, text) => el("div", { class: "note" + (bad ? " bad" : "") }, icon("circle-alert"), el("span", {}, el("b", { style: "font-weight:500" }, title), ` ${text}`));
  async function look() {
    try { can = await api(url); } catch (e) { can = { problem: e.message }; }
    open.disabled = !!can.problem;
    const failed = can.last?.error ? `The last try didn't work: ${can.last.error}` : "";
    why.textContent = [can.problem, failed].filter(Boolean).join(" ");
    why.hidden = !why.textContent;
  }
  const sync = () => {
    const v = form.version.value;
    $("[data-version] small", form).textContent = v === can.version ? "" : `It runs ${can.version} now. Players will need Minecraft ${v}, and the world can't go back to an older version.`;
    go.disabled = !$("[data-sure]", form).hidden && !form.sure.checked;
  };
  open.addEventListener("click", async () => {
    await look();                          // plugins may have changed since
    if (can.problem) return;
    const warn = [], n = can.plugins.length;
    if (n) warn.push(note(true, n === 1 ? "1 plugin will stop working:" : `${n} plugins will stop working:`, `${some(can.plugins)}. ${n === 1 ? "It isn't" : "They aren't"} made for Folia, so ${n === 1 ? "it is" : "they are"} turned off. Anything that depends on ${n === 1 ? "it" : "them"} may break. Settings are kept, and moving back to Paper turns ${n === 1 ? "it" : "them"} on again.`));
    if (can.packs.length) warn.push(note(true, "Data packs may break:", `${some(can.packs)}. Folia doesn't run data pack functions.`));
    if (can.to === "folia" && can.threads < 16) warn.push(note(false, `This server has ${can.threads} thread${can.threads === 1 ? "" : "s"}.`, "Folia is meant for 16 or more. With fewer, Paper is probably faster."));
    if (can.to === "folia") warn.push(note(false, "Not on Folia:", "scoreboards, teams, and commands such as /clone, /data, /function and /schedule. Backups hold what the game last saved by itself, up to about 5 minutes earlier."));
    if (can.to === "paper" && can.back) warn.push(note(false, "Plugins:", `The ${can.back === 1 ? "one" : can.back} turned off for Folia will be turned on again.`));
    $("[data-warnings]", form).replaceChildren(...warn);
    form.version.replaceChildren(...can.versions.map((v) => el("option", { value: v }, v)));
    $("[data-version]", form).hidden = can.versions.length === 1 && can.versions[0] === can.version;
    $("[data-backup]", form).hidden = !can.backup;
    $("[data-sure]", form).hidden = !n && !can.packs.length;
    form.sure.checked = false;
    sync();
    dialog.showModal();
  });
  form.addEventListener("change", sync);
  form.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    go.disabled = true;
    try {
      await api(url, { method: "POST", body: new FormData(form) });
      dialog.close();
      open.disabled = true;
      why.hidden = false;
      why.textContent = `Moving to ${NAMES[can.to]}…`;
      toast(`Moving to ${NAMES[can.to]}. This takes a few minutes, and you can leave this page.`);
      const from = can.from;
      const wait = setInterval(async () => {
        const live = await api(`/api/servers/${SID}`).catch(() => null);
        if (!live || live.job) return;
        clearInterval(wait);
        const now = await api(url).catch(() => null);
        if (now && now.from !== from) location.reload(); else look();
      }, 3000);
    } catch (e) { toast(e.message, true); go.disabled = false; }
  });
  look();
}

/* ---- plugins ---- */
const addons = $("[data-addons]");
if (addons) {
  const kind = addons.dataset.addons, packs = kind === "datapack", word = packs ? "data pack" : "plugin", ending = packs ? ".zip" : ".jar";
  const base = `/api/servers/${SID}/${kind}s`, mc = addons.dataset.version;
  const results = $("[data-results]", addons), q = $("[data-search]", addons), all = $("[data-any]", addons);
  const card = $("[data-installed]"), list = $("tbody", card), empty = $("[data-empty]", card), del = $("[data-remove]");
  let have = [], found = [], round = 0, timer, busy = null, doomed = null, other = false;
  const form = (o) => { const b = new FormData(); for (const [k, v] of Object.entries(o)) b.append(k, v); return b; };
  const line = (text) => el("div", { class: "pack soft", style: "cursor:default" }, text);

  function drawFound() {
    results.replaceChildren(...found.map((p) => {
      const mine = have.some((h) => h.project === p.id);
      return el("div", { class: "pack", style: "cursor:default" }, p.icon ? el("img", { src: p.icon, alt: "", loading: "lazy" }) : el("span", { class: "ph" }),
        el("div", {}, el("a", { class: "name", href: p.page, target: "_blank", rel: "noreferrer" }, p.name), el("small", {}, p.fits ? p.summary : `Not marked for ${mc}. ${p.summary}`)),
        el("button", { type: "button", class: "btn sm", disabled: mine || busy !== null, onclick: () => install(p.id, p.name) },
          mine ? "Installed" : busy === p.id ? "Installing…" : "Install"));
    }));
    if (!found.length) results.replaceChildren(line(`${all.checked ? `No ${word}s found.` : `Nothing found for ${mc}. Try showing the others too.`}${packs ? " If it isn't on Modrinth, download its .zip and upload it here." : ""}`));
  }
  async function search() {
    const mine = ++round;
    try {
      const data = await api(`${base}/search?` + new URLSearchParams({ q: q.value, all: all.checked ? "1" : "" }));
      if (mine !== round) return;
      found = data.found;
      drawFound();
    } catch (e) {
      if (mine === round) results.replaceChildren(line(e.message));
    }
  }
  const after = () => ($("#server").dataset.status === "running" ? " Restart the server to apply it." : "");
  /** What a change means for the textures players get. */
  function tell(r) {
    if (r.textures) toast(`Players are asked to download the textures of ${r.textures} when they join.`);
    if (r.home) toast("The textures come from this site, at the address you have it open at now. That only works in your home network. Open the site at its public address and send them again if others play too.", true);
  }
  async function install(id, name) {
    busy = id;
    drawFound(); draw();
    try {
      const r = await api(`${base}/install`, { method: "POST", body: form({ project: id }) }), { installed, missing = [] } = r;
      const others = installed.map((i) => i.name).filter((n) => n !== name), early = installed.filter((i) => !i.fits).map((i) => i.name);
      toast(`${name} is ${have.some((h) => h.project === id) ? "updated" : "installed"}${others.length ? `, with ${others.join(", ")}` : ""}.${after()}`);
      if (early.length) toast(`${early.join(", ")}: not marked for ${mc} yet. If something doesn't work, look at the console.`);
      if (missing.length) toast(`It also asks for ${missing.join(", ")}, which can't be installed as a data pack from Modrinth. Add that yourself.`, true);
      tell(r);
    } catch (e) { toast(e.message, true); }
    busy = null;
    await load();
  }
  async function change(p, what) {
    try {
      const r = await api(base, { method: "POST", body: form({ file: p.file, do: what }) });
      toast(`${p.name} is ${{ on: "on", off: "off", remove: "removed" }[what]}.${after()}`);
      tell(r);
    } catch (e) { toast(e.message, true); }
    await load();
  }
  async function top(p, btn) {
    btn.disabled = true;
    try {
      await api(base, { method: "POST", body: form({ file: p.file, do: "top" }) });
      toast(`${p.name} is now above the other data packs.`);
    } catch (e) { toast(e.message, true); }
    btn.disabled = false;
  }
  async function textures(p) {
    try {
      const r = await api(`${base}/textures`, { method: "POST", body: form({ file: p.sent ? "" : p.file }) });
      toast((p.sent ? "Players no longer get its textures." : `Players are asked to download the textures of ${p.name} when they join.`) + after());
      tell(r);
    } catch (e) { toast(e.message, true); }
    await load();
  }
  function about(p) {
    if (packs) return p.broken ? "Not a data pack: it has no pack.mcmeta. " : p.about ? `${p.about} ` : "";
    return p.broken ? "Not a plugin, or damaged. " : addons.dataset.preset === "folia" && !p.folia ? "Not made for Folia, which won't load it. " : "";
  }
  function draw() {
    $("h2", card).textContent = have.length ? `${have.length} installed` : "Installed";
    list.replaceChildren(...have.map((p) => el("tr", { class: p.enabled ? null : "off-mod" },
      el("td", { class: "full" }, el("b", {}, p.name), el("small", {}, `${p.enabled ? "" : "Off: "}${about(p)}`, packs && about(p) ? el("br") : null, p.file),
        p.sent ? el("small", {}, "Players get its textures when they join") : null),
      el("td", { class: "soft" }, p.version), el("td", { class: "num soft nowrap" }, p.folder ? "Folder" : bytes(p.size)),
      el("td", { class: "end" }, el("div", { class: "row tight" },
        p.update ? el("button", { type: "button", class: "btn sm primary", disabled: busy !== null, title: `Update to ${p.update}`, onclick: () => install(p.project, p.name) }, busy === p.project ? "Updating…" : "Update") : null,
        p.textures && p.enabled ? el("button", { type: "button", class: "btn sm", title: p.sent ? "" : other || have.some((h) => h.sent) ? "Minecraft can only send one resource pack, so this takes the place of the one players get now" : "Its new items and blocks need them", onclick: () => textures(p) }, p.sent ? "Stop textures" : "Send textures") : null,
        el("button", { type: "button", class: "btn sm", onclick: () => change(p, p.enabled ? "off" : "on") }, p.enabled ? "Turn off" : "Turn on"),
        packs && p.enabled && !p.broken && have.filter((h) => h.enabled).length > 1 ? el("button", { type: "button", class: "btn ghost sm icon-only", title: "Put above the others: where two data packs change the same thing, the highest one counts", "aria-label": `Put ${p.name} above the others`, onclick: (ev) => top(p, ev.currentTarget) }, icon("arrow-up-to-line")) : null,
        p.folder ? null : el("a", { class: "btn ghost sm icon-only", href: `/api/servers/${SID}/file?` + new URLSearchParams({ path: p.path || `${p.enabled ? "plugins" : "plugins-disabled"}/${p.file}` }), title: "Download", "aria-label": `Download ${p.name}` }, icon("download")),
        el("button", { type: "button", class: "btn ghost sm icon-only", title: "Remove", "aria-label": `Remove ${p.name}`, onclick: () => { doomed = p; $("h2", del).textContent = `Remove ${p.name}?`; del.showModal(); } }, icon("trash-2")))))));
    empty.hidden = have.length > 0;
    empty.textContent = `No ${word}s yet. Install one above.`;
  }
  async function load() {
    try { const r = await api(base); have = r[`${kind}s`]; other = !!r.other; draw(); drawFound(); } catch (e) { if (!have.length) empty.textContent = e.message; }
  }
  $("[data-confirm]", del).addEventListener("click", () => { del.close(); change(doomed, "remove"); });
  q.addEventListener("input", () => { clearTimeout(timer); timer = setTimeout(search, 400); });
  all.addEventListener("change", search);
  const file = $("input[type=file]", addons), up = $("[data-upload]", addons);
  up.addEventListener("click", () => file.click());
  file.addEventListener("change", async () => {
    up.disabled = true;
    const done = [];
    for (const f of file.files) {
      if (!f.name.toLowerCase().endsWith(ending)) { toast(`${f.name} isn't a ${ending} file.`, true); continue; }
      try {
        tell(await api(packs ? `${base}/upload` : `/api/servers/${SID}/file?` + new URLSearchParams({ path: `plugins/${f.name}` }), { method: "POST", body: form({ file: f }) }));
        done.push(f.name);
      } catch (e) { toast(`${f.name}: ${e.message}`, true); }
    }
    if (done.length) toast(`${done.join(", ")} uploaded.${after()}`);
    file.value = ""; up.disabled = false;
    load();
  });
  results.replaceChildren(line("Searching…"));
  load().then(search);
}

/* ---- choosing a modpack: for a new server, and in a server's settings ---- */
const latest = new Map();
/** Minecraft or loader versions. `first` is what an optional choice offers when nothing is picked. */
async function fill(select, query, first, wanted) {
  const mine = {}, before = select.value;
  latest.set(select, mine);
  select.replaceChildren(el("option", { value: "" }, first || "Loading…"));
  try {
    const { versions } = await api("/api/versions?" + new URLSearchParams(query));
    if (mine !== latest.get(select)) return;
    select.replaceChildren(...(first ? [el("option", { value: "" }, first)] : []),
      ...versions.map((v) => el("option", { value: v }, v)));
    const back = first ? before : wanted;
    if (versions.includes(back)) select.value = back;
  } catch (e) {
    if (mine === latest.get(select) && !first) select.replaceChildren(el("option", { value: "" }, "Couldn't load versions"));
    toast(e.message, true);
  }
}
/** The fields of _pack_picker.html, inside `pick`. `changed` is told about every other choice. `every`: also old versions. */
function packPicker(pick, changed = () => {}, every = false) {
  const results = $("#pack-results"), chosen = $("#pack-chosen"), q = $("#pack-search");
  const project = $("[name=pack_project]", pick), packVersion = $("[name=pack_version]", pick);
  let searched = false, timer, round = 0;
  const source = () => $("[name=pack_source]:checked", pick)?.value || "modrinth";
  let about = [];
  async function search() {
    searched = true;
    const mine = ++round;
    const upload = source() === "upload";
    $("#pack-upload")?.toggleAttribute("hidden", !upload);
    $("#pack-browse").hidden = upload;
    if (upload) return packVersions();
    q.placeholder = source() === "curseforge" ? "Name, Project ID or file link" : "Search modpacks";
    results.hidden = false;
    $("#pack-note").textContent = "";
    results.replaceChildren(el("div", { class: "pack soft" }, "Searching…"));
    try {
      const { packs, note } = await api("/api/modpacks?" + new URLSearchParams({ source: source(), q: q.value }));
      if (mine !== round) return;
      results.replaceChildren(...packs.map((p) => el("button", { type: "button", class: "pack", onclick: () => choose(p) }, ...face(p))));
      if (!packs.length && !note) results.replaceChildren(el("div", { class: "pack soft" }, "No modpacks found."));
      results.hidden = !results.children.length;
      $("#pack-note").textContent = note || "";
    } catch (e) {
      if (mine === round) results.replaceChildren(el("div", { class: "pack soft" }, e.message));
    }
  }
  // an uploaded pack: the versions its loader exists for
  const packLoader = $("[name=upload_loader]", pick);
  let listed = null;
  function packVersions() {
    const kind = packLoader.value || "vanilla";
    if (listed !== kind) fill($("[name=upload_version]", pick), { kind }, "Read from the pack");
    listed = kind;
  }
  packLoader?.addEventListener("change", packVersions);
  const face = (p) => [p.icon ? el("img", { src: p.icon, alt: "", loading: "lazy" }) : el("span", { class: "ph" }),
    el("div", {}, el("b", {}, p.name), el("small", {}, p.summary)),
    p.downloads == null ? "" : el("span", { class: "faint small nowrap" }, `${Intl.NumberFormat("en", { notation: "compact" }).format(p.downloads)} downloads`)];
  async function choose(p) {
    round++;                             // a search that is still on its way comes too late
    project.value = p.id;
    $("#pack-face").replaceChildren(...face(p));
    results.hidden = q.parentElement.hidden = $("#pack-note").hidden = true;
    chosen.hidden = false;
    packVersion.replaceChildren(el("option", { value: "" }, "Loading…"));
    try {
      const { versions } = await api("/api/modpacks/versions?" + new URLSearchParams({ source: source(), project: p.id, ...(every ? { all: 1 } : {}) }));
      packVersion.replaceChildren(...versions.map((v) => el("option", { value: v.id }, `${v.name} (Minecraft ${v.mc}${v.loader ? ", " + v.loader : ""})${v.client_only ? " - no server pack" : ""}`)));
      if (p.version && versions.some((v) => v.id === p.version)) packVersion.value = p.version;
      about = versions;
      changed();
    } catch (e) { toast(e.message, true); unchoose(); }
  }
  function unchoose() {
    project.value = "";
    about = [];
    changed();
    packVersion.replaceChildren();
    chosen.hidden = true;
    results.hidden = q.parentElement.hidden = $("#pack-note").hidden = false;
  }
  $("#pack-change").addEventListener("click", unchoose);
  q.addEventListener("input", () => { clearTimeout(timer); timer = setTimeout(search, 400); });
  q.addEventListener("keydown", (ev) => { if (ev.key === "Enter") ev.preventDefault(); });
  $$("[name=pack_source]", pick).forEach((r) => r.addEventListener("change", () => { unchoose(); search(); }));
  packVersion.addEventListener("change", changed);
  return { source, project, packVersion, unchoose, choose, version: () => about.find((v) => v.id === packVersion.value),
    start: () => { if (!searched) search(); } };
}

/* ---- choosing what a server runs ---- */
const pick = $("#type-picker");
if (pick) {
  const form = pick.closest("form");
  const val = (name) => (name === "kind" && "multi" in pick.dataset ? single() : form.querySelector(`[name="${name}"]:checked`)?.value);
  /** For a plan, where several can be ticked: the one whose version is set here, if so. */
  function single() {
    const on = $$("[name=kind]:checked", pick).map((i) => i.value), one = on.length === 1 && ["paper", "folia", "vanilla", "modded", "modpack"].includes(on[0]);
    const fix = $("[data-fix]", pick);
    fix.hidden = fix.disabled = !one;
    fix.querySelector("label").lastChild.textContent = on[0] === "modpack" ? "They choose the modpack" : "They choose the version";
    $("[data-several]", pick).hidden = on.length === 1 && ["keep", "any"].includes(on[0]);
    return one && $("[name=fixed]:checked", fix).value ? on[0] : "any";
  }
  if ("multi" in pick.dataset) pick.addEventListener("change", (ev) => {      // these two stand for themselves
    if (ev.target.name !== "kind" || !ev.target.checked) return;
    const alone = ["keep", "any"].includes(ev.target.value);
    $$("[name=kind]", pick).forEach((i) => { if (i !== ev.target && (alone || ["keep", "any"].includes(i.value))) i.checked = false; });
  }, true);
  const version = $("[name=version]", pick), loaderVersion = $("[name=loader_version]", pick);
  const wanted = version.dataset.value;
  const flavour = () => (val("kind") === "modded" ? val("loader") : val("kind"));
  let filled = null;
  async function sync() {
    const kind = val("kind"), online = $("#online-mode");
    if (online) online.hidden = kind === "import";           // it comes with the server's own settings
    $$("fieldset[data-for]", pick).forEach((f) => { f.hidden = f.disabled = !f.dataset.for.split(" ").includes(kind); });
    if (["vanilla", "paper", "folia", "modded"].includes(kind) && filled !== flavour()) {
      filled = flavour();
      await fill(version, { kind: filled }, null, wanted);
      loaders();
    }
    if (kind === "modpack") packs.start();
  }
  function loaders() {
    if (val("kind") === "modded" && version.value) fill(loaderVersion, { kind: val("loader"), mc: version.value }, "Recommended");
  }
  version.addEventListener("change", loaders);
  $$("[name=kind], [name=loader], [name=fixed]", pick).forEach((r) => r.addEventListener("change", sync));

  const packs = packPicker(pick);
  // a server brought along: sent in pieces right away, then looked into
  const bring = $("#import");
  if (bring) {
    const id = form.import_id, file = $("input[type=file]", bring), [pickBox, sending, found] = ["[data-pick]", "[data-sending]", "[data-found]"].map((s) => $(s, bring));
    const kind = form.import_kind, mc = form.import_version, build = form.import_loader_version;
    let round = 0, about = null, fetching = false;
    const only = (box) => [pickBox, sending, found].forEach((b) => { b.hidden = b !== box; });
    const NAMED = { bedrock: "Bedrock", vanilla: "Vanilla", paper: "Paper", folia: "Folia", fabric: "Fabric", forge: "Forge", neoforge: "NeoForge" };
    const MODDED = ["fabric", "forge", "neoforge"];

    function set(select, value) {
      if (!value) return;
      if (![...select.options].some((o) => o.value === value)) select.append(el("option", { value }, value));
      select.value = value;
    }
    async function builds() {
      const on = MODDED.includes(kind.value);
      $("[data-build]", bring).hidden = !on;
      build.replaceChildren(el("option", { value: "" }, "Recommended"));
      if (!on || !mc.value) return;
      await fill(build, { kind: kind.value, mc: mc.value }, "Recommended");
      if (kind.value === about.preset && mc.value === about.version) set(build, about.loader_version);
    }
    async function versions() {
      await fill(mc, { kind: kind.value });
      if (about.version && [...mc.options].some((o) => o.value === about.version)) mc.value = about.version;
      else if (about.version) { mc.prepend(el("option", { value: "" }, `Choose (it was ${about.version})`)); mc.value = ""; }
      else { mc.prepend(el("option", { value: "" }, "Choose a version")); mc.value = ""; }
      await builds();
    }
    async function show(info) {
      about = info.found;
      const bedrock = about.preset === "bedrock";
      const when = info.backup && new Date(info.backup.at * 1000).toLocaleString([], { dateStyle: "medium", timeStyle: "short" });
      $("b", found).textContent = when ? `${info.name}, ${when}` : info.name;
      $("span.soft", found).textContent = `${NAMED[about.preset]}${about.version ? ` ${about.version}` : ""}, ${bytes(about.size)} unpacked`;
      $("[data-notes]", found).replaceChildren(...about.notes.map((n) => el("div", { class: "note" }, icon("circle-alert"), el("span", {}, n))));
      $(".cols", found).hidden = $("[data-guess]", found).hidden = bedrock;
      kind.disabled = mc.disabled = build.disabled = bedrock;
      kind.value = bedrock ? "vanilla" : about.preset;
      only(found);
      const disk = form.disk_gb, need = Math.ceil(about.size / 2 ** 30 + 1);
      if (disk && Number(disk.value) < need) { disk.value = need; disk.dispatchEvent(new Event("input")); }
      if (!bedrock) await versions();
    }
    function again() { round++; fetching = false; id.value = file.value = ""; about = null; only(pickBox); }
    file.addEventListener("change", async () => {
      const f = file.files[0], mine = ++round;
      if (!f) return;
      const text = $("span", sending), bar = $(".bar i", sending), began = Date.now();
      const say = (got) => {
        text.textContent = `Uploading ${f.name}: ${progress(got, f.size, began)}`;
        bar.style.width = `${100 * got / f.size}%`;
      };
      say(0); only(sending);
      try {
        const body = new FormData();
        body.append("name", f.name); body.append("size", f.size);
        const up = await api("/api/imports", { method: "POST", body }), url = `/api/imports/${up.id}`;
        for (let got = 0; got < f.size;) {
          ({ got } = await piece(`${url}?at=${got}`, f.slice(got, got + up.piece)));
          if (mine !== round) return;
          say(got);
        }
        text.textContent = "Looking at what is in it…";
        const info = await api(url, { method: "POST" });
        if (mine !== round) return;
        id.value = up.id;
        await show(info);
      } catch (e) { if (mine === round) { toast(e.message, true); again(); } }
    });
    $$("button", bring).forEach((b) => b.addEventListener("click", again));
    kind.addEventListener("change", versions);
    mc.addEventListener("change", builds);
    window.addEventListener("beforeunload", (ev) => { if (!sending.hidden && !fetching) ev.preventDefault(); });
    // the form came back with a message and the file is still there, or a backup is on its way here
    async function resume() {
      const mine = ++round, url = `/api/imports/${id.value}`;
      try {
        for (;;) {
          let info = await api(url);
          if (mine !== round) return;
          if (info.error) throw new Error(info.error);
          if (info.ready && !info.found) info = await api(url, { method: "POST" });
          if (mine !== round) return;
          if (info.found) { fetching = false; return show(info); }
          if (!info.backup) return again();
          fetching = true;
          $("span", sending).textContent = `Getting the backup of ${info.backup.name}: ${bytes(info.got)} of ${bytes(info.size)}`;
          $(".bar i", sending).style.width = `${100 * info.got / info.size}%`;
          only(sending);
          await new Promise((r) => setTimeout(r, 700));
        }
      } catch (e) { if (mine === round) { toast(e.message, true); again(); } }
    }
    if (id.value) resume();
    form.addEventListener("submit", (ev) => {
      if (val("kind") !== "import" || (id.value && (about?.preset === "bedrock" || mc.value))) return;
      ev.preventDefault();
      toast(!sending.hidden ? fetching ? "Wait until the backup is here." : "Wait until the upload is done." : id.value ? "Choose the Minecraft version." : "Choose the .zip with your server first.", true);
    });
  }
  form.addEventListener("submit", (ev) => {
    if (val("kind") === "modpack" && packs.source() !== "upload" && !packs.project.value) {
      ev.preventDefault();
      toast("Pick a modpack first.", true);
    }
  });
  sync();

  // sizes: presets, which hosters fit, and the Paper hint
  const size = ["vcpus", "ram_gb", "disk_gb"].map((n) => form.querySelector(`[name="${n}"]`));
  let custom = false;
  function fit() {
    const slider = $("[name=sizing]:checked", form)?.value === "slider", least = slider && $("[data-list=ram] > .step", form);
    const together = least && $("[name=pick]:checked", form).value === "together";
    const [cpu, ram, disk] = (least ? [$(together ? "[name=step_cpu]" : "[name=cpu_n]", form), ...["ram", "disk"].map((n) => $(`[name=step_${n}]`, least))] : size).map((i) => Number(i?.value));
    const presets = $$("[data-size]"), same = !custom && presets.find((b) => b.dataset.size === `${cpu},${ram},${disk}`);
    presets.forEach((b) => b.setAttribute("aria-pressed", b === (same || presets.at(-1))));      // the last one is Custom
    $$("[data-free]").forEach((c) => {
      const [t, r, d] = c.dataset.free.split(",").map(Number), ok = cpu <= t && ram <= r && disk <= d;
      const input = $("input", c);
      $("[data-fit]", c).textContent = ok ? "" : slider ? "Not enough room for the first step" : "Not enough room for this size";
      if (input.type === "radio") { input.disabled = !ok; if (!ok) input.checked = false; }
    });
    const radios = $$("[data-free] input[type=radio]");
    if (radios.length && !radios.some((i) => i.checked)) { const first = radios.find((i) => !i.disabled); if (first) first.checked = true; }
    const hint = $("#paper-hint");
    if (hint) hint.hidden = !(val("kind") === "paper" && (cpu < 4 || ram < 12));
  }
  if (size.every(Boolean)) {                 // a slider for customers only has two of them
    size.forEach((i) => i.addEventListener("input", () => { custom = true; fit(); }));
    $$("[data-size]").forEach((b) => b.addEventListener("click", () => {
      custom = !b.dataset.size;
      if (custom) size[0].select();
      else b.dataset.size.split(",").forEach((v, i) => { size[i].value = v; });
      fit();
    }));
    $$("[name=kind]", pick).forEach((r) => r.addEventListener("change", fit));
    if ($("[data-steps]", form)) ["input", "change"].forEach((n) => form.addEventListener(n, fit));
    fit();
  }
}

/* ---- hosters: reload when the picture changes, unless a dialog is open ---- */
if ($("[data-hosters]")) every(5000, async () => {
  if ($("dialog[open]")) return;
  const html = await (await fetch(location.href)).text();
  const next = new DOMParser().parseFromString(html, "text/html");
  $$("[data-refresh]").forEach((n) => {
    const fresh = next.getElementById(n.id);
    if (fresh) n.replaceWith(fresh);
  });
});

/* ---- plans where customers pick the size ----
   data-sizer: {steps: [{ram, disk, cpu: [[threads, cents, in stock], ...]}, ...], apart} */
const dollars = (cents) => cents ? `$${(cents / 100).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}` : "Free";
const threads = (n) => `${n} CPU thread${n === 1 ? "" : "s"}`;
function sizer(box) {
  const area = box.closest("[data-size-preview], form"), [ram, cpu] = $$("input[type=range]", box);
  const [ramGb, vcpus, price] = ["ram_gb", "vcpus", "price"].map((n) => $(`[name=${n}]`, box));
  const show = (name, text) => $$(`[data-size-${name}]`, area).forEach((n) => { n.textContent = text; });
  let data;
  function marks(range, words, out) {
    const last = words.length - 1, holder = range.closest(".slide").querySelector(".marks");
    const room = Math.max(2, Math.floor((holder.clientWidth || 600) / 52)), every = Math.max(1, Math.ceil(last / room));
    holder.replaceChildren(...words.flatMap((word, i) => i !== last && (i % every || last - i < every && i) ? [] : [el("button", {
      type: "button", tabindex: "-1", style: `left:${last ? 100 * i / last : 0}%`, "data-on": i === Number(range.value), "data-out": out(i),
      onclick: () => { range.value = i; draw(); } }, word)]));
    range.style.setProperty("--at", `${last ? 100 * range.value / last : 0}%`);
  }
  function draw() {
    const step = data.steps[ram.value], [n, cents, ok] = step.cpu[data.apart ? cpu.value : 0];
    ramGb.value = step.ram; vcpus.value = n; price.value = cents;
    marks(ram, data.steps.map((s) => `${s.ram} GB`), (i) => !data.steps[i].cpu.some((c) => c[2] && (!data.apart || c[0] === n)));
    if (data.apart) marks(cpu, step.cpu.map((c) => String(c[0])), (i) => !step.cpu[i][2]);
    show("ram", `${step.ram} GB RAM`); show("cpu", threads(n)); show("disk", `${step.disk} GB disk`); show("cost", dollars(cents));
    $$("[data-size-price]", area).forEach((p) => p.replaceChildren(dollars(cents), ...(cents ? [" ", el("small", {}, box.dataset.monthly)] : [])));
    $$("[data-size-paid]", area).forEach((p) => { p.hidden = !cents; });
    ram.setAttribute("aria-valuetext", `${step.ram} GB of RAM, ${threads(n)}, ${dollars(cents)}`);
    cpu.setAttribute("aria-valuetext", `${threads(n)}, ${dollars(cents)}`);
    $$("[data-size-go]", area).forEach((b) => {
      b.disabled = !ok;
      b.textContent = !ok ? "Out of stock" : b.dataset.sizeGo !== "order" ? b.dataset.sizeGo : !cents ? "Create server"
        : `Order for ${dollars(cents)}${box.dataset.monthly === "a month" ? " a month" : ""}`;
    });
  }
  /** Other steps. Stays on the size it shows, or else takes the first that is in stock. */
  function use(next) {
    data = next;
    const at = data.steps.findIndex((s) => String(s.ram) === ramGb.value), nth = (s) => s.cpu.findIndex((c) => String(c[0]) === vcpus.value);
    const kept = at >= 0 && nth(data.steps[at]) >= 0, free = Math.max(0, data.steps.findIndex((s) => s.cpu.some((c) => c[2])));
    ram.max = data.steps.length - 1;
    cpu.max = data.steps[0].cpu.length - 1;
    ram.value = kept ? at : free;
    cpu.value = kept ? nth(data.steps[at]) : Math.max(0, data.steps[free].cpu.findIndex((c) => c[2]));
    cpu.closest(".slide").hidden = !data.apart;
    draw();
  }
  [ram, cpu].forEach((r) => r.addEventListener("input", draw));
  let width = 0;
  new ResizeObserver(() => { if (data && box.clientWidth !== width) { width = box.clientWidth; draw(); } }).observe(box);
  box.use = use;
  const given = JSON.parse(box.dataset.sizer);
  if (given.steps) use(given);
}
$$("[data-sizer]").forEach(sizer);

const stepForm = $("[data-steps]");
if (stepForm) {
  const form = stepForm.closest("form"), preview = $("[data-sizer]", stepForm);
  const picked = (name) => $(`[name=${name}]:checked`, form).value;
  const cents = (text) => Math.round(Number(text.trim().replace(",", ".")) * 100) || 0;
  const rows = (kind) => $$(`[data-list=${kind}] > .step`, stepForm).map((row) => ({ row, get: (n) => $(`[name=${n}]`, row).value }));
  // the preview's own fields are not part of the plan
  $$("input", preview).forEach((i) => i.removeAttribute("name"));
  function update() {
    const apart = picked("pick") === "apart", rate = picked("pricing") === "rate";
    const [base, perRam, perCpu] = ["base", "per_ram", "per_cpu"].map((n) => cents(form[n].value));
    const cpus = rows("cpu").map(({ row, get }) => {
      const n = Number(get("cpu_n")), cost = rate ? n * perCpu : cents(get("cpu_price"));
      $("output", row).textContent = `+ $${(cost / 100).toFixed(2)}`;
      return [n, cost, 1];
    }).filter(([n]) => n > 0).sort((a, b) => a[0] - b[0]);
    const steps = rows("ram").map(({ row, get }) => {
      const ram = Number(get("step_ram")), n = Number(get("step_cpu")), own = rate ? base + ram * perRam : cents(get("step_price"));
      const all = apart ? cpus.map(([c, cost]) => [c, own + cost, 1]) : [[n, own + (rate ? n * perCpu : 0), 1]];
      $("output", row).textContent = apart ? `$${(own / 100).toFixed(2)}` : dollars(all[0][1]);
      return { ram, disk: Number(get("step_disk")), cpu: all };
    }).filter((s) => s.ram > 0 && s.cpu.length).sort((a, b) => a.ram - b.ram);
    $("[data-plan-name]", stepForm).textContent = form.elements.name.value || "Your plan";
    preview.closest("[data-size-preview]").parentElement.hidden = !steps.length;
    if (steps.length) preview.use({ apart, steps });
  }
  const changed = () => form.dispatchEvent(new Event("change"));        // shows the right columns in new rows, and updates
  function add(kind, values) {
    const list = $(`[data-list=${kind}]`, stepForm), template = $("template", list), row = template.content.firstElementChild.cloneNode(true);
    for (const [name, value] of Object.entries(values)) $(`[name=${name}]`, row).value = value;
    template.before(row);
    return row;
  }
  stepForm.addEventListener("click", (ev) => {
    if (ev.target.closest("[data-drop]")) ev.target.closest(".step").remove();
    else if (ev.target.closest("[data-add]")) {
      const kind = ev.target.closest("[data-list]").dataset.list, last = rows(kind).at(-1)?.row;
      $("input", add(kind, Object.fromEntries((last ? $$("input", last) : []).map((i) => [i.name, i.value])))).select();
    } else return;
    changed();
  });
  form.addEventListener("input", update);
  form.addEventListener("change", update);
  $$("[data-fill]").forEach((fill) => fill.addEventListener("submit", (ev) => {
    const kind = fill.dataset.fill, get = (n) => Number(fill.elements[n].value), all = [];
    for (let n = get("from"); n <= get("to") && all.length <= 64; n += get("by")) all.push(n);
    if (!all.length || all.length > 64) { ev.preventDefault(); toast(all.length ? "A slider can have 64 steps at most." : "“To” has to be larger than “From”.", true); return; }
    const [base, perRam, perCpu] = ["base", "per_ram", "per_cpu"].map((n) => cents(form[n].value)), apart = picked("pick") === "apart";
    rows(kind).forEach(({ row }) => row.remove());
    all.forEach((n) => {
      const cpu = Math.max(1, Math.round(n / (kind === "ram" ? get("ratio") : 1))), price = (c) => (c / 100).toFixed(2);
      if (kind === "cpu") add(kind, { cpu_n: n, cpu_price: price(n * perCpu) });
      else add(kind, { step_ram: n, step_cpu: cpu, step_disk: Math.max(1, Math.round(n * get("disk"))), step_price: price(base + n * perRam + (apart ? 0 : cpu * perCpu)) });
    });
    changed();
  }));
  update();
}

/* ---- parts of a form that only apply to some choices ----
   data-when="name=a b" shows for those values, "name!" when a box is not ticked */
$$("[data-conditional]").forEach((form) => {
  const sync = () => {
    $$("[data-when]", form).forEach((n) => {
      const [, name, not, values] = n.dataset.when.match(/^(\w+)(!)?=?(.*)$/);
      const chosen = $(`[name="${name}"]:checked`, form);
      // "everything else" isn't offered for Bedrock, so a tick left there doesn't count
      const show = not ? !chosen || chosen.closest("fieldset").hidden : !!chosen && values.split(" ").includes(chosen.value);
      n.hidden = !show;
      if (n.tagName === "FIELDSET") n.disabled = !show;
    });
    const kind = $("[name=kind]:checked", form)?.value, target = $("[data-placeholder]", form);
    if (kind && target) target.placeholder = JSON.parse(target.dataset.placeholder)[kind];
  };
  form.addEventListener("change", () => { sync(); sync(); });
  sync(); sync();
});
$$("[data-all]").forEach((box) => box.addEventListener("change", () => {
  $$(`[name="${box.dataset.all}"]:not(:disabled)`).forEach((i) => { i.checked = box.checked; });
}));

/* ---- address patterns: show what a server would get ---- */
const patterns = $("[data-patterns]");
if (patterns) {
  const sample = { random_id: "k7m2xq", name: "my-server", id: "12", owner: "alex", group: "friends" };
  let last = patterns.join_pattern;
  $$("[data-preview]", patterns).forEach((note) => {
    const input = patterns[note.dataset.preview], idle = note.textContent;
    const draw = () => {
      const text = input.value.trim();
      note.textContent = text ? `For example ${text.replace(/\{(\w+)\}/g, (all, t) => sample[t] ?? all)}` : idle;
    };
    input.addEventListener("input", draw);
    input.addEventListener("focus", () => { last = input; });
    draw();
  });
  $$("[data-token]", patterns).forEach((b) => b.addEventListener("click", () => {
    const at = last.selectionStart ?? last.value.length;
    last.setRangeText(b.dataset.token, at, last.selectionEnd ?? at, "end");
    last.focus();
    last.dispatchEvent(new Event("input"));
  }));
}

/* ---- how routes and ports are doing ---- */
if ($("[data-routing]")) {
  let before = null;
  every(6000, async () => {
    const { routes, ports } = await api("/admin/routing/status");
    for (const [id, r] of Object.entries(routes)) {
      const cell = $(`[data-route="${id}"] [data-check]`);
      if (!cell) continue;
      const s = el("span", { class: "status", "data-tone": r.tone }, el("i", { class: "dot" }), el("span", {}, r.label));
      cell.replaceChildren(s, ...(r.detail ? [el("small", { class: "faint small", style: "display:block" }, r.detail)] : []));
    }
    const now = JSON.stringify(ports.map((p) => [p.name, p.label, p.detail]));
    if (before !== null && now !== before && !$("dialog[open]")) {
      const next = new DOMParser().parseFromString(await (await fetch(location.href)).text(), "text/html");
      $("#ports").replaceWith(next.getElementById("ports"));
    }
    before = now;
  });
}

/* ---- what an admin may use ---- */
$$("[data-limits]").forEach((box) => {
  const all = $("[name=lim_all]", box);
  box.addEventListener("input", (ev) => {
    if (ev.target === all) {
      if (!all.checked) return;
      $$("input[type=number]", box).forEach((n) => { n.value = 0; });
      $$("input[type=checkbox]", box).forEach((n) => { n.checked = true; });
      return;
    }
    // Any other change means it is no longer simply everything.
    if (all) all.checked = false;
    if (ev.target.type === "number" && ev.target.value > 0) {
      const row = ev.target.closest(".limit");
      if (row) $("input[type=checkbox]", row).checked = true;
    }
  });
});

// Everything: there is nothing left to choose.
$$("[name=everything]").forEach((all) => {
  const sync = () => $$("[data-perms], [data-limits], [data-actions]", all.form).forEach((n) => {
    n.hidden = all.checked;
    (n.matches("fieldset") ? n : $("fieldset", n)).disabled = all.checked;
  });
  all.addEventListener("change", sync);
  sync();
});

$$("[data-group]").forEach((select) => {
  const sync = () => $$("[data-alone]", select.closest("form")).forEach((n) => { n.hidden = select.value !== "0"; });
  select.addEventListener("change", sync);
  sync();
});

/* ---- updating mchoster ---- */
const updating = $("#update-run[data-state=working]");
if (updating) {
  const text = $("[data-text]", updating);
  let away = 0;
  setInterval(async () => {
    let run;
    try {
      const resp = await fetch("/api/update");
      if (!resp.ok) throw new Error();
      ({ run } = await resp.json());
      away = 0;
    } catch {                     // expected: the site itself restarts at the end
      text.textContent = ++away < 90 ? "The site is restarting. This page continues by itself."
        : "The site hasn't come back yet. On its machine, run ./mchoster-site status.";
      return;
    }
    if (run.state !== "working") return location.reload();
    text.textContent = run.text;
    for (const [id, step] of Object.entries(run.steps)) {
      const row = $(`[data-machine="${id}"]`);
      if (row) {
        $("[data-step]", row).textContent = step.text;
        $(".status", row).dataset.tone = { done: "ok", working: "busy", failed: "bad" }[step.state] || "off";
      }
    }
  }, 2000);
}

/* ---- another captcha ---- */
$("[data-new-captcha]")?.addEventListener("click", async (ev) => {
  const button = ev.currentTarget, box = button.closest(".captcha");
  button.disabled = true;
  try {
    const next = await api("/api/captcha");
    $("img", box).src = next.image;
    $("[name=captcha_code]", box).value = next.code;
    $("[name=captcha]", box).value = "";
    $("[name=captcha]", box).focus();
  } catch (exc) { toast(exc.message, true); }
  button.disabled = false;
});
