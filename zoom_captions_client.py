"""Feed Zoom's own live captions into the subtitle server (no local ASR).

Reads Zoom's caption window ("CaptionWindow", class ZConfCCRecieveWndExClass)
via Windows UI Automation and POSTs each new/updated caption line to
``/api/caption``; the server translates it and fans it out to /view and the
overlay exactly like ASR output.

Prereqs: in Zoom turn on captions (CC / 顯示字幕), caption language = the
speakers' language (e.g. Japanese). ``pip install uiautomation psutil``.

    py -3 zoom_captions_client.py [--server http://localhost:8000] [--token T]
"""
import argparse
import difflib
import json
import time
import urllib.request
import uuid

import psutil
import uiautomation as auto

CAPTION_CLASS = "ZConfCCRecieveWndExClass"


def find_caption_window():
    zoom_pids = {p.pid for p in psutil.process_iter(["name"])
                 if "zoom" in (p.info["name"] or "").lower()}
    for w in auto.GetRootControl().GetChildren():
        if w.ProcessId in zoom_pids and w.ClassName == CAPTION_CLASS:
            return w
    return None


def read_items(win):
    """Return [(speaker or None, text)] in display order."""
    items = []
    for c, _depth in auto.WalkControl(win, maxDepth=6):
        if c.ControlTypeName != "ListItemControl":
            continue
        speaker, text = None, None
        for sub, _ in auto.WalkControl(c, maxDepth=4):
            if sub.ControlTypeName == "TextControl" and speaker is None:
                speaker = (sub.Name or "").strip() or None
            elif sub.ControlTypeName == "EditControl" and text is None:
                text = (sub.Name or "").strip() or None
        if text is None:  # fall back to "Speaker, text" item name
            name = (c.Name or "").strip()
            if speaker and name.startswith(speaker + ","):
                text = name[len(speaker) + 1:].strip()
            else:
                text = name
        if text and (not items or items[-1] != (speaker, text)):
            items.append((speaker, text))
    return items


_TRAIL = " 　。、，,.!?！？…・"


def same_line(a: str, b: str) -> bool:
    """Is b a grown/corrected version of caption line a? Zoom appends a
    provisional "。" and then keeps growing the line ("あと。" -> "あと八…"),
    so compare without trailing punctuation."""
    a, b = a.rstrip(_TRAIL).casefold(), b.rstrip(_TRAIL).casefold()
    if not a or not b:
        return False
    if a == b or b.startswith(a) or a.startswith(b):
        return True
    n = min(len(a), len(b), 30)
    return n >= 4 and difflib.SequenceMatcher(None, a[:n], b[:n]).ratio() >= 0.6


def post(server, token, payload):
    req = urllib.request.Request(
        server.rstrip("/") + "/api/caption", data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json",
                 **({"Authorization": f"Bearer {token}"} if token else {})})
    urllib.request.urlopen(req, timeout=5).read()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--server", default="http://localhost:8000")
    ap.add_argument("--token", default=None)
    ap.add_argument("--interval", type=float, default=0.5)
    args = ap.parse_args()
    auto.SetGlobalSearchTimeout(1)

    tracked = []  # recent [id, speaker, text], oldest first
    warned = False
    while True:
        try:
            win = find_caption_window()
            if win is None:
                if not warned:
                    print("Zoom caption window not found -- turn on captions (CC) in Zoom. Waiting...")
                    warned = True
                time.sleep(2)
                continue
            if warned:
                print("Zoom captions found, streaming.")
                warned = False
            # Zoom shows the name only on the first item of a speaker's run, so an
            # unnamed item inherits the previous item's speaker -- unless it is the
            # top item, whose named predecessor has scrolled away. Match lines by
            # text (not speaker) so such items keep the speaker we already know.
            last_speaker = None
            for speaker, text in read_items(win):
                speaker = speaker or last_speaker
                match = next((t for t in reversed(tracked[-10:])
                              if same_line(t[2], text) and (not speaker or not t[1] or t[1] == speaker)),
                             None)
                if match is None:
                    match = [uuid.uuid4().hex[:12], speaker, ""]
                    tracked.append(match)
                    del tracked[:-50]
                elif speaker and not match[1]:
                    match[1] = speaker
                last_speaker = match[1]
                if match[2] != text:
                    match[2] = text
                    post(args.server, args.token, {"id": match[0], "speaker": match[1], "text": text})
                    print(f"[{match[1]}] {text}")
        except KeyboardInterrupt:
            return
        except Exception as e:  # Zoom UI churn / server restart: keep going
            print("warn:", e)
            time.sleep(1)
        time.sleep(args.interval)


if __name__ == "__main__":
    main()
