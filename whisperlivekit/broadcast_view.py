"""Self-contained viewer page for the broadcast hub (spec.md §6 前端).

A single dark-themed page with a live, auto-scrolling subtitle feed. It connects
read-only to ``/live`` and renders each line. Design notes:

- **No flicker**: each line is a persistent DOM node, updated in place (text
  only). Only genuinely new lines get created (and animate once). We never
  rebuild the whole feed, which is what caused the flashing.
- **Language modes**: pick one language, or "全部 / All" to show every language
  stacked at once -- for screen-sharing to a mixed-language meeting.
- Every line carries all languages, so switching is instant and client-side.
"""
from __future__ import annotations

import json
from typing import List

LANGUAGE_LABELS = {
    "zh-TW": "繁體中文",
    "zh-Hant": "繁體中文",
    "zh-CN": "简体中文",
    "ja": "日本語",
    "en": "English",
    "ko": "한국어",
    "fr": "Français",
    "de": "Deutsch",
    "es": "Español",
}


def _label(code: str) -> str:
    return LANGUAGE_LABELS.get(code, code)


def get_broadcast_view_html(languages: List[str]) -> str:
    opts = "".join(f'<option value="{c}">{_label(c)}</option>' for c in languages)
    opts += '<option value="__all__">全部 / All</option>'
    pairs = [{"code": c, "label": _label(c)} for c in languages]
    return (
        _TEMPLATE
        .replace("__OPTIONS__", opts)
        .replace("__LANGS__", json.dumps(pairs, ensure_ascii=False))
    )


