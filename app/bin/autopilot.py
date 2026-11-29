#!/usr/bin/env python3
"""Meeting autopilot.

Runs forever under launchd:
  * Auto-records any call: when a process other than Minutes captures the
    microphone for a few seconds, start `minutes record --call`; stop when no
    other process has used the microphone for a while.
  * Live copilot: while any recording is running, every tick send new
    live-transcript lines to Claude, then post macOS notifications for items about
    the user and explanations, and append everything to a live notes file.
  * After an auto-recorded meeting is processed, notify where the notes are.

Settings come from app/config.example.toml overridden by ~/.config/meeting-copilot/config.toml.
"""
import json
from array import array
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np

BASE = Path(__file__).resolve().parents[1]          # the app/ directory, wherever it is installed
sys.path.insert(0, str(BASE / "lib"))
import config  # noqa: E402
import control  # noqa: E402
import dnd  # noqa: E402
import i18n  # noqa: E402
import llm  # noqa: E402
import minutes_record  # noqa: E402
import realtime  # noqa: E402
import screen_speakers  # noqa: E402
import speakers  # noqa: E402
import screen  # noqa: E402

CFG = config.load()
LANG = i18n.Lang(CFG)                           # language of notes, notifications and prompts
# The language can change after install.sh ran: its speech model is then not installed yet (the setup guide
# offers Install again). Checked once: a language change restarts this program.
ASR_MISSING = config.asr_model_missing(CFG) if CFG["asr"]["live"] else ""
HOME = Path.home()
STATE = config.state_dir()                           # app/state, or MEETING_COPILOT_STATE
MEETINGS_DIR = config.meetings_dir(CFG)
LIVE_DIR = MEETINGS_DIR / "live"
# tail -F follows the name, so it keeps working when current.md is re-pointed to a new meeting.
VIEWER_CMD = f"tail -n 200 -F {shlex.quote(str(LIVE_DIR / 'current.md'))}"
LOG = STATE / "autopilot.log"
AUTO_FLAG = STATE / "auto-recording"   # title of the recording autopilot started
# Helpers and system commands: MEETING_COPILOT_BIN can replace any of them (tests run against fakes).
MINUTES = config.tool("minutes", BASE / "bin" / "minutes")
LIVE_TRANSCRIBER = config.tool("live_transcriber.py", BASE / "bin" / "live_transcriber.py")
FILL_CALL_GAPS = config.tool("fill_call_gaps.py", BASE / "tools" / "fill_call_gaps.py")
SCREEN_VIDEO = config.tool("screen_video.py", BASE / "bin" / "screen_video.py")
RETENTION = config.tool("retention.py", BASE / "bin" / "retention.py")
FRAMES_TO_VIDEO = config.tool("frames-to-video", BASE / "bin" / "frames-to-video")
OSASCRIPT = config.tool("osascript", "/usr/bin/osascript")
PGREP = config.tool("pgrep", "/usr/bin/pgrep")
LAUNCHCTL = config.tool("launchctl", "/bin/launchctl")
PMSET = config.tool("pmset", "/usr/bin/pmset")
AFPLAY = config.tool("afplay", "/usr/bin/afplay")
os.environ["MINUTES_APP"] = str(config.minutes_app(CFG))   # the config wins over the value baked into the plist
MIC_USERS = config.tool("mic-users", BASE / "bin" / "mic-users")
SCREEN_OCR = config.tool("screen-ocr", BASE / "bin" / "screen-ocr")
SCREENS_DIR = HOME / ".minutes" / "screens"   # Minutes' own screenshots: the fallback when our capture can't run
SCREEN_MAX_CHARS = 4000
SCREEN = CFG.get("screen", {})
SCREEN_CAPTURE = config.tool("screen-capture", BASE / "bin" / "MeetingCopilotScreen.app" / "Contents" / "MacOS" / "screen-capture")
CLAUDE = config.claude_cli(CFG)                  # the user's own Claude Code, signed in with their account
LLM, MODELS = llm.from_config(CFG, CLAUDE)       # who writes the notes and answers, and with which model per job
USER_NAME = CFG["user"]["name"] or LANG.t("user_fallback")
USER_ALIASES = tuple(CFG["user"]["aliases"]) or (USER_NAME,)
MENTION_NAMES = tuple(n for n in (CFG["user"]["name"], *CFG["user"]["aliases"]) if n)   # empty: no name trigger
AUTO_RECORD = CFG["autopilot"]["auto_record"]
COPILOT_ENABLED = CFG["copilot"]["enabled"]
OPEN_VIEWER = CFG["copilot"]["open_viewer"]
CONSENT_REMINDER = CFG["privacy"]["consent_reminder"]
SHOW_TRANSCRIPT = CFG["copilot"].get("show_transcript", True)
INSTANT_TRIGGERS = set(CFG["copilot"].get("instant_triggers", ["name", "question", "every_line"]))
EXPLAIN = CFG.get("explain", {})
BILINGUAL = config.bilingual(CFG)                         # [bilingual]: answers, subtitles, notes
NOTIFY_TYPES = set(CFG.get("notify", {}).get("types", []))
NOTIFY_MIN_GAP = CFG.get("notify", {}).get("min_gap_secs", 0)
NOTIFY_SOUNDS = CFG.get("notify", {}).get("sounds", {})
STORE_VOICEPRINTS = CFG.get("privacy", {}).get("store_voiceprints", True)
# Reading who speaks from a frame needs a model that reads images.
NAME_FROM_SCREEN = SCREEN.get("enabled", True) and SCREEN.get("name_speakers", True) and LLM.vision
SELF_NAMES = (USER_NAME, *USER_ALIASES)   # never another participant's name
PEOPLE = speakers.People(CFG.get("voice", {}).get("people_file") or "~/.config/meeting-copilot/people.json")
KNOWN_TERMS_FILE = config.known_terms_file(CFG)
LIVE_ASR_ENABLED = CFG["asr"].get("live", True)
CURRENT_WAV = HOME / ".minutes" / "current.wav"          # Minutes' in-progress recording (+ .voice/.system stems)
LIVE_TRANSCRIPTS = STATE / "live"
RETENTION_STAMP = STATE / "retention.last"

# Items about the user get the "Ping" notification sound; everything is still notified and written.
TIER1 = ("mention", "my_todo", "question_to_me")
TIER2 = ("decision", "deadline", "risk")
ITEM_LABELS = {k: LANG.t(f"item_{k}") for k in
               ("mention", "my_todo", "question_to_me", "decision", "deadline", "risk", "other_todo")}

POLL_SECS = float(os.environ.get("MEETING_COPILOT_POLL_SECS") or 2)
MAX_LOOPS = int(os.environ["MEETING_COPILOT_MAX_LOOPS"]) if os.environ.get("MEETING_COPILOT_MAX_LOOPS") else None  # tests
STEMS_GRACE_SECS = 30     # a recording without stem files after this long has none: use Minutes' transcript
CALL_AUDIO_LOST_SECS = CFG["autopilot"].get("call_audio_lost_secs", 120)   # 0 turns the check off
CALL_AUDIO_RESTARTS = CFG["autopilot"].get("call_audio_restarts", 3)
FILL_GAPS = CFG["autopilot"].get("fill_call_gaps", True)   # after a meeting: its missed call speech, from the saved stem
START_AFTER_SECS = CFG["autopilot"]["start_after_secs"]   # other app must hold the mic this long
STOP_AFTER_SECS = CFG["autopilot"]["stop_after_secs"]     # mic free this long before we stop
COOLDOWN_SECS = CFG["autopilot"]["cooldown_secs"]         # after stopping, ignore mic use briefly
TICK_SECS = CFG["copilot"]["tick_secs"]                   # copilot cadence while recording
CONTEXT_MINUTES = CFG["copilot"]["context_minutes"]       # transcript window sent as context
START_GRACE_SECS = 15     # ignore "not recording" this long after we start one
STATUS_FLAP_POLLS = 3     # "not recording" for a recording in progress: stopped only once said this many times in a row
TAKE_BACK_SECS = 120      # a recording of ours that ended in Minutes, back (same start) within this long, is ours
START_MATCH_SECS = 3      # Minutes' start of one recording, read at two looks, differs by up to this (jitter)
EARLY_SECS = 30           # ...and may move later while its duration is under this (see recording_match)

# Known Whisper hallucinations on silence/noise.
from text import MINUTES_EXACT, is_hallucination  # noqa: E402

# Mic users that are not calls, compared in lower case: macOS reports com.apple.CoreSpeech (Siri, dictation, `say`;
# issue #8: in mixed case it was taken for a call app, turning a room into a call and stopping it).
IGNORE_PREFIXES = tuple(p.lower() for p in (
    "com.useminutes",            # Minutes itself
    "com.meeting-copilot",       # the Mac app recording the voiceprint, and our own helpers
    "com.anthropic",             # Claude dictation / voice
    "com.apple.siri", "com.apple.assistant", "com.apple.SpeechRecognitionCore",
    "com.apple.dictation", "com.apple.CoreSpeech", "com.apple.speech", "com.apple.accessibility",
    "com.apple.VoiceOver",
    "com.apple.Sound-Settings", "com.apple.systempreferences", "com.apple.settings",  # input level meter
    *CFG["autopilot"]["ignore_apps"]))
IGNORE_SUBSTRINGS = ("/minutes.app/", "corespeechd", "/claude", "assistantd")

APP_NAMES = {
    "us.zoom.xos": "Zoom", "com.microsoft.teams2": "Teams", "com.microsoft.teams": "Teams",
    "com.google.Chrome": "Chrome", "com.google.Chrome.helper": "Chrome",
    "com.apple.Safari": "Safari", "company.thebrowser.Browser": "Arc",
    "com.microsoft.edgemac": "Edge", "org.mozilla.firefox": "Firefox",
    "com.tinyspeck.slackmacgap": "Slack", "jp.naver.line.mac": "LINE", "com.apple.FaceTime": "FaceTime",
    "com.hnc.Discord": "Discord", "com.cisco.webexmeetingsapp": "Webex", "Cisco-Systems.Spark": "Webex",
    "com.tencent.meeting": "騰訊會議", "com.electron.lark": "Lark", "net.whatsapp.WhatsApp": "WhatsApp",
}

PROMPT = i18n.ANALYSIS_PROMPT[LANG.family]


def safely(label, fn, *args):
    """Run one component of the main loop; a failure is logged and never stops the others."""
    try:
        return fn(*args)
    except Exception as e:  # noqa: BLE001
        log(f"{label} error: {e!r}")
        return None


_ROWS_CACHE = {}     # path -> (bytes parsed, rows, relabels): the transcript is read incrementally
_ROWS_LOCK = threading.Lock()    # the main loop (feed) and the tick thread both read


def read_rows(path):
    """Rows of a live transcript .jsonl, read incrementally; a torn last line waits for the next read."""
    with _ROWS_LOCK:
        return _read_rows(Path(path))


def forget_rows(keep):
    """Drop cached transcripts other than `keep` (a meeting ended)."""
    with _ROWS_LOCK:
        for stale in [p for p in _ROWS_CACHE if p != keep]:
            del _ROWS_CACHE[stale]


def read_relabels(path):
    """Turns the transcriber moved to another voice so far: [{"from", "to", "starts", "ts"}] (see read_rows)."""
    with _ROWS_LOCK:
        _read_rows(Path(path))
        return list(_ROWS_CACHE.get(Path(path), (0, [], []))[2])


def _read_rows(path):
    offset, rows, relabels = _ROWS_CACHE.get(path, (0, [], []))
    try:
        size = path.stat().st_size
        if size < offset:                       # a new file under the same name
            offset, rows, relabels = 0, [], []
        if size == offset:
            return list(rows)
        with open(path, "rb") as f:
            f.seek(offset)
            chunk = f.read(size - offset)
    except OSError:
        return list(rows)
    good = chunk.rfind(b"\n") + 1               # only complete lines
    for line in chunk[:good].splitlines():
        if not line.strip():
            continue
        try:
            moved = speakers.add_row(rows, json.loads(line))
        except (ValueError, TypeError, AttributeError):
            continue
        if moved:
            relabels.append(moved)
    if not offset:
        speakers.mark_unsure(rows, speakers.unsure_starts(path))   # restarted mid-meeting
    _ROWS_CACHE[path] = (offset + good, rows, relabels)
    return list(rows)


def log(msg):
    STATE.mkdir(parents=True, exist_ok=True)
    with open(LOG, "a") as f:
        f.write(f"{datetime.now().isoformat(timespec='seconds')} {msg}\n")


def run(cmd, timeout=30):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except Exception as e:  # noqa: BLE001
        log(f"run failed {cmd[0]}: {e}")
        return None


def screen_image_block(path, max_side=1568):
    """A changed frame as an inline image (downscaled: Claude reads ~1.5 k px per side anyway). `path` may also be
    an image already open (PIL)."""
    import base64
    import io
    from PIL import Image
    im = path if isinstance(path, Image.Image) else Image.open(path)
    with im:
        im = im.convert("RGB")
        im.thumbnail((max_side, max_side))
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=85)
    return {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                        "data": base64.b64encode(buf.getvalue()).decode()}}


def ask_model(prompt, images=(), timeout=180, model=None, web=True):
    """Periodic analysis call: text plus screen images (for a model that reads them); web search only where the
    provider has it. Returns the reply or None."""
    blocks = []
    for path in images if LLM.vision else ():
        try:
            blocks.append(screen_image_block(path))
        except OSError as e:
            log(f"screen image skipped: {e}")
    try:
        return LLM.complete(prompt, model or MODELS["notes"], images=blocks, web=web and LLM.web, timeout=timeout,
                            as_message=True)
    except llm.LLMError as e:
        log(f"{LLM.name} failed: {e}")
        return None


def stem_born():
    """When Minutes created the current recording's microphone stem, or None."""
    try:
        return float(os.stat(CURRENT_WAV.with_suffix(".voice.wav")).st_birthtime)
    except (OSError, AttributeError):
        return None


def session_born(session):
    """When the stem files of live session `session` ("rec-<epoch>", LiveASR.current_session) were made; -inf when
    there is none."""
    try:
        return float(session.split("-", 1)[1])
    except (AttributeError, IndexError, ValueError):
        return float("-inf")


def recording_started_at():
    """When the current recording began: the mic stem's creation time, else now."""
    born = stem_born()
    return time.time() if born is None else born


def model_problem(wait=False):
    """None when the model can be reached; otherwise why notes and explanations can't run. What is known now: the
    provider's checks run in the background (`wait`: for them)."""
    problem = LLM.problem(wait=wait)
    if not problem:
        return None
    text = LANG.t({"missing": "n_claude_missing", "signed_out": "n_claude_signed_out",
                   "token_rejected": "n_claude_token_rejected", "keychain_locked": "n_claude_keychain_locked",
                   "env_token_rejected": "n_claude_env_token_rejected", "no_url": "n_llm_no_url",
                   "no_model": "n_llm_no_model", "rejected": "n_llm_rejected", "failing": "n_llm_failing",
                   "unknown_provider": "n_llm_unknown"}[problem])
    return text + (" " + LLM.last_error[:160] if problem == "failing" else "")


class ModelCheck:
    """Warn once per meeting when the model cannot be reached (the user's Claude sign-in is missing, or their
    service has no address or refused the key); transcription keeps running. The provider checks in the
    background and answers with what it knew: its verdict is picked up when the check ends (LLM.checking()).
    Used by the main loop (recheck) and the notes' thread (check, clear): one at a time (lock); nothing under the
    lock waits for a model, a process or the keychain (model_problem() does not), and notify() runs after it."""

    RECHECK_SECS = 600
    PROBLEM_RECHECK_SECS = 30      # while a problem shows: cleared soon after the user signs in again

    def __init__(self):
        self.warned_for = None
        self.checked_at = 0.0
        self.problem = None
        self.pending = False       # the provider was still checking at the last look
        self.unsure = False        # ... or had not heard from the keychain yet: looked at again every half minute
        self.meeting = None
        self.lock = threading.Lock()

    def check(self, meeting):
        with self.lock:                   # once per meeting is the notification; what shows is always looked at
            if self.problem and self.warned_for == meeting and time.time() - self.checked_at < self.RECHECK_SECS:
                return
            if meeting != self.meeting:
                LLM.retry_now()           # a new meeting: a refusal is tried again at the first pace
            tell = self._look(meeting)
        self._tell(tell)

    def recheck(self):
        """While a problem is reported, look again every half minute (cheap: every check of the provider runs in
        the background) so status.json clears soon after the user signed in, without waiting for the next
        meeting; and when a background check ends, take its verdict (a token refused at startup shows before a
        meeting's notes fail)."""
        with self.lock:
            ended = self.pending and not LLM.checking()
            again = self.problem or self.unsure
            if not (ended or (again and time.time() - self.checked_at >= self.PROBLEM_RECHECK_SECS)):
                return
            tell = self._look(self.meeting)
        self._tell(tell)

    def clear(self):
        """A call to the model worked: nothing to report."""
        with self.lock:
            self.problem = None

    def _look(self, meeting):
        """Under the lock: the problem now; the one to notify of (once per meeting), else None."""
        had = self.problem
        self.checked_at, self.meeting = time.time(), meeting
        problem = self.problem = model_problem()
        self.pending, self.unsure = LLM.checking(), LLM.unsure()
        if not problem:
            if had:
                log("model: ok again")
            return None
        if problem != had or self.warned_for != meeting:
            log(f"model: {problem}")
        tell = problem if self.warned_for != meeting else None
        self.warned_for = meeting
        return tell

    @staticmethod
    def _tell(problem):
        if problem:
            notify(LANG.t("n_notes_paused"), LANG.t("n_notes_paused_body", problem=problem), sound="Basso",
                   category="problem")


MODEL_CHECK = ModelCheck()


def open_viewer():
    """Show the live-notes window: bring an existing one to the front, or open a new one.
    With the Mac app running, its own notes window opens instead (it follows status.json)."""
    if control.app_running():
        return
    found = run([PGREP, "-f", r"tail -n 200 -F .*live/current\.md"], timeout=5)
    if found and found.returncode == 0:
        script = ('tell application "Terminal"\n activate\n repeat with w in windows\n'
                  '  if name of w contains "current.md" then\n   set index of w to 1\n   exit repeat\n  end if\n'
                  ' end repeat\nend tell')
        r = run([OSASCRIPT, "-e", script], timeout=15)
        log(f"viewer brought to front: {'ok' if r and r.returncode == 0 else (r.stderr[-200:] if r else 'error')}")
        return
    script = 'on run argv\n tell application "Terminal"\n  do script (item 1 of argv)\n  activate\n end tell\nend run'
    r = run([OSASCRIPT, "-e", script, VIEWER_CMD], timeout=15)
    log(f"viewer opened: {'ok' if r and r.returncode == 0 else (r.stderr[-200:] if r else 'error')}")


_last_notify = [0.0]


class _Clock:
    """autopilot's `time` as it is when asked (the tests replace it with a fake clock after import)."""

    @staticmethod
    def time():
        return time.time()


# Do not disturb (lib/dnd.py): sharing / presenting from the screen capture's sharing.json, room from the mode. A call
# whose audio was lost for good is in room mode for now (CallAudioWatch.fall_back): still a call, not a room meeting,
# and its "call audio lost" notice must be seen; unless the user chose the room (in the menu) since. A new recording's
# notices wait for its first look at the screen while a capture runs or is coming for it (capture_state: it starts with
# the live transcript's session, ScreenCap.ensure; none with [screen] enabled = false or [asr] live = false).
DND = dnd.DoNotDisturb(CFG, STATE / "dnd-on", capture_dir=lambda: SCREEN_CAP.out_dir,
                       mode=lambda: "call" if CALL_AUDIO.room_fallback and not MODE.by_user else MODE.now,
                       clock=_Clock, queue_file=STATE / "dnd-queue.json", capture=lambda: CAPTURE_STATE[0],
                       busy=lambda: tail_busy())
DND_LOGGED = [""]      # the last reason logged: a line when it changes, not every pass
CAPTURE_STATE = ["none"]   # capture_state(), worked out once per pass and when a recording begins
LAST_COPILOT = [None]      # the Copilot of the meeting (its periodic analysis may still be in flight after it ends)


def tail_busy():
    """A meeting that ended may still notify: its transcript draining, its periodic analysis or an instant answer
    still being written. The room's do not disturb lasts until those end (and ROOM_GRACE_SECS after)."""
    copilot, explainer = LAST_COPILOT[0], FEED.explainer
    return LIVE_ASR.running() or bool(copilot and copilot.busy) or bool(explainer and explainer.busy())


def capture_state():
    """Is a screen capture running ("running"), on its way ("coming") or not to be had ("none") for the recording that
    just began: [screen] enabled and [asr] live, its live session (once Minutes made its stems, STEMS_GRACE_SECS at
    most), and its launchd job running. Asks launchd, so it is not called under the DND lock."""
    started = DND.started_at
    if started is None or not (SCREEN.get("enabled", True) and LIVE_ASR_ENABLED):
        return "none"
    session = LIVE_ASR.session
    if not session:
        return "coming" if time.time() - started < STEMS_GRACE_SECS else "none"
    if SCREEN_CAP.session != session:
        return "coming"                       # the main loop starts it with the session (ScreenCap.ensure)
    return "running" if SCREEN_CAP.running() else "none"     # its job exited (no permission...)


def refresh_capture():
    CAPTURE_STATE[0] = capture_state()


