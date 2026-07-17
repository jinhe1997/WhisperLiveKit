// Unified desktop app for the meeting-translation system (ui-ux-spec §1, §2, §4).
// Two modes in ONE app, switched at runtime with Ctrl+Alt+M:
//
//   personal : frameless, transparent, always-on-top subtitle OVERLAY that also
//              records (the viewer's ?controls=1 strip lets you pick the audio
//              source and start/stop). LiveCaptions-style, floats over Zoom.
//   host     : normal window showing the full control console (/console) --
//              source, start/stop, status, QR share, transcript export.
//
// Global hotkeys (frameless personal mode has no menu bar):
//   Ctrl+Alt+M   switch personal <-> host
//   Ctrl+Alt+T   toggle always-on-top     Ctrl+Alt+C   toggle click-through
//   Ctrl+Alt+Up/Down   opacity            Ctrl+Alt+R   reload   Ctrl+Alt+Q   quit
//   drag the text to move (overlay); drag edges to resize
//
//   cd electron && npm install && npm start

const { app, BrowserWindow, globalShortcut, ipcMain } = require("electron");
const path = require("path");

const BASE = process.env.WLK_BASE || "http://localhost:8000";
const URLS = {
  personal: process.env.WLK_URL ||
    `${BASE}/view?capture=1&overlay=1&controls=1&showOriginal=0&fontScale=1.1`,
  host: `${BASE}/console`,
};

let win;
let mode = "personal";
let clickThrough = false;

function waitingPage(msg) {
  const html = `<!DOCTYPE html><html><body style="margin:0;height:100vh;display:flex;
    align-items:center;justify-content:center;font-family:'Segoe UI',system-ui,'Microsoft JhengHei',sans-serif">
    <div style="background:#0b0d10ee;border:1px solid #232a34;border-radius:14px;padding:22px 26px;
      color:#8b95a5;text-align:center;max-width:90vw">
      <div style="font-size:18px;color:#f4f6fb;margin-bottom:10px">${msg}</div>
      <div style="font-size:12px;line-height:1.7;opacity:.85">重試中… 請先啟動伺服器:<br>
      <code style="color:#4f9dff">py -3 -m whisperlivekit.basic_server --backend faster-whisper --lan auto --broadcast-languages zh-TW,ja,en --pcm-input</code>
      <br><br>Ctrl+Alt+M 切換模式 · Ctrl+Alt+T 置頂 · Ctrl+Alt+C 穿透 · Ctrl+Alt+↑↓ 透明度 · Ctrl+Alt+Q 離開</div>
    </div></body></html>`;
  return "data:text/html;charset=utf-8," + encodeURIComponent(html);
}

function load() {
  if (win) win.loadURL(URLS[mode]).catch(() => {});
}

function createWindow() {
  const personal = mode === "personal";
  win = new BrowserWindow({
    width: personal ? 640 : 900,
    height: personal ? 260 : 720,
    minWidth: 300, minHeight: 120,
    frame: !personal,
    transparent: personal,
    hasShadow: !personal,
    alwaysOnTop: personal,
    resizable: true,
    backgroundColor: personal ? "#00000000" : "#0b0d10",
    title: "即時字幕 · Live subtitles",
    webPreferences: { preload: path.join(__dirname, "preload.js") },
  });
  if (personal) win.setAlwaysOnTop(true, "screen-saver");

  win.webContents.on("did-finish-load", () => {
    if (mode === "personal") {
      win.webContents.insertCSS(
        "html,body{-webkit-app-region:drag} " +
        "select,a,button,input,option,#ctrlbar,header{-webkit-app-region:no-drag}"
      ).catch(() => {});
    }
  });
  win.webContents.on("did-fail-load", () => {
    win.loadURL(waitingPage("等待伺服器… Waiting for server"));
    setTimeout(load, 2000);
  });

  load();
  win.on("closed", () => { win = null; });
}

function switchMode() {
  mode = mode === "personal" ? "host" : "personal";
  clickThrough = false;
  const old = win;
  createWindow();                 // new window exists before destroying the old
  if (old) { old.removeAllListeners("closed"); old.destroy(); }
}

function registerShortcuts() {
  const opac = (d) => win && win.setOpacity(Math.min(1, Math.max(0.2, win.getOpacity() + d)));
  globalShortcut.register("CommandOrControl+Alt+M", switchMode);
  globalShortcut.register("CommandOrControl+Alt+T", () => {
    if (win) win.setAlwaysOnTop(!win.isAlwaysOnTop(), "screen-saver");
  });
  globalShortcut.register("CommandOrControl+Alt+C", () => {
    if (!win) return;
    clickThrough = !clickThrough;
    win.setIgnoreMouseEvents(clickThrough, { forward: true });
  });
  globalShortcut.register("CommandOrControl+Alt+Up", () => opac(0.1));
  globalShortcut.register("CommandOrControl+Alt+Down", () => opac(-0.1));
  globalShortcut.register("CommandOrControl+Alt+R", () => load());
  globalShortcut.register("CommandOrControl+Alt+Q", () => app.quit());
}

app.whenReady().then(() => {
  createWindow();
  registerShortcuts();
  ipcMain.on("set-opacity", (_e, v) => {
    if (win) win.setOpacity(Math.min(1, Math.max(0.2, Number(v) || 1)));
  });
  ipcMain.on("switch-mode", () => switchMode());
});
app.on("activate", () => { if (!win) createWindow(); });
app.on("will-quit", () => globalShortcut.unregisterAll());
app.on("window-all-closed", () => app.quit());
