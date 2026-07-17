// Always-on-top desktop subtitle window for the meeting-translation system
// (ui-ux-spec §2.2 personal mode: resizable / movable / pin-on-top overlay).
//
// It loads the personal viewer (auto-captures this machine's system audio and
// shows subtitles) from a running WhisperLiveKit server. If the server is not
// up yet it shows a waiting page and retries.
//
//   cd electron && npm install && npm start
//   WLK_URL=http://host:8000/view?capture=1  npm start   # custom server/URL

const { app, BrowserWindow, Menu } = require("electron");

const URL = process.env.WLK_URL ||
  "http://localhost:8000/view?capture=1&showOriginal=1&fontScale=1.1";

let win;

function waitingPage(msg) {
  const html = `<!DOCTYPE html><html><body style="margin:0;background:#0b0d10;
    color:#8b95a5;font-family:'Segoe UI',system-ui,'Microsoft JhengHei',sans-serif;
    display:flex;align-items:center;justify-content:center;height:100vh;text-align:center">
    <div style="padding:20px">
      <div style="font-size:19px;margin-bottom:12px;color:#f4f6fb">${msg}</div>
      <div style="font-size:12px;opacity:.75;line-height:1.6">重試中… 請先啟動伺服器:<br>
      <code style="color:#4f9dff">py -3 -m whisperlivekit.basic_server --backend faster-whisper
      --lan auto --broadcast-languages zh-TW,ja,en --pcm-input</code></div>
    </div></body></html>`;
  return "data:text/html;charset=utf-8," + encodeURIComponent(html);
}

function load() {
  if (win) win.loadURL(URL).catch(() => {});
}

function createWindow() {
  win = new BrowserWindow({
    width: 620,
    height: 300,
    minWidth: 320,
    minHeight: 140,
    alwaysOnTop: true,
    resizable: true,
    backgroundColor: "#0b0d10",
    title: "即時字幕 · Live subtitles",
  });
  // stay above full-screen apps / most windows
  win.setAlwaysOnTop(true, "screen-saver");

  win.webContents.on("did-fail-load", () => {
    win.loadURL(waitingPage("等待伺服器… Waiting for server"));
    setTimeout(load, 2000);
  });

  load();
  buildMenu();
  win.on("closed", () => { win = null; });
}

function buildMenu() {
  const zoom = (d) => {
    const z = Math.min(3, Math.max(0.4, win.webContents.getZoomFactor() + d));
    win.webContents.setZoomFactor(z);
  };
  const opac = (d) => win.setOpacity(Math.min(1, Math.max(0.25, win.getOpacity() + d)));
  const template = [{
    label: "字幕 Subtitles",
    submenu: [
      { label: "永遠置頂 Always on top", type: "checkbox", checked: true,
        accelerator: "CmdOrCtrl+T",
        click: (mi) => win.setAlwaysOnTop(mi.checked, "screen-saver") },
      { label: "重新載入 Reload", accelerator: "CmdOrCtrl+R", click: load },
      { type: "separator" },
      { label: "字放大 Zoom in", accelerator: "CmdOrCtrl+=", click: () => zoom(0.1) },
      { label: "字縮小 Zoom out", accelerator: "CmdOrCtrl+-", click: () => zoom(-0.1) },
      { label: "更透明 More transparent", accelerator: "CmdOrCtrl+Down", click: () => opac(-0.1) },
      { label: "更不透明 More opaque", accelerator: "CmdOrCtrl+Up", click: () => opac(0.1) },
      { type: "separator" },
      { label: "離開 Quit", accelerator: "CmdOrCtrl+Q", click: () => app.quit() },
    ],
  }];
  Menu.setApplicationMenu(Menu.buildFromTemplate(template));
}

app.whenReady().then(createWindow);
app.on("activate", () => { if (!win) createWindow(); });
app.on("window-all-closed", () => app.quit());