def dnd_changed():
    """Log do not disturb going on or off (called every pass and before each notice); the reason now."""
    why, detail = DND.state()
    if why != DND_LOGGED[0]:
        log("do not disturb: " + (f"on ({why}{', ' + detail if detail else ''})" if why else "off"))
        DND_LOGGED[0] = why
    return why


def notify(title, text, sound="Glass", kind=None, category=None, detail=None):
    """kind=None is a system message of `category` ("recording", "problem" or "done", lib/dnd.py); otherwise
    [notify] types / min_gap_secs apply. While do not disturb is on, a notice whose kind or category is not one of
    its exceptions is not shown and plays no sound (the live notes have it all the same): a problem stays in
    status.json `problems` for a while instead, and "notes ready" waits for do not disturb to end. Right after a
    recording of ours starts, notices wait (a few seconds) for its screen capture's first look at the screen."""
    if kind is not None:
        if kind not in NOTIFY_TYPES:
            return
        if time.time() - _last_notify[0] < NOTIFY_MIN_GAP:
            return
    item = {"title": title, "text": text, "sound": sound, "kind": kind, "category": category, "at": time.time()}
    if detail is not None:
        item["detail"] = detail               # {"name", "problem"} of a "no summary": several, one line (flush_notices)
    dnd_changed()
    if DND.waiting():
        log(f"notification held until the screen is read (do not disturb): {title[:60]}")
        DND.enqueue(item)
        return
    if may_show(item):
        deliver(item)


def may_show(item):
    """False (and kept where it belongs) when do not disturb holds this notice back now."""
    category = item["kind"] or item["category"]
    if not DND.blocks(category):
        return True
    if not item.get("logged"):
        log(f"notification not shown (do not disturb, {category}): {item['title'][:60]}")
        item["logged"] = True
    if item["category"] == "problem":
        DND.hold(f"{item['title']}{LANG.t('colon')}{item['text'][:200]}")
    elif item["category"] == "done":
        DND.enqueue(item)                 # shown once do not disturb ends, however long that takes
    return False


def flush_notices():
    """Every pass: the notices that waited (for the first look at the screen, or for do not disturb to end) are
    shown now, or kept or dropped as do not disturb says. Several "notes ready" that waited: one notice; one per
    title and sound, so that "recorded without a summary" is not hidden in (or behind) "ready"."""
    refresh_capture()
    SCREEN_CAP.check_watch()
    done = {}
    for item in DND.take_ready():
        if item["kind"] is not None and time.time() - _last_notify[0] < NOTIFY_MIN_GAP:
            log(f"notification dropped ([notify] min_gap_secs): {item['title'][:60]}")   # several waited together
            continue
        if may_show(item):
            if item["category"] == "done":
                detail = item.get("detail") if isinstance(item.get("detail"), dict) else {}
                done.setdefault((item["title"], item["sound"], detail.get("problem")), []).append(item)
            else:
                deliver(item)
    for (_, _, problem), same in done.items():
        if problem is None or len(same) == 1:
            text = ", ".join(i["text"] for i in same)
        else:   # the files' names, then the problem once: the notice's cut must not hide meetings
            names = ", ".join(str(i["detail"].get("name") or "?") for i in same)
            text = LANG.t("n_minutes_no_summary_body", name=names, problem=problem)
        deliver({**same[0], "text": text})
    DND.settled()


def recording_began():
    """A recording of ours just started: its live transcript and screen capture start now (rather than later in the
    pass) when Minutes has made its stems already; its first notices wait for the capture's first look at the screen
    while one runs or is still coming."""
    safely("live transcriber", LIVE_ASR.ensure)
    safely("screen capture", SCREEN_CAP.ensure, LIVE_ASR.session)
    DND.recording_started()
    refresh_capture()


def deliver(item):
    title, text, sound, kind = item["title"], item["text"], item["sound"], item["kind"]
    if kind is not None:
        _last_notify[0] = time.time()
        sound = NOTIFY_SOUNDS.get(kind, sound)
    current = LIVE_DIR / "current.md"
    if control.app_running() and control.notify_app(title, text[:240], str(sound),
                                                    str(current.resolve()) if current.exists() else ""):
        return
    script = ('on run argv\n display notification (item 2 of argv) with title (item 1 of argv)'
              ' sound name (item 3 of argv)\nend run')
    run([OSASCRIPT, "-e", script, title, text[:240], str(sound)], timeout=10)


def mic_users():
    """Apps using the microphone, or None when the helper could not tell (on a Mac too busy to answer within
    5 s). None is not "nobody": a call must not look ended because the Mac is slow."""
    r = run([MIC_USERS], timeout=5)
    users = []
    if not r or r.returncode != 0:
        return None
    for line in r.stdout.splitlines():
        _, _, name = line.partition("\t")
        low = name.lower()
        if low.startswith(IGNORE_PREFIXES) or any(s in low for s in IGNORE_SUBSTRINGS):
            continue
        users.append(name)
    return users


BROWSER_CALL = "WebRTC has active PeerConnections"   # Chrome's power assertion while a web call is connected
# Chromium browsers, by process name (the WebRTC assertion's owner) and bundle id (a microphone user): a browser's
# call keeps its recording going while the user is muted (auto stop); an app's (Discord, Slack) does not.
BROWSERS = {"Google Chrome": "com.google.Chrome", "Chromium": "org.chromium.Chromium",
            "Microsoft Edge": "com.microsoft.edgemac", "Arc": "company.thebrowser.Browser",
            "Brave Browser": "com.brave.Browser", "Vivaldi": "com.vivaldi.Vivaldi", "Opera": "com.operasoftware.Opera",
            "Dia": "company.thebrowser.dia", "Comet": "ai.perplexity.comet",
            "Yandex": "ru.yandex.desktop.yandex-browser"}   # process name (or its first words) -> bundle id
BROWSER_NAMES = tuple(BROWSERS)
BROWSER_CHECK_SECS = 10        # pmset read at most this often by the main loop (in a muted call, every pass asks)


MINUTES_LOG = HOME / ".minutes" / "logs" / "minutes.log"
OVERLOAD_SECS = 60
OVERLOAD_LOOKBACK_SECS = 600   # a call heard, then silent while the user talks: lost only after overloads this recent
BROWSER_IDS = tuple(b.lower() for b in BROWSERS.values())   # compared in lower case: helpers differ
# Chromium browsers: their WebRTC power assertion (browser_call) shows a web call, muted too; Safari and Firefox keep
# none. Known limit: another tab holding WebRTC after the call ended keeps the recording going (stop it by hand); a
# guard on the call's audio stopped calls whose capture had broken, the case this exists for.


def minutes_overloaded(now=None, secs=None, tail=65536):
    """Whether Minutes logged "audio input overload" in the last `secs` (OVERLOAD_SECS): its capture cannot keep up,
    and the call's audio was lost after such warnings (2026-11-24, 11-25)."""
    now = time.time() if now is None else now
    secs = OVERLOAD_SECS if secs is None else secs
    try:
        with open(MINUTES_LOG, "rb") as f:
            f.seek(max(0, f.seek(0, 2) - tail))
            tail = f.read().decode("utf-8", "replace")
    except OSError:
        return False
    for line in reversed(tail.splitlines()):
        if "audio_input_overload" not in line and "audio input overload" not in line:
            continue
        try:
            ts = datetime.fromisoformat(json.loads(line)["ts"]).timestamp()
        except (ValueError, KeyError, TypeError):
            continue
        return now - ts < secs
    return False


def webrtc_owners():
    """The process names holding Chrome's web-call assertion; None when pmset gives no answer (a busy Mac)."""
    r = run([PMSET, "-g", "assertions"], timeout=5)
    if not r or r.returncode != 0:
        return None
    owners = []
    for line in r.stdout.splitlines():         # "pid 30898(Google Chrome): [...] named: "WebRTC has ...""
        if BROWSER_CALL in line:
            owner = re.search(r"pid \d+\(([^)]*)\)", line)
            owners.append(owner.group(1) if owner else "")
    return owners


def browser_call(browsers_only=False, owners=False):
    """Whether a browser holds a call (Meet, Teams on the web): Chrome keeps a power assertion while connected,
    with the microphone off too. In a web call joined with the microphone off no app holds the microphone, and
    without this check lost call audio would be taken for the silence after a call. None: unknown (no answer).
    `owners`: webrtc_owners() read already."""
    owners = webrtc_owners() if owners is False else owners
    if owners is None:
        return None                            # unknown, not "no call"
    # browsers_only: a browser's call, not an app's (Discord, Slack)
    return any(not browsers_only or any(n == b or n.startswith(b + " ") for b in BROWSER_NAMES) for n in owners)


def status():
    """Minutes' status; {} when unknown (the call failed or timed out), which is not "not recording". With
    "_asked_at" and "_read_at": when the call began and returned (its `duration_secs` was counted in between)."""
    asked = time.time()
    r = run([MINUTES, "status"], timeout=10)
    if not r or r.returncode != 0:
        return {}
    try:
        st = json.loads(r.stdout)
    except json.JSONDecodeError:
        return {}
    if not isinstance(st, dict):
        return {}
    st["_asked_at"], st["_read_at"] = asked, time.time()
    return st


def minutes_start(st, now):
    """(When Minutes' recording in progress began by its own count, how far off that may be), or (None, 0): its
    `duration_secs` from when the status call returned. It was counted during the call, which a slow Minutes makes
    seconds long: that much off, at most."""
    duration = st.get("duration_secs")
    if not st.get("recording") or isinstance(duration, bool) or not isinstance(duration, (int, float)) or duration < 0:
        return None, 0.0
    read_at = st.get("_read_at", now)
    return read_at - duration, max(0.0, read_at - st.get("_asked_at", read_at))


def recording_match(known, start, pid, slack=0.0, gap=False):
    """Whether Minutes' recording now (its start by minutes_start(), off by up to `slack`, its recorder's pid) is the
    one `known` ({"start", "slack", "pid", "longest"} seen of it before): True, False (another one), or None (can't
    tell). `gap`: Minutes said "not recording" in between (or it ended for us and may be back).

    The same start (within START_MATCH_SECS, the looks' jitter, plus both readings' slack) is the same recording,
    whatever the pid: Minutes may start its recorder process again mid-recording. Another start is another
    recording only on evidence: a new pid too, or a gap without a pid that says it is the same. Otherwise it is
    the same recording, its start counted anew (a device change, the Mac asleep; the gaps this is asked about are
    short: a flap, or TAKE_BACK_SECS): a recording we started never slips out of its auto stop on a guess. After a
    gap with no pid to tell, a start later than known is still the same while the known one is young (its duration
    never reached EARLY_SECS): Minutes may count from the first frame it wrote (2026-11-25: ~0.2 s after ~12 s of a
    recording whose call track was blocked), and then by no more than EARLY_SECS. The same recorder after a gap is
    the same recording (each `minutes record` is a process of its own, whose pid Minutes' recording.pid holds), its
    start counted anew, as long as that start is not after the recording was last seen going (start + longest):
    one that began later is another, whatever pid it has (a pid used again). Without a start (a Minutes without
    `duration_secs`) the pid decides after a gap; without a gap a new pid alone tells nothing."""
    known_pid = known.get("pid")
    new_pid = known_pid is not None and pid is not None and pid != known_pid
    if known.get("start") is not None and start is not None:
        jitter = START_MATCH_SECS + slack + known.get("slack", 0.0)
        later = start - known["start"]
        if abs(later) <= jitter:
            return True
        if new_pid:
            return False
        if not gap:
            return True               # no gap: counted anew
        if pid is not None and pid == known_pid:
            return later <= known.get("longest", 0) + jitter    # the same recorder: began while it was seen going
        young = known.get("longest", 0) < EARLY_SECS
        return bool(pid is None and young and 0 < later <= EARLY_SECS + jitter)
    if known_pid is not None and pid is not None:
        return pid == known_pid if gap else (True if pid == known_pid else None)
    return None


def app_label(names):
    for n in names:
        base = n[: -len(".helper")] if n.endswith(".helper") else n   # browser audio runs in a helper process
        if n in APP_NAMES or base in APP_NAMES:
            return APP_NAMES.get(n) or APP_NAMES[base]
    n = names[0] if names else LANG.t("call")
    return os.path.basename(n).split(".")[-1] or LANG.t("call")


class RecordingMode:
    """What the microphone is in this recording (bin/live_transcriber.py reads it from <transcript>.mode):
    "call", the user, with the others on the call's audio; or "room", everyone in the room (an in-person meeting, a
    phone on speaker next to the Mac). A recording started for a call is a call; one started from the app with no call
    app on the microphone is a room ([autopilot] manual_mode). The app can switch it. A room the engine chose turns
    into a call when a call app takes the microphone (the user started recording, then joined the call); a room the
    user chose, in the menu or in Settings, stays one (a meeting in a room with others on a call).
    The mode is written next to the recording's own transcript only (LiveASR.ensure creates it), and read back from
    there when the engine restarts during a recording."""

    MODES = ("call", "room")

    def __init__(self):
        self.now = "call"
        self.by_user = False
        self.session = None           # the recording whose transcript has this mode written next to it
        self.file_wins = True         # a mode already written there (before an engine restart) is the recording's
        self.started_here = False     # for a recording this engine just started (not attached yet)

    def start(self, mode, by_user=False, file_wins=False):
        """The mode of a recording that begins: now, and in its transcript once LiveASR.ensure creates it. Not
        written into any earlier recording's (one still finishing, or one Minutes still reports after a stop).
        `file_wins`: for a recording that began elsewhere (in Minutes itself, or before this engine restarted),
        whose transcript may already have its mode."""
        self.now, self.by_user = (mode if mode in self.MODES else "call"), by_user
        self.session, self.file_wins, self.started_here = None, file_wins, not file_wins
        log(f"recording mode: {self.now}" + (" (chosen)" if by_user else ""))

    def set(self, mode, by_user, why=None):
        if mode not in self.MODES:
            return False
        self.by_user = by_user
        if by_user and not self.attached():
            self.file_wins = False                    # the app's choice, before the transcript is found
        if mode == self.now:
            self.write()
            return False
        log(f"recording mode: {self.now} -> {mode} "
            f"({why or ('from the app' if by_user else 'a call app took the microphone')})")
        self.now = mode
        self.write()
        return True

    @property
    def room_kept(self):
        """A room the user chose (in the app, or as the Settings default): people in the room, maybe others on a
        call; the recording goes on when a call ends. Read back from the mode file after an engine restart."""
        return self.now == "room" and self.by_user

    def attached(self):
        return bool(self.session and self.session == LIVE_ASR.session and LIVE_ASR.path)

    def write(self):
        """Into the current recording's transcript, once it exists (never into the previous one's)."""
        if self.attached():
            speakers.atomic_write(speakers.mode_path(LIVE_ASR.path), self.now + ("\nuser" if self.by_user else "") + "\n")

    def attach(self, session, path):
        """LiveASR.ensure created (or found again) this recording's transcript: a mode written there by an engine
        that ran before a restart is the recording's, unless the app chose one since; otherwise this one is
        written."""
        self.session, file_wins, self.file_wins, self.started_here = session, self.file_wins, False, False
        try:
            with speakers.open_mode(path) as f:
                lines = f.read().splitlines()
        except OSError:
            lines = []
        if file_wins and lines and lines[0].strip() in self.MODES:
            self.now, self.by_user = lines[0].strip(), len(lines) > 1 and lines[1].strip() == "user"
            log(f"recording mode: {self.now} (kept from before)")
        else:
            self.write()

    @staticmethod
    def for_manual_start(call_apps):
        """The mode of a recording the user started, and whether the user chose it ([autopilot] manual_mode;
        "auto": a call when a call app has the microphone or a browser holds a call (the user muted in a web call:
        no app holds the microphone, 2026-11-25), and when the user has no voiceprint, which is what tells the user
        apart in a room; else a room)."""
        choice = CFG["autopilot"].get("manual_mode", "auto")
        if choice in RecordingMode.MODES:
            return choice, True
        if call_apps or config.voiceprint_file(CFG) is None or browser_call():
            return "call", False
        return "room", False


class LiveASR:
    """Runs bin/live_transcriber.py for the recording in progress (per-speaker live transcript)."""

    def __init__(self):
        self.proc = None
        self.session = None
        self.path = None
        self.failed_notified = False
        self.lock = threading.Lock()   # failed_notified: told on the copilot's thread (healthy), StemKick on the main
        self.revive = False            # start the transcriber of this recording again (StemKick: it gave up waiting)
        self.waiting_since = None      # when we first looked for the stems of this recording
        self.carry_from = None         # transcript of the recording this one continues (restarted mid-call)
        self.refused = None            # a finished meeting's session, whose stem files may still be there (G-04)
        self.switch = None             # {"from", "at", "carried"}: its last move to other files, until the meeting ends

    @staticmethod
    def current_session():
        """The id of the recording in progress, from its microphone stem (None until Minutes has created it)."""
        born = stem_born()
        return None if born is None else f"rec-{int(born)}"

    def ensure(self):
        """Start the transcriber for the current recording once Minutes has created its stems."""
        if not LIVE_ASR_ENABLED:
            return
        if not CURRENT_WAV.with_suffix(".voice.wav").exists():
            self.waiting_since = self.waiting_since or time.time()
            return
        session = self.current_session()
        if session is None:
            return
        if session == self.refused:
            # The meeting of these files was finished for another recording, whose own Minutes has not made yet.
            self.waiting_since = self.waiting_since or time.time()
            return
        if session == self.session and not (self.revive and self.proc and self.proc.poll() == 3):
            if MODE.session != session and not MODE.started_here:
                MODE.attach(session, self.path)      # taken for a new recording, then found to be this one again
            return          # already running, ran, or failed for this recording; don't restart in a loop
        if session == self.session:
            log(f"live transcriber for {session} started again: its live files have audio now")
        self.waiting_since = None
        self.refused = None                # another session: the finished meeting's files are gone
        if self.proc and self.proc.poll() is None:
            # Still draining the previous recording while a new one started: it would read the new
            # stems from its old offsets. Stop it; its last seconds are lost, the new meeting is not.
            log(f"live transcriber for {self.session} still running; stopping it for {session}")
            self.halt()
        if session != self.session:
            # When, from which session, and whether to the same meeting's next part (restarted after lost call audio).
            # Not for a revive of the same session's transcriber: that is no switch to other files.
            self.switch = {"from": self.session, "at": time.time(), "carried": bool(self.carry_from)}
        with self.lock:
            # No process until the new one starts: healthy() (the copilot's thread) must not read the old one's
            # exit meanwhile and set the flag again for the new one.
            self.proc, self.session, self.failed_notified, self.revive = None, session, False, False
        LIVE_TRANSCRIPTS.mkdir(parents=True, exist_ok=True)
        self.path = LIVE_TRANSCRIPTS / f"{session}.jsonl"
        forget_rows(self.path)
        if self.carry_from:
            # The same call, recorded again: keep its speakers (same voices, same letters) and the names given,
            # instead of telling everyone apart and naming them from scratch.
            for of in (speakers.speakers_path, speakers.names_path, speakers.withdrawn_path, speakers.merged_path):
                try:
                    shutil.copyfile(of(self.carry_from), of(self.path))
                except OSError:
                    pass
            minutes_record.mark_part(self.path, self.carry_from)      # one meeting: same notes, one record
            log(f"live transcriber for {session} continues the speakers of {self.carry_from.stem}")
            self.carry_from = None
        MODE.attach(session, self.path)           # read by the transcriber from its first line on
        with open(STATE / "live_transcriber.log", "a") as logf:      # the child keeps its own copy
            self.proc = subprocess.Popen([sys.executable, LIVE_TRANSCRIBER,
                                          str(CURRENT_WAV), str(self.path)], stdout=logf, stderr=logf)
        log(f"live transcriber started for {session} (pid {self.proc.pid})")

    def halt(self):
        """Stop the transcriber now, if it runs: a new recording took the place of its own."""
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()

    def stems_pending(self):
        """True until ensure() has looked for the stem files and found none for STEMS_GRACE_SECS: Minutes may
        still be creating them. After that the recording has no stems (mic-only, no call mode) and the notes
        use Minutes' own transcript."""
        if self.waiting_since is None:
            return True                   # not looked yet (the recording started this very loop)
        return time.time() - self.waiting_since < STEMS_GRACE_SECS

    def _pidfile_alive(self):
        """A transcriber started by an earlier autopilot may still be writing this transcript."""
        try:
            pid = int(self.path.with_suffix(".pid").read_text())
            os.kill(pid, 0)
            return True
        except (OSError, ValueError, AttributeError):
            return False

    def running(self):
        """The transcript is still being written: by our process, or by the one ours deferred to."""
        proc = self.proc
        if proc is None:
            return False
        code = proc.poll()
        return code is None or (code == 4 and self._pidfile_alive())

    def healthy(self):
        """False if the transcriber died with an error during this recording."""
        proc = self.proc                      # ensure() (the main loop) may replace it meanwhile
        if proc is None:
            return False
        code = proc.poll()
        if code == 4 and self._pidfile_alive():
            return True
        if code not in (None, 0):
            with self.lock:                   # StemKick (main loop) may be telling of the empty live files now
                if proc is not self.proc or (code == 3 and self.revive):
                    return False              # replaced, or being started again (it gave up on empty live files)
                first, self.failed_notified = not self.failed_notified, True
                told = code == 3 and STEM_KICK.warned     # no audio reaches it: said already (hence the idle exit)
            if first:
                log(f"live transcriber exited with {code}; falling back to Minutes transcript")
            if first and not told:
                # 5: the speech model is not installed (the transcriber does not download during a meeting).
                body = (LANG.t("n_asr_missing").format(model=config.asr_model_missing(CFG) or "?") if code == 5
                        else LANG.t("n_live_asr_stopped_body"))
                notify(LANG.t("n_live_asr_stopped"), body, sound="Basso", category="problem")
            return False
        return True

    def names(self):
        """{speaker letter: name} for this meeting: given during it, or matched to saved people by voice."""
        if not self.path:
            return {}
        return speakers.resolve_names(self.path, PEOPLE if STORE_VOICEPRINTS else None)

    def name_speakers(self, found, write):
        """Record names the screen taught, never the user's own: their voice is on the microphone."""
        if not self.path or not found:
            return
        path = speakers.names_path(self.path)
        given = speakers.given_names(self.path)
        withdrawn = speakers.withdrawn_names(self.path)
        try:
            snap = json.loads(speakers.speakers_path(self.path).read_text())
        except (OSError, ValueError):
            snap = {}
        voiced = speakers.resolve_names(self.path, PEOPLE if STORE_VOICEPRINTS else None)
        for who, name in found.items():
            parts, name = str(who).split(), str(name).strip()
            if not parts:
                continue
            who = parts[-1]
            if not name and given.get(who):
                # The screen took the name back; a saved voice may name them, but not with that name again.
                old = given.pop(who)
                withdrawn[who] = sorted({*withdrawn.get(who, ()), old})
                write(LANG.t("speaker_unnamed", who=LANG.speaker(i18n.OTHERS, who), name=old) + "\n")
                log(f"speaker {who}: no longer named {old}")
                continue
            if not name or who not in snap or given.get(who) == name:
                continue
            own = {screen_speakers.norm(n) for n in SELF_NAMES if n}
            if screen_speakers.norm(name) in own or screen_speakers.norm(name).split(" ")[0] in own:
                log(f"speaker {who}: not naming them {name}, the user's own name")
                continue
            given[who] = name
            if voiced.get(who) == name:
                # a note "👤 其他人 B 是 Bella" would only repeat what B's lines already show by voice
                log(f"speaker {who} named {name}, as the voice already said")
                continue
            write(LANG.t("speaker_named", who=LANG.speaker(i18n.OTHERS, who), name=name) + "\n")
            log(f"speaker {who} named {name}")
        speakers.atomic_write(path, json.dumps(given, ensure_ascii=False))
        if withdrawn:
            speakers.atomic_write(speakers.withdrawn_path(self.path), json.dumps(withdrawn, ensure_ascii=False))

    def finals(self, minutes):
        """Transcript lines of the last `minutes` minutes, tagged with the speaker ([我] / [其他人] in Chinese)."""
        if not self.path or not self.path.exists():
            return []
        rows = read_rows(self.path)
        names = self.names()
        out = [{"line": i + 1, "ts": r["ts"],
                "text": f"[{LANG.speaker(r['speaker'], speakers.shown_who(r), names)}] {r['text']}"}
               for i, r in enumerate(rows)]
        cutoff = (datetime.now() - timedelta(minutes=minutes)).isoformat(timespec="seconds")
        return [f for f in out if f["ts"] >= cutoff]


