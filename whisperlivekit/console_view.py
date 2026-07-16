"""Host console page (ui-ux-spec §3.1): start/stop capture, pick audio source,
watch the audio-level meter and status, and open the viewer pages -- all from the
browser, no terminal. Separate from the viewer output (/view)."""
from __future__ import annotations


def get_console_html() -> str:
    return _TEMPLATE


def get_landing_html() -> str:
    return _LANDING


_LANDING = r"""<!DOCTYPE html>
<html lang="zh-Hant">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>即時會議翻譯字幕</title>
<style>
  :root { color-scheme: dark; }
  body { margin:0; min-height:100vh; background:#0b0d10; color:#f4f6fb;
    font-family:"Segoe UI",system-ui,"Noto Sans CJK TC","Microsoft JhengHei",sans-serif;
    display:flex; align-items:center; justify-content:center; }
  main { max-width:760px; padding:32px; text-align:center; }
  h1 { font-weight:700; letter-spacing:.03em; margin-bottom:6px; }
  .lead { color:#8b95a5; margin-bottom:30px; }
  .cards { display:flex; gap:20px; flex-wrap:wrap; justify-content:center; }
  a.c { flex:1 1 260px; text-decoration:none; color:inherit; background:#12161c;
    border:1px solid #232a34; border-radius:16px; padding:26px 22px; transition:border-color .15s, transform .15s; }
  a.c:hover { border-color:#4f9dff; transform:translateY(-2px); }
  a.c .i { font-size:34px; }
  a.c h2 { margin:10px 0 8px; }
  a.c p { color:#8b95a5; font-size:14px; line-height:1.5; margin:0; }
  .foot { margin-top:28px; color:#5a6472; font-size:13px; }
  .foot a { color:#8b95a5; }
</style>
</head>
<body>
<main>
  <h1>即時會議翻譯字幕</h1>
  <div class="lead">Real-time meeting translation subtitles</div>
  <div class="cards">
    <a class="c" href="/view?capture=1&showOriginal=1">
      <div class="i">🙋</div><h2>個人使用</h2>
      <p>聽不懂?開了就看——自動擷取這台的系統聲音,選一個語言即時顯示字幕。</p>
    </a>
    <a class="c" href="/console">
      <div class="i">🎛️</div><h2>主持分享</h2>
      <p>擷取會議聲音 → 翻譯 → 廣播給參會者。開始/停止、選音源、看狀態都在網頁上。</p>
    </a>
    <a class="c" href="/view" target="_blank">
      <div class="i">💬</div><h2>觀看字幕</h2>
      <p>參會者即時看字幕,右上角各自選語言,或「全部」三語同框投影。</p>
    </a>
  </div>
  <div class="foot"><a href="/mic">個人麥克風測試</a> · <a href="/health">/health</a></div>
</main>
</body>
</html>
"""

_TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-Hant">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>主持控制台 · Console</title>
<style>
  :root { color-scheme: dark; --bg:#0b0d10; --fg:#f4f6fb; --dim:#8b95a5;
          --card:#12161c; --line:#232a34; --accent:#4f9dff; --good:#34d399; --bad:#f87171; }
  * { box-sizing: border-box; }
  body { margin:0; background:var(--bg); color:var(--fg); min-height:100vh;
    font-family:"Segoe UI",system-ui,-apple-system,"Noto Sans CJK TC","Microsoft JhengHei",sans-serif; }
  header { padding:16px 26px; border-bottom:1px solid var(--line); display:flex; align-items:center; gap:12px; }
  header .t { font-weight:700; letter-spacing:.04em; }
  header .sub { color:var(--dim); font-size:13px; }
  main { max-width:820px; margin:0 auto; padding:26px 22px 60px; display:flex; flex-direction:column; gap:18px; }
  .card { background:var(--card); border:1px solid var(--line); border-radius:14px; padding:18px 20px; }
  .card h2 { margin:0 0 14px; font-size:14px; letter-spacing:.06em; text-transform:uppercase; color:var(--dim); }
  .row { display:flex; align-items:center; gap:12px; flex-wrap:wrap; }
  select { background:#161b22; color:var(--fg); border:1px solid #30363d; border-radius:9px;
    padding:10px 12px; font-size:15px; min-width:280px; flex:1; }
  button { border:0; border-radius:10px; padding:11px 20px; font-size:15px; font-weight:600; cursor:pointer; }
  #start { background:var(--accent); color:#04122b; }
  #stop  { background:#2a313c; color:var(--fg); }
  button:disabled { opacity:.4; cursor:default; }
  .meter { height:14px; background:#0d1014; border:1px solid var(--line); border-radius:8px; overflow:hidden; margin-top:14px; }
  .meter > div { height:100%; width:0%; background:linear-gradient(90deg,#34d399,#facc15,#f87171); transition:width .12s linear; }
  .status { display:flex; gap:26px; flex-wrap:wrap; font-size:15px; }
  .status b { color:var(--dim); font-weight:500; margin-right:6px; }
  .dot { display:inline-block; width:10px; height:10px; border-radius:50%; background:#4b5563; margin-right:7px; vertical-align:middle; }
  .dot.on { background:var(--good); box-shadow:0 0 8px var(--good); }
  .err { color:var(--bad); font-size:14px; margin-top:8px; min-height:1.2em; }
  a.link { color:var(--accent); text-decoration:none; border:1px solid var(--line); border-radius:10px;
    padding:10px 16px; display:inline-block; }
  a.link:hover { border-color:var(--accent); }
  #feed { max-height:240px; overflow-y:auto; font-size:15px; }
  #feed .ln { padding:7px 0; border-bottom:1px solid var(--line); }
  #feed .o { color:var(--dim); font-size:13px; }
  .hint { color:var(--dim); font-size:13px; }
  .modelab { font-size:14px; cursor:pointer; margin-right:14px; }
  .modelab input { vertical-align:middle; margin-right:5px; }
</style>
</head>
<body>
  <header><span class="t">主持控制台</span><span class="sub">Host Console · 開始擷取後把 /view 投影或分享給參會者</span></header>
  <main>
    <div class="card">
      <h2>音訊來源 Audio source</h2>
      <div class="row" style="margin-bottom:12px">
        <label class="modelab"><input type="radio" name="mode" value="system" checked> 整個系統 System</label>
        <label class="modelab"><input type="radio" name="mode" value="process"> 指定程式 Process(只抓一個,如 Zoom)</label>
      </div>
      <div class="row">
        <select id="dev"></select>
        <select id="proc" style="display:none"></select>
        <button id="refresh" title="重新整理清單">↻</button>
        <button id="start">▶ 開始</button>
        <button id="stop" disabled>■ 停止</button>
      </div>
      <div class="meter"><div id="bar"></div></div>
      <div class="hint" style="margin-top:8px">先播放會議聲音,音量條有動 = 收到音訊(靜音時錄不到)。「指定程式」只抓該程式(含子程序)的聲音,不混系統雜音。</div>
      <div class="err" id="err"></div>
    </div>
    <div class="card">
      <h2>狀態 Status</h2>
      <div class="status">
        <span><span class="dot" id="dot"></span><span id="cap">idle</span></span>
        <span><b>裝置</b><span id="dname">—</span></span>
        <span><b>觀看者</b><span id="viewers">0</span></span>
        <span><b>語言</b><span id="langs">—</span></span>
      </div>
    </div>
    <div class="card">
      <h2>分享 Share</h2>
      <div class="row" style="align-items:flex-start; gap:20px">
        <img id="qr" width="150" height="150" alt="QR" style="background:#fff;border-radius:8px;padding:4px" />
        <div style="flex:1">
          <div class="hint" style="margin:0 0 6px">手機掃碼開觀看頁,各自選語言:</div>
          <div id="viewurl" style="font-size:15px;margin-bottom:14px;word-break:break-all">—</div>
          <div class="row">
            <a class="link" href="/view" target="_blank">開啟觀看頁</a>
            <a class="link" href="/view?mode=all&layout=columns&showOriginal=0&fontScale=1.3" target="_blank">大螢幕 (三語同框)</a>
          </div>
        </div>
      </div>
    </div>
    <div class="card">
      <h2>會議紀錄 Transcript</h2>
      <div class="row">
        <a class="link" href="/api/transcript?format=txt" target="_blank">下載 TXT</a>
        <a class="link" href="/api/transcript?format=json" target="_blank">下載 JSON</a>
        <a class="link" href="/api/transcript?format=srt&lang=zh-TW" target="_blank">下載 SRT (繁中)</a>
        <button id="reset">清除紀錄 (新會議)</button>
      </div>
      <div class="hint" style="margin-top:8px">下載這場會議完整逐字稿(原文 + 多語譯文)。目前 <span id="tcount">0</span> 句。</div>
    </div>
    <div class="card">
      <h2>即時確認 Live check</h2>
      <div id="feed"><div class="hint">開始擷取後,最新字幕會顯示在這裡供你確認品質。</div></div>
    </div>
  </main>
<script>
const $ = (id) => document.getElementById(id);
function mode() { return document.querySelector('input[name=mode]:checked').value; }
async function loadDevices() {
  try {
    const devs = await (await fetch("/api/devices")).json();
    $("dev").innerHTML = (Array.isArray(devs) ? devs : []).map(d =>
      `<option value="${d.index}"${d.default ? " selected" : ""}>${d.name} [${d.rate}Hz]</option>`).join("")
      || '<option value="">(找不到 loopback 裝置)</option>';
  } catch (e) { $("err").textContent = "讀取裝置失敗: " + e; }
}
async function loadProcesses() {
  try {
    const ps = await (await fetch("/api/processes")).json();
    $("proc").innerHTML = (Array.isArray(ps) ? ps : []).map(p =>
      `<option value="${p.pid}">${p.name} — pid ${p.pid} (${p.memory_mb}MB)</option>`).join("")
      || '<option value="">(需安裝 psutil / proc-tap)</option>';
  } catch (e) { $("err").textContent = "讀取程式清單失敗: " + e; }
}
function applyMode() {
  const m = mode();
  $("dev").style.display = m === "system" ? "" : "none";
  $("proc").style.display = m === "process" ? "" : "none";
  if (m === "process") loadProcesses(); else loadDevices();
}
document.querySelectorAll('input[name=mode]').forEach(r => r.addEventListener("change", applyMode));
async function start() {
  $("err").textContent = "";
  const qs = mode() === "process"
    ? `mode=process&pid=${encodeURIComponent($("proc").value)}`
    : `mode=system&device=${encodeURIComponent($("dev").value)}`;
  try { await fetch(`/api/capture/start?${qs}`, {method:"POST"}); }
  catch (e) { $("err").textContent = "啟動失敗: " + e; }
}
async function stop() {
  try { await fetch("/api/capture/stop", {method:"POST"}); } catch (e) {}
}
$("refresh").onclick = applyMode;
$("start").onclick = start;
$("stop").onclick = stop;
if ($("reset")) $("reset").onclick = async () => {
  if (confirm("清除目前會議紀錄?")) await fetch("/api/transcript/reset", {method:"POST"});
};

async function poll() {
  try {
    const s = await (await fetch("/api/status")).json();
    $("bar").style.width = Math.min(100, Math.round((s.level||0)*140)) + "%";
    $("dot").className = "dot" + (s.capturing ? " on" : "");
    $("cap").textContent = s.capturing ? "擷取中 capturing" : "idle";
    $("dname").textContent = s.device_name || "—";
    $("viewers").textContent = s.viewers ?? 0;
    $("langs").textContent = (s.languages||[]).join(" / ") || "—";
    $("err").textContent = s.error || "";
    $("start").disabled = s.capturing;
    $("stop").disabled = !s.capturing;
    if ($("tcount")) $("tcount").textContent = s.transcript_lines ?? 0;
    if (s.view_url && $("viewurl")) {
      $("viewurl").textContent = s.view_url;
      const q = "/api/qr?data=" + encodeURIComponent(s.view_url);
      if ($("qr").getAttribute("src") !== q) $("qr").setAttribute("src", q);
    }
  } catch (e) {}
}
setInterval(poll, 500); poll();

// live check feed (read-only)
const seen = new Map();
function connectLive() {
  const proto = location.protocol === "https:" ? "wss" : "ws";
  const ws = new WebSocket(`${proto}://${location.host}/live`);
  ws.onmessage = (ev) => {
    let m; try { m = JSON.parse(ev.data); } catch { return; }
    if (m.type !== "line") return;
    const feed = $("feed");
    if (!seen.size) feed.innerHTML = "";
    let el = seen.get(m.id);
    if (!el) { el = document.createElement("div"); el.className = "ln"; feed.appendChild(el); seen.set(m.id, el);
               feed.scrollTop = feed.scrollHeight; }
    const zh = (m.translations && (m.translations["zh-TW"]||m.translations["zh-Hant"])) || "";
    el.innerHTML = `<div>${zh || "…"}</div><div class="o">${m.original||""}</div>`;
  };
  ws.onclose = () => setTimeout(connectLive, 1500);
  ws.onerror = () => ws.close();
}
connectLive();
applyMode();
</script>
</body>
</html>
"""
