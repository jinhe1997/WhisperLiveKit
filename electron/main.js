// Floating, transparent, always-on-top subtitle overlay (LiveCaptions-style) for
// the meeting-translation system (ui-ux-spec §2.2 personal mode).
//
// The window is frameless + transparent so subtitles float over Zoom/anything.
// It loads the personal viewer (auto-captures this machine's audio) in overlay
// mode. Frameless windows have no menu bar, so controls are GLOBAL HOTKEYS:
//
//   Ctrl+Alt+T   toggle always-on-top
//   Ctrl+Alt+C   toggle click-through (let clicks pass to the app below)
//   Ctrl+Alt+↑/↓ more / less opaque
//   Ctrl+Alt+R   reload      Ctrl+Alt+Q   quit
//   drag the text to move · drag edges to resize (turn click-through OFF first)
//
//   cd electron && npm install && npm start
//   WLK_URL=http://host:8000/view?...  npm start   # custom server/URL

const { app, BrowserWindow, globalShortcut } = require("electron");

const URL = process.env.WLK_URL ||
  "http://localhost:8000/view?capture=1&overlay=1&showOriginal=0&fontScale=1.1";

let win;
let clickThrough = false;

function waitingPage(msg) {
  const html = `<!DOCTYPE html><html><body style="margin:0;height:100vh;display:flex;
    align-items:center;justify-content:center;font-family:'Segoe UI',system-ui,'Microsoft JhengHei',sans-serif">
    <div style="background:#0b0d10ee;border:1px solid #232a34;border-radius:14px;padding:22px 26px;
      color:#8b95a5;text-align:center;max-width:90vw">
      <div style="font-size:18px;color:#f4f6fb;margin-bottom:10px">${msg}</div>
      <div style="font-size:12px;line-height:1.7;opacity:.85">重試中… 請先啟動伺服器:<br>
      <code style="color:#4f9dff">py -3 -m whisperlivekit.basic_server --backend faster-whisper --lan auto --broadcast-languages zh-TW,ja,en --pcm-input</code>
      <br><br>熱鍵:Ctrl+Alt+T 置頂 · Ctrl+Alt+C 點擊穿透 · Ctrl+Alt+↑↓ 透明度 · Ctrl+Alt+Q 離開</div>
    </div></body></html>`;
  return "data:text/html;charset=utf-8," + encodeURIComponent(html);
}

function load() {
  if (win) win.loadURL(URL).catch(() => {});
}

function createWindow() {
  win = new BrowserWindow({
    width: 640, height: 260, minWidth: 300, minHeight: 110,
    frame: false, transparent: true, hasShadow: false,
    alwaysOnTop: true, resizable: true, skipTaskbar: false,
    backgroundColor: "#00000000",
    title: "即時字幕 · Live subtitles",
  });
  win.setAlwaysOnTop(true, "screen-saver");

  // Drag the whole window by the subtitle text; keep controls clickable.
  win.webContents.on("did-finish-load", () => {
    win.webContents.insertCSS(
      "html,body{-webkit-app-region:drag} " +
      "select,a,button,input,option{-webkit-app-region:no-drag}"
    ).catch(() => {});
  });
  win.webContents.on("did-fail-load", () => {
    win.loadURL(waitingPage("等待伺服器… Waiting for server"));
    setTimeout(load, 2000);
  });

  load();
  win.on("closed", () => { win = null; });
}

function registerShortcuts() {
  const opac = (d) => win && win.setOpacity(Math.min(1, Math.max(0.2, win.getOpacity() + d)));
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

app.whenReady().then(() => { createWindow(); registerShortcuts(); });
app.on("activate", () => { if (!win) createWindow(); });
app.on("will-quit", () => globalShortcut.unregisterAll());
app.on("window-all-closed", () => app.quit());