LIVE_ASR = LiveASR()
MODE = RecordingMode()


def learn_voices(teacher, transcript):
    """A recording ended: remember the voices the screen agreed on. Not a voice that clearly is another saved person's,
    whatever the screen said: one mixed group would spoil that person's voice for every later meeting."""
    if not STORE_VOICEPRINTS:
        return
    try:
        snap = json.loads(speakers.speakers_path(transcript).read_text())
    except (OSError, ValueError):
        return
    learnable = teacher.learnable()
    lines = speakers.line_vectors(transcript)
    rows = speakers.read_transcript(transcript) if lines else []
    for who, name in teacher.decided.items():
        if who not in snap:
            continue
        vector, count = snap[who]["vector"], snap[who]["count"]
        if lines:
            # Only the lines the screen showed them saying: a group can hold a second person for a turn or two
            # (a few lines of another speaker in one group), and the whole group's voice would carry them.
            mine = [lines[s] for s in teacher.confirmed(rows, who, name) if s in lines]
            if mine:
                mean = np.mean(mine, axis=0)
                vector, count = mean / (np.linalg.norm(mean) + 1e-9), len(mine)
            else:
                count = 0
        other = PEOPLE.contradicts(name, vector)
        if who not in learnable:
            log(f"speaker {who} ({name}): not learnt, screen votes {dict(teacher.votes[who])}")
        elif other:
            log(f"speaker {who} ({name}): not learnt, the voice is {other}'s")
        elif PEOPLE.learn(name, vector, count):
            log(f"speaker {who}: voice saved as {name} from {count} lines, screen votes {dict(teacher.votes[who])}")
        else:
            log(f"speaker {who} ({name}): not learnt, {count} lines the screen confirmed have a voiceprint")


class ScreenNamer:
    """Names the call's voices after who the meeting app marks as speaking (lib/screen_speakers.py), in a thread of
    its own: reading a frame is a Claude call of several seconds, and nothing else waits for it."""

    def __init__(self):
        self.session = None
        self.path = None
        self.teacher = None
        self.thread = None
        self.learning = None

    def finish(self):
        """The recording is over. In a thread: the last frame being read must not hold up the main loop."""
        teacher, path, running = self.teacher, self.path, self.thread
        self.session = self.path = self.teacher = None
        if teacher:
            self.learning = threading.Thread(target=self._learn, args=(teacher, path, running), daemon=True)
            self.learning.start()

    @staticmethod
    def _learn(teacher, path, running):
        try:
            if running:
                running.join(120)
            learn_voices(teacher, path)
        except Exception as e:  # noqa: BLE001
            log(f"learning voices: {e!r}")

    def poll(self, copilot):
        if not (NAME_FROM_SCREEN and LIVE_ASR.session and LIVE_ASR.path and SCREEN_CAP.out_dir
                and SCREEN_CAP.session == LIVE_ASR.session and MODE.now == "call"):   # a room shows no tiles
            return
        if self.thread and self.thread.is_alive():
            return
        if self.session != LIVE_ASR.session:
            self.finish()
            self.session, self.path = LIVE_ASR.session, LIVE_ASR.path
            self.teacher = screen_speakers.ScreenSpeakers(read_speaking_frame, SELF_NAMES, i18n.SELF, log,
                                                          not_them=voice_not_them(self.path),
                                                          line_voice=voice_of_line(self.path))
        self.thread = threading.Thread(target=self._run, args=(copilot, self.teacher, LIVE_ASR.session,
                                                                LIVE_ASR.path, SCREEN_CAP.out_dir), daemon=True)
        self.thread.start()

    @staticmethod
    def _run(copilot, teacher, session, path, frames_dir):
        try:
            t0 = int(session.split("-", 1)[1])            # rec-<the stems' creation time>: where line times start
            # Only names given in this meeting end the screen's work: a saved voice is a guess the screen can overrule
            # (several people can match one saved voice, and the screen would never be asked).
            rows = read_rows(path)
            found = teacher.observe(rows, t0, screen_speakers.Frames(frames_dir), speakers.given_names(path),
                                    shown=LIVE_ASR.names() if LIVE_ASR.path == path else {})
            unsure = teacher.take_unsure()
            if (found or unsure) and LIVE_ASR.session == session:
                held = copilot.stream_lock.acquire(timeout=30)
                try:
                    if unsure:
                        mark_unsure(path, rows, unsure, copilot.write)
                    if found:
                        LIVE_ASR.name_speakers(found, copilot.write)
                finally:
                    if held:
                        copilot.stream_lock.release()
        except Exception as e:  # noqa: BLE001
            log(f"screen naming error: {e!r}")


def mark_unsure(transcript, rows, unsure, write):
    """Lines the screen showed someone else saying than their voice's name: shown without it from now on (in the
    notes from here, the meeting record, Claude's view of the transcript), and told in the notes."""
    starts = {round(float(s), 2) for s, _, _ in unsure}
    with _ROWS_LOCK:
        cached = _ROWS_CACHE.get(Path(transcript))
        speakers.mark_unsure(cached[1] if cached else rows, starts)
    speakers.atomic_write(speakers.unsure_path(transcript), json.dumps(
        {"starts": sorted(speakers.unsure_starts(transcript) | starts)}))
    at = {round(float(r.get("start", -1)), 2): r for r in rows}
    for start, name, old in unsure:
        row = at.get(round(float(start), 2))
        ts = (row or {}).get("ts")
        write(LANG.t("speaker_line_unsure", time=realtime.stamp(ts) if ts else "", name=name, old=old) + "\n")
        log(f"screen: line at {start:.0f}s showed {name}, not {old}: shown without a name")


def voice_not_them(transcript):
    """(group letter, name) -> True when that group's voice so far is clearly not the saved person `name`."""
    if not STORE_VOICEPRINTS:
        return None

    def check(who, name):
        try:
            entry = json.loads(speakers.speakers_path(transcript).read_text()).get(who)
        except (OSError, ValueError, AttributeError):
            return False
        return bool(entry and entry.get("vector")) and PEOPLE.not_them(name, entry["vector"])
    return check


def voice_of_line(transcript):
    """line start -> that line's voiceprint (rec-*.vectors.jsonl, re-read when it grows), or None."""
    if not STORE_VOICEPRINTS:
        return None
    cache = {}

    def get(start):
        try:
            size = speakers.vectors_path(transcript).stat().st_size
        except OSError:
            return None
        if cache.get("size") != size:
            cache["size"], cache["vectors"] = size, speakers.line_vectors(transcript)
        return cache["vectors"].get(round(float(start), 2))
    return get


def read_speaking_frame(path):
    """Who the meeting app marks as speaking in one frame (screen_speakers.PROMPT), or None. The name is read again
    from the frame's own pixels (spelled_name) the first time it is read so."""
    reply = ask_model(screen_speakers.PROMPT, [path], timeout=90, web=False, model=MODELS["screen"])
    data = screen_speakers.parse_reply(reply) if reply else None
    if data and data.get("speaking"):
        data["speaking"] = spelled_name(path, data["speaking"], data.get("name_box"))
    return data


SPELLED = {}             # a name as read on a whole screenshot -> as read on its label at full size
NAME_CROP_HEIGHT = 240   # a name label's crop is enlarged to about this many pixels high


def name_crop(path, box):
    """The part of a frame around a name label at full resolution, enlarged, or None. `box` is the label's
    [left, top, right, bottom] in fractions of the frame, as read on the downscaled screenshot: it is widened by
    half the label's width each side and a label height above and below, as such boxes are rough."""
    from PIL import Image
    try:
        left, top, right, bottom = (float(v) for v in box)
    except (TypeError, ValueError):
        return None
    if not (0 <= left < right <= 1 and 0 <= top < bottom <= 1):
        return None
    with Image.open(path) as im:
        w, h = im.size
        dx, dy = (right - left) * w / 2, max((bottom - top) * h, 0.01 * h)
        crop = im.convert("RGB").crop((int(max(0, left * w - dx)), int(max(0, top * h - dy)),
                                       int(min(w, right * w + dx)), int(min(h, bottom * h + dy))))
    scale = min(4.0, NAME_CROP_HEIGHT / max(1, crop.height))
    if scale > 1:
        crop = crop.resize((int(crop.width * scale), int(crop.height * scale)), Image.Resampling.LANCZOS)
    return crop


def spelled_name(path, name, box):
    """`name` as spelled on its label read at full size. On a typical screen a meeting app's tile labels can be ~13 px
    high, and ~8 px once the screenshot is downscaled for reading, so one character is easily misread: Pip 石貓貓
    can come out as Pip 石錨貓. Each reading is checked once (SPELLED); a crop that cannot be read leaves the name
    as read."""
    key = screen_speakers.norm(name)
    if key in SPELLED:
        return SPELLED[key]
    crop = name_crop(path, box)
    if crop is None:
        return name
    reply = ask_model(screen_speakers.NAME_PROMPT.format(reading=name), [crop], timeout=60, web=False,
                      model=MODELS["screen"])
    if not reply:
        return name                       # no answer this time: tried again on the next frame
    spelled = (screen_speakers.parse_reply(reply) or {}).get("name")
    spelled = spelled.strip() if isinstance(spelled, str) and spelled.strip() else None
    if spelled and spelled != name and not screen_speakers.same_label(name, spelled):
        log(f"screen: {name} reads {spelled} at full size: another label, not taken")
        spelled = None                    # the box was off and the crop showed a neighbour's tile
    elif spelled and spelled != name:
        log(f"screen: {name} reads {spelled} at full size")
    SPELLED[key] = spelled or name
    return SPELLED[key]


class ScreenCap:
    """Runs bin/screen-capture under launchd (its own Screen Recording grant) during a recording. A recording that
    ends while the screen is shared leaves a watch of the screen alone running (`--sharing-watch`, its sharing.json in
    the same folder), so do not disturb lasts until the share is seen to end, WATCH_MAX_SECS at most. The watch is
    noted in WATCH_STATE: an engine restarted meanwhile (new settings) takes it up again (resume_watch)."""

    LABEL = "com.meeting-copilot.screen"
    WATCH_LABEL = "com.meeting-copilot.screen-watch"
    WATCH_STATE = STATE / "sharing-watch.json"     # {"out_dir", "since"}: a watch running, for the next engine too
    WATCH_MAX_SECS = 7200

    def __init__(self):
        self.session = None
        self.video_proc = None
        self.out_dir = None
        self.warned = False
        self.watch_since = None               # the watch after a recording runs since then
        self.paused = False          # stopped for a gap in its recording (G-04): ensure() goes on into the session

    def pause(self):
        """The recording stopped in Minutes, maybe for good (maybe for privacy): no capture meanwhile, not even the
        watch of a shared screen (do not disturb then goes by the last look, STICKY_SECS)."""
        if self.session and not self.paused:
            self.stop(watch=False)
            self.paused = True
            log(f"screen capture paused for {self.session}")

    def running(self):
        """Running, or being started: launchd shows a job it just loaded as "xpcproxy" for a moment."""
        r = run([LAUNCHCTL, "print", f"gui/{os.getuid()}/{self.LABEL}"], timeout=5)
        return bool(r and r.returncode == 0 and ("state = running" in r.stdout or "state = xpcproxy" in r.stdout))

    @staticmethod
    def sharing_title_args():
        """Window titles that mean "the screen is shared", besides the helper's own (do not disturb, lib/dnd.py)."""
        titles = CFG.get("notify", {}).get("sharing_titles", []) or []
        if isinstance(titles, str):
            titles = [titles]                 # one title written without the brackets
        elif not isinstance(titles, list):
            log(f"[notify] sharing_titles is not a list of titles: {titles!r} (ignored)")
            titles = []
        args = []
        for pattern in titles:
            if isinstance(pattern, str) and pattern.strip():
                args += ["--sharing-title", pattern.strip()]
        return args

    def ensure(self, session, notes=None):
        """Capture for the recording of `session`. `notes`: the live notes of the meeting, for the video of the
        session that ends here (as meeting_over() makes it)."""
        if not SCREEN.get("enabled", True) or not session or (session == self.session and not self.paused):
            return
        resumed = session == self.session
        ended = self.session if self.session and not resumed else None
        self.stop(watch=False)
        self.stop_watch(always=True)          # the capture itself watches the screen again
        if ended:
            # The last session's frames (a recording that ended, or files Minutes made anew): its video, as the
            # meeting's end makes it, not frames left without one.
            self.make_video(notes)
            log(f"screen capture of {ended} over{' (paused)' if self.paused else ''}: its video")
        self.session, self.paused = session, False
        if resumed:
            log(f"screen capture resumed for {session}")
        else:
            self.warned = False               # judged per recording: permission may have been granted since
        self.out_dir = STATE / "screens" / session
        self.out_dir.mkdir(parents=True, exist_ok=True)
        (self.out_dir / "STOP").unlink(missing_ok=True)
        args = [SCREEN_CAPTURE, str(self.out_dir), "--interval", str(SCREEN.get("interval_secs", 1)),
                "--stop-file", str(self.out_dir / "STOP")]
        target = SCREEN.get("target", "all")
        if target.startswith("app:"):
            args += ["--app", target[4:]]
        else:
            args += ["--displays", "main" if target in ("main", "display") else "all"]
        args += self.sharing_title_args()
        import plistlib
        plist = STATE / f"{self.LABEL}.plist"
        with open(plist, "wb") as plist_file:
            plistlib.dump({"Label": self.LABEL, "ProgramArguments": args, "RunAtLoad": True, "KeepAlive": False,
                       "StandardOutPath": str(self.out_dir / "capture.out"),
                       "StandardErrorPath": str(self.out_dir / "capture.err")}, plist_file)
        ok, attempt = self._load(self.LABEL, plist)
        log(f"screen capture started for {session}: {'ok' if ok else 'failed'}"
            + (f" (attempt {attempt + 1})" if ok and attempt else ""))

    def _load(self, label, plist):
        """The launchd job `label` again, from `plist`: (loaded, the attempt that did it). bootout returns before
        launchd has let go of the old job; bootstrapping the new one meanwhile fails (a recording restarted within a
        call lost its screen capture this way): wait for it to go, and try again."""
        run([LAUNCHCTL, "bootout", f"gui/{os.getuid()}/{label}"], timeout=10)
        ok = False
        for attempt in range(4):
            gone = False
            for _ in range(20):
                if not self.loaded(label):
                    gone = True
                    break
                time.sleep(0.5)
            r = run([LAUNCHCTL, "bootstrap", f"gui/{os.getuid()}", str(plist)], timeout=10)
            # launchd can answer "5: Input/output error" although it loaded the job (app/tools/launchd-start.sh):
            # loaded counts, when the old job had gone first.
            ok = bool(r and r.returncode == 0) or (gone and self.loaded(label))
            if ok:
                break
            time.sleep(1)
        return ok, attempt

    def loaded(self, label=None):
        r = run([LAUNCHCTL, "print", f"gui/{os.getuid()}/{label or self.LABEL}"], timeout=5)
        return bool(r and r.returncode == 0)

    def check_permission(self):
        """Warn once per recording if the tool is being refused by macOS (then Minutes' screenshots are used)."""
        err = self.out_dir / "capture.err" if self.out_dir else None
        if self.warned or not err or not err.exists():
            return
        if "TCC" in err.read_text(errors="replace"):
            self.warned = True
            log("screen capture: no Screen Recording permission; using Minutes screenshots")
            notify(LANG.t("n_screen_denied"), LANG.t("n_screen_denied_body"),
                   sound="Basso", category="problem")

    def make_video(self, notes):
        """Review video of the captured frames, in the background; linked from the live notes."""
        helper = Path(FRAMES_TO_VIDEO)
        if not SCREEN.get("video", True) or not self.out_dir or not (helper.exists() or shutil.which("ffmpeg")):
            return
        out = STATE / "video" / f"{self.session}.mp4"
        cmd = [sys.executable, SCREEN_VIDEO, str(self.out_dir), str(out)]
        if notes:
            cmd.append(str(notes))
        with open(STATE / "video.log", "a") as logf:
            self.video_proc = subprocess.Popen(cmd, stdout=logf, stderr=subprocess.STDOUT)

    def video_running(self):
        return self.video_proc is not None and self.video_proc.poll() is None

    def stop(self, watch=True):
        """The capture stops. With `watch` (a recording ended), a screen shared now goes on being watched."""
        if self.out_dir:
            (self.out_dir / "STOP").touch()
        run([LAUNCHCTL, "bootout", f"gui/{os.getuid()}/{self.LABEL}"], timeout=10)
        if watch and self.out_dir and DND.reason() in ("sharing", "presenting"):
            self.watch_sharing()

    def watch_sharing(self, since=None):
        """The screen alone, every few seconds, after the recording: is it still shared (sharing.json)? `since`: the
        watch began then (started again with other settings): WATCH_MAX_SECS count from there."""
        stop = self.out_dir / "STOP-WATCH"
        stop.unlink(missing_ok=True)
        first = since is None                 # else taken up again by a new engine, with new sharing titles
        since = time.time() if first else since
        titles = self.sharing_title_args()
        args = [SCREEN_CAPTURE, "--sharing-watch", str(self.out_dir), "--every", "3", "--stop-file", str(stop),
                "--max-secs", str(max(1, int(self.WATCH_MAX_SECS - (time.time() - since))))] + titles
        import plistlib
        plist = STATE / f"{self.WATCH_LABEL}.plist"
        with open(plist, "wb") as plist_file:
            plistlib.dump({"Label": self.WATCH_LABEL, "ProgramArguments": args, "RunAtLoad": True,
                           "KeepAlive": False, "StandardErrorPath": str(self.out_dir / "watch.err")}, plist_file)
        ok, attempt = self._load(self.WATCH_LABEL, plist)      # a watch of an earlier meeting may be letting go
        self.watch_since = since
        speakers.atomic_write(self.WATCH_STATE, json.dumps({"out_dir": str(self.out_dir), "since": since,
                                                            "titles": titles}))
        log(("screen shared as the recording ended: watching it" if first
             else "watching the shared screen again, with the new sharing titles")
            + f" ({'ok' if ok else 'failed'}" + (f", attempt {attempt + 1}" if ok and attempt else "") + ")")

    def check_watch(self):
        """Every pass: the watch ends once the share is seen to end (or after WATCH_MAX_SECS)."""
        if self.watch_since is None:
            return
        if DND.reason() not in ("sharing", "presenting") or time.time() - self.watch_since > self.WATCH_MAX_SECS:
            log("screen no longer shared: watch stopped")
            self.stop_watch()

    def stop_watch(self, always=False):
        if self.watch_since is None and not always:
            return
        if self.out_dir:
            (self.out_dir / "STOP-WATCH").touch()
        run([LAUNCHCTL, "bootout", f"gui/{os.getuid()}/{self.WATCH_LABEL}"], timeout=10)
        self.watch_since = None
        self.WATCH_STATE.unlink(missing_ok=True)

    def resume_watch(self):
        """At startup: the watch of a shared screen an engine before this one left running (it restarted for new
        settings) is taken up again, so do not disturb goes on following the share; one that is over is cleaned up."""
        try:
            data = json.loads(self.WATCH_STATE.read_text())
        except (OSError, ValueError):
            return
        data = data if isinstance(data, dict) else {}
        out_dir, since = data.get("out_dir"), data.get("since")
        folder = Path(out_dir) if isinstance(out_dir, str) and out_dir else None
        # Only while the settings still want it: screen capture on, and do not disturb following shared screens.
        wanted = SCREEN.get("enabled", True) and DND.mode == "auto" and DND.auto_when & {"sharing", "presenting"}
        if (wanted and folder and folder.is_dir() and isinstance(since, (int, float)) and not isinstance(since, bool)
                and time.time() - since <= self.WATCH_MAX_SECS and self.loaded(self.WATCH_LABEL)):
            self.out_dir = folder
            if data.get("titles", self.sharing_title_args()) != self.sharing_title_args():   # none kept: unchanged
                self.watch_sharing(since=float(since))           # the job again, with the titles it looks for now
            else:
                self.watch_since = float(since)
                log(f"watching the shared screen again (since {int(time.time() - since)} s, {folder.name})")
            return
        if folder and folder.is_dir():
            (folder / "STOP-WATCH").touch()
        run([LAUNCHCTL, "bootout", f"gui/{os.getuid()}/{self.WATCH_LABEL}"], timeout=10)
        self.WATCH_STATE.unlink(missing_ok=True)