_TEMPLATE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Live subtitles</title>
<style>
  :root { color-scheme: dark; --bg:#0b0d10; --fg:#f4f6fb; --dim:#8b95a5;
          --card:#12161c; --line:#1c222b; --accent:#4f9dff; }
  * { box-sizing: border-box; }
  html, body { margin: 0; height: 100%; }
  body { background: var(--bg); color: var(--fg);
    font-family: "Segoe UI", system-ui, -apple-system, "Noto Sans CJK TC",
                 "Microsoft JhengHei", sans-serif;
    display: flex; flex-direction: column; }
  header { display: flex; align-items: center; gap: 14px; padding: 12px 22px;
    border-bottom: 1px solid var(--line); background: #0e1116; flex: 0 0 auto; }
  header .title { font-weight: 700; letter-spacing: .06em; opacity: .85; }
  #status { font-size: 13px; color: var(--dim); }
  #status.live { color: #34d399; }
  .spacer { flex: 1; }
  header label { color: var(--dim); font-size: 13px; }
  select { background: #161b22; color: var(--fg); border: 1px solid #30363d;
    border-radius: 9px; padding: 8px 12px; font-size: 15px; }
  #feed { flex: 1; overflow-y: auto; padding: 26px 6vw 42vh; scroll-behavior: smooth; }
  .line { padding: 10px 0 16px; border-bottom: 1px solid transparent; }
  .line.enter { animation: rise .28s ease both; }
  .spk { font-size: calc(13px * var(--fs, 1)); font-weight: 700; letter-spacing: .02em; margin-bottom: 2px; }
  .spk:empty { display: none; }
  body.overlay .spk { text-shadow: 0 1px 2px #000, 0 0 4px #000; }
  .line.over { display: none !important; }   /* beyond the "lines" limit */
  @keyframes rise { from { opacity: 0; transform: translateY(8px); } to { opacity: 1; } }
  /* single-language mode */
  .tr { font-size: calc(clamp(26px, 3.6vw, 46px) * var(--fs, 1)); line-height: 1.28; font-weight: 650; }
  /* all-languages mode */
  .langs { display: none; }
  .lrow { display: flex; gap: 12px; align-items: baseline; margin: 2px 0; }
  .llabel { flex: 0 0 5.5em; text-align: right; color: var(--accent); opacity: .8;
    font-size: 14px; font-weight: 600; padding-top: .35em; }
  .ltext { flex: 1; font-size: calc(clamp(20px, 2.4vw, 32px) * var(--fs, 1)); line-height: 1.3; font-weight: 550; }
  .tr.pending, .ltext.pending { color: var(--dim); font-style: italic; }
  .orig { font-size: clamp(13px, 1.25vw, 17px); color: var(--dim); margin-top: 6px; }
  body.no-orig .orig { display: none; }
  body[data-mode="all"] .tr { display: none; }
  body[data-mode="all"] .langs { display: block; }
  /* ?layout=columns : show the languages side by side (projection split-screen) */
  body[data-layout="columns"][data-mode="all"] .langs { display: flex; gap: clamp(16px, 3vw, 40px); }
  body[data-layout="columns"] .lrow { flex-direction: column; align-items: stretch; flex: 1; gap: 3px; }
  body[data-layout="columns"] .llabel { text-align: left; flex: none; padding-top: 0; }
  #preview { color: var(--dim); font-style: italic; opacity: .75; padding-top: 10px; }
  #preview:empty { display: none; }
  #preview .plabel { color: var(--accent); opacity: .6; font-size: 12px; margin-right: 8px;
    text-transform: uppercase; font-style: normal; }
  .empty { color: var(--dim); font-size: 18px; padding: 46px 0; }
  /* overlay mode (Electron floating window): transparent, readable over anything */
  body.overlay { background: transparent; }
  body.overlay header { display: none; }
  body.overlay #feed { padding: 12px 18px 30vh; }
  body.overlay .tr, body.overlay .ltext, body.overlay .orig, body.overlay #preview {
    text-shadow: 0 1px 2px #000, 0 0 5px #000, 0 0 2px #000; }
  body.overlay .orig { color: #d3dae4; }
  /* ?controls=1 : capture control strip (personal mode = view + record) */
  #ctrlbar { position: fixed; top: 0; left: 0; right: 0; display: none; gap: 8px;
    align-items: center; padding: 8px 12px; background: #0e1116ee; border-bottom: 1px solid var(--line);
    z-index: 10; transition: opacity .2s; }
  body.show-ctrl #ctrlbar { display: flex; }
  body.show-ctrl #feed { padding-top: 60px; }
  body.overlay.show-ctrl #ctrlbar { opacity: 0; }          /* overlay: reveal on hover */
  body.overlay.show-ctrl:hover #ctrlbar { opacity: 1; }
  #ctrlbar select { padding: 6px 8px; font-size: 13px; min-width: 140px; }
  #ctrlbar button { padding: 6px 12px; font-size: 13px; border-radius: 8px; border: 0; cursor: pointer; }
  #cstart { background: var(--accent); color: #04122b; } #cstop { background: #2a313c; color: var(--fg); }
  #cdot { width: 9px; height: 9px; border-radius: 50%; background: #4b5563; display: inline-block; }
  #cdot.on { background: #34d399; box-shadow: 0 0 7px #34d399; }
  /* settings panel (gear) -- font size, opacity, backing, language, layout */
  #gear { position: fixed; top: 8px; right: 12px; z-index: 20; cursor: pointer;
    font-size: 20px; background: none; border: 0; color: var(--fg); opacity: .55; }
  #gear:hover { opacity: 1; }
  body.overlay #gear { opacity: 0; }
  body.overlay:hover #gear { opacity: .7; }
  body.show-ctrl #gear { display: none; }   /* use the gear inside the control bar */
  #settings { position: fixed; top: 42px; right: 12px; z-index: 20; display: none; width: 244px;
    background: #12161cf7; border: 1px solid var(--line); border-radius: 12px; padding: 12px 16px 16px;
    box-shadow: 0 10px 34px #000a; }
  #settings.open { display: block; }
  #settings label { display: block; font-size: 13px; color: var(--dim); margin: 11px 0 4px; }
  #settings input[type=range] { width: 100%; }
  #settings select { width: 100%; padding: 6px 8px; background: #161b22; color: var(--fg);
    border: 1px solid #30363d; border-radius: 8px; }
  #settings .chk { display: flex; align-items: center; gap: 8px; margin-top: 12px; color: var(--fg); }
</style>
</head>
<body data-mode="single" data-lang="">
  <div id="ctrlbar">
    <span id="cdot"></span>
    <select id="cmode"><option value="system">系統 System</option><option value="process">程式 Process</option></select>
    <select id="csrc"></select>
    <button id="cstart">▶ 開始</button>
    <button id="cstop">■ 停止</button>
    <button id="cswitch" title="切換到主持台 (Ctrl+Alt+M)" style="display:none;margin-left:auto">⇄ 主持</button>
    <button id="cgear" title="設定 Settings" style="background:none;border:0;color:var(--fg);font-size:18px;cursor:pointer;opacity:.75">⚙</button>
  </div>
  <button id="gear" title="設定 Settings">⚙</button>
  <div id="settings">
    <label>字級 Font <span id="fsval"></span></label>
    <input type="range" id="set-fs" min="0.6" max="2.4" step="0.1" value="1">
    <label>背景不透明 Background <span id="bgval"></span></label>
    <input type="range" id="set-bg" min="0" max="1" step="0.05" value="0.5">
    <label>顯示行數 Lines <span id="lnval"></span></label>
    <input type="range" id="set-lines" min="1" max="15" step="1" value="15">
    <label id="oplabel">整體透明 Whole window <span id="opval"></span></label>
    <input type="range" id="set-op" min="0.3" max="1" step="0.05" value="1">
    <label>語言 Language</label>
    <select id="set-lang"></select>
    <label>版面 Layout</label>
    <select id="set-layout"><option value="rows">堆疊 Rows</option><option value="columns">並排 Columns</option></select>
    <label class="chk"><input type="checkbox" id="set-orig"> 顯示原文 Show original</label>
  </div>
  <header>
    <span class="title">LIVE 字幕</span>
    <span id="status">connecting…</span>
    <span class="spacer"></span>
    <label for="lang">顯示</label>
    <select id="lang">__OPTIONS__</select>
  </header>
  <main id="feed"><div class="empty" id="empty">等待字幕… (Waiting for audio)</div></main>
<script>
const LANGS = __LANGS__;
const feed = document.getElementById("feed");
const statusEl = document.getElementById("status");
const langSel = document.getElementById("lang");
const emptyEl = document.getElementById("empty");

const order = [];               // line ids in arrival order
const data = new Map();         // id -> last message
const els = new Map();          // id -> line element
let previewEl = null;

// URL params for big-screen / projection presets (ui-ux-spec §3.3):
//   ?lang=zh-TW  ?mode=all  ?showOriginal=0  ?fontScale=1.4
const params = new URLSearchParams(location.search);
if (params.get("mode") === "all") { document.body.dataset.mode = "all"; langSel.value = "__all__"; }
else if (params.get("lang")) { document.body.dataset.lang = params.get("lang"); langSel.value = params.get("lang"); }
else if (LANGS.length) { document.body.dataset.lang = LANGS[0].code; langSel.value = LANGS[0].code; }
if (params.get("showOriginal") === "0") document.body.classList.add("no-orig");
if (params.get("layout")) document.body.dataset.layout = params.get("layout");
if (params.get("overlay") === "1") document.body.classList.add("overlay");
// personal mode: ?capture=1 auto-starts system capture on this machine (open & watch)
if (params.get("capture") === "1") {
  fetch("/api/capture/start", {method:"POST"}).catch(() => {});
  window.addEventListener("pagehide", () => { try { navigator.sendBeacon("/api/capture/stop"); } catch (e) {} });
}
// ?controls=1 : capture control strip (personal mode also records)
if (params.get("controls") === "1") {
  document.body.classList.add("show-ctrl");
  const cmode = document.getElementById("cmode"), csrc = document.getElementById("csrc");
  async function loadSrc() {
    const path = cmode.value === "process" ? "/api/processes" : "/api/devices";
    try {
      const items = await (await fetch(path)).json();
      csrc.innerHTML = (Array.isArray(items) ? items : []).map(d => cmode.value === "process"
        ? `<option value="${d.pid}">${d.name} (${d.memory_mb}MB)</option>`
        : `<option value="${d.index}"${d.default ? " selected" : ""}>${d.name}</option>`).join("");
    } catch (e) {}
  }
  cmode.addEventListener("change", loadSrc);
  document.getElementById("cstart").onclick = () => {
    const qs = cmode.value === "process" ? `mode=process&pid=${encodeURIComponent(csrc.value)}`
                                         : `mode=system&device=${encodeURIComponent(csrc.value)}`;
    fetch(`/api/capture/start?${qs}`, {method:"POST"}).catch(() => {});
  };
  document.getElementById("cstop").onclick = () => fetch("/api/capture/stop", {method:"POST"}).catch(() => {});
  setInterval(async () => {
    try { const s = await (await fetch("/api/status")).json();
      document.getElementById("cdot").className = s.capturing ? "on" : ""; } catch (e) {}
  }, 1000);
  const sw = document.getElementById("cswitch");
  if (sw && window.overlayAPI && window.overlayAPI.switchMode) {
    sw.style.display = ""; sw.onclick = () => window.overlayAPI.switchMode();
  }
  loadSrc();
}
const _fs = parseFloat(params.get("fontScale"));
if (_fs > 0) document.body.style.setProperty("--fs", _fs);

langSel.addEventListener("change", () => {
  if (langSel.value === "__all__") document.body.dataset.mode = "all";
  else { document.body.dataset.mode = "single"; document.body.dataset.lang = langSel.value; }
  for (const id of order) renderLine(id);   // in-place, no rebuild
  limitLines();
});

function makeLineEl(id) {
  const div = document.createElement("div");
  div.className = "line enter";
  const spk = document.createElement("div"); spk.className = "spk";
  div.appendChild(spk);
  const tr = document.createElement("div"); tr.className = "tr";
  const langs = document.createElement("div"); langs.className = "langs";
  for (const L of LANGS) {
    const row = document.createElement("div"); row.className = "lrow"; row.dataset.lang = L.code;
    const lab = document.createElement("span"); lab.className = "llabel"; lab.textContent = L.label;
    const txt = document.createElement("span"); txt.className = "ltext";
    row.appendChild(lab); row.appendChild(txt); langs.appendChild(row);
  }
  const orig = document.createElement("div"); orig.className = "orig";
  div.appendChild(tr); div.appendChild(langs); div.appendChild(orig);
  div.addEventListener("animationend", () => div.classList.remove("enter"), { once: true });
  return div;
}

function renderLine(id) {
  const el = els.get(id), msg = data.get(id);
  if (!el || !msg) return;
  const trs = msg.translations || {};
  const src = msg.detected_language;   // source language: its own slot == the original
  const lang = document.body.dataset.lang;
  const mode = document.body.dataset.mode;
  // single-language: the translation, or the original only if this IS the source
  // language. Otherwise leave it blank -- no "…" placeholder.
  const single = el.querySelector(".tr");
  const singleText = (trs[lang] || "").trim() || (lang === src ? (msg.original || "") : "");
  single.textContent = singleText;
  // all-languages: each row shows its translation (or the original for the source
  // row); pending rows stay blank, never a placeholder or another language.
  let anyMulti = false;
  for (const row of el.querySelectorAll(".lrow")) {
    const L = row.dataset.lang, span = row.querySelector(".ltext");
    const t = (trs[L] || "").trim() || (L === src ? (msg.original || "") : "");
    span.textContent = t;
    if (t) anyMulti = true;
  }
  el.querySelector(".orig").textContent = msg.original || "";
  // speaker label (named speakers, e.g. from Zoom captions), stable color per name
  const spk = el.querySelector(".spk");
  const name = typeof msg.speaker === "string" ? msg.speaker : "";
  spk.textContent = name;
  if (name) spk.style.color = speakerColor(name);
  // Hide a line until it has something to show, so the previous translated line
  // stays as the last visible content (no "…" flicker; LiveCaptions-style).
  const hasContent = mode === "all" ? anyMulti : !!singleText;
  el.dataset.has = hasContent ? "1" : "0";
  el.style.display = hasContent ? "" : "none";
}

const SPK_COLORS = ["#4f9dff", "#f59e0b", "#34d399", "#f472b6", "#a78bfa", "#22d3ee", "#fb7185", "#facc15"];
function speakerColor(name) {
  let h = 0;
  for (const ch of name) h = (h * 31 + ch.codePointAt(0)) >>> 0;
  return SPK_COLORS[h % SPK_COLORS.length];
}

let maxLines = 15;
function limitLines() {
  const vis = order.map((id) => els.get(id)).filter((el) => el && el.dataset.has === "1");
  const cut = vis.length - maxLines;
  vis.forEach((el, i) => el.classList.toggle("over", i < cut));
}

function upsertLine(msg) {
  if (emptyEl) { emptyEl.remove(); }
  const atBottom = feed.scrollHeight - feed.scrollTop - feed.clientHeight < 160;
  if (!els.has(msg.id)) {
    const el = makeLineEl(msg.id);
    els.set(msg.id, el); order.push(msg.id);
    if (previewEl) feed.insertBefore(el, previewEl); else feed.appendChild(el);
  }
  data.set(msg.id, msg);
  renderLine(msg.id);
  limitLines();
  if (atBottom) feed.scrollTop = feed.scrollHeight;
}

function setPreview(msg) {
  const atBottom = feed.scrollHeight - feed.scrollTop - feed.clientHeight < 160;
  if (!previewEl) { previewEl = document.createElement("div"); previewEl.id = "preview"; feed.appendChild(previewEl); }
  const text = (msg.original || "").trim();
  if (!text) { previewEl.textContent = ""; return; }
  previewEl.innerHTML = '<span class="plabel">' + (msg.detected_language || "…") + '</span>';
  previewEl.appendChild(document.createTextNode(text));
  if (atBottom) feed.scrollTop = feed.scrollHeight;
}

function connect() {
  const proto = location.protocol === "https:" ? "wss" : "ws";
  const ws = new WebSocket(`${proto}://${location.host}/live`);
  ws.onopen = () => { statusEl.textContent = "● live"; statusEl.className = "live"; };
  ws.onclose = () => { statusEl.textContent = "reconnecting…"; statusEl.className = ""; setTimeout(connect, 1500); };
  ws.onerror = () => ws.close();
  ws.onmessage = (ev) => {
    let msg; try { msg = JSON.parse(ev.data); } catch { return; }
    if (msg.type === "line") upsertLine(msg);
    else if (msg.type === "preview") setPreview(msg);
  };
}
// settings panel: font size, window opacity (Electron), backing, language, layout, bilingual
(function initSettings() {
  const $s = (id) => document.getElementById(id);
  const toggle = () => $s("settings").classList.toggle("open");
  $s("gear").onclick = toggle;
  if ($s("cgear")) $s("cgear").onclick = toggle;
  const SET = JSON.parse(localStorage.getItem("wlk-settings") || "{}");
  const save = () => localStorage.setItem("wlk-settings", JSON.stringify(SET));
  const fs = (v) => { document.body.style.setProperty("--fs", v); $s("fsval").textContent = (+v).toFixed(1) + "x"; $s("set-fs").value = v; };
  const op = (v) => { $s("opval").textContent = Math.round(v * 100) + "%"; $s("set-op").value = v; if (window.overlayAPI) window.overlayAPI.setOpacity(parseFloat(v)); };
  const bg = (v) => { feed.style.background = v > 0 ? `rgba(11,13,16,${v})` : ""; $s("bgval").textContent = Math.round(v * 100) + "%"; $s("set-bg").value = v; };
  const overlayMode = document.body.classList.contains("overlay");
  fs(SET.fs ?? (parseFloat(params.get("fontScale")) || 1));
  op(SET.op ?? 1);
  bg(SET.bg ?? (overlayMode ? 0.5 : 0));   // overlay: readable semi-opaque bar by default (adjustable)
  const ln = (v) => { maxLines = parseInt(v) || 15; $s("lnval").textContent = maxLines >= 15 ? "全部" : maxLines; $s("set-lines").value = v; limitLines(); };
  ln(SET.lines ?? (overlayMode ? 3 : 15));
  $s("set-fs").oninput = (e) => { SET.fs = e.target.value; fs(SET.fs); save(); };
  $s("set-op").oninput = (e) => { SET.op = e.target.value; op(SET.op); save(); };
  $s("set-bg").oninput = (e) => { SET.bg = e.target.value; bg(SET.bg); save(); };
  $s("set-lines").oninput = (e) => { SET.lines = e.target.value; ln(SET.lines); save(); };
  if (!window.overlayAPI) { $s("oplabel").style.display = "none"; $s("set-op").style.display = "none"; }
  const sl = $s("set-lang");
  sl.innerHTML = langSel.innerHTML; sl.value = langSel.value;
  sl.onchange = () => { langSel.value = sl.value; langSel.dispatchEvent(new Event("change")); };
  langSel.addEventListener("change", () => { sl.value = langSel.value; });
  const layout = $s("set-layout");
  if (SET.layout) document.body.dataset.layout = SET.layout;
  layout.value = document.body.dataset.layout || "rows";
  layout.onchange = () => { document.body.dataset.layout = layout.value; SET.layout = layout.value; save(); };
  const orig = $s("set-orig");
  if (SET.orig === false) document.body.classList.add("no-orig");
  orig.checked = !document.body.classList.contains("no-orig");
  orig.onchange = () => { document.body.classList.toggle("no-orig", !orig.checked); SET.orig = orig.checked; save(); };
})();
connect();
</script>
</body>
</html>
"""
