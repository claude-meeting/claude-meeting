"""Do not disturb: while it is on, no notification pops up and no sound plays, system notices included (recording
started or stopped, call audio lost, notes paused, meeting notes ready...). Only the categories the user ticked
as exceptions still go out. What would have been notified still reaches the live notes; a serious problem shows
silently in status.json `problems` (top of the menu and of the live-notes window) for a while instead, and a
"meeting notes ready" is kept and shown once do not disturb ends, however long that takes (several: one notice).

[notify] dnd_mode:
  "auto"    everything is off while one of the situations in dnd_auto_when holds, and back to normal when it ends:
              "sharing"     the screen is shared in a call app or a browser
              "presenting"  Keynote or PowerPoint plays a full-screen slide show
              "room"        a room-mode meeting is being recorded, and ROOM_GRACE_SECS after it and its tail
                            (`busy()`: its transcript draining, an analysis or an answer still being written; the
                            tail counts TAIL_MAX_SECS after the recording ended at most)
            dnd_auto_allow: the categories still notified meanwhile. The manual switch means nothing here (its
            file is removed).
  "manual"  a switch in the menu and in the live-notes window (state/dnd-on); dnd_manual_allow: the categories
            still notified while it is on.

Sharing and presenting come from <screen capture folder>/sharing.json, written every few seconds by
bin/screen-capture (src/screen-capture.swift), which has the Screen Recording permission that window titles need.
So they are only seen during a recording whose screen is captured (in bin/autopilot.py: [screen] enabled and [asr]
live, as the capture starts with the live transcript's session), and after it while a share seen as it ended goes on
(the screen alone is watched then, `--sharing-watch`). A file older than STALE_SECS says nothing (the
capture stopped or hangs); a share seen less than STICKY_SECS ago still counts then, so a capture that misses a few
writes does not turn do not disturb off in the middle of a share. Right after a recording of ours begins, notices
are held until its capture's first file is there (at most FIRST_READING_SECS), unless `capture()` says no capture is
coming for it ("none": no live transcript, no session in time, or its job exited); "coming" or "running" keep the
hold. The caller works that out once per pass, outside the lock (asking launchd can take seconds).

The "notes ready" notices kept for do not disturb to end are kept in `queue_file` too, so an engine restart (after a
settings change) does not drop them; notices held for the first look at the screen are not (they are moments old).

Thread-safe: notices come from the main loop and from the instant-answer threads.
"""
import json
import threading
import time
from pathlib import Path

import speakers

CONTENT = ("heard_name", "explain", "mention", "my_todo", "question_to_me", "decision", "deadline", "risk",
           "other_todo")
# Categories of the engine's own notices (autopilot.notify(..., category=...)):
#   recording  started, stopped, consent reminder, mode switched, call audio back, recording device changed
#   problem    recording or stop failed, call audio lost, notes paused, live transcription stopped, no screen
#              permission, a Minutes job failed, a meeting file missing
#   done       the meeting notes are ready
SYSTEM = ("recording", "problem", "done")
CATEGORIES = CONTENT + SYSTEM
SITUATIONS = ("sharing", "presenting", "room")
MODES = ("auto", "manual")
STALE_SECS = 10          # sharing.json is written every ~3 s; older means the capture is gone or stuck
STICKY_SECS = 30         # a share seen this recently still counts while the file is stale
FIRST_READING_SECS = 20  # notices of a new recording wait at most this long for its first sharing.json
HOLD_SECS = 900          # a problem not notified stays in status.json `problems` this long
ROOM_GRACE_SECS = 30     # a room meeting's own "recording stopped" notice still counts as the room's
TAIL_MAX_SECS = 300      # its tail (busy()) keeps the room on this long after the recording ended, at most: a hung
                         # transcriber, or a pid used again, must not keep do not disturb on for good


def valid_item(item):
    """A queued notice as notify() makes it (a file on disk can hold anything)."""
    if not isinstance(item, dict):
        return False
    at, kind, category = item.get("at"), item.get("kind"), item.get("category")
    return (isinstance(at, (int, float)) and not isinstance(at, bool)
            and isinstance(item.get("title"), str) and isinstance(item.get("text"), str)
            and isinstance(item.get("sound", ""), str)
            and (kind in CONTENT if kind is not None else category in SYSTEM))


def _names(value, allowed):
    """The known names in a config list (anything else, or a list that is not one, is dropped)."""
    if not isinstance(value, (list, tuple)):
        return set()
    return {v for v in value if v in allowed}