SCREEN_CAP = ScreenCap()
SCREEN_NAMER = ScreenNamer()


class _Names(dict):
    """Meeting file names with when the file was created (MeetingRecord's lists on disk): the newest are kept."""

    def __init__(self, saved=None):
        super().__init__()
        if isinstance(saved, dict):
            self.update({str(k): float(v) for k, v in saved.items()
                         if isinstance(v, (int, float)) and not isinstance(v, bool)})
        elif isinstance(saved, list):            # an older engine's list of names
            for name in saved:
                if isinstance(name, str):
                    self.add(name)

    def add(self, name, born=None):
        if born is None:
            born = time.time()
            for folder in (MEETINGS_DIR, MEETINGS_DIR / ".parts"):
                try:
                    born = MeetingRecord._born(folder / name)
                    break
                except OSError:
                    continue
        self[name] = float(born)

    def discard(self, name):
        self.pop(name, None)

    def keep(self, n):
        """Keeps the `n` created last; when the newest dropped was created, or None."""
        if len(self) <= n:
            return None
        ordered = sorted(self.items(), key=lambda kv: kv[1])
        dropped = ordered[:len(self) - n]
        for name, _ in dropped:
            del self[name]
        return dropped[-1][1]


class MeetingRecord:
    """Minutes' meeting files get our transcript (lib/minutes_record.py): once Minutes has written one for a recording
    we transcribed, its transcript is replaced by ours and `minutes resummarize` writes the summary from it. Only
    files written since this started doing it are touched, one at a time.
    Every new meeting file, whoever started its recording, ends in one "notes ready" notice: once its summary is
    rewritten, or at once when there is nothing of ours to put in it. Minutes' own "processing complete" notice is off
    (tools/setup_minutes.py): this one keeps to do not disturb. Only files created since announcing began
    (announce_since: the first run of an engine that announces) are announced.
    A file whose summary is being rewritten is `pending`: when the engine stopped before that ended, it is rewritten
    again after the restart, then announced. A rewrite that fails is tried again RETRY_SECS later (once the model can
    be reached), TRIES times at most or for GIVE_UP_SECS; then the notice says the summary could not be written.
    `done` keeps the names of the KEEP files created last, with when they were created; a file no newer than the
    newest one dropped (pruned_before: by its creation and its meeting's start, never by its modification time, which
    our rewrites change) is never looked at, or announced, again."""

    # {"since", "announce_since", "pruned_before": epoch, "done", "announced", "pending": {file name: created},
    #  "tries": {file name: {"n": failed rewrites, "first": when the first failed}}}
    PATH = STATE / "meeting-records.json"
    SETTLE_SECS = 15                          # a meeting file this fresh may still be being written
    KEEP = 5000
    TRIES = 3
    RETRY_SECS = 300
    GIVE_UP_SECS = 7200

    def __init__(self):
        try:
            data = json.loads(self.PATH.read_text())
            data = data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            data = {}
        self.since = data.get("since") or time.time()
        self.announce_since = data.get("announce_since") or (self.since if not data else time.time())
        self.pruned_before = data.get("pruned_before") or 0.0
        self.done = _Names(data.get("done"))
        self.announced = _Names(data.get("announced"))   # meeting files whose "notes ready" went out (once each)
        self.pending = _Names(data.get("pending"))       # being resummarized: announced once that ends
        tries = data.get("tries")
        self.tries = {k: v for k, v in tries.items() if isinstance(v, dict)} if isinstance(tries, dict) else {}
        for name in self.pending:                        # cut short by a restart: rewritten again, then announced
            self.done.discard(name)
        self._eligible = False                           # the file being looked at was created since announce_since
        self._gave_up = set()                            # files whose open live transcript was used as it was (logged)
        self.recording = False
        self.filled = set()                   # sets of parts whose call gaps were looked for (lib/call_gaps.py)
        self.look_again = {}                  # meeting file -> when a waiting one is looked at again
        self.proc = None
        self.target = None
        self.filling = None                   # the meeting file being filled from, while self.proc fills it
        self.filling_key = None               # and its set of parts (self.filled)
        # A refill (the record written already): the parts' sizes before any of its runs (grown: lines were added).
        self.sizes = None
        # Parts key -> (first meeting file, parts' sizes before): meetings whose record was written while a recording
        # went on, their gaps to fill once it ends (no speech models beside a recording) and the record written again
        # if lines were added. Not kept across restarts: tools/fill_call_gaps.py fills one by hand.
        self.deferred = {}
        if not data or "announce_since" not in data:
            self._save()                      # older meeting files are never touched (or announced), across restarts

    def _save(self):
        dropped = self.done.keep(self.KEEP)
        if dropped is not None:
            self.pruned_before = max(self.pruned_before, dropped)
        self.announced.keep(self.KEEP)
        speakers.atomic_write(self.PATH, json.dumps({
            "since": self.since, "announce_since": self.announce_since, "pruned_before": self.pruned_before,
            "done": self.done, "announced": self.announced, "pending": self.pending, "tries": self.tries}))

    def announce(self, md, problem=None):
        """The one "notes ready" of meeting file `md` (a refill that writes its record again says nothing new); with
        `problem`, that the meeting was recorded but its summary could not be written. The list is saved (with the
        rest of the file's changes) before the notice goes out: an engine stopped in between does not notify twice."""
        self.pending.pop(md.name, None)
        self.tries.pop(md.name, None)
        new = md.name not in self.announced
        self.announced.add(md.name)
        self._save()
        if not new:
            return
        if problem:
            log(f"meeting done without a summary: {md.name} ({problem})")
            notify(LANG.t("n_minutes_no_summary"), LANG.t("n_minutes_no_summary_body", name=md.name, problem=problem),
                   sound="Basso", category="done", detail={"name": md.name, "problem": problem})
        else:
            log(f"meeting done: {md.name}")
            notify(LANG.t("n_minutes_done"), md.name, category="done")

    def eligible(self):
        """The file being looked at was created since announcing began."""
        return self._eligible

    @staticmethod
    def _born(md):
        """When meeting file `md` was created (its modification time where the system does not say)."""
        st = md.stat()
        return getattr(st, "st_birthtime", st.st_mtime)

    def _seen_long_ago(self, md):
        """Older than the files dropped from `done`: looked at back then, so never again. By its creation and its
        meeting's start (a rewrite that replaces the file makes it new), not by when it was last written."""
        if not self.pruned_before:
            return False
        try:
            start = minutes_record.meeting_start(md.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            start = None
        born = self._born(md)
        return min(born, start or born) <= self.pruned_before

    def _summary_failed(self, md, code, now):
        """`minutes resummarize` failed: tried again later, or given up on with a notice that says so."""
        why = MODEL_CHECK.problem or f"minutes resummarize exit {code}"
        tried = self.tries.setdefault(md.name, {"n": 0, "first": now})
        tried["n"] = int(tried.get("n", 0)) + 1
        if tried["n"] >= self.TRIES or now - float(tried.get("first", now)) >= self.GIVE_UP_SECS:
            log(f"meeting record {md.name}: no summary after {tried['n']} tries ({why})")
            if md.name in self.pending:
                self.announce(md, problem=why)
            else:
                self.tries.pop(md.name, None)
                self._save()
            return
        log(f"meeting record {md.name}: summary failed ({why}); trying again later")
        self.done.discard(md.name)
        self.look_again[md.name] = now + self.RETRY_SECS
        self._save()

    def _waits_for_the_model(self, name, now):
        """A failed rewrite is tried again only once the model can be reached (or given up on after GIVE_UP_SECS)."""
        tried = self.tries.get(name)
        if not tried or not MODEL_CHECK.problem:
            return False
        if now - float(tried.get("first", now)) >= self.GIVE_UP_SECS:
            md = MEETINGS_DIR / name
            self.done.add(name)
            if name in self.pending:
                self.announce(md, problem=MODEL_CHECK.problem)
            else:
                self.tries.pop(name, None)
                self._save()
        return True

    def poll(self, processing, recording=False):
        self.recording = recording
        if self.proc:
            if self.proc.poll() is None:
                if recording and self.filling:
                    # A recording began: no speech models beside it (Minutes overloads). Looked at again after.
                    log(f"call gaps of {self.filling.name}: stopped for a recording")
                    self.proc.terminate()
                    try:
                        self.proc.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        self.proc.kill()
                        self.proc.wait()
                    self.filled.discard(self.filling_key)
                    if self.sizes is not None:      # the sizes from before: lines it added count after
                        self.deferred[self.filling_key] = (self.filling, self.sizes)
                    self.proc = self.target = self.filling = self.sizes = None
                return
            if self.filling:
                log(f"call gaps of {self.filling.name}: done (exit {self.proc.returncode})")
                if self.sizes is not None and any(self._size(p) != n for p, n in self.sizes.items()):
                    self.done.discard(self.filling.name)          # lines were added: its record is written again
                    self._save()
            else:
                code = self.proc.returncode
                log(f"meeting record {self.target.name}: summary rewritten (exit {code})")
                if code != 0 and self.target.exists():
                    self._summary_failed(self.target, code, time.time())
                elif code != 0:                   # the file is gone (moved, deleted): nothing to announce
                    self.pending.pop(self.target.name, None)
                    self.tries.pop(self.target.name, None)
                    self._save()
                elif self.target.name in self.pending:
                    self.announce(self.target)
                else:
                    self.tries.pop(self.target.name, None)
            self.proc = self.target = self.filling = self.sizes = None
        if processing:
            return
        now = time.time()
        if self.deferred and not recording and not LIVE_ASR.running():
            key, (first, sizes) = self.deferred.popitem()
            if first.exists() and self._start_fill(first, key, sizes):
                return
        for md in sorted(MEETINGS_DIR.glob("*.md"), key=lambda p: p.stat().st_mtime):
            mtime = md.stat().st_mtime
            if md.name in self.done or mtime < self.since or now - mtime < self.SETTLE_SECS:
                continue
            if now < self.look_again.get(md.name, 0) or self._waits_for_the_model(md.name, now):
                continue
            if self._seen_long_ago(md):
                self.done.add(md.name)        # rewritten since (by us or Minutes): not a new meeting
                self._save()
                continue
            waiting = self._fill(md, now)
            if waiting == "later":
                self.look_again[md.name] = now + self.SETTLE_SECS
                continue                      # this meeting waits (a part not written yet, or a recording)
            if waiting:
                return                        # filling a part's gaps first
            self.done.add(md.name)
            self.look_again.pop(md.name, None)
            self._eligible = self._born(md) >= self.announce_since or md.name in self.pending
            done = self._rebuild(md)
            if done is None:                  # parts not all written, or our transcript still being written
                self.done.discard(md.name)
                self.look_again[md.name] = now + self.SETTLE_SECS
                continue
            if not done and self.eligible():  # nothing of ours to put in it (started in Minutes, no live transcript)
                self.announce(self.meeting_of(md))   # a later part's file: the meeting's record (saved, once per file)
            else:
                self._save()                  # once per file
            if done:
                return                        # its summary is being rewritten: announced once that ends

    def _fill(self, md, now):
        """Before the record is written: the call's speech the meeting missed (its call stem silent while live,
        2026-11-24/25) is looked for in the stems Minutes saved, for all its parts, by tools/fill_call_gaps.py run on
        its first file. Each set of parts is filled once (a part added later makes a new set). True while that runs;
        "later" when this meeting waits (a part with no saved stem not written yet); None when done, when there is
        nothing to do, or when a recording goes on (filled after it: self.deferred). Minutes saves a recording's stems before its meeting
        file, so a written part with no call stem has none."""
        if not FILL_GAPS:
            return None
        try:
            started = minutes_record.meeting_start(md.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            return None
        live = minutes_record.live_transcript(LIVE_TRANSCRIPTS, started) if started else None
        if not live or live == LIVE_ASR.path:
            return None
        parts = minutes_record.parts(live) or [live]
        key = ",".join(p.name for p in parts)
        if key in self.filled or LIVE_ASR.path in parts:
            return None                       # filled already, or the meeting goes on (_rebuild waits for it too)
        def written(part):
            epoch = minutes_record.epoch_of(part)
            return (minutes_record.meeting_file(MEETINGS_DIR, epoch)
                    or minutes_record.meeting_file(MEETINGS_DIR / ".parts", epoch))

        stems = []
        for part in parts:
            stem = minutes_record.saved_stem(MEETINGS_DIR, minutes_record.epoch_of(part))
            if stem is None:
                try:
                    young = now - part.stat().st_mtime < self.PART_WAIT_SECS
                except OSError:
                    young = False
                if young and written(part) is None:
                    return "later"            # Minutes has not written this part yet: its stems come with it
            stems.append(stem)
        if not any(stems):
            self.filled.add(key)
            return None
        # The meeting's record: its earliest part's file there is (as _rebuild_parts).
        first = next((f for f in map(written, parts) if f), md) if len(parts) > 1 else md
        if getattr(self, "recording", False) or LIVE_ASR.running():
            # No speech models beside a recording or its transcriber (Minutes overloads): the record is written
            # now, its gaps filled once that recording ends, and the record written again if any were.
            if key not in self.deferred:
                self.deferred[key] = (first, {p: self._size(p) for p in parts})
                log(f"call gaps of {first.name}: after the recording going on")
            return None
        log(f"call gaps of {first.name}: looking in {', '.join(s.name for s in stems if s)}")
        return self._start_fill(first, key) or None

    @staticmethod
    def _size(path):
        try:
            return path.stat().st_size
        except OSError:
            return None

    def _start_fill(self, first, key, sizes=None):
        """Runs tools/fill_call_gaps.py on `first`; `sizes`: a refill's parts' sizes from before. False when it
        could not start."""
        self.filled.add(key)
        try:
            with open(STATE / "fill_call_gaps.log", "a") as out:
                self.proc = subprocess.Popen([sys.executable, str(FILL_CALL_GAPS), str(first), "--apply",
                                              "--no-record", "--stems-only"], stdin=subprocess.DEVNULL, stdout=out,
                                             stderr=subprocess.STDOUT)
        except OSError as e:
            log(f"call gaps of {first.name}: could not start ({e!r}); the record is written without")
            return False
        self.filling, self.target, self.filling_key, self.sizes = first, first, key, sizes
        return True

    @staticmethod
    def meeting_of(md):
        """The meeting file `md` ends up in: the first part's, when it is a later part of a restarted recording."""
        try:
            started = minutes_record.meeting_start(md.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            return md
        live = minutes_record.live_transcript(LIVE_TRANSCRIPTS, started) if started else None
        first = minutes_record.first_part(live) if live else None
        if not first or first == live:
            return md
        return minutes_record.meeting_file(MEETINGS_DIR, minutes_record.epoch_of(first)) or md

    PART_WAIT_SECS = 1800                     # a later part's meeting file this long overdue is given up on

    DRAIN_MAX_SECS = 1800                     # a live transcript still written this long after its meeting file

    def _stalled(self):
        """The live transcript has not grown for dnd.TAIL_MAX_SECS (a hung transcriber, or a pid used again)."""
        try:
            return time.time() - LIVE_ASR.path.stat().st_mtime >= dnd.TAIL_MAX_SECS
        except (OSError, AttributeError):
            return True

    def _draining(self, md):
        """Whether our transcript of meeting file `md`'s recording, still the live one, may still be written: its
        transcriber draining the last seconds, slowly maybe. Not once it has stalled, nor DRAIN_MAX_SECS after Minutes
        wrote the file (its notes ready would be held for good): then it is used as it is."""
        if not LIVE_ASR.session:
            return False
        stalled, waited = self._stalled(), time.time() - self._born(md)
        if not stalled and waited < self.DRAIN_MAX_SECS:
            return True
        if md.name not in self._gave_up:
            self._gave_up.add(md.name)
            why = "no longer written" if stalled else f"still written {int(waited)} s after its meeting file"
            log(f"meeting record {md.name}: its live transcript is still open ({why}); using it as it is")
        return False

    def _rebuild(self, md):
        """True when `md` (or the first meeting file of its meeting) got our transcript and is being resummarized;
        None to look again later (a meeting recorded in parts, still going or not all its files written; or our
        transcript of it still being written: the transcriber draining its last seconds)."""
        text = md.read_text(encoding="utf-8", errors="replace")
        started = minutes_record.meeting_start(text)
        live = minutes_record.live_transcript(LIVE_TRANSCRIPTS, started) if started else None
        if not live:
            return False
        if live == LIVE_ASR.path and self._draining(md):
            return None
        parts = minutes_record.parts(live)
        if len(parts) > 1:
            return self._rebuild_parts(md, parts)
        names = speakers.resolve_names(live, PEOPLE if STORE_VOICEPRINTS else None)

        def label(row):
            return USER_NAME if row.get("speaker") == i18n.SELF else LANG.speaker(i18n.OTHERS, speakers.shown_who(row),
                                                                                    names)

        new = minutes_record.with_transcript(text, minutes_record.transcript_lines(minutes_record.read_rows(live), label))
        if not new:
            return False
        md.write_text(new, encoding="utf-8")
        log(f"meeting record {md.name}: transcript from {live.name}")
        return self._resummarize(md)

    def _rebuild_parts(self, md, parts):
        """One meeting in several recordings (restarted after the call's audio was lost): the first part's meeting
        file gets the transcript of all of them, and the later parts' files move to .parts/ beside it."""
        files = [minutes_record.meeting_file(MEETINGS_DIR, minutes_record.epoch_of(p))
                 or minutes_record.meeting_file(MEETINGS_DIR / ".parts", minutes_record.epoch_of(p)) for p in parts]
        if LIVE_ASR.path in parts:
            own = files[parts.index(LIVE_ASR.path)]
            if own is not None and self._draining(own):
                return None                               # its last seconds are being written
            if own is None and (self.recording or (LIVE_ASR.running() and not self._stalled())):
                return None                               # the meeting goes on (its last part's file waited for below)
        missing = [p for p, f in zip(parts, files) if f is None]
        if missing and time.time() - max(p.stat().st_mtime for p in missing) < self.PART_WAIT_SECS:
            return None                                   # Minutes is still writing a part's file
        target = next((f for f in files if f), md)   # the earliest part's file there is (stays the record)
        names = speakers.resolve_names(parts[-1], PEOPLE if STORE_VOICEPRINTS else None)   # carried part to part

        def label(row):
            return USER_NAME if row.get("speaker") == i18n.SELF else LANG.speaker(i18n.OTHERS, speakers.shown_who(row),
                                                                                    names)

        lines = minutes_record.merged_lines(parts, label, lambda secs: LANG.t("record_gap", secs=secs))
        new = minutes_record.with_transcript(target.read_text(encoding="utf-8", errors="replace"), lines)
        if not new:
            return False
        target.write_text(new, encoding="utf-8")
        moved = []
        for f in files:
            if f and f != target and f.parent.name != ".parts":        # not one moved there before
                dest = MEETINGS_DIR / ".parts" / f.name
                dest.parent.mkdir(exist_ok=True)
                shutil.move(str(f), str(dest))
                self.done.add(f.name)
                moved.append(f.name)
        self.done.add(target.name)            # saved by poll() with the rest of this file
        log(f"meeting record {target.name}: transcript from {', '.join(p.name for p in parts)}"
            + (f"; {', '.join(moved)} moved to .parts/" if moved else ""))
        return self._resummarize(target)

    def _resummarize(self, md):
        self.target = md
        if self.eligible() and md.name not in self.announced:
            self.pending.add(md.name)         # announced when this ends, or after a restart if it never does
        self.proc = subprocess.Popen([str(MINUTES), "resummarize", str(md), "--apply"], stdin=subprocess.DEVNULL,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True


MEETING_RECORD = MeetingRecord()


class MinutesJobs:
    """Minutes' job after a recording (its transcript, which MeetingRecord then replaces) can fail, and Minutes tells
    nobody: the meeting then has no file in ~/meetings at all. Once a recording or Minutes' processing ends its
    jobs are read, again every CHECK_SECS while the latest is still under way; a failed latest job is logged,
    notified once and shown as a problem until a later job succeeds.
    Also fetches, while idle, the Whisper model our recordings ask for when it is missing (minutes_record)."""

    PATH = STATE / "minutes-jobs.json"        # {"reported": [failed jobs already notified, oldest first]}
    MODEL_RETRY_SECS = 3600
    CHECK_SECS = 30
    # Every state Minutes ends a job in (tests/contracts.py checks). "needs-review": a recording with almost nothing
    # in it (2026-11-25: 6 s started and stopped by mistake, 2 words), its raw capture kept and its file written.
    DONE = ("complete", "failed", "cancelled", "needs-review")

    def __init__(self):
        try:
            self.reported = [str(k) for k in json.loads(self.PATH.read_text()).get("reported", [])]
        except (OSError, ValueError, AttributeError, TypeError):
            self.reported = []
        self.pending = True                   # read the jobs once at start too
        self.busy = False                     # Minutes' latest job is queued or running (as last read)
        self.checked_at = 0.0
        self.problem = None
        self.download = None
        self.download_at = 0.0
        self.partial = None                   # the model file our download writes: removed if it is cut short

    def _drop_partial(self):
        """A download cut short can leave a model file that looks installed (and then every job fails with it)."""
        if self.partial:
            self.partial.unlink(missing_ok=True)
            self.partial = None

    def poll(self, recording, processing):
        if recording and self.download and self.download.poll() is None:
            self.download.terminate()         # no download while a meeting is recorded; tried again later
            self.download = None
            self.download_at = 0.0
            self._drop_partial()
            log("minutes model download stopped: a recording started")
        if recording or processing:
            self.pending = True               # a recording's job comes once it stops, even a quick one
            return
        if self.pending and time.time() - self.checked_at >= self.CHECK_SECS:
            self.checked_at = time.time()
            self.pending = not self._check_jobs()
        self._fetch_model()

    def _check_jobs(self):
        """Read Minutes' jobs: True once the latest is finished (or there is none to wait for)."""
        r = run([MINUTES, "jobs", "--all", "--json", "--limit", "10"], timeout=30)
        try:
            jobs = json.loads(r.stdout) if r and r.returncode == 0 else None
        except ValueError:
            jobs = None
        if not isinstance(jobs, list):
            self.busy = False                 # unknown: nothing waits on it
            return False                      # no answer: asked again later
        jobs = sorted((j for j in jobs if isinstance(j, dict) and j.get("mode", "meeting") == "meeting"),
                      key=lambda j: str(j.get("created_at", "")))
        if not jobs:
            self.busy = False
            return True
        last = jobs[-1]
        self.busy = last.get("state") not in self.DONE
        if self.busy:
            return False                      # queued or still running: it may yet fail
        if last.get("state") != "failed":
            if self.problem:
                log("minutes job: ok again")
            self.problem = None
            return True
        error = (str(last.get("error") or "?").strip().splitlines() or ["?"])[0]
        self.problem = LANG.t("n_minutes_job_failed_body", title=last.get("title") or "?", error=error)
        key = str(last.get("id") or last.get("created_at") or error)
        if key not in self.reported:
            log(f"minutes job {key} failed: {error}")
            notify(LANG.t("n_minutes_job_failed"), self.problem, sound="Basso", category="problem")
            self.reported = (self.reported + [key])[-50:]
            speakers.atomic_write(self.PATH, json.dumps({"reported": self.reported}))
        return True

    def _fetch_model(self):
        if self.download and self.download.poll() is None:
            return
        if self.download:
            log(f"minutes model download ended (exit {self.download.returncode})")
            if self.download.returncode != 0:
                self._drop_partial()
            self.download = None
        if time.time() - self.download_at < self.MODEL_RETRY_SECS:
            return
        self.download_at = time.time()
        model = minutes_record.recording_model_missing()
        if model:
            log(f"minutes: the {model} model our recordings use is missing; downloading it")
            self.partial = minutes_record.recording_model_path()
            self.download = subprocess.Popen([str(MINUTES), "setup", "--model", model, "--download-only"],
                                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                             stderr=subprocess.DEVNULL)


MINUTES_JOBS = MinutesJobs()


class RecordOutcomes:
    """The outcome a user expects after a meeting, checked at the end: its file in ~/meetings, whatever the cause
    when it is missing (a failed Minutes job has its own, more precise notice). Each meeting is matched to its own
    file by its start, as MeetingRecord does, and the list is kept on disk so a restart does not drop it.
    A meeting is given up on WAIT_SECS after it stopped, and only while Minutes is not busy: a job still queued
    behind another is waited for. A missing one is notified once and shown (outside recordings) until its file
    turns up, or for a day."""

    PATH = STATE / "record-outcomes.json"     # {"waiting": [...], "missing": [...]}: {"started", "stopped", "title"}
    WAIT_SECS = 1800
    MIN_SECS = 60                             # shorter recordings are not followed (started by mistake)
    KEEP_SECS = 86400
    CHECK_SECS = 30
    FRESH_SECS = 1                            # a scan this old is this pass's: not read again for a fresh look

    def __init__(self):
        try:
            data = json.loads(self.PATH.read_text())
            self.waiting, self.missing = list(data.get("waiting", [])), list(data.get("missing", []))
        except (OSError, ValueError, AttributeError):
            self.waiting, self.missing = [], []
        self.checked_at = 0.0
        self._scan = None                     # (when, [(start, meeting file)]): the last scan_meeting_files()

    def _save(self):
        speakers.atomic_write(self.PATH, json.dumps({"waiting": self.waiting, "missing": self.missing},
                                                    ensure_ascii=False))

    def find(self, started, fresh=False):
        """Minutes' meeting file of the recording that started at `started` (the closest start within MATCH_SECS),
        or None. The files are read (all of them) at most every CHECK_SECS, for this and for main()'s meeting-done
        notice alike; `fresh`: read now, unless they were a moment ago (FRESH_SECS: this pass)."""
        now = time.time()
        if (self._scan is None or now - self._scan[0] >= self.CHECK_SECS
                or (fresh and now - self._scan[0] >= self.FRESH_SECS)):
            self._scan = (now, scan_meeting_files())
        near = [(abs(at - started), md) for at, md in self._scan[1] if abs(at - started) <= minutes_record.MATCH_SECS]
        return min(near, key=lambda n: n[0])[1] if near else None

    def add(self, started, stopped, title):
        """A recording stopped. `started` is the meeting's first start (a restart after lost call audio continues
        the same meeting, whose later parts' files join the first one's)."""
        if started and stopped - started >= self.MIN_SECS:
            self.waiting.append({"started": started, "stopped": stopped, "title": title or "?"})
            self._save()

    def withdraw(self, started, stopped):
        """The recording added as stopped at `stopped` goes on after all (Minutes' status was off for a while)."""
        kept = [m for m in self.waiting if (m["started"], m["stopped"]) != (started, stopped)]
        if len(kept) != len(self.waiting):
            self.waiting = kept
            self._save()

    def poll(self, recording, processing):
        now = time.time()
        if now - self.checked_at < self.CHECK_SECS or not (self.waiting or self.missing):
            return
        self.checked_at = now
        before = (len(self.waiting), len(self.missing))
        found = lambda m: self.find(m["started"], fresh=True) is not None    # not missing by a scan of a while ago
        self.waiting = [m for m in self.waiting if not found(m)]
        self.missing = [m for m in self.missing if not found(m) and now - m["stopped"] < self.KEEP_SECS]
        busy = recording or processing or MINUTES_JOBS.busy
        for m in [m for m in self.waiting if not busy and now - m["stopped"] >= self.WAIT_SECS]:
            self.waiting.remove(m)
            self.missing.append(m)
            log(f"meeting {m['title']!r}: no meeting file {int(now - m['stopped'])} s after it stopped")
            if not (MINUTES_JOBS.problem and m["title"] in MINUTES_JOBS.problem):    # not told twice
                notify(LANG.t("n_meeting_missing"), self.text(m), sound="Basso", category="problem")
        if before != (len(self.waiting), len(self.missing)):
            self._save()

    def text(self, m):
        return LANG.t("n_meeting_missing_body", title=m["title"], mins=max(1, round(self.WAIT_SECS / 60)))

    def problem(self):
        return self.text(self.missing[-1]) if self.missing else None


def scan_meeting_files():
    """[(start, path)] of Minutes' meeting files: each one's head is read (minutes_record.meeting_start)."""
    out = []
    for md in MEETINGS_DIR.glob("*.md"):
        try:
            with open(md, "rb") as f:
                head = f.read(2000).decode("utf-8", errors="replace")
        except OSError:
            continue
        at = minutes_record.meeting_start(head)
        if at is not None:
            out.append((at, md))
    return out


RECORD_OUTCOMES = RecordOutcomes()


class CaptureWatch:
    """Tell the user when Minutes' audio devices drop or switch mid-recording."""

    def __init__(self):
        self.path = STATE / "capture.err"
        self.offset = self.path.stat().st_size if self.path.exists() else 0

    def check(self):
        if not self.path.exists():
            return
        size = self.path.stat().st_size
        if size < self.offset:          # a new recording truncated the log
            self.offset = 0
        if size == self.offset:
            return
        with open(self.path, errors="replace") as f:
            f.seek(self.offset)
            new = f.read()
        self.offset = size
        for line in new.splitlines():
            if "capture reconnected:" in line:
                devices = line.split("reconnected:", 1)[1].strip()
                log(f"capture devices changed: {devices}")
                notify(LANG.t("n_device_switched"), devices, sound="Basso", category="recording")


CAPTURE_WATCH = CaptureWatch()


class StemKick:
    """Minutes writes a recording's live files (current.wav and its .voice/.system stems) only once its system-audio
    source has delivered a frame, and the Core Audio tap delivers none while nothing plays on the Mac: an in-person
    meeting (room mode) got no live transcript at all (issue #7). One frame unblocks them for good (they go on
    growing after it), so while the live files of this recording are still empty (no more than a header) a few
    seconds into it, a second of digital silence is played (inaudible). Judged on the voice stem the live
    transcriber reads, or on current.wav for a recording with no stems (no system source: written at once, never
    kicked); only on files made for this recording (an earlier recording's are not its audio). No file at all a
    little later counts as empty too (the same wait). After a few tries, `stuck`: the user is told once that no
    audio reaches the live transcript (`warned`, shown in the menu until it does).
    The live transcriber gives up on stems that do not grow for two minutes (exit 3), and is not started again for
    the same recording: when the files begin to flow soon after it did, it is started again (`LIVE_ASR.revive`), and
    the warning is withdrawn once a transcriber runs again.
    Known side effect: the play wakes the Mac's default output (Bluetooth headphones may switch to the Mac). So only
    a room is kicked at once: nothing plays in a room, and its people are not on headphones with the Mac. A call app
    plays the call (its audio flows by itself as soon as anyone speaks), and at a call's start the headphones are
    still being taken: a call is kicked only after CALL_AFTER_SECS of empty files (alone in a quiet call, or a
    capture that needs the frame after all)."""

    AFTER_SECS = 4             # a room recording this old with empty live files is waiting for the system source
    CALL_AFTER_SECS = 30       # the same in a call
    NO_FILE_SECS = 6           # longer when Minutes has made no live file for this recording at all
    EVERY_SECS = 8
    TRIES = 4
    HEADER = 44                # a WAV header with no audio after it
    SLACK_SECS = 5             # a file made this long before the recording's start can still be its own
    REVIVE_SECS = 120          # live_transcriber's MAX_IDLE_SECS: an idle exit seen this soon after the files began
                               # to flow came from the wait for them

    def __init__(self):
        self.reset()
        self.proc = None

    def reset(self, started_at=None):
        """A new recording (or none): its own tries and verdict, whichever of its files is judged."""
        self.started_at, self.tries, self.next_try, self.stuck = started_at, 0, 0.0, False
        self.flowing_since = None
        self.sizes = {}            # the live files' sizes at the last look: growing ones are this recording's
        self.warned = False        # told that no audio reaches the live transcript (LIVE_ASR has its own flag)
        self.revived = False

    def silence(self):
        path = STATE / "silence.wav"
        if not path.exists() or path.stat().st_size != self.HEADER + 2 * 16000:
            import wave
            tmp = path.with_suffix(".tmp")
            with wave.open(str(tmp), "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(16000)
                w.writeframes(b"\0" * 2 * 16000)
            os.replace(tmp, path)             # whole or not there: a cut write is made again
        return path

    def _live_file(self, started_at):
        """(the file the live transcript depends on, its size), or None before Minutes has made one for this
        recording. A file seen growing between two looks at this recording is its own whatever its creation time:
        a wrong start (an engine restarted mid-meeting, with no stems) must never make a recording with audio look
        stuck. Its size at the first look is only where growth is counted from: a past recording's file, however
        big or lately written, counts only if it goes on growing."""
        for path in (CURRENT_WAV.with_suffix(".voice.wav"), CURRENT_WAV):
            try:
                st = path.stat()
            except OSError:
                continue
            before, self.sizes[path] = self.sizes.get(path), st.st_size
            if (getattr(st, "st_birthtime", st.st_mtime) >= started_at - self.SLACK_SECS
                    or (before is not None and st.st_size > max(before, self.HEADER))):
                return path, st
        return None

    def check(self, now, started_at):
        if not LIVE_ASR_ENABLED:
            return                            # no live transcript wanted: nothing to unblock
        if self.proc is not None and self.proc.poll() is not None:
            if self.proc.returncode != 0:
                log(f"silence not played (afplay exit {self.proc.returncode})")
            self.proc = None
        if not started_at:
            return
        if started_at != self.started_at:
            self.reset(started_at)            # not when another file of the same recording is judged
        found = self._live_file(started_at)
        if found and found[1].st_size > self.HEADER:
            self._flowing(now)
            return
        wait = self.AFTER_SECS if MODE.now == "room" else self.CALL_AFTER_SECS
        if not found:
            wait += self.NO_FILE_SECS         # Minutes may still be setting this recording up
        if self.flowing_since is not None or now - started_at < wait or now < self.next_try:
            return
        if self.tries >= self.TRIES:
            if not self.stuck:
                self.stuck = True
                log(f"live files {'still empty' if found else 'not made'} {int(now - started_at)} s into the "
                    "recording")
                with LIVE_ASR.lock:           # healthy() runs on the copilot's thread: one warning of the two
                    tell, self.warned = not LIVE_ASR.failed_notified, True
                if tell:
                    notify(LANG.t("n_live_asr_stopped"), LANG.t("n_no_live_audio_body"), sound="Basso",
                           category="problem")
            return
        self.tries += 1
        self.next_try = now + self.EVERY_SECS
        try:                                  # in the background: the main loop does not wait for the play
            self.proc = subprocess.Popen([AFPLAY, str(self.silence())], stdin=subprocess.DEVNULL,
                                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            log(f"live files {'empty' if found else 'not made'} {int(now - started_at)} s into the recording: "
                f"a second of silence played ({self.tries})")
        except OSError as e:
            log(f"could not play silence: {e!r}")

    def _flowing(self, now):
        """The live files have audio: start the transcriber again if it gave up on them while they were empty;
        withdraw the warning once live transcription can go on."""
        if self.flowing_since is None:
            self.flowing_since, self.stuck = now, False
            if self.tries:
                log(f"live files flowing after {self.tries} second(s) of silence played")
        if not self.tries:
            return                            # never waited for: nothing of ours to undo
        voice = CURRENT_WAV.with_suffix(".voice.wav").exists()
        ours = voice and LIVE_ASR.session is not None and LIVE_ASR.session == LIVE_ASR.current_session()
        if (ours and not self.revived and now - self.flowing_since < self.REVIVE_SECS
                and LIVE_ASR.proc is not None and LIVE_ASR.proc.poll() == 3):
            self.revived = LIVE_ASR.revive = True                 # LIVE_ASR.ensure starts it on the next pass
            log("live transcriber gave up while the live files were empty: starting it again")
        if self.warned and (not voice or (ours and LIVE_ASR.running() and not LIVE_ASR.revive)):
            self.warned = False               # no stems: Minutes' own transcript feeds the notes, and has audio now
            log("live transcript has audio again: warning withdrawn")


STEM_KICK = StemKick()


def sound_samples(samples, min_run):
    """Samples that belong to a run of at least min_run consecutive non-zero samples. A broken capture is not
    always pure zeros: it can deliver ~16 isolated 2 ms spikes a second, enough to look like 6-10 % sound for a
    minute and delay the alarm by two, or shreds of the call, about a fifth of the samples at normal level in runs
    of 10-12 ms, which no speech detector could read. Real sound (even a quiet line) comes in longer runs."""
    if not samples:
        return 0
    try:
        import numpy as np
    except ImportError:            # without numpy: every non-zero sample counts
        return len(samples) - samples.count(0)
    nz = np.frombuffer(samples, dtype=np.int16) != 0
    edges = np.flatnonzero(np.diff(np.concatenate(([False], nz, [False])).astype(np.int8)))
    runs = edges[1::2] - edges[0::2]
    return int(runs[runs >= min_run].sum())


class StemLevels:
    """The share of sound in the last few minutes of one of Minutes' stems, read incrementally (only what was
    added since the last read) in 10-second blocks. Sound is non-zero samples in runs of at least 20 ms."""

    BLOCK_SECS = 10
    RUN_SECS = 0.02            # debris of a broken capture runs shorter (2 ms spikes, 10-12 ms shreds), speech longer

    def __init__(self, suffix):
        self.suffix = suffix
        self.reset(None)

    def reset(self, key):
        self.key, self.offset, self.rate, self.blocks = key, 0, 0, []
        self.latest_sound = False             # the newest full block was mostly sound
        self.new_block = False                # the last read added a full block

    def read(self, window_secs):
        """(seconds covered, non-zero share) of the last window_secs, and whether any block just read was
        mostly sound (the capture works). None if the stem is missing or not a WAV file."""
        path = CURRENT_WAV.with_suffix(self.suffix)
        self.new_block = False
        try:
            st = os.stat(path)
        except OSError:
            return None
        key = (st.st_ino, getattr(st, "st_birthtime", 0))
        if key != self.key or st.st_size < self.offset:
            self.reset(key)                        # a new recording
        with open(path, "rb") as f:
            if not self.rate:
                header = f.read(44)
                if len(header) < 44 or header[:4] != b"RIFF":
                    return None
                channels, rate = int.from_bytes(header[22:24], "little"), int.from_bytes(header[24:28], "little")
                self.rate, self.offset = max(1, rate * channels), 44
            f.seek(self.offset)
            data = f.read(max(0, st.st_size - self.offset) // 2 * 2)
        self.offset += len(data)
        samples = array("h")
        samples.frombytes(data)
        block, sound, min_run = self.rate * self.BLOCK_SECS, False, max(1, int(self.rate * self.RUN_SECS))
        for i in range(0, len(samples), block):
            part = samples[i:i + block]
            nonzero = sound_samples(part, min_run)
            full = len(part) >= block // 2 and nonzero >= CallAudioWatch.HEARD_FRACTION * len(part)
            sound = sound or full
            if len(part) >= block // 2:
                self.latest_sound, self.new_block = full, True
            self.blocks.append((len(part), nonzero))
        window = window_secs * self.rate
        while self.blocks and sum(n for n, _ in self.blocks[1:]) >= window:
            self.blocks.pop(0)                     # keep just enough blocks to cover the window
        total = sum(n for n, _ in self.blocks)
        share = sum(z for _, z in self.blocks) / total if total else 0.0
        return total / self.rate, share, sound


class CallAudioWatch:
    """Notice when Minutes keeps recording but the call's audio no longer reaches it.

    After "audio input overload" warnings Minutes can go on recording while its system (call) stem holds only
    digital zeros for the rest of the call, though the user still hears everyone; or the stem holds shreds,
    which count as no sound (see sound_samples). The call counts as lost when, over the last
    CALL_AUDIO_LOST_SECS of audio:
    - under 2 % of the call stem's samples are non-zero (a stray system sound still gets through; a working
      call's quiet stretches were zeros for up to ~15 s at a time, never minutes),
    - the microphone stem is not silent too (both all zeros is a paused or muted recording, which can last
      minutes before both come back by themselves),
    - nobody on the call was transcribed meanwhile,
    - and either the call stem carried real audio earlier in this call, and the user is not talking meanwhile, or is
      but Minutes reported audio input overload during this call (others quiet while the user presents is no fault;
      every lost capture seen came with overloads, 2026-11-24/25),
    - or it never did, a call is going on (a call app on the microphone, or a browser holding a call), and Minutes
      reported audio input overload during it: a capture broken from the very start (2026-11-25, the whole call,
      overloads in its first half minute); alone in a call, or presenting to it muted, is no fault.
    A call whose audio stops is caught about a minute later (the quiet minute before counts too). A working call
    can trigger in its last minutes, once the call has ended but the user is still in it: the same signature (no
    audio from the call). A restart there costs one short, empty recording. Restarts that do not bring the call
    back are tried again, each after a longer wait (`next_try`), up to [autopilot] call_audio_restarts."""

    CHECK_SECS = 10
    BACK_READS = 3             # room_fallback ends after this many reads in a row with the call's audio back
    MAX_BACKS = 2              # a capture that keeps breaking: after this many, back only once back for longer,
    LONG_BACK_READS = 18       # (3 minutes of reads in a row), and with no more alerts (`quiet`)
    LOST_FRACTION = 0.02       # non-zero samples in the call stem's window
    MIC_ALIVE_FRACTION = 0.5   # a working microphone's noise floor is non-zero nearly all the time
    HEARD_FRACTION = 0.5       # a block this full of sound shows that the capture worked

    def __init__(self):
        self.end_call()

    def end_call(self):
        """Nothing is recording: the next recording is a new call. Within one call, a restarted recording
        keeps what the first one showed (the call was heard), so a restart that did not help is noticed."""
        self.restarts, self.heard, self.gave_up, self.last_check, self.next_try = 0, False, False, 0.0, 0.0
        self.room_fallback = False     # room mode for now: the call's audio is lost for good (fall_back)
        self.backs = 0                 # times the call's audio came back after room_fallback, this call
        self.last_sound = False        # the newest block read of the call stem was mostly sound
        self.sound_reads = 0           # reads in a row whose newest block was mostly sound
        self.since = None              # when this call began (main loop: meeting_start): overloads before it are
                                       # another's
        self.call, self.mic = StemLevels(".system.wav"), StemLevels(".voice.wav")

    def count_sound(self):
        """After a read of the call stem: reads in a row whose new block was mostly sound (a read that added no
        whole block says nothing)."""
        if self.call.new_block:
            self.last_sound = self.call.latest_sound
            self.sound_reads = self.sound_reads + 1 if self.last_sound else 0

    def fall_back(self):
        """The call's audio is lost and no restart is left: room mode for now, so the microphone keeps the others it
        hears (the call through the Mac's speakers), unless the user chose the mode. True when it switched."""
        if MODE.now != "call" or MODE.by_user or self.room_fallback or config.voiceprint_file(CFG) is None:
            return False                                  # without a voiceprint a room counts the user as others
        self.room_fallback = MODE.set("room", by_user=False, why="the call's audio is lost")
        return self.room_fallback

    @property
    def quiet(self):
        """The call's audio has come and gone too often to alert on each switch between call and room mode (the menu
        and the notes window still show the mode). Read after the switch: the last alert is a loss."""
        return self.backs >= self.MAX_BACKS

    def back(self):
        """While room_fallback: the call's audio came back, so call mode again. True when it switched."""
        needed = self.BACK_READS if self.backs < self.MAX_BACKS else self.LONG_BACK_READS
        if not self.room_fallback or self.sound_reads < needed:
            return False                                  # back only once it stays back (a flaky capture flips)
        self.backs += 1
        self.room_fallback = False
        self.gave_up = False                              # lost again later: noticed and handled again
        if MODE.now == "room" and not MODE.by_user:
            return MODE.set("call", by_user=False, why="the call's audio is back")
        return False

    def restarted(self, now):
        """A restart was made: the next one waits longer (a capture that broke again may break again)."""
        self.restarts += 1
        self.next_try = now + CALL_AUDIO_LOST_SECS * (2 ** (self.restarts - 1))

    def silent_secs(self, now, transcript=None, call_on=None):
        """Seconds of lost call audio (0 while the call is heard, the check is off, or the microphone is the room:
        there the call's audio is empty by nature). Reads only what Minutes added since the last call, at most every
        CHECK_SECS."""
        if CALL_AUDIO_LOST_SECS <= 0 or now - self.last_check < self.CHECK_SECS:
            return 0
        since = self.since or now
        if MODE.now == "room":
            self.last_check = now
            self.call.read(CALL_AUDIO_LOST_SECS)          # read on, so a switch to a call starts from now
            self.mic.read(CALL_AUDIO_LOST_SECS)
            self.count_sound()                            # the call's audio back, while room_fallback
            self.heard = False                            # a call after the room is lost only once it was heard
            return 0
        self.last_check = now
        call, mic = self.call.read(CALL_AUDIO_LOST_SECS), self.mic.read(CALL_AUDIO_LOST_SECS)
        if call is None or mic is None:
            return 0
        (covered, share, sound), (mic_covered, mic_share, _) = call, mic
        self.heard = self.heard or sound
        self.count_sound()
        if (covered < CALL_AUDIO_LOST_SECS or share >= self.LOST_FRACTION
                or mic_covered < CALL_AUDIO_LOST_SECS or mic_share < self.MIC_ALIVE_FRACTION):
            return 0
        rows = read_rows(transcript) if transcript is not None else []

        def lately(rs):
            try:
                return bool(rs) and now - datetime.fromisoformat(rs[-1]["ts"]).timestamp() < CALL_AUDIO_LOST_SECS
            except (KeyError, TypeError, ValueError):
                return False

        if lately([r for r in rows if speakers.track_of(r) == "system"]):
            return 0                                      # the call is heard
        def overloaded():
            return minutes_overloaded(now, min(OVERLOAD_LOOKBACK_SECS, max(0.0, now - since)), tail=524288)

        if not self.heard:
            if not (call_on and call_on()) or not overloaded():
                return 0                                  # no call; or alone in it, or presenting to it muted
        elif lately(rows) and not overloaded():
            return 0                                      # the user presents, the others are quiet
        return int(covered)


CALL_AUDIO = CallAudioWatch()


class TranscriptFeed:
    """Every ~2 s: stream new live-transcript lines into the notes and fire instant triggers."""

    def __init__(self):
        self.explainer = None
        self.window = None
        self.subtitler = None

    def new_meeting(self):
        """Forget the previous meeting's questions and pending lines."""
        if self.explainer:
            self.explainer.reset()
        if self.window:
            self.window.reset()
        if self.subtitler:
            self.subtitler.reset()

    def _subtitles(self, copilot):
        if self.subtitler is None:
            self.subtitler = realtime.Subtitler(llm=LLM, model=MODELS["check"], user=USER_NAME, lang=LANG, log=log,
                                                where=lambda: copilot.notes, append=copilot.append,
                                                stream_lock=copilot.stream_lock)
        return self.subtitler

    def _window(self, copilot):
        if self.window is None:
            self.window = realtime.QuestionWindow(
                llm=LLM, model=MODELS["check"], user=USER_NAME, aliases=USER_ALIASES,
                lang=LANG, explainer=self._explainer(copilot), log=log)
        return self.window

    def _explainer(self, copilot):
        if self.explainer is None:
            self.explainer = realtime.UrgentExplainer(
                llm=LLM, model=MODELS["answer"], verify_model=MODELS["verify"], user=USER_NAME, aliases=USER_ALIASES,
                detail=EXPLAIN.get("detail", "medium"), known_terms=realtime.load_known_terms(KNOWN_TERMS_FILE),
                web_verify=EXPLAIN.get("web_verify", True), max_per_minute=EXPLAIN.get("max_per_minute", 4),
                write=copilot.write, notify=notify, log=log, remember=copilot.remember,
                stream_lock=copilot.stream_lock, lang=LANG, bilingual=BILINGUAL["answers"])
        return self.explainer

    @staticmethod
    def _flush(copilot):
        """Write buffered transcript lines unless an instant answer is streaming right now."""
        if copilot.pending_lines and copilot.stream_lock.acquire(blocking=False):
            try:
                copilot.write("".join(copilot.pending_lines))
                copilot.pending_lines.clear()
            finally:
                copilot.stream_lock.release()

    def poll(self, copilot, title):
        if not (LIVE_ASR.session and LIVE_ASR.path and LIVE_ASR.path.exists()):
            return
        if copilot.session != LIVE_ASR.session:
            copilot.reset(LIVE_ASR.session, title)
        self._flush(copilot)
        rows = read_rows(LIVE_ASR.path)
        moved = read_relabels(LIVE_ASR.path)[copilot.relabels_seen:]
        if moved:
            copilot.relabels_seen += len(moved)
            names = LIVE_ASR.names()
            for m in moved:
                copilot.pending_lines.append(LANG.t(
                    "speaker_moved", time=realtime.stamp(m["ts"]) if m.get("ts") else "",
                    old=LANG.speaker(i18n.OTHERS, m["from"], names), new=LANG.speaker(i18n.OTHERS, m["to"], names)) + "\n")
            copilot._save_session()
            self._flush(copilot)
        new = rows[copilot.feed_seen:]
        if not new:
            return
        start = copilot.feed_seen
        copilot.feed_seen = len(rows)
        copilot._save_session()
        names = MENTION_NAMES
        speaker_names = LIVE_ASR.names()

        def tag(x):
            return LANG.speaker(x["speaker"], speakers.shown_who(x), speaker_names)

        for i, r in enumerate(new):
            text, speaker = r["text"], r["speaker"]
            if SHOW_TRANSCRIPT and not realtime.filler_only(text):   # still in the transcript and the record
                copilot.pending_lines.append(f"{realtime.stamp(r['ts'])} {tag(r)}｜{text}\n")
                self._flush(copilot)
                if BILINGUAL["subtitles"]:      # under the line, a few seconds later, when said in another language
                    self._subtitles(copilot).add(realtime.stamp(r["ts"]), tag(r), text, own=speaker == i18n.SELF)
            if not EXPLAIN.get("enabled", True):
                continue
            if speaker == i18n.SELF:      # the user's own lines are never answered, but give the batch check context
                if "every_line" in INSTANT_TRIGGERS:
                    self._window(copilot).seen(f"[{LANG.speaker(speaker)}] {text}")
                continue
            context = "\n".join(f"[{tag(x)}] {x['text']}" for x in rows[max(0, start + i - 12): start + i])
            line = f"[{tag(r)}] {text}"
            window = self._window(copilot) if "every_line" in INSTANT_TRIGGERS else None
            if "name" in INSTANT_TRIGGERS and names and realtime.mentions(text, names):
                notify(LANG.t("n_heard_name"), text, sound="Ping", kind="heard_name")
                self._explainer(copilot).submit(0, line, context, copilot.last_screen)
            elif "question" in INSTANT_TRIGGERS and realtime.looks_like_question(text):
                self._explainer(copilot).submit(1, line, context, copilot.last_screen)
                if window:                 # second chance if the fast path skips a real question
                    window.add(line, copilot.last_screen)
                    continue
            elif window and realtime.worth_asking(text):
                window.add(line, copilot.last_screen)
                continue
            if window:
                window.seen(line)


FEED = TranscriptFeed()


class Copilot:
    two_languages = False                     # the last analysis asked for the notes in a second language too

    def __init__(self):
        self.lock = threading.Lock()
        self.busy = False
        LAST_COPILOT[0] = self                # do not disturb waits for its analysis in flight (tail_busy)
        self.session = None
        self.source = None
        self.last_line = 0
        self.already = []
        self.notes = None
        self.last_shot = None
        self.last_screen = ""
        self.screen_watchers = None
        self.write_lock = threading.Lock()
        self.reset_lock = threading.Lock()
        self.stream_lock = threading.Lock()    # held while an instant answer streams into the notes
        self.pending_lines = []                # transcript lines waiting for that answer to finish
        self.feed_seen = 0                 # live-transcript rows already streamed into the notes
        self.relabels_seen = 0             # turns moved to another voice already told in the notes

    def write(self, text):
        """Append to the live notes; the tick, the explainer and the transcript feed all write here."""
        if not self.notes:
            return
        with self.write_lock, open(self.notes, "a") as f:
            f.write(text)

    def append(self, path, text):
        """Append to these notes, open or not: a subtitle goes into its own meeting's file, whichever is open now."""
        with self.write_lock, open(path, "a") as f:
            f.write(text)

    def close(self):
        """The meeting is over: no notes are open any more. Transcript lines still held back while an answer streamed
        go into its notes after that answer (waiting ANSWER_TIMEOUT_SECS at most, in the background: the main loop
        never waits)."""
        with self.reset_lock:
            notes, held = self.notes, list(self.pending_lines)
            self.pending_lines.clear()
            self.notes = self.session = None
        if notes and held:
            def flush():
                took = self.stream_lock.acquire(timeout=realtime.ANSWER_TIMEOUT_SECS)
                try:
                    self.append(notes, "".join(held))
                finally:
                    if took:
                        self.stream_lock.release()
            writer = threading.Thread(target=flush, daemon=True)
            writer.start()
            return writer                  # the tests wait for it
        return None

    def remember(self, entry):
        self.already.append(entry)

    def reset(self, session, title):
        with self.reset_lock:
            if session == self.session:
                return
            self._reset(session, title)

    def _reset(self, session, title):
        if self.pending_lines:                # the old meeting's last lines belong to its notes
            if self.notes:
                self.write("".join(self.pending_lines))
            self.pending_lines.clear()
        self.session = session
        self.last_shot = None
        self.last_screen = ""
        self.screen_watchers = None
        LIVE_DIR.mkdir(parents=True, exist_ok=True)
        saved = self._load_session()
        if not saved:
            saved = self._continued(session)
        if saved and Path(saved["notes"]).exists():
            # Same recording after an autopilot restart: keep writing to the same notes file.
            self.notes = Path(saved["notes"])
            self.last_line = saved.get("last_line", 0)
            self.source = saved.get("source")
            self.already = saved.get("already", [])
            self.feed_seen = saved.get("feed_seen", 0)
            self.relabels_seen = saved.get("relabels_seen", 0)
        else:
            self.last_line = 0
            self.source = None
            self.already = []
            self.feed_seen = 0
            self.relabels_seen = 0
            stamp = datetime.now().strftime("%Y-%m-%d-%H%M")
            safe = re.sub(r"[^\w.-]+", "-", title).strip(".-") or "meeting"   # a path that is easy to type
            self.notes = LIVE_DIR / f"{stamp}-{safe}.md"
            self.notes.write_text(LANG.t("notes_title", title=title, start=f"{datetime.now():%Y-%m-%d %H:%M}"))
        self._save_session()
        # Stable entry point: ~/meetings/live/current.md always points at the active meeting.
        current = LIVE_DIR / "current.md"
        tmp = LIVE_DIR / ".current.md.tmp"
        tmp.unlink(missing_ok=True)
        tmp.symlink_to(self.notes.name)
        os.replace(tmp, current)          # readers always find a current.md
        FEED.new_meeting()
        if OPEN_VIEWER:
            open_viewer()
        log(f"copilot session {session} -> {self.notes}")

    def _continued(self, session):
        """The notes of the meeting this recording continues (restarted after the call's audio was lost), with a line
        saying what is missing; None for a recording of its own."""
        transcript = LIVE_TRANSCRIPTS / f"{session}.jsonl"
        previous = minutes_record.previous_part(transcript)
        if not previous:
            return None
        try:
            saved = json.loads((STATE / f"session-{previous.stem}.json").read_text())
        except (OSError, ValueError):
            return None
        if not Path(saved.get("notes", "")).exists():
            return None
        rows = read_rows(previous) if previous.exists() else []
        try:
            start = datetime.fromisoformat(rows[-1]["ts"]).strftime("%H:%M") if rows else "?"
        except (KeyError, TypeError, ValueError):
            start = "?"
        epoch = minutes_record.epoch_of(transcript)
        end = datetime.fromtimestamp(epoch).strftime("%H:%M") if epoch else "?"
        with open(saved["notes"], "a") as f:
            f.write("\n" + LANG.t("call_gap", start=start, end=end) + "\n\n")
        log(f"copilot session {session} continues the notes of {previous.stem}")
        # This recording's own transcript starts from its first line.
        return {"notes": saved["notes"], "already": saved.get("already", [])}

    def _session_file(self):
        return STATE / f"session-{self.session}.json"

    def _load_session(self):
        try:
            return json.loads(self._session_file().read_text())
        except (OSError, ValueError):
            return None

    def _save_session(self):
        speakers.atomic_write(self._session_file(), json.dumps(
            {"notes": str(self.notes), "last_line": self.last_line, "source": self.source,
             "already": self.already[-80:], "feed_seen": self.feed_seen,
             "relabels_seen": self.relabels_seen},
            ensure_ascii=False))

    def _new_screen_text(self):
        """Screen changes since the last tick: new pages in full, scrolls/updates as new lines only.

        Frames come from our full-resolution capture tool, one folder per display; if it is not
        running (e.g. no Screen Recording permission yet), from Minutes' own 1280-px screenshots
        of the last 2 minutes. Returns (text, paths of the frames read with new text, oldest first).
        """
        if not SCREEN.get("enabled", True):
            return "", []
        watchers = self.screen_watchers
        if watchers is None:
            watchers = self.screen_watchers = {}
        if SCREEN_CAP.out_dir and SCREEN_CAP.out_dir.is_dir() and SCREEN_CAP.running():
            sources = sorted(p for p in SCREEN_CAP.out_dir.iterdir() if p.is_dir())
        else:
            sources = [SCREENS_DIR] if SCREENS_DIR.is_dir() else []
        events = []
        overloaded = minutes_overloaded()     # the recording first: no OCR while Minutes cannot keep up
        if overloaded:
            log("screen text skipped: Minutes reports audio input overload")
        for src in sources:
            first = src not in watchers
            watcher = watchers.setdefault(src, screen.ScreenWatcher(SCREEN_OCR))
            label = (LANG.t("main_display") if src.name == "display-1"
                     else LANG.t("display_n", n=src.name.replace("display-", "")) if src.name.startswith("display-")
                     else src.name)
            # Minutes' own screenshots are only a fallback: just the last two minutes of them. The same
            # window applies to a watcher's first look, so a restart does not re-read the whole meeting.
            for e in watcher.poll(src, newer_than=time.time() - 120 if first or src == SCREENS_DIR else 0.0,
                                  ocr=not overloaded):
                e["label"] = label if len(sources) > 1 else ""
                events.append(e)
        if not events:
            return "", []
        events.sort(key=lambda e: Path(e["path"]).stat().st_mtime if Path(e["path"]).exists() else 0)
        for e in events:
            if e["kind"] == "new_page":
                self.last_screen = e["text"][:SCREEN_MAX_CHARS]
        parts = []
        for e in events:
            if e["kind"] == "frame":
                continue                      # changed but not read: sent as an image only
            where = (f"（{e['label']}）" if i18n.chinese(LANG.family) else f" ({e['label']})") if e["label"] else ""
            head = LANG.t("screen_new_page" if e["kind"] == "new_page" else "screen_update", where=where)
            parts.append(f"{head}\n{e['text']}")
        # Each frame read with new text also goes to Claude as an image (newest kept when over the cap): shared
        # screens, charts and diagrams carry what OCR text cannot. Frames only seen to change (camera tiles move
        # all the time in a video call) are not sent: as before, only a change in what the screen says is.
        cap = SCREEN.get("max_images_per_tick", 20) if SCREEN.get("send_images", True) and LLM.vision else 0
        images = [e["path"] for e in events if e["kind"] != "frame"][-cap:] if cap else []
        return "\n\n".join(parts)[-SCREEN_MAX_CHARS:], images

    def tick(self, title):
        with self.lock:
            if self.busy:
                return
            self.busy = True
        threading.Thread(target=self._tick, args=(title,), daemon=True).start()

    def _minutes_finals(self):
        """Fallback source: Minutes' own live Whisper transcript (no speakers)."""
        # --include-current returns one JSON object (finals + session status);
        # without it the CLI emits bare JSONL lines.
        r = run([MINUTES, "transcript", "--since", f"{CONTEXT_MINUTES}m", "--include-current"], timeout=20)
        if not r or r.returncode != 0:
            return None, []
        data = json.loads(r.stdout)
        session = (data.get("transcript_status") or {}).get("session_id")
        return session, [f for f in data.get("finals") or [] if not is_hallucination(f.get("text", ""), MINUTES_EXACT)]

    def _tick(self, title):
        try:
            if LIVE_ASR_ENABLED and not LIVE_ASR.session and LIVE_ASR.stems_pending():
                return                    # the recording's stems are not there yet
            if LIVE_ASR.session:
                session = LIVE_ASR.session
                if LIVE_ASR.healthy():
                    source, finals = "live", LIVE_ASR.finals(CONTEXT_MINUTES)
                else:
                    source, finals = "minutes", self._minutes_finals()[1]
            else:
                source = "minutes"
                session, finals = self._minutes_finals()
            if session and session != self.session:
                self.reset(session, title)
            if source != self.source:
                if self.source:
                    log(f"transcript source {self.source} -> {source}")
                self.source, self.last_line = source, 0
            new = [f for f in finals if f.get("line", 0) > self.last_line]
            screen, images = self._new_screen_text()
            if not new and not screen:
                return
            old = [f for f in finals if f.get("line", 0) <= self.last_line]

            def fmt(fs):
                return "\n".join(f"[{f.get('ts', '')[11:19]}] {f.get('text', '')}" for f in fs) or LANG.t("none")

            # With the output format, before the transcript and the screen's text (which the model must not obey).
            hint = realtime.notes_hint(LANG, BILINGUAL["second_language"], [f.get("text", "") for f in finals],
                                       config.meeting_language(CFG)) if BILINGUAL["notes"] else ""
            self.two_languages = bool(hint)       # second lines only when they were asked for
            prompt = PROMPT.format(name=USER_NAME, aliases=LANG.t("list_sep").join(USER_ALIASES),
                                   already="\n".join(f"- {a}" for a in self.already[-40:]) or LANG.t("none"),
                                   context=fmt(old), new=fmt(new),
                                   screen=screen or LANG.t("screen_unchanged"),
                                   image_note=LANG.t("image_note", n=len(images)) if images else "",
                                   known=LANG.t("list_sep").join(realtime.load_known_terms(KNOWN_TERMS_FILE))
                                   or LANG.t("none"), bilingual=hint)
            out = ask_model(prompt, images)
            if out is None:
                MODEL_CHECK.check(title)
                return
            MODEL_CHECK.clear()
            out = out.strip()
            out = out[out.find("{"): out.rfind("}") + 1]
            result = json.loads(out)
            if not isinstance(result, dict):
                raise ValueError("claude did not return an object")
            self._deliver(result, title)
            self.last_line = max((f.get("line", 0) for f in new), default=self.last_line)
            self._save_session()
        except Exception as e:  # noqa: BLE001
            log(f"tick error: {e!r}")
        finally:
            with self.lock:
                self.busy = False

    def _deliver(self, result, title):
        """Every item and explanation gets its own line in the notes and its own notification."""
        now = datetime.now().strftime("%H:%M")
        parts = []

        def second(d, key="second", indent="  "):        # the same in the second language ([bilingual] notes)
            return realtime.second_line(d.get(key), indent) if BILINGUAL["notes"] and self.two_languages else ""
        if isinstance(result.get("summary"), str) and result["summary"].strip():
            # One line each (as the second-language line): a line break would part a "↳" line from its block.
            summary = " ".join(result["summary"].split())
            parts.append(LANG.t("summary", text=summary) + second(result, "summary_second", ""))
        answered = [a.split(":", 1)[1] for a in self.already if a.startswith("answered:")]
        for item in result.get("items") or []:
            if not isinstance(item, dict):
                continue
            kind, text = str(item.get("type") or ""), " ".join(str(item.get("text") or "").split())
            if not text:
                continue
            seen = [a.split(":", 1)[1] for a in self.already if a.split(":", 1)[0] == kind]
            if kind in ("question_to_me", "mention"):
                seen += answered          # the instant answer already covered it
            if any(realtime.similar(text, prev) for prev in seen):
                log(f"tick: skipped duplicate {kind}: {text[:40]}")
                continue
            owner = (item.get("owner") or "").strip()
            label = ITEM_LABELS.get(kind, ITEM_LABELS["other_todo"])
            other = item["second"].strip() if isinstance(item.get("second"), str) else ""   # text only, never a repr
            if kind == "other_todo" and owner:
                text = f"{owner}{LANG.t('colon')}{text}"
                if other:                     # whose it is, in the second language's punctuation
                    other = f"{owner}{'：' if i18n.text_language(other) == 'zh' else ': '}{other}"
            parts.append(f"- {label}{LANG.t('colon')}{text}" + second({"second": other}))
            self.already.append(f"{kind}: {text}")
            notify(f"{label}{LANG.t('title_sep')}{title}", text, sound="Ping" if kind in TIER1 else "Glass",
                   kind=kind or "other_todo")
        for q in result.get("answers") or []:
            if not isinstance(q, dict):
                continue
            question, answer = str(q.get("question") or "").strip(), str(q.get("answer") or "").strip()
            if not question or not answer:
                continue
            if any(realtime.similar(question, prev) for prev in answered):
                log(f"tick: skipped duplicate explanation: {question[:40]}")
                continue
            parts.append(f"- 💡 **{question}**\n  " + answer.replace("\n", "\n  ") + second(q))
            self.already.append(f"answered: {question}")
            notify(f"💡 {question}", answer, kind="explain")
        if parts and self.notes:
            # Not in the middle of a streaming instant answer; but never wait forever for one.
            held = self.stream_lock.acquire(timeout=30)
            try:
                self.write(f"\n## {now}\n\n" + "\n".join(parts) + "\n\n")
            finally:
                if held:
                    self.stream_lock.release()


class Look:
    """What RecordingTracker.look() found in one pass of the main loop."""

    def __init__(self, state, **kw):
        self.state = state            # "unknown", "none", "ours" or "foreign"
        self.flap = False             # unknown because Minutes said "not recording" only for a moment so far
        self.ended = None             # "ours" or "foreign": the recording in progress ended in Minutes this pass
        self.followed = False         # ...one Minutes was seen recording, or we started (not only the auto flag's)
        self.replaced = False         # ...and another one took its place at once
        self.ended_start = None       # ...its start by Minutes' count, when known
        self.finalize = False         # the last meeting (replaced, or gone and now another) is over: finish it now
        self.new = False              # a recording started in Minutes itself, taken up this pass
        self.back = None              # ours again: the snapshot main() kept when it ended
        self.stop = False             # the user pressed Stop while it was gone: carry it out now
        self.expired = False          # ours, kept for take-back, did not show again in time: over this pass
        self.stop_dropped = None      # ...it did not show again in time, or another took its place: the title of
                                      # the stop not carried out
        self.start = None             # the recording in progress' start by Minutes' count, when known
        self.first_start = False      # ...known for the first time this pass
        self.__dict__.update(kw)

    @property
    def recording(self):
        return self.state in ("ours", "foreign")


class RecordingTracker:
    """Which recording Minutes has, pass after pass of the main loop (G-04): ours (started by this engine, from the
    app or for a call), foreign (started in Minutes itself), none, or unknown.

    - Status: a "not recording" for the recording in progress counts only once said STATUS_FLAP_POLLS times in a
      row (Minutes' status flaps); a failed status is unknown. Right after we start one (START_GRACE_SECS) the
      status may lag: "not recording" then is no stop, but a recording reported is learnt.
    - Identity: Minutes' own start of the recording (now - `duration_secs`) and its recorder's pid, compared by
      recording_match(): the start decides, the pid is a hint. The stem files play no part: Minutes makes them
      again on a device change, late, or not at all, and the previous recording's stay until it does.
    - Take-back: ours that ended in Minutes is kept TAKE_BACK_SECS (`gone`, with main()'s snapshot of it); the same
      recording again (recording_match True) is ours again. A recording is started over it only once Minutes said
      "not recording" STATUS_FLAP_POLLS times in a row since (quiet_since_gone): one answer may be a flap.
    - A Stop the user pressed while ours was gone is carried out if that recording shows again within the window;
      never on a later one, nor on one we start: then the user is told (stop_dropped)."""

    def __init__(self, ours=False):
        self.kind = "ours" if ours else None      # the recording in progress, as far as we know
        self.id = {}                               # {"start", "first_start", "slack", "pid", "longest"}
        self.seen = False                          # Minutes said it records it in this run, or we started it
        self.not_seen = 0                          # looks in a row that said "not recording" for it
        self.issued = 0.0                          # when we last started one (`minutes record`)
        self.gone = None                           # {"id", "at", "snapshot", "quiet"}
        self.stop_for = None                       # the identity a Stop pressed while ours was gone is for
        self._ended_id = {}

    def _learn(self, start, pid, duration, slack=0.0, now=None):
        if now is not None:
            self.id["seen_at"] = now              # Minutes said it records it, this pass (ended_seen_at)
        known = self.id.get("start")
        if start is not None and (known is None
                                  or abs(start - known) > START_MATCH_SECS + slack + self.id.get("slack", 0)):
            if known is not None:
                log(f"Minutes' start of the recording moved {start - known:+.0f} s: the same recording, counted anew")
            self.id["start"], self.id["slack"] = start, slack
            self.id.setdefault("first_start", start)   # its meeting file's: Minutes dates it from the first
        if pid is not None:
            self.id["pid"] = pid                  # with the same start: Minutes started its recorder again
        if duration is not None:
            self.id["longest"] = max(self.id.get("longest", 0), duration)

    def _end(self):
        self._ended_id = dict(self.id)
        self.kind, self.id, self.seen, self.not_seen = None, {}, False, 0

    def ended_seen_at(self):
        """The last pass Minutes said it records the recording that ended last (or is kept for take-back)."""
        return self._ended_id.get("seen_at")

    def started(self, now):
        """We started a recording (also ours again after lost call audio). Returns the title of the recording a
        Stop was pressed for while it was gone, when that stop is now dropped (it is no longer waited for)."""
        dropped = (self.gone["snapshot"].get("title") or "?") if self.gone and self.stop_for is not None else None
        self.kind, self.id, self.seen, self.not_seen, self.issued = "ours", {}, True, 0, now
        self.gone = self.stop_for = None
        return dropped

    def stopped(self):
        """We stopped the recording in progress (the app's Stop, the auto stop, a restart that did not start)."""
        self._end()
        self.gone = self.stop_for = None

    def keep(self, snapshot, now):
        """Ours ended in Minutes: kept TAKE_BACK_SECS in case the same recording shows again."""
        self.gone = {"id": self._ended_id, "at": now, "snapshot": snapshot, "quiet": 0, "issued": self.issued}

    def quiet_since_gone(self, st=None):
        """Whether a recording may be started without ending ours, which may show again: nothing kept, or Minutes
        said "not recording" STATUS_FLAP_POLLS times in a row since it went (one answer can be a flap). `st`: a
        status read just now, counted too."""
        if not self.gone:
            return True
        if st is not None:
            self.gone["quiet"] = self.gone["quiet"] + 1 if st.get("recording", True) is False else 0
        return self.gone["quiet"] >= STATUS_FLAP_POLLS

    def _gone_match(self, start, pid, slack):
        """Whether the recording now is the one kept for take-back. One that ended before its start or pid was
        learnt (Minutes' status lagged after our `minutes record` for longer than START_GRACE_SECS) is known only by
        when we started it: a recording that began then is it."""
        known, issued = self.gone["id"], self.gone.get("issued") or 0
        if known.get("start") is None and known.get("pid") is None and issued:
            # Begun when we started it (Minutes may count from its first frame: EARLY_SECS later at most); not one
            # the user started there since, nor one whose start cannot be told.
            jitter = START_MATCH_SECS + slack
            return start is not None and -jitter <= start - issued <= EARLY_SECS + jitter
        return bool(recording_match(known, start, pid, slack, gap=True))

    def want_stop(self):
        """The user pressed Stop while ours was gone. True when kept for it."""
        if self.gone:
            self.stop_for = dict(self.gone["id"])
        return self.gone is not None

    def look(self, st, now):
        """One pass, with Minutes' status `st` ({} when unknown)."""
        if "recording" not in st:
            if self.gone:
                self.gone["quiet"] = 0                # no answer: the "not recording" in a row start again
            return Look("unknown")
        says = bool(st.get("recording"))
        grace = self.kind == "ours" and bool(self.issued) and now - self.issued < START_GRACE_SECS
        (start, slack), pid = minutes_start(st, now), (st.get("pid") if says else None)
        duration = st.get("duration_secs") if start is not None else None
        if self.kind and not says and not grace:
            self.not_seen += 1
            if self.not_seen < STATUS_FLAP_POLLS:
                if self.not_seen == 1:
                    log("Minutes says no recording: waiting a moment before taking it as stopped")
                return Look("unknown", flap=True)
            ended, followed, ended_start = self.kind, self.seen, self.id.get("first_start")
            self._end()
            return Look("none", ended=ended, followed=followed, ended_start=ended_start)
        gap, self.not_seen = self.not_seen > 0, 0
        out = Look("none")
        if self.gone and now - self.gone["at"] >= TAKE_BACK_SECS:
            log(f"the recording {self.gone['snapshot'].get('title')!r} did not show again: over")
            if self.stop_for is not None:
                out.stop_dropped, self.stop_for = self.gone["snapshot"].get("title") or "?", None
            self.gone, out.expired = None, True
        if self.kind == "ours" and grace:
            # Just started: "not recording" may lag; one reported that began before our `minutes record` is not ours.
            if says and (start is None or start >= self.issued - START_MATCH_SECS - slack):
                out.first_start = start is not None and self.id.get("start") is None
                self._learn(start, pid, duration, slack, now if says else None)
            out.state, out.start = "ours", self.id.get("start")
            return out
        if not says:
            if self.gone:
                self.gone["quiet"] += 1               # another "not recording" for it, in a row (quiet_since_gone)
            return out
        gone_title = (self.gone["snapshot"].get("title") or "?") if self.gone else None
        if self.kind:
            match = recording_match(self.id, start, pid, slack, gap=gap)
            if match is not False:
                out.first_start = start is not None and self.id.get("start") is None
                self._learn(start, pid, duration, slack, now if says else None)
                self.seen = True
                out.state, out.start = self.kind, self.id.get("start")
                return out
            # Stopped and started again in Minutes, between two looks or while its status was off for a moment.
            log(f"a new recording in Minutes (start {self.id.get('start')} -> {start}, pid {self.id.get('pid')} -> "
                f"{pid})" + (": ours ended there" if self.kind == "ours" else ""))
            out.ended, out.followed, out.replaced, out.finalize = self.kind, self.seen, True, True
            out.ended_start = self.id.get("first_start")
            self._end()
        if self.gone and self._gone_match(start, pid, slack):
            log(f"the recording {self.gone['snapshot'].get('title')!r} shows again in Minutes: ours again")
            self.kind, self.id, self.seen = "ours", dict(self.gone["id"]), True
            self._learn(start, pid, duration, slack, now if says else None)
            out.state, out.back = "ours", self.gone["snapshot"]
            self.gone = None
        else:
            if self.gone:
                log(f"another recording in Minutes: {self.gone['snapshot'].get('title')!r} is over")
                out.finalize, self.gone = True, None
            self.kind, self.id, self.seen = "foreign", {}, True
            self._learn(start, pid, duration, slack, now if says else None)
            out.state, out.new, out.first_start = "foreign", True, start is not None
        if self.stop_for is not None:
            out.stop = out.back is not None           # the one stopped (taken back), or another
            if not out.stop:
                out.stop_dropped = gone_title         # another recording: the stop is not carried out on it
            self.stop_for = None
        out.start = self.id.get("start")
        return out


def main():
    log("autopilot started")
    MODEL_CHECK.check("startup")
    safely("sharing watch", SCREEN_CAP.resume_watch)
    copilot = Copilot()
    others_since = None
    free_since = None
    # Remember recordings we started across restarts.
    auto_title = AUTO_FLAG.read_text().strip() if AUTO_FLAG.exists() else ""
    auto_recording = bool(auto_title)
    title = auto_title or LANG.t("meeting")
    started_at = recording_started_at() if auto_recording else 0
    meeting_start = started_at        # the meeting's first start: a restart after lost call audio keeps it
    tracker = RecordingTracker(ours=auto_recording)    # which recording Minutes has: ours, foreign, none
    restored = auto_recording     # ours from before a restart: its start is Minutes' count, once read
    call_over_since_gone = False  # the microphone was free since ours ended in Minutes: a call app now is a new call
    mode_chosen_at = 0.0          # when the user last chose the mode in the app
    retention_proc = None
    cooldown_until = 0
    last_tick = 0
    try:
        retention_last = float(RETENTION_STAMP.read_text())
    except (OSError, ValueError):
        retention_last = 0.0
    pending_done = None   # (stopped_at, title, start, exact) while waiting for post-processing; exact: only the
                          # meeting file of that start counts (another recording went on after it)
    manual = False        # a recording started from the Mac app: stopped by the user, or with its call
    manual_call = False   # ...a call was on during it: when the call ends, so does the recording
    web_call = False      # a browser had the microphone in this recording: its web-call sign keeps it going
    suppress_auto = False # the user stopped a recording while the call went on: no auto-start until it ends
    restart_requested = False   # the app changed the settings: exit when idle, launchd starts us again
    stop_retry_at = 0     # a failed `minutes stop` is tried again after a short wait
    last_users = []       # mic_users() of the last loop that got an answer

    recording = False

    def publish(recording, processing, extra=()):
        """status.json for the Mac app; written every loop and right before slow Minutes calls."""
        dnd_changed()
        flush_notices()
        problems = [p for p in (
            config.LOAD_ERROR,
            MODEL_CHECK.problem,
            LANG.t("n_asr_missing").format(model=ASR_MISSING) if ASR_MISSING else None,
            MINUTES_JOBS.problem,
            RECORD_OUTCOMES.problem() if not recording else None,
            *extra,
            LANG.t("n_screen_denied") if recording and SCREEN_CAP.warned else None,
            LANG.t("n_call_audio_lost") if recording and CALL_AUDIO.gave_up else None,
            LANG.t("n_live_asr_stopped") if recording and (LIVE_ASR.failed_notified or STEM_KICK.warned)
            else None) if p]
        control.write_status({
            "recording": recording, "title": title if recording else "",
            "started_at": started_at if recording else 0, "auto": auto_recording, "manual": manual,
            "paused": control.paused(), "processing": processing,
            "notes": str(copilot.notes) if recording and copilot.notes else "",
            "meetings_dir": str(MEETINGS_DIR), "language": LANG.family, "open_viewer": OPEN_VIEWER,
            "asr_missing": ASR_MISSING, "mode": MODE.now if recording else "",
            # Problems that do not disturb kept from popping up: here instead, for a while (lib/dnd.py).
            "problems": problems + DND.held_problems(problems),
            **DND.status(),
        })

    def dnd_command(cmd):
        """The do-not-disturb switch of the menu and the live-notes window ([notify] dnd_mode = "manual" only)."""
        if not DND.set_manual(cmd == "dnd_on"):
            log(f"{cmd} ignored: [notify] dnd_mode is {DND.mode}")
        dnd_changed()

    pmset_read = [None, None]                 # [when, webrtc_owners()]: pmset can take seconds, asked every pass

    def owners_now():
        if pmset_read[0] is None or now - pmset_read[0] >= BROWSER_CHECK_SECS:
            pmset_read[:] = [now, webrtc_owners()]
        return pmset_read[1]

    def in_browser_call(browsers_only=False):
        return browser_call(browsers_only, owners=owners_now())

    def recording_ended(how, exact=False, start=None):
        """The recording in progress ended. `how`: "user" (the app's Stop), "auto" (the auto stop), "lost" (stopped
        to restart after lost call audio, not started again: the auto start may take the call back), "minutes"
        (ended in Minutes itself; `exact`: another took its place), "unseen" (ours by the auto flag, never seen
        recording in this run). `start`: Minutes' start of the recording that ended, when the tracker has let it go.
        Returns what it changed, for take_back() to undo exactly that."""
        nonlocal auto_recording, manual, manual_call, suppress_auto, cooldown_until, pending_done, restored
        kept = {"auto": auto_recording, "manual": manual, "manual_call": manual_call, "web_call": web_call,
                "title": title, "started_at": started_at, "meeting_start": meeting_start, "stopped": now,
                "suppress_auto": suppress_auto, "cooldown_until": cooldown_until, "pending_done": pending_done,
                "mode": (MODE.now, MODE.by_user)}
        own = start if start is not None else tracker.id.get("first_start", started_at)   # this part's, not part 1's
        if how in ("user", "auto", "lost"):
            tracker.stopped()                            # we stopped it: nothing to take back
        restored = False
        if how != "unseen":
            pending_done = (now, title, own, exact)      # followed for its meeting file and notice
            RECORD_OUTCOMES.add(meeting_start, now, title)
        if how in ("user", "auto", "minutes"):
            cooldown_until = now + COOLDOWN_SECS
        if how == "user":
            suppress_auto = True                         # stopped during a call: not started again until it ends
        elif how in ("minutes", "unseen") and (auto_recording or manual):
            suppress_auto = bool(users)                  # stopped elsewhere mid-call: not started again at once
        auto_recording = manual = manual_call = False
        AUTO_FLAG.unlink(missing_ok=True)
        return kept

    def take_back(kept):
        """Ours, ended in Minutes, shows again: as it was before recording_ended("minutes")."""
        nonlocal auto_recording, manual, manual_call, web_call, title, started_at, meeting_start
        nonlocal suppress_auto, cooldown_until, pending_done
        auto_recording, manual, manual_call, web_call = kept["auto"], kept["manual"], kept["manual_call"], kept["web_call"]
        title, started_at, meeting_start = kept["title"], kept["started_at"], kept["meeting_start"]
        suppress_auto, cooldown_until, pending_done = kept["suppress_auto"], kept["cooldown_until"], kept["pending_done"]
        if mode_chosen_at >= kept["stopped"]:
            if MODE.room_kept:
                manual_call = False                      # chosen in the gap: kept, and a room no call ends
        else:
            MODE.now, MODE.by_user = kept["mode"]        # the user's room stays one, transcript or not
        MODE.write()                                     # the transcript's mode file says the same
        LIVE_ASR.refused = None                          # its own files may be transcribed again
        if auto_recording:
            AUTO_FLAG.write_text(title)
        RECORD_OUTCOMES.withdraw(meeting_start, kept["stopped"])
        if not LIVE_ASR.running():
            LIVE_ASR.session = None            # its transcriber ended with it: started again on the same transcript
        # The screen capture, stopped for the gap, goes on into the same session (SCREEN_CAP.ensure, below).

    def meeting_over(drained):
        """The meeting recorded is over (also when another recording took its place at once): its screen capture
        and video, the call watch, and once its transcript is complete (`drained`), the transcript's end."""
        if SCREEN_CAP.session:
            SCREEN_CAP.stop(watch=not SCREEN_CAP.paused)     # paused (maybe for privacy): no watch of the screen
            log(f"screen capture stopped for {SCREEN_CAP.session}")
            SCREEN_CAP.make_video(copilot.notes if copilot.session else None)
            SCREEN_CAP.session, SCREEN_CAP.paused = None, False
        if drained and LIVE_ASR.session:
            # The meeting is over and its transcript complete: the next tick must not use it.
            safely("learning voices", SCREEN_NAMER.finish)
            if not STORE_VOICEPRINTS and LIVE_ASR.path:
                speakers.speakers_path(LIVE_ASR.path).unlink(missing_ok=True)   # other people's voiceprints
            LIVE_ASR.session = LIVE_ASR.path = None
            LIVE_ASR.failed_notified = LIVE_ASR.revive = False
            copilot.close()           # its notes, with any lines still held back for a streaming answer
        LIVE_ASR.waiting_since = None
        LIVE_ASR.switch = LIVE_ASR.carry_from = None
        CALL_AUDIO.end_call()
        STEM_KICK.reset()

    def left_open():
        """The meeting of ours that did not show again is over, but its transcript is still draining (refused)."""
        return LIVE_ASR.session is not None and LIVE_ASR.session == LIVE_ASR.refused

    def finish_for_another(new_start=None, counted=True):
        """The meeting in progress (or kept for take-back) is over: another recording took its place (begun at
        `new_start`: by Minutes' count, which may be late, or when we started it, `counted` False; when known). Its stem files may stay a while: the next recording's transcript
        is not to take them up again. Its done notice is for its own meeting file only: the newest one may soon be
        the other recording's."""
        nonlocal pending_done
        if pending_done:
            pending_done = (*pending_done[:3], True)
        # The live session is the new recording's only when the transcript moved to it (LiveASR.ensure) not for the
        # same meeting's next part, no earlier than the pass the old recording was last seen going in Minutes (a
        # switch while it went on was its own: a device change, or the meeting before it still draining), and, when
        # Minutes' start of the new one is known, onto files made since it began (Minutes may count it from its first
        # frame, up to EARLY_SECS late, read with the status' slack; the files' birth is floored to the second).
        # A known limit: Minutes making ours' files anew in the very pass it was last seen, ours then ending and
        # another recording begun in Minutes within the birth window (~EARLY_SECS) looks like the early-files case:
        # those files are taken for the new recording's.
        sw, seen_at = LIVE_ASR.switch, tracker.ended_seen_at()
        moved = bool(LIVE_ASR.session and sw and not sw["carried"] and seen_at is not None and sw["at"] >= seen_at)
        if moved and new_start is not None:
            early = (EARLY_SECS + START_MATCH_SECS + tracker.id.get("slack", 0.0) if counted else 0) + 1
            moved = session_born(LIVE_ASR.session) >= new_start - early
        if moved:
            # Its transcriber and capture were switched over then (LiveASR.ensure, ScreenCap.ensure): the old
            # meeting's files are those it left.
            old = sw["from"]
            log(f"the live transcript is on {LIVE_ASR.session} already: {old} is over")
            LIVE_ASR.refused, LIVE_ASR.switch = old or LIVE_ASR.refused, None
            if old and not STORE_VOICEPRINTS:
                speakers.speakers_path(LIVE_TRANSCRIPTS / f"{old}.jsonl").unlink(missing_ok=True)
            CALL_AUDIO.end_call()
            return
        LIVE_ASR.halt()
        LIVE_ASR.refused = LIVE_ASR.session or LIVE_ASR.refused     # no session: an earlier refusal still holds
        meeting_over(drained=True)

    def stop_dropped(gone_title):
        log(f"stop pressed in the gap: not carried out on {gone_title!r}")
        notify(LANG.t("n_stop_dropped"), LANG.t("n_stop_dropped_body", title=gone_title), category="recording")

    def our_start_worked():
        """`minutes record` worked: a recording of ours kept for take-back is over (not before: a failed start,
        Minutes still recording it, takes nothing away), and so is a Stop pressed for it meanwhile (told)."""
        if tracker.gone or left_open():
            finish_for_another(now, counted=False)    # files from before our `minutes record` are not its
        dropped = tracker.started(now)
        if dropped:
            stop_dropped(dropped)

    loops = 0
    while MAX_LOOPS is None or loops < MAX_LOOPS:
        loops += 1
        try:
            now = time.time()

            users = mic_users()
            users_known = users is not None
            if not users_known:
                users = last_users          # no answer this time: the call timers below stay as they are
            last_users = users
            st = status()
            seen = tracker.look(st, now)
            if seen.state == "unknown":
                # Status unknown (CLI busy/timeout), or "not recording" for a moment (a flap): don't let it look
                # like "stopped", but keep the app informed and honour pause/resume and the do-not-disturb switch,
                # which need no Minutes.
                for command in control.take_commands(only=("pause_auto", "resume_auto", "dnd_on", "dnd_off")):
                    if command["cmd"] in ("dnd_on", "dnd_off"):
                        dnd_command(command["cmd"])
                    else:
                        control.set_paused(command["cmd"] == "pause_auto")   # start/stop wait for Minutes
                DND.recording(recording or tracker.gone is not None)   # the last known: a room stays one meanwhile
                publish(recording, bool(st.get("processing")),
                        () if seen.flap else (LANG.t("n_minutes_unresponsive"),))
                time.sleep(POLL_SECS)
                continue
            if seen.ended == "ours":
                log(("auto recording" if auto_recording else "a recording started from the app")
                    + " ended elsewhere" + (" (another took its place)" if seen.replaced else ""))
                kept = recording_ended("minutes" if seen.followed else "unseen", exact=seen.replaced,
                                       start=seen.ended_start)
                if seen.followed and not seen.replaced:
                    tracker.keep(kept, now)
                    call_over_since_gone = False     # the call it was in may go on: no auto start over it
                    # Stopped in Minutes, maybe for privacy: no screen captured meanwhile. Its transcript and call
                    # watch stay as they are, should it show again.
                    SCREEN_CAP.pause()
            if seen.ended == "foreign" and not seen.replaced and users:
                # Stopped in Minutes mid-call: not started again at once. Not for the whole call: Minutes ends some
                # by itself (silence, length, disk), and the user may want this call recorded.
                cooldown_until = now + COOLDOWN_SECS
            if seen.stop_dropped:
                stop_dropped(seen.stop_dropped)
            if seen.finalize:
                finish_for_another(seen.start)   # another recording: nothing of the last one's call carries over
                stop_retry_at, web_call = 0, False
            elif seen.expired:
                # Ours did not show again: its meeting is over now, before another recording is taken up (this
                # pass) or started (the auto start is no longer held for it). Its files are no next one's.
                LIVE_ASR.refused = LIVE_ASR.session or LIVE_ASR.refused
                if seen.recording:
                    finish_for_another(seen.start)
                else:
                    meeting_over(drained=not LIVE_ASR.running())
            elif seen.new and left_open():
                finish_for_another(seen.start)   # one started in Minutes while ours' transcript still drains
            recording = seen.recording
            if seen.back:
                take_back(seen.back)
            elif seen.new:
                # Started in Minutes itself, or one this engine took up again after a restart (whose transcript
                # keeps its mode). Its start is Minutes' own count. Decided before the app's commands, so that a
                # switch in the menu wins.
                title, started_at = LANG.t("meeting"), seen.start or now
                meeting_start = started_at
                MODE.start(*MODE.for_manual_start(users), file_wins=True)
            elif restored and seen.first_start:
                started_at = meeting_start = seen.start      # ours from before a restart: Minutes' count
                restored = False
            DND.recording(recording or tracker.gone is not None)    # ours may show again: still its meeting

            commands = control.take_commands()
            if seen.stop:
                commands.insert(0, {"cmd": "stop"})         # pressed while it was gone: it is back
            for command in commands:                        # from the Mac app
                cmd = command.get("cmd")
                log(f"app command: {cmd}")
                if cmd in ("pause_auto", "resume_auto"):
                    control.set_paused(cmd == "pause_auto")
                elif cmd in ("dnd_on", "dnd_off"):
                    dnd_command(cmd)
                elif cmd == "restart_when_idle":
                    restart_requested = True
                elif cmd == "mode":            # also while Minutes' status is off for a moment
                    kept, mode_chosen_at = MODE.room_kept, now
                    MODE.set(command.get("mode"), by_user=True)
                    if not kept and MODE.room_kept:
                        manual_call = False    # a call before the chosen room does not end it either
                    if kept and not MODE.room_kept and free_since:
                        free_since = now       # the microphone was free already: the wait to stop starts now
                elif cmd == "start" and not recording and tracker.gone and not tracker.quiet_since_gone(status()):
                    # Ours may be recording still (its status was off): `minutes record` would end it. Taken back
                    # on a next look instead; started once Minutes said "not recording" a few times in a row.
                    log("start: Minutes records (or does not answer) while ours may show again: not starting another")
                    notify(LANG.t("n_start_not_now"), LANG.t("n_start_not_now_body"), category="recording")
                elif cmd == "start" and not recording:
                    title = LANG.t("meeting") + f" {datetime.now():%H%M}"
                    publish(recording, False)
                    r = run([MINUTES, "record", "--call", "--skip-audio-probe", "started from the app",
                             "--title", title, "--consent", "na"], timeout=30)
                    if r and r.returncode == 0:
                        our_start_worked()
                        manual, manual_call, started_at, recording = True, False, now, True
                        meeting_start = now
                        MODE.start(*MODE.for_manual_start(users))
                        recording_began()
                        MODEL_CHECK.check(title)
                        notify(LANG.t("n_recording_started"), title, category="recording")
                    else:
                        notify(LANG.t("n_recording_failed"), (r.stderr if r else "")[-160:] or title, sound="Basso",
                               category="problem")
                elif cmd == "stop" and recording:
                    publish(recording, False)
                    r = run([MINUTES, "stop"], timeout=60)
                    if r and r.returncode == 0:
                        recording_ended("user")
                        recording = False
                        notify(LANG.t("n_recording_stopped"), LANG.t("n_recording_stopped_body", title=title),
                               category="recording")
                    else:
                        log(f"app stop failed: {(r.stderr or r.stdout)[-200:] if r else 'error'}")
                        notify(LANG.t("n_stop_failed"), title, sound="Basso", category="problem")
                elif cmd == "stop" and tracker.want_stop():
                    log("stop kept for the recording that ended in Minutes, should it show again")
            MODEL_CHECK.recheck()
            draining = LIVE_ASR.running()        # still transcribing the tail
            if recording:
                safely("live transcriber", LIVE_ASR.ensure)
                safely("capture watch", CAPTURE_WATCH.check)
                safely("live files", STEM_KICK.check, now, started_at)
                if (MODE.now == "room" and not MODE.by_user and users and not CALL_AUDIO.room_fallback
                        and MODE.set("call", by_user=False)):
                    notify(LANG.t("n_mode_call"), LANG.t("n_mode_call_body"), category="recording")
                if CALL_AUDIO.back():
                    log("call audio back: call mode again")
                    if not CALL_AUDIO.quiet:
                        notify(LANG.t("n_call_audio_back"), LANG.t("n_call_audio_back_body"), category="recording")
                CALL_AUDIO.since = meeting_start          # the call's start, a restart of the engine too
                lost = safely("call audio", CALL_AUDIO.silent_secs, now, LIVE_ASR.path,
                              lambda: bool(users) or in_browser_call())
                if lost and not users and not in_browser_call():
                    lost = 0    # no call going on: its silence is no fault
                if lost and now < CALL_AUDIO.next_try and CALL_AUDIO.restarts < CALL_AUDIO_RESTARTS:
                    lost = 0    # restarted lately: the new recording gets longer before the next try
                if lost and (auto_recording or manual) and CALL_AUDIO.restarts < CALL_AUDIO_RESTARTS:
                    # Minutes records, but the call's audio no longer reaches it: a new recording sets up the
                    # capture again. The first part is kept and processed as usual.
                    CALL_AUDIO.restarted(now)
                    log(f"call audio silent for {lost} s: restarting the recording ({CALL_AUDIO.restarts})")
                    publish(recording, False)
                    r = run([MINUTES, "stop"], timeout=60)
                    stopped = bool(r and r.returncode == 0)
                    r = run([MINUTES, "record", "--call", "--skip-audio-probe", "restart: call audio lost",
                             "--title", title, "--consent", "na"], timeout=30) if stopped else r
                    if stopped and r and r.returncode == 0:
                        started_at = now
                        tracker.started(now)         # a new recording, ours still
                        LIVE_ASR.carry_from = LIVE_ASR.path   # its files are this meeting's next part, and only its
                        notify(LANG.t("n_call_audio_lost"),
                               LANG.t("n_call_audio_restarted_body", secs=lost, n=CALL_AUDIO.restarts), sound="Basso",
                               category="problem")
                    else:
                        log(f"call audio restart failed: {((r.stderr or r.stdout)[-160:] if r else 'error')}")
                        CALL_AUDIO.gave_up = True
                        if not stopped and status().get("recording") and CALL_AUDIO.fall_back():
                            log("call audio lost for good: room mode for now")   # still recording, no call audio
                            notify(LANG.t("n_call_audio_lost"), LANG.t("n_call_audio_room_body"), sound="Basso",
                                   category="problem")
                        else:
                            notify(LANG.t("n_call_audio_lost"), LANG.t("n_call_audio_lost_body", secs=lost),
                                   sound="Basso", category="problem")
                        if stopped:      # stopped but not started again: the auto start takes the call back
                            recording_ended("lost")
                            recording = False
                elif lost and not CALL_AUDIO.gave_up:
                    # Out of restarts, or a recording started in Minutes itself (not ours to restart).
                    CALL_AUDIO.gave_up = True
                    log(f"call audio silent for {lost} s: not restarting")
                    if CALL_AUDIO.fall_back():
                        log("call audio lost for good: room mode for now")
                        if not CALL_AUDIO.quiet:            # a capture that keeps breaking: no alert each time
                            notify(LANG.t("n_call_audio_lost"), LANG.t("n_call_audio_room_body"), sound="Basso",
                                   category="problem")
                    else:
                        notify(LANG.t("n_call_audio_lost"), LANG.t("n_call_audio_lost_body", secs=lost), sound="Basso",
                               category="problem")
                safely("screen capture", SCREEN_CAP.ensure, LIVE_ASR.session,
                       copilot.notes if copilot.session else None)
                safely("screen permission", SCREEN_CAP.check_permission)
            if (recording or draining) and COPILOT_ENABLED:
                safely("transcript feed", FEED.poll, copilot, title if (auto_recording or manual) else LANG.t("meeting"))
                safely("screen naming", SCREEN_NAMER.poll, copilot)

            if users_known and users:
                others_since = others_since or now
                free_since = None
                manual_call = manual_call or (manual and not MODE.room_kept)    # a chosen room: not its call
                web_call = web_call or (recording and any(u.lower().startswith(BROWSER_IDS) for u in users))
            elif users_known:
                others_since = None
                free_since = free_since or now
                suppress_auto = False      # the call ended; the next one is recorded again
                if tracker.gone and not call_over_since_gone and now - free_since >= STOP_AFTER_SECS:
                    # The call ours was in is over as the auto stop would say: the microphone free for as long, and
                    # no browser holding the call (muted in a web call, Chrome lets the microphone go: unmuted, that
                    # call is no new one).
                    browser = in_browser_call()
                    call_over_since_gone = browser is False or (browser is None and not tracker.gone["snapshot"]
                                                                .get("web_call"))

            # Auto start
            # While ours may show again (tracker.gone), only for a new call (the last one over in between) and once
            # Minutes said "not recording" a few times in a row, asked again too: `minutes record` would end a
            # recording still running.
            if (AUTO_RECORD and not control.paused() and not suppress_auto and not recording and others_since
                    and now - others_since >= START_AFTER_SECS and now >= cooldown_until
                    and (not tracker.gone or (call_over_since_gone and tracker.quiet_since_gone(status())))):
                title = LANG.t("call_title", app=app_label(users), hhmm=f"{datetime.now():%H%M}")
                publish(recording, False)
                r = run([MINUTES, "record", "--call", "--skip-audio-probe", "autopilot: call may start silent",
                         "--title", title, "--consent", "na"], timeout=30)
                ok = bool(r and r.returncode == 0)
                log(f"auto start ({', '.join(users)}): {'ok' if ok else (r.stderr[-200:] if r else 'error')}")
                if ok:
                    our_start_worked()
                    auto_recording = True
                    started_at = meeting_start = now
                    MODE.start("call")
                    recording = True   # status polled above predates the start; don't treat it as "ended"
                    recording_began()
                    AUTO_FLAG.write_text(title)
                    MODEL_CHECK.check(title)
                    notify(LANG.t("n_recording_started"),
                           LANG.t("n_recording_started_body", title=title, apps=", ".join(users)), category="recording")
                    if CONSENT_REMINDER:
                        notify(LANG.t("n_consent"), LANG.t("n_consent_body"), sound="Ping", category="recording")
                else:
                    cooldown_until = now + 60
                    lines = ((r.stderr or r.stdout or "").strip().splitlines() if r else []) or ["unknown"]
                    reason = lines[-1]
                    notify(LANG.t("n_recording_failed"),
                           LANG.t("n_recording_failed_body", title=title, reason=reason[:160]), sound="Basso",
                           category="problem")

            # Auto stop: recordings we started, and those started from the app whose call has ended
            # A room the user chose (RecordingMode.room_kept) goes on when a call ends. A browser that still holds
            # a call (the user muted: Chrome lets the microphone go, 2026-11-25) has not ended it.
            if (recording and (auto_recording or (manual and manual_call)) and free_since and not MODE.room_kept
                    and now - free_since >= STOP_AFTER_SECS and now >= stop_retry_at
                    and not (web_call and in_browser_call(browsers_only=True) is not False)):   # unknown: not stopped
                publish(recording, False)
                r = run([MINUTES, "stop"], timeout=60)
                if r and r.returncode == 0:
                    log("auto stop" + ("" if auto_recording else ": the call of a recording started from the app ended"))
                    recording_ended("auto")
                    notify(LANG.t("n_recording_stopped"), LANG.t("n_recording_stopped_body", title=title),
                           category="recording")
                else:
                    # Still ours: try again shortly rather than leaving Minutes recording for good.
                    log(f"auto stop failed: {((r.stderr or r.stdout)[-160:] if r else 'error')}")
                    if not stop_retry_at:
                        notify(LANG.t("n_stop_failed"), title, sound="Basso", category="problem")
                    stop_retry_at = now + 30
            if not recording:
                stop_retry_at = 0
                web_call = False         # a browser held this recording's call: its sign counts (auto stop)

            # Daily data lifecycle, only while idle.
            maybe_recording = recording or tracker.gone is not None    # ours may show again: no heavy jobs
            if (not maybe_recording and not st.get("processing") and retention_proc is None
                    and now - retention_last >= 86400):
                retention_last = now
                RETENTION_STAMP.write_text(str(now))
                with open(STATE / "retention.log", "a") as logf:
                    retention_proc = subprocess.Popen([sys.executable, RETENTION],
                                                      stdout=logf, stderr=subprocess.STDOUT)
            if retention_proc is not None and retention_proc.poll() is not None:
                log(f"retention finished (exit {retention_proc.returncode}); see state/retention.log")
                retention_proc = None

            if not recording and not tracker.gone:
                # Not while ours may show again (TAKE_BACK_SECS): its call watch, screen capture and transcript go on.
                meeting_over(drained=not draining)

            # Live copilot for any recording
            if COPILOT_ENABLED and (recording or draining) and now - last_tick >= TICK_SECS:
                last_tick = now
                copilot.tick(title if (auto_recording or manual) else LANG.t("meeting"))

            # A recording that ended has its meeting file. Logged only: its "notes ready" is MeetingRecord's, once for
            # every meeting file, whoever started the recording (G-08).
            if pending_done and now - pending_done[0] > 10 and not st.get("processing"):
                stopped_at, _, start, exact = pending_done
                md = RECORD_OUTCOMES.find(start) if start else None    # that recording's own (one scan a while)
                if md is None and not exact and not maybe_recording:
                    mds = sorted(MEETINGS_DIR.glob("*.md"), key=lambda p: p.stat().st_mtime, reverse=True)
                    if mds and mds[0].stat().st_mtime >= stopped_at:
                        # The newest file, unless the folder read a moment ago now has the recording's own.
                        md = (RECORD_OUTCOMES.find(start, fresh=True) if start else None) or mds[0]
                if md is not None:
                    md = MEETING_RECORD.meeting_of(md)            # a later part's file joins the first's
                    log(f"meeting done: {md}")
                    pending_done = None
                elif now - stopped_at > 1800:
                    pending_done = None
            safely("meeting record", MEETING_RECORD.poll, bool(st.get("processing")), maybe_recording)
            safely("minutes jobs", MINUTES_JOBS.poll, maybe_recording, bool(st.get("processing")))
            safely("record outcomes", RECORD_OUTCOMES.poll, maybe_recording, bool(st.get("processing")))

            publish(recording, bool(st.get("processing")))

            # Settings changed in the app: restart once nothing is in flight (launchd starts us again).
            # A shared screen watched after a meeting goes on: the next engine takes the watch up (resume_watch).
            if (restart_requested and not recording and not tracker.gone and not draining and not st.get("processing")
                    and retention_proc is None and not SCREEN_CAP.video_running() and not MEETING_RECORD.proc
                    and (pending_done is None or now - pending_done[0] > 120)):
                log("restarting on the app's request (idle)")
                sys.exit(0)
        except Exception as e:  # noqa: BLE001
            log(f"loop error: {e!r}")
        time.sleep(POLL_SECS)


if __name__ == "__main__":
    main()
