// Exposes a tiny API to the viewer page so the in-page settings panel can
// control the real Electron window opacity (the "window transparency" slider).
const { contextBridge, ipcRenderer } = require("electron");

contextBridge.exposeInMainWorld("overlayAPI", {
  setOpacity: (v) => ipcRenderer.send("set-opacity", v),
  switchMode: () => ipcRenderer.send("switch-mode"),
});