class DoNotDisturb:
    def __init__(self, cfg, switch_file, capture_dir=lambda: None, mode=lambda: "", clock=time,
                 capture=lambda: "running", queue_file=None, busy=lambda: False):
        n = cfg.get("notify", {}) if isinstance(cfg, dict) else {}
        self.mode = n.get("dnd_mode", "auto") if n.get("dnd_mode", "auto") in MODES else "auto"
        self.auto_when = _names(n.get("dnd_auto_when", list(SITUATIONS)), SITUATIONS)
        self.allow = {"auto": _names(n.get("dnd_auto_allow", []), CATEGORIES),
                      "manual": _names(n.get("dnd_manual_allow", []), CATEGORIES)}
        self.switch_file = Path(switch_file)
        self.capture_dir = capture_dir        # the current (or last) recording's screen capture folder
        self.recording_mode = mode            # "call" / "room" of the current (or last) recording
        self.clock = clock
        self.capture = capture                # "running", "coming" or "none": a capture for the new recording
        self.queue_file = Path(queue_file) if queue_file else None
        self.lock = threading.RLock()
        self.recording_at = None              # last time a recording was known to run
        self.ended_at = None                  # when the last recording ended, or its tail (busy()) was last seen
        self.stopped_at = None                # when the last recording itself ended (the tail's cap counts from it)
        self.busy = busy                      # its last notices may still come (transcript draining, answers)
        self.active = False                   # a recording runs (as the main loop last said)
        self.kind = ""                        # recording_mode() while it ran: what an ended recording was
        self.started_at = None                # a recording began then: its first sharing.json is awaited
        self.held = []                        # [(when, text)]: problems not notified
        self.queue = []                       # notices waiting (for the first reading, or for the end of dnd)
        self._read = (None, None, {})         # (path, (mtime_ns, size), data): sharing.json parsed once per change
        self._sticky = None                   # (situation, at, detail) of the last fresh reading of a share
        if self.queue_file:
            try:
                kept = json.loads(self.queue_file.read_text())
                self.queue = [i for i in kept if valid_item(i) and i.get("category") == "done"] \
                    if isinstance(kept, list) else []
            except (OSError, ValueError):
                self.queue = []
        if self.mode == "auto":
            self.switch_file.unlink(missing_ok=True)    # a switch left from manual mode must not wait for its return

    # ---------------------------------------------------------------- inputs
    def recording(self, on):
        """The main loop says whether a recording runs (also while Minutes does not answer: the last known). While it
        runs, its mode is noted: after it ends, the room grace goes by what it was (a call that fell back to room
        mode for lost audio was a call, though the mode stays "room" once the call is over)."""
        with self.lock:
            now = self.clock.time()
            if on:
                self.recording_at = now
                self.kind = self.recording_mode()
            elif self.active:
                self.ended_at = self.stopped_at = now   # the room grace counts from here (or from its tail's end)
            self.active = bool(on)

    def recording_started(self):
        """A recording of ours just began: hold its notices until its screen capture has looked at the screen."""
        with self.lock:
            self.recording(True)
            self.started_at = self.recording_at

    def manual_on(self):
        return self.mode == "manual" and self.switch_file.exists()

    def set_manual(self, on):
        """The app's switch. False (nothing changed) in auto mode, where it means nothing."""
        if self.mode != "manual":
            return False
        if on:
            self.switch_file.parent.mkdir(parents=True, exist_ok=True)
            self.switch_file.touch()
        else:
            self.switch_file.unlink(missing_ok=True)
        return True

    def _reading(self):
        """(sharing.json's data, fresh): parsed again only when the file changed."""
        folder = self.capture_dir()
        if not folder:
            return {}, False
        path = Path(folder) / "sharing.json"
        try:
            st = path.stat()
        except OSError:
            return {}, False
        key = (st.st_mtime_ns, st.st_size)
        if self._read[0] != path or self._read[1] != key:
            try:
                data = json.loads(path.read_text())
            except (OSError, ValueError):
                data = {}
            self._read = (path, key, data if isinstance(data, dict) else {})
        data = self._read[2]
        try:
            at = float(data.get("at") or 0)
        except (TypeError, ValueError):
            return {}, False
        return data, abs(self.clock.time() - at) <= STALE_SECS

    # ---------------------------------------------------------------- state
    def state(self):
        """(why, detail): why notifications are off now ("manual", "sharing", "presenting", "room", or "": they are
        on) and, for sharing / presenting, what was seen on screen ("owner: title")."""
        with self.lock:
            now = self.clock.time()
            if self.mode == "manual":
                return ("manual" if self.manual_on() else ""), ""
            screen = self.auto_when & {"sharing", "presenting"}
            if screen:
                data, fresh = self._reading()
                if fresh:
                    self._sticky = None
                    for situation in ("sharing", "presenting"):
                        if situation in screen and data.get(situation) is True:
                            self._sticky = (situation, now, str(data.get("why") or "")[:120])
                            break
                if self._sticky and now - self._sticky[1] <= STICKY_SECS:
                    return self._sticky[0], self._sticky[2]
            if "room" in self.auto_when:
                if self.active:                   # a room meeting going on: no clock (a slow pass is no end)
                    if self.recording_mode() == "room":
                        return "room", ""
                elif self.kind == "room" and self.ended_at is not None:
                    if now - (self.stopped_at or self.ended_at) <= TAIL_MAX_SECS and self.busy():
                        self.ended_at = now        # its tail: the transcript draining, an answer being written
                    if now - self.ended_at <= ROOM_GRACE_SECS:
                        return "room", ""
            return "", ""

    def reason(self):
        return self.state()[0]

    def waiting(self):
        """True while a new recording's notices wait for its first look at the screen (auto mode, sharing or
        presenting ticked, a screen capture running or still coming)."""
        with self.lock:
            if self.started_at is None:
                return False
            if (self.mode != "auto" or not self.auto_when & {"sharing", "presenting"} or self.capture() == "none"
                    or self.clock.time() - self.started_at > FIRST_READING_SECS):
                self.started_at = None
                return False
            data, fresh = self._reading()
            try:
                seen = fresh and float(data.get("at") or 0) >= self.started_at - 1
            except (TypeError, ValueError):
                seen = False
            if seen:
                self.started_at = None
                self.state()                  # takes the reading in (a share seen now holds for STICKY_SECS)
                return False
            return True

    def blocks(self, category):
        """True when a notice of this category must not be shown now."""
        why = self.reason()
        return bool(why) and category not in self.allow[self.mode]

    # ---------------------------------------------------------------- what was not shown
    def enqueue(self, item):
        """A notice for later: `item` is a dict with "at" (when it was made); see take_ready()."""
        with self.lock:
            self.queue.append(item)
            self._persist()

    def take_ready(self):
        """The notices to decide on again now (all of them, once no first reading is awaited; a "notes ready" never
        expires: Minutes' own is off). The caller shows them, or puts back those still not to be shown, then calls
        settled() (the file keeps them meanwhile)."""
        with self.lock:
            if self.waiting() or not self.queue:
                return []
            ready, self.queue = self.queue, []
            return ready

    def settled(self):
        """After take_ready()'s notices were shown or put back: the file says what still waits."""
        with self.lock:
            self._persist()

    _written = None

    def _persist(self):
        """The "notes ready" notices of the queue on disk (queue_file), written when that changed."""
        if not self.queue_file:
            return
        state = [{k: v for k, v in i.items() if k != "logged"} for i in self.queue if i.get("category") == "done"]
        if state == self._written:
            return
        try:
            self.queue_file.parent.mkdir(parents=True, exist_ok=True)
            speakers.atomic_write(self.queue_file, json.dumps(state, ensure_ascii=False))
            self._written = state
        except (OSError, TypeError, ValueError):
            pass

    def hold(self, text):
        """A problem that was not notified: shown in status.json `problems` for HOLD_SECS."""
        with self.lock:
            now = self.clock.time()
            self.held = [(t, x) for t, x in self.held if now - t < HOLD_SECS and x != text] + [(now, text)]

    def held_problems(self, shown=()):
        """Problems not notified lately, except those another status entry already says."""
        with self.lock:
            now = self.clock.time()
            self.held = [(t, x) for t, x in self.held if now - t < HOLD_SECS]
            return [x for _, x in self.held if not any(s and s in x for s in shown)]

    def status(self):
        """Fields of status.json for the app, from one look: is it off now and why, which mode, the manual switch
        (manual mode only), what was seen on screen."""
        why, detail = self.state()
        return {"dnd": bool(why), "dnd_why": why, "dnd_mode": self.mode, "dnd_manual": self.manual_on(),
                "dnd_detail": detail}
