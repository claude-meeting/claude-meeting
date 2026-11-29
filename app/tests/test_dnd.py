"""Do not disturb (lib/dnd.py and its use in bin/autopilot.py): which situations turn every notification off,
the exceptions per mode, the categories of the engine's own notices, the screen capture's sharing.json, the
manual switch and status.json. (Minutes' own completion notice: test_logic, a recording of ours.)

    cd app && asr-venv/bin/python -m unittest tests.test_dnd -v
"""
import ast
import json
import os
import plistlib
import sys
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import APP, FakeClock, Sandbox  # noqa: E402

sys.path.insert(0, str(APP / "lib"))
import dnd  # noqa: E402


class Clock:
    def __init__(self, t=1_000_000.0):
        self.t = t

    def time(self):
        return self.t


class RulesBase(unittest.TestCase):
    """lib/dnd.py on its own: a sharing.json in a folder, a mode, a clock."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.capture = self.dir / "screens" / "rec-1"
        self.capture.mkdir(parents=True)
        self.mode = "call"
        self.clock = Clock()

    def tearDown(self):
        self.tmp.cleanup()

    def make(self, **notify):
        d = dnd.DoNotDisturb({"notify": notify}, self.dir / "dnd-on", capture_dir=lambda: self.capture,
                             mode=lambda: self.mode, clock=self.clock)
        d.recording(True)
        return d

    def share(self, sharing=False, presenting=False, age=0, why="Google Chrome: meet.google.com is sharing your screen."):
        (self.capture / "sharing.json").write_text(json.dumps(
            {"sharing": sharing, "presenting": presenting, "why": why, "at": self.clock.t - age}))


class Rules(RulesBase):
    def test_defaults_are_auto_with_every_situation_and_no_exception(self):
        d = self.make()
        self.assertEqual(d.mode, "auto")
        self.assertEqual(d.auto_when, {"sharing", "presenting", "room"})
        self.assertEqual(d.allow, {"auto": set(), "manual": set()})
        self.assertEqual(d.reason(), "")
        for category in dnd.CATEGORIES:
            self.assertFalse(d.blocks(category), category)

    def test_sharing_the_screen_turns_everything_off_until_it_ends(self):
        d = self.make()
        self.share(sharing=True)
        self.assertEqual(d.reason(), "sharing")
        for category in dnd.CATEGORIES:                       # system notices too
            self.assertTrue(d.blocks(category), category)
        self.assertEqual(d.status()["dnd_detail"], "Google Chrome: meet.google.com is sharing your screen.")
        self.share(sharing=False)
        self.assertFalse(d.blocks("problem"))

    def test_a_slide_show_turns_everything_off(self):
        d = self.make()
        self.share(presenting=True, why="Keynote: ")
        self.assertEqual(d.reason(), "presenting")
        self.assertTrue(d.blocks("recording"))
        self.assertTrue(d.blocks("my_todo"))

    def test_a_room_meeting_turns_everything_off_while_it_is_recorded(self):
        d = self.make()
        self.mode = "room"
        self.assertEqual(d.reason(), "room")
        self.assertTrue(d.blocks("done"))
        d.recording(True)
        d.recording(False)                                    # the meeting ended
        self.clock.t += dnd.ROOM_GRACE_SECS - 1               # its own "recording stopped" still counts
        self.assertEqual(d.reason(), "room")
        self.clock.t += 2                                     # long after: the mode of the last recording only
        self.assertEqual(d.reason(), "")
        never = dnd.DoNotDisturb({}, self.dir / "dnd-on", mode=lambda: "room", clock=self.clock)
        self.assertEqual(never.reason(), "")                  # no recording seen at all

    def test_a_stale_or_broken_sharing_file_is_ignored(self):
        d = self.make()
        self.share(sharing=True, age=dnd.STALE_SECS + 1)      # the capture stopped (or hangs)
        self.assertEqual(d.reason(), "")
        self.share(sharing=True, age=-(dnd.STALE_SECS + 1))   # from the future: a clock that jumped
        self.assertEqual(d.reason(), "")
        for text in ("not json", "[1]", '{"sharing": true}', '{"sharing": true, "at": "soon"}',
                     '{"sharing": "yes", "at": %f}' % self.clock.t):
            (self.capture / "sharing.json").write_text(text)
            self.assertEqual(d.reason(), "", text)
        (self.capture / "sharing.json").unlink()
        self.assertEqual(d.reason(), "")
        none = dnd.DoNotDisturb({}, self.dir / "dnd-on", capture_dir=lambda: None, clock=self.clock)
        self.assertEqual(none.reason(), "")                   # no capture at all ([screen] enabled = false)

    def test_only_the_ticked_situations_count(self):
        d = self.make(dnd_auto_when=["room"])
        self.share(sharing=True, presenting=True)
        self.assertEqual(d.reason(), "")
        self.mode = "room"
        self.assertEqual(d.reason(), "room")
        self.assertEqual(self.make(dnd_auto_when=[]).reason(), "")
        self.assertEqual(self.make(dnd_auto_when=["presenting", "nonsense"]).reason(), "presenting")

    def test_exceptions_belong_to_their_mode(self):
        self.share(sharing=True)
        d = self.make(dnd_auto_allow=["problem", "question_to_me", "nonsense"], dnd_manual_allow=["done"])
        self.assertFalse(d.blocks("problem"))
        self.assertFalse(d.blocks("question_to_me"))
        self.assertTrue(d.blocks("done"))                     # the manual mode's exception, not auto's
        self.assertTrue(d.blocks("recording"))
        self.assertNotIn("nonsense", d.allow["auto"])
        m = self.make(dnd_mode="manual", dnd_auto_allow=["problem"], dnd_manual_allow=["done", "heard_name"])
        m.set_manual(True)
        self.assertFalse(m.blocks("done"))
        self.assertFalse(m.blocks("heard_name"))
        self.assertTrue(m.blocks("problem"))                  # auto's exception, not manual's
        self.assertTrue(m.blocks("explain"))

    def test_manual_mode_is_the_switch_only(self):
        d = self.make(dnd_mode="manual")
        self.share(sharing=True)
        self.mode = "room"
        self.assertEqual(d.reason(), "")                      # no situation turns it off by itself
        d.set_manual(True)
        self.assertTrue((self.dir / "dnd-on").exists())        # survives an engine restart
        self.assertEqual(d.status(), {"dnd": True, "dnd_why": "manual", "dnd_mode": "manual", "dnd_manual": True,
                                      "dnd_detail": ""})
        self.assertTrue(d.blocks("recording"))
        d.set_manual(False)
        self.assertEqual(d.status()["dnd"], False)
        self.assertFalse(d.blocks("recording"))
        (self.capture / "sharing.json").unlink()
        self.mode = "call"
        auto = self.make()
        auto.set_manual(True)                                 # the switch means nothing in auto mode
        self.assertEqual(auto.reason(), "")

    def test_unknown_settings_fall_back(self):
        d = self.make(dnd_mode="sometimes", dnd_auto_when="sharing", dnd_auto_allow="problem")
        self.assertEqual(d.mode, "auto")
        self.assertEqual(d.auto_when, set())
        self.assertEqual(d.allow["auto"], set())

    def test_problems_not_notified_stay_in_the_status_for_a_while(self):
        d = self.make()
        d.hold("⚠️ Recording failed: no disk")
        d.hold("📞 Call audio lost: 120 s")
        d.hold("⚠️ Recording failed: no disk")                # once, the latest
        self.assertEqual(d.held_problems(), ["📞 Call audio lost: 120 s", "⚠️ Recording failed: no disk"])
        self.assertEqual(d.held_problems(["📞 Call audio lost"]), ["⚠️ Recording failed: no disk"])   # said already
        self.clock.t += dnd.HOLD_SECS
        self.assertEqual(d.held_problems(), [])


class Review(RulesBase):
    """What the review of the first version found (PR #61)."""

    def test_a_share_holds_while_the_file_misses_a_few_writes(self):
        d = self.make()
        self.share(sharing=True)
        self.assertEqual(d.reason(), "sharing")
        self.clock.t += dnd.STALE_SECS + 5                    # the capture is late (a long back-off, a long interval)
        self.assertEqual(d.state(), ("sharing", "Google Chrome: meet.google.com is sharing your screen."))
        self.clock.t += dnd.STICKY_SECS                      # gone for good
        self.assertEqual(d.reason(), "")
        self.share(sharing=False)                             # a fresh "not shared" ends it at once
        self.share(sharing=True)
        d.reason()
        self.share(sharing=False)
        self.assertEqual(d.reason(), "")

    def test_a_new_recording_waits_for_its_first_look_at_the_screen(self):
        d = self.make()
        self.share(sharing=False, age=5)                      # the previous recording's file
        d.recording_started()
        self.assertTrue(d.waiting())
        self.assertEqual(d.take_ready(), [])
        self.clock.t += 2
        self.share(sharing=True)                              # this recording's first reading
        self.assertFalse(d.waiting())
        self.assertEqual(d.reason(), "sharing")
        d.recording_started()
        self.clock.t += dnd.FIRST_READING_SECS + 1            # no capture comes: not held for ever
        self.assertFalse(d.waiting())

    def test_nothing_waits_without_a_screen_to_read(self):
        for d in (self.make(dnd_mode="manual"), self.make(dnd_auto_when=["room"]),
                  dnd.DoNotDisturb({}, self.dir / "dnd-on", capture_dir=lambda: self.capture, clock=self.clock,
                                   capture=lambda: "none")):
            d.recording_started()
            self.assertFalse(d.waiting())

    def test_waiting_notices_come_back(self):
        d = self.make()
        d.enqueue({"title": "old", "at": self.clock.t - 7 * 86400})   # never too old
        d.enqueue({"title": "new", "at": self.clock.t})
        d.recording_started()
        self.assertEqual(d.take_ready(), [])                  # still waiting for the screen
        self.share()
        self.clock.t += 1
        self.share()
        self.assertEqual([i["title"] for i in d.take_ready()], ["old", "new"])
        self.assertEqual(d.queue, [])

    def test_the_manual_switch_means_nothing_in_auto_mode(self):
        m = self.make(dnd_mode="manual")
        m.set_manual(True)
        auto = self.make()                                    # manual -> auto: the switch is cleared
        self.assertFalse((self.dir / "dnd-on").exists())
        self.assertFalse(auto.set_manual(True))
        self.assertFalse((self.dir / "dnd-on").exists())
        (self.dir / "dnd-on").touch()                         # left by an older engine
        self.assertEqual(auto.status()["dnd_manual"], False)
        self.assertEqual(auto.reason(), "")
        self.make()                                           # the engine restarts in auto mode: cleared
        self.assertEqual(self.make(dnd_mode="manual").reason(), "")   # -> manual again: off until switched on

    def test_sharing_json_is_read_once_per_change(self):
        d = self.make()
        self.share(sharing=True)
        real, reads = dnd.json.loads, []
        dnd.json.loads = lambda s: (reads.append(1), real(s))[1]
        try:
            for _ in range(5):
                d.status()
                d.blocks("done")
            self.assertEqual(len(reads), 1)
            self.share(sharing=False)
            d.reason()
            self.assertEqual(len(reads), 2)
        finally:
            dnd.json.loads = real

    def test_the_room_grace_goes_by_what_the_ended_recording_was(self):
        """Second review: a call that fell back to room mode for lost audio ends; the mode stays "room"."""
        d = self.make()                                       # recording, a call (mode() says "call" in fallback)
        d.recording(False)                                    # the call ended
        self.mode = "room"                                    # its fallback cleared: MODE.now still "room"
        self.assertEqual(d.reason(), "")
        self.assertFalse(d.blocks("recording"))
        d.recording(True)                                     # a real room meeting
        d.recording(False)
        self.assertEqual(d.reason(), "room")                  # its own "recording stopped" still counts
        self.mode = "call"
        self.assertEqual(d.reason(), "room")                  # what it was, not what the mode is now

    def test_a_room_meeting_going_on_is_a_room_however_slow_the_passes(self):
        """Final review: one slow pass (a minute in a Minutes call) must not turn do not disturb off mid-meeting."""
        d = self.make()
        self.mode = "room"
        d.recording(True)
        self.clock.t += 600                                   # no pass for ten minutes, the recording still on
        self.assertEqual(d.reason(), "room")

    def test_the_room_lasts_while_its_tail_is_in_flight(self):
        """Final review: the transcript draining and a slow analysis notify after the meeting ended."""
        tail = [True]
        d = dnd.DoNotDisturb({}, self.dir / "dnd-on", capture_dir=lambda: self.capture, mode=lambda: self.mode,
                             clock=self.clock, busy=lambda: tail[0])
        self.mode = "room"
        d.recording(True)
        d.recording(False)
        self.clock.t += 120                                   # the analysis takes its time
        self.assertEqual(d.reason(), "room")
        tail[0] = False                                       # it came back
        self.clock.t += dnd.ROOM_GRACE_SECS - 1
        self.assertEqual(d.reason(), "room")                  # the grace counts from there
        self.clock.t += 2
        self.assertEqual(d.reason(), "")

    def test_a_tail_that_never_ends_keeps_the_room_only_a_few_minutes(self):
        """Seventh review: a hung transcriber (or a pid used again) says busy for good."""
        d = dnd.DoNotDisturb({}, self.dir / "dnd-on", capture_dir=lambda: self.capture, mode=lambda: self.mode,
                             clock=self.clock, busy=lambda: True)
        self.mode = "room"
        d.recording(True)
        d.recording(False)
        for _ in range(dnd.TAIL_MAX_SECS // 10):
            self.clock.t += 10
            self.assertEqual(d.reason(), "room")
        self.clock.t += dnd.ROOM_GRACE_SECS + 11
        self.assertEqual(d.reason(), "")                      # the recording's end + TAIL_MAX_SECS + the grace
        self.clock.t += 3600
        self.assertEqual(d.reason(), "")


class EngineNotices(unittest.TestCase):
    """bin/autopilot.py: notify() and its callers."""

    def setUp(self):
        self.sb = Sandbox(dnd_auto_when=dnd.SITUATIONS)
        self.sb.tick_result()
        self.clock = FakeClock()
        self.ap = self.sb.import_autopilot(self.clock)
        self.ap.NOTIFY_MIN_GAP = 0
        self.ap.SCREEN_CAP.out_dir = self.sb.state / "screens" / "rec-1"
        self.ap.SCREEN_CAP.out_dir.mkdir(parents=True)

    def tearDown(self):
        self.sb.cleanup()

    def share(self, sharing=True):
        (self.ap.SCREEN_CAP.out_dir / "sharing.json").write_text(json.dumps(
            {"sharing": sharing, "presenting": False, "why": "zoom.us: zoom share toolbar window",
             "at": self.clock.time()}))

    def titles(self):
        return [n[0] for n in self.sb.notifications()]

    def capturing(self):
        """A screen capture runs for the recording (the fake launchctl says its job runs)."""
        self.ap.SCREEN_CAP.session = self.ap.LIVE_ASR.session = "rec-1"

    def begin(self):
        """A recording of ours begins (what recording_began does once its capture is or is not started)."""
        self.ap.DND.recording_started()
        self.ap.refresh_capture()

    def test_every_engine_notice_has_a_category(self):
        """A notice without a category would be a system message nobody can make an exception for."""
        for path in (APP / "bin" / "autopilot.py", APP / "lib" / "realtime.py"):
            tree = ast.parse(path.read_text())
            calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call)
                     and getattr(n.func, "id", getattr(n.func, "attr", None)) == "notify"]
            self.assertGreater(len(calls), 2, path)
            for call in calls:
                kw = {k.arg: k.value for k in call.keywords}
                if "kind" in kw:
                    continue
                self.assertIn("category", kw, f"{path.name}:{call.lineno}")
                self.assertIn(kw["category"].value, dnd.SYSTEM, f"{path.name}:{call.lineno}")

    def test_the_categories_of_the_system_notices(self):
        src = (APP / "bin" / "autopilot.py").read_text()
        tree = ast.parse(src)
        found = {}
        for call in ast.walk(tree):
            if (isinstance(call, ast.Call) and getattr(call.func, "id", None) == "notify" and call.args
                    and isinstance(call.args[0], ast.Call) and call.args[0].args
                    and isinstance(call.args[0].args[0], ast.Constant)):
                kw = {k.arg: k.value for k in call.keywords}
                if "category" in kw:
                    found.setdefault(call.args[0].args[0].value, set()).add(kw["category"].value)
        self.assertEqual(found, {
            "n_recording_started": {"recording"}, "n_recording_stopped": {"recording"}, "n_consent": {"recording"},
            "n_mode_call": {"recording"}, "n_call_audio_back": {"recording"}, "n_device_switched": {"recording"},
            "n_recording_failed": {"problem"}, "n_stop_failed": {"problem"}, "n_call_audio_lost": {"problem"},
            "n_notes_paused": {"problem"}, "n_live_asr_stopped": {"problem"}, "n_screen_denied": {"problem"},
            "n_minutes_job_failed": {"problem"}, "n_meeting_missing": {"problem"}, "n_minutes_done": {"done"},
            "n_minutes_no_summary": {"done"},
            "n_stop_dropped": {"recording"}, "n_start_not_now": {"recording"}})

    def test_sharing_turns_off_system_notices_and_content_alike(self):
        ap = self.ap
        ap.DND.recording(True)
        self.share()
        ap.notify("📝 Notes ready", "x", category="done")
        ap.notify("⚠️ Recording failed", "no disk", sound="Basso", category="problem")
        ap.notify("Decision", "ship it", kind="decision")
        ap.control.HEARTBEAT.touch()                                   # the app shows them: not handed over either
        ap.notify("🎙️ Recording started", "Zoom", category="recording")
        self.assertEqual(self.titles(), [])
        self.assertFalse(ap.control.NOTIFICATIONS.exists() and any(ap.control.NOTIFICATIONS.iterdir()))
        self.assertIn("do not disturb: on (sharing, zoom.us: zoom share toolbar window)", self.sb.log())
        self.assertIn("notification not shown (do not disturb, problem)", self.sb.log())
        self.assertEqual(ap.DND.held_problems(), [f"⚠️ Recording failed{ap.LANG.t('colon')}no disk"])
        os.utime(ap.control.HEARTBEAT, (0, 0))                         # the app quit
        self.share(sharing=False)                                      # back to normal
        ap.notify("📝 Notes ready", "y", category="done")
        self.assertEqual([n[1] for n in self.sb.notifications()], ["y"])
        self.assertIn("do not disturb: off", self.sb.log())
        ap.flush_notices()                                             # the one kept back: shown now
        self.assertEqual([n[1] for n in self.sb.notifications()], ["y", "x"])

    def test_a_stale_sharing_file_holds_notices_back_only_a_little_while(self):
        ap = self.ap
        ap.DND.recording(True)
        self.share()
        ap.notify("🎙️ Recording stopped", "1", category="recording")
        self.clock.t += 11                                             # the capture missed a few writes
        ap.notify("🎙️ Recording stopped", "2", category="recording")
        self.assertEqual(self.titles(), [])
        self.clock.t += ap.dnd.STICKY_SECS
        ap.notify("🎙️ Recording stopped", "3", category="recording")
        self.assertEqual([n[1] for n in self.sb.notifications()], ["3"])

    def test_the_first_notices_of_a_recording_wait_for_the_screen(self):
        ap = self.ap
        self.capturing()
        self.begin()
        ap.notify("🎙️ Recording started", "Zoom", category="recording")
        ap.notify("🔔 Tell the participants", "x", sound="Ping", category="recording")
        ap.flush_notices()
        self.assertEqual(self.titles(), [])                            # not known yet whether the screen is shared
        self.assertIn("notification held until the screen is read", self.sb.log())
        self.clock.t += 3
        self.share(sharing=True)                                       # it is: they are dropped
        ap.flush_notices()
        self.assertEqual(self.titles(), [])
        self.assertIn("notification not shown (do not disturb, recording): 🔔", self.sb.log())
        self.assertEqual(ap.DND.queue, [])
        self.clock.t += 5
        self.begin()                                     # the next recording: nothing shared
        ap.notify("🎙️ Recording started", "Zoom", category="recording")
        self.clock.t += 3
        self.share(sharing=False)
        ap.flush_notices()
        self.assertEqual(self.titles(), ["🎙️ Recording started"])

    def test_notes_ready_waits_for_the_room_to_end(self):
        ap = self.ap
        ap.DND.recording(True)
        ap.MODE.now = "room"
        ap.notify("📝 Notes ready", "room meeting", category="done")
        ap.flush_notices()
        self.assertEqual(self.titles(), [])
        ap.DND.recording(False)                                        # the room meeting is over
        self.clock.t += ap.dnd.ROOM_GRACE_SECS + 1
        ap.flush_notices()
        self.assertEqual([n[1] for n in self.sb.notifications()], ["room meeting"])
        self.assertEqual(self.sb.log().count("notification not shown (do not disturb, done)"), 1)   # logged once

    def test_notes_ready_never_expires_and_several_make_one_notice(self):
        """Fourth review: Minutes' own banner is off, so a dropped "notes ready" would be no notice at all."""
        ap = self.ap
        ap.DND.recording(True)
        self.share(sharing=True)
        ap.notify("📝 Notes ready", "a.md", category="done")
        ap.notify("📝 Notes ready", "b.md", category="done")
        self.clock.t += 3 * 3600                                       # a long afternoon of sharing
        self.share(sharing=True)
        ap.flush_notices()
        self.assertEqual(self.titles(), [])
        self.share(sharing=False)
        ap.flush_notices()
        self.assertEqual(self.sb.notifications(), [["📝 Notes ready", "a.md, b.md", "Glass"]])
        self.assertEqual(ap.DND.queue, [])

    def test_auto_exceptions_still_notify(self):
        ap = self.ap
        ap.DND.allow["auto"] = {"problem", "decision"}
        ap.DND.recording(True)
        self.share()
        ap.notify("⚠️ Recording failed", "no disk", category="problem")
        ap.notify("Decision", "ship it", kind="decision")
        ap.notify("Risk", "late", kind="risk")
        ap.notify("📝 Notes ready", "x", category="done")
        self.assertEqual(self.titles(), ["⚠️ Recording failed", "Decision"])
        self.assertEqual(ap.DND.held_problems(), [])                  # it was shown

    def test_a_call_in_room_mode_for_lost_audio_is_not_a_room_meeting(self):
        ap = self.ap
        ap.DND.recording(True)
        ap.MODE.now = "room"
        ap.notify("🙂 In the room", "x", category="recording")
        ap.CALL_AUDIO.room_fallback = True                 # the call's audio is lost for good: room mode for now
        ap.notify("📞 Call audio lost", "room mode for now", category="problem")
        self.assertEqual(self.titles(), ["📞 Call audio lost"])

    def test_without_a_live_transcript_nothing_waits_for_a_capture_that_never_starts(self):
        ap = self.ap
        ap.LIVE_ASR_ENABLED = False                    # [asr] live = false: ScreenCap.ensure never runs
        self.begin()
        ap.notify("🎙️ Recording started", "Zoom", category="recording")
        self.assertEqual(self.titles(), ["🎙️ Recording started"])

    def test_the_hold_lasts_until_no_capture_is_coming(self):
        """Fourth review: no stems yet means no session and no capture yet, not none to come."""
        ap = self.ap
        ap.LIVE_ASR.session = ap.SCREEN_CAP.session = None                # Minutes has not made the stems yet
        self.begin()
        ap.notify("🎙️ Recording started", "1", category="recording")
        ap.flush_notices()
        self.assertEqual(self.titles(), [])                               # held: its capture is coming
        self.clock.t += ap.STEMS_GRACE_SECS + 1                           # no stems: no capture will come
        ap.flush_notices()
        self.assertEqual([n[1] for n in self.sb.notifications()], ["1"])
        ap.LIVE_ASR.session, ap.SCREEN_CAP.session = "rec-2", "rec-1"     # stems; the capture not started yet
        self.begin()
        ap.notify("🎙️ Recording started", "2", category="recording")
        ap.flush_notices()
        self.assertEqual([n[1] for n in self.sb.notifications()], ["1"])
        self.capturing()
        ap.flush_notices()
        self.assertEqual([n[1] for n in self.sb.notifications()], ["1"])  # it runs: still waiting for its first look
        self.sb.flag("launchctl-stopped")                                 # its job exited (no permission)
        ap.flush_notices()
        self.assertEqual([n[1] for n in self.sb.notifications()], ["1", "2"])

    def test_launchd_is_asked_once_per_pass_and_not_under_the_lock(self):
        ap = self.ap
        self.capturing()
        asked = []
        real = ap.SCREEN_CAP.running
        ap.SCREEN_CAP.running = lambda: (asked.append(ap.DND.lock._is_owned()), real())[1]
        self.begin()
        for _ in range(5):
            ap.notify("Decision", "x", kind="decision")                    # every notice while held
        self.assertEqual(asked, [False])
        ap.flush_notices()
        self.assertEqual(asked, [False, False])

    def test_a_bad_queue_file_is_dropped_and_only_notes_ready_are_kept(self):
        ap = self.ap
        good = {"title": "📝", "text": "a.md", "sound": "Glass", "kind": None, "category": "done", "at": 1.0}
        (self.sb.state / "dnd-queue.json").write_text(json.dumps([
            good, {"title": 5, "text": "x", "kind": None, "category": "done", "at": 1},
            {"title": "t", "text": "x", "kind": None, "category": "done", "at": "soon"},
            {"title": "t", "text": "x", "kind": None, "category": "nonsense", "at": 1},
            {"title": "t", "text": "x", "kind": None, "category": "recording", "at": 1}, "junk"]))
        ap = self.ap = self.sb.import_autopilot(self.clock)
        self.assertEqual(ap.DND.queue, [good])
        ap.flush_notices()
        self.assertEqual([n[1] for n in self.sb.notifications()], ["a.md"])
        self.capturing()
        self.begin()
        ap.notify("🎙️ Recording started", "held", category="recording")   # held for the first look: not on disk
        self.assertEqual(json.loads((self.sb.state / "dnd-queue.json").read_text()), [])

    def test_a_notes_ready_held_back_survives_an_engine_restart(self):
        ap = self.ap
        ap.DND.recording(True)
        ap.MODE.now = "room"
        ap.notify("📝 Notes ready", "kept", category="done")
        self.assertEqual(self.titles(), [])
        self.assertTrue((self.sb.state / "dnd-queue.json").exists())
        ap = self.ap = self.sb.import_autopilot(self.clock)              # restart_when_idle: a new engine
        ap.flush_notices()
        self.assertEqual([n[1] for n in self.sb.notifications()], ["kept"])   # no room any more: shown
        self.assertEqual(json.loads((self.sb.state / "dnd-queue.json").read_text()), [])
        ap = self.ap = self.sb.import_autopilot(self.clock)
        ap.flush_notices()
        self.assertEqual([n[1] for n in self.sb.notifications()], ["kept"])   # once

    def test_a_room_the_user_picked_during_lost_call_audio_is_a_room(self):
        ap = self.ap
        ap.MODE.now, ap.CALL_AUDIO.room_fallback = "room", True    # the call's audio lost: room mode for now
        ap.MODE.set("room", by_user=True)                           # then the user picks Room in the menu
        ap.DND.recording(True)
        ap.notify("🎙️ Recording stopped", "x", category="recording")
        self.assertEqual(self.titles(), [])
        self.assertEqual(ap.DND.reason(), "room")

    def test_notices_released_together_keep_the_minimum_gap(self):
        ap = self.ap
        ap.NOTIFY_MIN_GAP = 1000
        self.capturing()
        self.begin()
        ap.notify("Decision", "one", kind="decision")
        ap.notify("Decision", "two", kind="decision")              # both wait for the first look at the screen
        self.clock.t += 3
        self.share(sharing=False)
        ap.flush_notices()
        self.assertEqual([n[1] for n in self.sb.notifications()], ["one"])
        self.assertIn("notification dropped ([notify] min_gap_secs)", self.sb.log())


    def test_a_type_turned_off_stays_off_under_an_exception(self):
        ap = self.ap
        ap.NOTIFY_TYPES = {"decision"}
        ap.DND.allow["auto"] = {"risk"}
        ap.notify("Risk", "late", kind="risk")
        self.assertEqual(self.titles(), [])

    def test_the_screen_capture_gets_the_extra_sharing_titles(self):
        ap = self.ap
        ap.CFG["notify"]["sharing_titles"] = ["Presenting to", " ", 5]
        ap.SCREEN_CAP.ensure("rec-2")
        plist = self.sb.state / f"{ap.ScreenCap.LABEL}.plist"
        program = plistlib.loads(plist.read_bytes())["ProgramArguments"]
        self.assertEqual(program[-2:], ["--sharing-title", "Presenting to"])
        self.assertEqual(program.count("--sharing-title"), 1)

    def program(self, session):
        self.ap.SCREEN_CAP.ensure(session)
        return plistlib.loads((self.sb.state / f"{self.ap.ScreenCap.LABEL}.plist").read_bytes())["ProgramArguments"]

    def test_one_sharing_title_without_brackets_is_one_title(self):
        self.ap.CFG["notify"]["sharing_titles"] = "Presenting to"
        program = self.program("rec-2")
        self.assertEqual(program.count("--sharing-title"), 1)          # not one per letter
        self.assertEqual(program[-1], "Presenting to")
        self.ap.CFG["notify"]["sharing_titles"] = 5
        self.assertNotIn("--sharing-title", self.program("rec-3"))
        self.assertIn("sharing_titles is not a list of titles: 5 (ignored)", self.sb.log())

    def test_the_tail_of_a_meeting_counts_as_busy(self):
        ap = self.ap
        self.assertFalse(ap.tail_busy())
        copilot = ap.Copilot()
        copilot.busy = True                                            # a periodic analysis in flight
        self.assertTrue(ap.tail_busy())
        copilot.busy = False
        self.assertFalse(ap.tail_busy())

    def test_a_screen_still_shared_when_the_recording_ends_is_watched_until_the_share_ends(self):
        """Final review: the capture stops with the recording; the share does not."""
        ap = self.ap
        ap.DND.recording(True)
        self.share(sharing=True)
        ap.SCREEN_CAP.stop()                                           # the recording ended
        watch = plistlib.loads((self.sb.state / f"{ap.ScreenCap.WATCH_LABEL}.plist").read_bytes())
        args = watch["ProgramArguments"]
        self.assertEqual(args[1:3], ["--sharing-watch", str(ap.SCREEN_CAP.out_dir)])
        self.assertIn("--max-secs", args)
        self.assertIsNotNone(ap.SCREEN_CAP.watch_since)
        ap.DND.recording(False)
        self.clock.t += 60                                             # long past STICKY_SECS: the watch writes on
        self.share(sharing=True)
        ap.notify("📝 Notes ready", "a.md", category="done")
        ap.flush_notices()
        self.assertEqual(self.titles(), [])                            # still on the shared screen: kept
        self.assertIsNotNone(ap.SCREEN_CAP.watch_since)
        self.share(sharing=False)                                      # the share ended
        ap.flush_notices()
        self.assertIsNone(ap.SCREEN_CAP.watch_since)
        self.assertIn(["bootout", f"gui/{os.getuid()}/{ap.ScreenCap.WATCH_LABEL}"],
                      [a for _, a in self.sb.calls("launchctl")])
        self.assertEqual([n[1] for n in self.sb.notifications()], ["a.md"])

    def test_no_watch_when_the_screen_was_not_shared_and_the_watch_has_a_cap(self):
        ap = self.ap
        ap.SCREEN_CAP.stop()
        self.assertFalse((self.sb.state / f"{ap.ScreenCap.WATCH_LABEL}.plist").exists())
        self.share(sharing=True)
        ap.SCREEN_CAP.stop()
        self.clock.t += ap.ScreenCap.WATCH_MAX_SECS + 1                # shared for hours: given up on
        self.share(sharing=True)
        ap.SCREEN_CAP.check_watch()
        self.assertIsNone(ap.SCREEN_CAP.watch_since)

    def test_the_watch_is_loaded_again_when_launchd_has_not_let_go_yet(self):
        """Seventh review: the watch of an earlier meeting may still be unloading; its bootstrap is tried again."""
        ap = self.ap
        ap.DND.recording(True)
        self.share(sharing=True)
        (self.sb.fake / "bootstrap-fails").write_text("1")
        ap.SCREEN_CAP.stop()                                           # the recording ended
        boots = [a for _, a in self.sb.calls("launchctl") if a and a[0] == "bootstrap"]
        self.assertEqual(len(boots), 2, boots)
        self.assertIn("watching it (ok, attempt 2)", self.sb.log())

    def test_notes_ready_and_no_summary_that_waited_are_two_notices(self):
        """Eighth review: merged into one, the problem (Basso) hid in a "ready" notice, or the other way round."""
        ap = self.ap
        ap.DND.recording(True)
        self.share(sharing=True)
        ap.notify(ap.LANG.t("n_minutes_done"), "a.md", category="done")
        ap.notify(ap.LANG.t("n_minutes_no_summary"), "b.md: no model", sound="Basso", category="done")
        ap.notify(ap.LANG.t("n_minutes_done"), "c.md", category="done")
        ap.flush_notices()
        self.assertEqual(self.sb.notifications(), [])                  # kept while shared
        ap.DND.recording(False)
        self.share(sharing=False)
        ap.flush_notices()
        got = sorted((n[0], n[1], n[2]) for n in self.sb.notifications() if len(n) == 3)
        self.assertEqual(got, sorted([(ap.LANG.t("n_minutes_done"), "a.md, c.md", "Glass"),
                                      (ap.LANG.t("n_minutes_no_summary"), "b.md: no model", "Basso")]))

    def test_several_without_a_summary_name_every_file_and_the_problem_once(self):
        """Ninth review: joined whole, the problem repeated for each file and the notice's cut hid meetings."""
        ap = self.ap
        ap.DND.recording(True)
        self.share(sharing=True)
        record = ap.MeetingRecord()
        problem = "Claude is signed out; sign in again in Terminal with `claude`"
        for name in ("2026-11-20-weekly-sync.md", "2026-11-21-design-review.md", "2026-11-22-planning.md"):
            record.announce(self.sb.meetings / name, problem=problem)
        ap.flush_notices()
        ap.DND.recording(False)
        self.share(sharing=False)
        ap.flush_notices()
        got = [n for n in self.sb.notifications() if len(n) == 3]
        self.assertEqual(len(got), 1, got)
        self.assertEqual(got[0][1], ap.LANG.t("n_minutes_no_summary_body", problem=problem, name=
                         "2026-11-20-weekly-sync.md, 2026-11-21-design-review.md, 2026-11-22-planning.md"))

    def test_the_screen_is_watched_once_the_permission_was_granted_during_the_recording(self):
        """Fourteenth review: `warned` stays set after the user grants Screen Recording mid-recording; the titles are
        read again (sharing.json says so), and a screen still shared when the recording ends is watched."""
        ap = self.ap
        ap.SCREEN_CAP.warned = True                                    # no permission at the start
        ap.DND.recording(True)
        self.share(sharing=True)                                       # granted since: the titles are read
        ap.SCREEN_CAP.stop()
        self.assertIsNotNone(ap.SCREEN_CAP.watch_since)
        self.assertTrue((self.sb.state / f"{ap.ScreenCap.WATCH_LABEL}.plist").exists())

    def test_a_meeting_file_is_saved_once(self):
        ap = self.ap
        record = ap.MeetingRecord()
        record.since = record.announce_since = time.time() - 120
        md = self.sb.meetings / "2025-01-15-memo.md"
        md.write_text("---\ntitle: t\n---\n")
        old = time.time() - 60
        os.utime(md, (old, old))
        saves = []
        real = record._save
        record._save = lambda: (saves.append(1), real())[1]
        record.poll(processing=False)
        self.assertEqual(len(saves), 1)
        self.assertIn(md.name, ap.MeetingRecord().announced)


class EngineLoop(unittest.TestCase):
    """The main loop: the manual switch from the app, a room meeting, status.json."""

    def setUp(self):
        self.sb = Sandbox(start_after=4, stop_after=6, dnd_auto_when=dnd.SITUATIONS)
        self.sb.tick_result()
        self.clock = FakeClock()
        self.ap = self.sb.import_autopilot(self.clock)
        self.ap.POLL_SECS = 1

    def tearDown(self):
        self.sb.cleanup()

    def notices(self):
        """Notification titles (the viewer command goes through osascript too)."""
        return [n[0] for n in self.sb.notifications() if len(n) == 3]

    def test_status_says_whether_notifications_are_off(self):
        self.sb.run_main(self.ap, loops=2, clock=self.clock)
        st = self.sb.status()
        self.assertEqual({k: st[k] for k in ("dnd", "dnd_why", "dnd_mode", "dnd_manual", "dnd_detail")},
                         {"dnd": False, "dnd_why": "", "dnd_mode": "auto", "dnd_manual": False, "dnd_detail": ""})

    def test_the_manual_switch_turns_off_the_recording_notices(self):
        self.ap.DND.mode = "manual"
        self.sb.command("dnd_on")
        self.sb.command("start")
        self.sb.run_main(self.ap, loops=4, clock=self.clock)
        st = self.sb.status()
        self.assertTrue(st["recording"])
        self.assertEqual((st["dnd"], st["dnd_why"], st["dnd_manual"]), (True, "manual", True))
        self.assertNotIn(self.ap.LANG.t("n_recording_started"), self.notices())
        self.assertTrue((self.sb.state / "dnd-on").exists())
        self.sb.command("dnd_off")
        self.sb.command("stop")
        self.sb.run_main(self.ap, loops=2, clock=self.clock)
        self.assertEqual(self.sb.status()["dnd"], False)
        self.assertIn(self.ap.LANG.t("n_recording_stopped"), self.notices())
        self.assertIn("app command: dnd_on", self.sb.log())

    def test_the_switch_works_while_minutes_does_not_answer(self):
        self.ap.DND.mode = "manual"
        self.sb.minutes(fail=["status"])
        self.sb.command("dnd_on")
        self.sb.run_main(self.ap, loops=2, clock=self.clock)
        self.assertTrue(self.sb.status()["dnd"])

    def test_a_room_meeting_turns_off_its_notices_and_a_problem_shows_in_the_status(self):
        ap = self.ap
        ap.CFG["autopilot"]["manual_mode"] = "room"
        self.sb.command("start")
        self.sb.flag("claude-signed-out")                            # "notes paused" as it starts
        ap.MODEL_CHECK.warned_for, ap.MODEL_CHECK.checked_at = "startup", self.clock.time()   # not at startup
        self.sb.run_main(ap, loops=25, clock=self.clock)       # past the wait for a first look at the screen
        st = self.sb.status()
        self.assertEqual((st["mode"], st["dnd"], st["dnd_why"]), ("room", True, "room"))
        self.assertEqual(self.notices(), [])
        self.assertIn(ap.LANG.t("n_notes_paused"), self.sb.log())
        self.assertTrue(st["problems"])                               # the model problem, said once
        self.assertEqual(len([p for p in st["problems"] if ap.MODEL_CHECK.problem in p]), 1, st["problems"])
        ap.notify(ap.LANG.t("n_recording_failed"), "no disk", category="problem")
        self.sb.run_main(ap, loops=1, clock=self.clock)
        self.assertIn(f"{ap.LANG.t('n_recording_failed')}{ap.LANG.t('colon')}no disk", self.sb.status()["problems"])

    def test_a_room_stays_a_room_while_minutes_does_not_answer(self):
        ap = self.ap
        ap.CFG["autopilot"]["manual_mode"] = "room"
        self.sb.command("start")
        self.clock.at(5, lambda: self.sb.minutes(fail=["status"]))      # Minutes stalls for a minute
        self.sb.run_main(ap, loops=60, clock=self.clock)
        st = self.sb.status()
        self.assertIn(ap.LANG.t("n_minutes_unresponsive"), st["problems"])
        self.assertEqual((st["dnd"], st["dnd_why"]), (True, "room"))

    def test_the_switch_is_ignored_in_auto_mode(self):
        self.sb.command("dnd_on")
        self.sb.run_main(self.ap, loops=2, clock=self.clock)
        st = self.sb.status()
        self.assertEqual((st["dnd"], st["dnd_manual"]), (False, False))
        self.assertFalse((self.sb.state / "dnd-on").exists())
        self.assertIn("dnd_on ignored: [notify] dnd_mode is auto", self.sb.log())

    def share(self, on=True):
        out = self.ap.SCREEN_CAP.out_dir
        if out:
            (out / "sharing.json").write_text(json.dumps(
                {"sharing": on, "presenting": False, "why": "zoom.us: zoom share toolbar window",
                 "at": self.clock.time()}))

    def test_a_restart_during_the_watch_applies_new_settings_and_the_watch_goes_on(self):
        """Eighth review: a restart for new settings is not held for the watch (up to 2 h): the next engine takes the
        watch up again, so do not disturb goes on following the shared screen, and the new settings apply at once."""
        ap = self.ap
        ap.SCREEN_CAP.out_dir = self.sb.state / "screens" / "rec-1"
        ap.SCREEN_CAP.out_dir.mkdir(parents=True)
        self.share()
        ap.DND.state()
        ap.SCREEN_CAP.watch_sharing()                                  # the meeting ended while it was shared
        for secs in range(1, 30):
            self.clock.at(secs, self.share)
        self.sb.command("restart_when_idle")
        self.sb.run_main(ap, loops=3, clock=self.clock)
        self.assertIn("restarting on the app's request", self.sb.log())
        self.ap = self.sb.import_autopilot(self.clock)                 # launchd starts the engine again
        self.ap.POLL_SECS = 1
        self.sb.run_main(self.ap, loops=2, clock=self.clock)
        st = self.sb.status()
        self.assertEqual((st["dnd"], st["dnd_why"]), (True, "sharing"), self.sb.log())
        self.assertIsNotNone(self.ap.SCREEN_CAP.watch_since)
        self.assertIn("watching the shared screen again", self.sb.log())
        self.sb.write_config(dnd_auto_when=("room",))                  # sharing no longer counts
        self.sb.command("restart_when_idle")
        self.sb.run_main(self.ap, loops=2, clock=self.clock)
        self.ap = self.sb.import_autopilot(self.clock)
        self.ap.POLL_SECS = 1
        self.sb.run_main(self.ap, loops=1, clock=self.clock)
        self.assertEqual(self.sb.status()["dnd"], False)
        self.sb.run_main(self.ap, loops=1, clock=self.clock)
        self.assertIsNone(self.ap.SCREEN_CAP.watch_since)              # nothing to follow it for: stopped
        self.assertFalse(self.ap.ScreenCap.WATCH_STATE.exists())

    def test_a_watch_that_ended_while_the_engine_was_away_is_cleaned_up(self):
        ap = self.ap
        ap.SCREEN_CAP.out_dir = self.sb.state / "screens" / "rec-1"
        ap.SCREEN_CAP.out_dir.mkdir(parents=True)
        self.share()
        ap.DND.state()
        ap.SCREEN_CAP.watch_sharing()
        self.clock.t += ap.ScreenCap.WATCH_MAX_SECS + 1                # its --max-secs ran out meanwhile
        self.ap = self.sb.import_autopilot(self.clock)
        self.sb.run_main(self.ap, loops=1, clock=self.clock)
        self.assertIsNone(self.ap.SCREEN_CAP.watch_since)
        self.assertFalse(self.ap.ScreenCap.WATCH_STATE.exists())
        self.assertTrue((self.sb.state / "screens" / "rec-1" / "STOP-WATCH").exists())

    def watching(self):
        """A meeting ended while the screen was shared: the watch runs (as SCREEN_CAP.stop() starts it)."""
        ap = self.ap
        ap.SCREEN_CAP.out_dir = self.sb.state / "screens" / "rec-1"
        ap.SCREEN_CAP.out_dir.mkdir(parents=True)
        self.share()
        ap.DND.state()
        ap.SCREEN_CAP.watch_sharing()
        for secs in range(1, 10):
            self.clock.at(secs, self.share)

    def test_a_watch_is_not_taken_up_when_the_new_settings_turned_the_screen_off(self):
        """Ninth review: the engine restarted for new settings; the old job is not adopted against them."""
        self.watching()
        self.sb.write_config(screen=False, dnd_auto_when=dnd.SITUATIONS)
        self.ap = self.sb.import_autopilot(self.clock)
        self.ap.POLL_SECS = 1
        self.sb.run_main(self.ap, loops=1, clock=self.clock)
        self.assertIsNone(self.ap.SCREEN_CAP.watch_since)
        self.assertFalse(self.ap.ScreenCap.WATCH_STATE.exists())
        self.assertTrue((self.sb.state / "screens" / "rec-1" / "STOP-WATCH").exists())

    def test_a_watch_taken_up_with_new_sharing_titles_looks_for_them(self):
        self.watching()
        since = self.ap.SCREEN_CAP.watch_since
        self.sb.write_config(dnd_auto_when=dnd.SITUATIONS, extra='sharing_titles = ["Huddle"]')
        self.ap = self.sb.import_autopilot(self.clock)
        self.ap.POLL_SECS = 1
        self.sb.run_main(self.ap, loops=1, clock=self.clock)
        args = plistlib.loads((self.sb.state / f"{self.ap.ScreenCap.WATCH_LABEL}.plist").read_bytes())["ProgramArguments"]
        self.assertEqual(args[-2:], ["--sharing-title", "Huddle"])
        self.assertEqual(self.ap.SCREEN_CAP.watch_since, since)        # its two hours count from the first start
        self.assertEqual(self.sb.status()["dnd_why"], "sharing")
        self.assertIn("watching the shared screen again, with the new sharing titles (ok)", self.sb.log())
        self.assertEqual(self.sb.log().count("screen shared as the recording ended"), 1)   # the first start only

    def test_a_watch_noted_by_an_older_engine_is_taken_up_as_it_is(self):
        """Tenth review: a state file without the titles (the build before) is no change of titles."""
        self.watching()
        since = self.ap.SCREEN_CAP.watch_since
        state = self.ap.ScreenCap.WATCH_STATE
        data = json.loads(state.read_text())
        del data["titles"]
        state.write_text(json.dumps(data))
        boots = len([a for _, a in self.sb.calls("launchctl") if a and a[0] == "bootstrap"])
        self.ap = self.sb.import_autopilot(self.clock)
        self.ap.POLL_SECS = 1
        self.sb.run_main(self.ap, loops=1, clock=self.clock)
        self.assertEqual(len([a for _, a in self.sb.calls("launchctl") if a and a[0] == "bootstrap"]), boots)
        self.assertEqual(self.ap.SCREEN_CAP.watch_since, since)
        self.assertIn("watching the shared screen again (since", self.sb.log())

    def test_a_room_stays_a_room_while_its_recording_may_show_again(self):
        """Seventh review: Minutes' status off for a while (G-04's gap) is no end of the room meeting."""
        ap = self.ap
        ap.CFG["autopilot"]["manual_mode"] = "room"
        ap.tail_busy = lambda: False                                    # no tail: only the gap counts
        self.sb.command("start")
        self.clock.at(25, lambda: self.sb.minutes(recording=False))     # gone from 27
        seen = []
        self.clock.at(27 + dnd.ROOM_GRACE_SECS + 15, lambda: seen.append(self.sb.status()["dnd_why"]))
        self.sb.run_main(ap, loops=75, clock=self.clock)
        self.assertIn("ended elsewhere", self.sb.log())
        self.assertEqual(seen, ["room"])

    def test_no_watch_of_the_screen_after_a_capture_paused_for_a_gap(self):
        """Seventh review: paused (maybe for privacy), the screen is not watched when the gap runs out either."""
        ap = self.ap
        ap.TAKE_BACK_SECS = 8
        self.sb.mic_users("us.zoom.xos")
        for secs in range(1, 45):
            self.clock.at(secs, self.share)
        self.clock.at(25, lambda: self.sb.minutes(recording=False))     # gone from 27, given up on at 35
        self.sb.run_main(ap, loops=45, clock=self.clock)
        self.assertIn("screen capture paused", self.sb.log())
        self.assertIn("did not show again", self.sb.log())
        self.assertNotIn("watching it", self.sb.log())
        self.assertIsNone(ap.SCREEN_CAP.watch_since)

    def done_notices(self):
        return [n for n in self.notices() if n == self.ap.LANG.t("n_minutes_done")]

    def meeting_file_at(self, secs):
        """Minutes writes the meeting's file `secs` from now (a file of its own: no live transcript of ours)."""
        def write():
            md = self.sb.meetings / "2026-11-25-zoom.md"
            md.write_text("---\ntitle: Zoom\n---\n")
            os.utime(md, (self.clock.t, self.clock.t))
        self.clock.at(secs, write)

    def test_a_recording_stopped_in_minutes_ends_in_one_notes_ready(self):
        """Minutes' own banner is off: every meeting file gets our notice, however its recording ended."""
        ap = self.ap
        self.sb.mic_users("us.zoom.xos")
        self.sb.run_main(ap, loops=30, clock=self.clock)
        self.assertTrue(self.sb.status()["recording"])
        self.clock.at(2, lambda: self.sb.minutes(recording=False, processing=False))   # stopped in Minutes
        self.meeting_file_at(8)
        self.sb.run_main(ap, loops=40, clock=self.clock)
        self.assertIn("auto recording ended elsewhere", self.sb.log())
        self.assertEqual(len(self.done_notices()), 1, self.notices())

    def test_a_recording_we_stopped_ends_in_one_notes_ready(self):
        ap = self.ap
        self.sb.mic_users("us.zoom.xos")
        self.sb.run_main(ap, loops=30, clock=self.clock)
        self.clock.at(1, self.sb.mic_users)                                  # the call ends: we stop it
        self.clock.at(14, lambda: self.sb.minutes(processing=False))         # Minutes is done
        self.meeting_file_at(15)
        self.sb.run_main(ap, loops=60, clock=self.clock)
        self.assertIn("auto stop", self.sb.log())
        self.assertEqual(len(self.done_notices()), 1, self.notices())         # not one more from pending_done


class MeetingNotesReady(unittest.TestCase):
    """Every new meeting file Minutes writes ends in exactly one "notes ready" (MeetingRecord.announce)."""

    def setUp(self):
        self.sb = Sandbox()
        self.ap = self.sb.import_autopilot(FakeClock())

    def tearDown(self):
        self.sb.cleanup()

    def meeting(self, name, start=None):
        md = self.sb.meetings / name
        date = f"date: {datetime.fromtimestamp(start).astimezone().isoformat()}\n" if start else ""
        md.write_text(f"---\ntitle: t\ntype: meeting\n{date}---\n\n## Summary\n\n- s\n\n## Transcript\n\n[SPEAKER_1 0:00] w\n")
        old = time.time() - 60
        os.utime(md, (old, old))
        return md

    def notices(self):
        return [n[1] for n in self.sb.notifications() if n[0] == self.ap.LANG.t("n_minutes_done")]

    def test_a_meeting_recorded_without_us_is_announced_once(self):
        """Started in Minutes, no live transcript of ours (the folder does not even exist)."""
        record = self.ap.MeetingRecord()
        record.since = record.announce_since = time.time() - 120
        self.assertFalse(self.ap.LIVE_TRANSCRIPTS.exists())
        memo = self.meeting("2025-01-15-memo.md")
        record.poll(processing=False)
        self.assertEqual(self.notices(), [memo.name])
        record.poll(processing=False)
        self.assertEqual(set(self.ap.MeetingRecord().announced), {memo.name})      # remembered across restarts
        record.done.discard(memo.name)                                        # written again (a refill)
        record.poll(processing=False)
        self.assertEqual(self.notices(), [memo.name])

    def test_notes_ready_is_saved_before_it_is_shown(self):
        """Seventh review: an engine stopped right after the notice must not announce the file again."""
        record = self.ap.MeetingRecord()
        record.since = record.announce_since = time.time() - 120
        memo = self.meeting("2025-01-15-memo.md")
        saved, real = [], self.ap.notify
        self.ap.notify = lambda *a, **k: (saved.append(set(self.ap.MeetingRecord().announced)), real(*a, **k))
        record.poll(processing=False)
        self.assertEqual(saved, [{memo.name}])
        self.assertEqual(self.notices(), [memo.name])

    def test_ours_is_announced_once_its_summary_is_rewritten(self):
        ap = self.ap
        start = 1_650_001_200
        live = ap.LIVE_TRANSCRIPTS / f"rec-{start}.jsonl"
        live.parent.mkdir(parents=True, exist_ok=True)
        live.write_text(json.dumps({"start": 1.2, "speaker": "我", "text": "好"}, ensure_ascii=False) + "\n")
        record = ap.MeetingRecord()
        record.since = record.announce_since = time.time() - 120
        ours = self.meeting("2025-01-15-call.md", start + 1)
        record.poll(processing=True)
        self.assertEqual(self.notices(), [])                                  # Minutes is still at work
        record.poll(processing=False)
        self.assertIsNotNone(record.proc)
        self.assertEqual(self.notices(), [])                                  # the summary is being rewritten
        record.proc.wait(10)
        record.poll(processing=False)
        self.assertEqual(self.notices(), [ours.name])

    def record(self):
        record = self.ap.MeetingRecord()
        record.since = record.announce_since = time.time() - 120
        return record

    def live(self, epoch, text="好"):
        t = self.ap.LIVE_TRANSCRIPTS / f"rec-{epoch}.jsonl"
        t.parent.mkdir(parents=True, exist_ok=True)
        t.write_text(json.dumps({"start": 1.2, "speaker": "我", "text": text}, ensure_ascii=False) + "\n")
        return t

    def test_an_upgrade_announces_only_meetings_written_after_it(self):
        """Fourth review: an engine from before announcing kept meeting-records.json with `since` = its install."""
        install = time.time() - 3600
        self.ap.MeetingRecord.PATH.write_text(json.dumps({"since": install, "done": []}))
        old = self.meeting("2025-01-15-before.md")                           # written since the install, before now
        record = self.ap.MeetingRecord()
        record.poll(processing=False)
        self.assertEqual(self.notices(), [])
        self.assertIn(old.name, record.done)                                 # looked at as before, just not announced
        self.assertEqual(self.ap.MeetingRecord().announce_since, record.announce_since)   # kept from the upgrade on
        new = self.sb.meetings / "2025-01-16-after.md"                      # created after the upgrade
        new.write_text("---\ntitle: t\n---\n")
        later = record.announce_since + 1
        os.utime(new, (later, later))
        self.ap.time = FakeClock(later + 30)
        record.poll(processing=False)
        self.assertEqual(self.notices(), [new.name])

    def test_more_than_two_hundred_meetings_are_not_announced_again(self):
        record = self.record()
        files = []
        for i in range(205):                                                 # names in the reverse order of times
            md = self.meeting(f"m-{204 - i:03d}.md")
            t = time.time() - 100 + i * 0.1
            os.utime(md, (t, t))
            files.append(md)
        record.poll(processing=False)
        self.assertEqual(len(self.notices()), 205)
        self.ap.MeetingRecord().poll(processing=False)                       # after a restart
        self.assertEqual(len(self.notices()), 205)

    def test_a_file_dropped_from_the_list_is_never_taken_up_again(self):
        """Fifth review: our rewrites change a file's modification time; dropping it from `done` must not make it new."""
        self.ap.time = time                                                  # first-seen times on the real clock
        record = self.record()
        record.KEEP, record.SETTLE_SECS = 3, 0
        files = []
        for i in range(5):
            md = self.sb.meetings / f"m-{i}.md"
            md.write_text("---\ntitle: t\n---\n")
            files.append(md)
            time.sleep(0.01)
        record.poll(processing=False)
        self.assertEqual(len(self.notices()), 5)
        self.assertEqual(len(record.done), 3)
        files[0].write_text("---\ntitle: t\n---\n\nedited\n")              # rewritten later (a summary, an edit)
        record.poll(processing=False)
        restarted = self.ap.MeetingRecord()
        restarted.SETTLE_SECS = 0
        restarted.poll(processing=False)
        self.assertEqual(len(self.notices()), 5)                             # not announced (or rewritten) again
        self.assertEqual(files[0].read_text(), "---\ntitle: t\n---\n\nedited\n")
        time.sleep(0.01)
        new = self.sb.meetings / "m-new.md"
        new.write_text("---\ntitle: t\n---\n")
        restarted.poll(processing=False)
        self.assertEqual(self.notices()[-1], new.name)                       # a new meeting still is

    def test_a_summary_cut_short_by_a_restart_is_written_again_then_announced(self):
        start = 1_650_001_200
        self.live(start)
        record = self.record()
        ours = self.meeting("2025-01-15-call.md", start + 1)
        record.poll(processing=False)
        self.assertIsNotNone(record.proc)                                    # the engine stops now
        record.proc.kill()
        record.proc.wait(10)
        self.ap.time.t += 60                                                 # the restart, a while later
        restarted = self.ap.MeetingRecord()
        restarted.poll(processing=False)
        self.assertEqual(self.notices(), [])                                 # no summary yet: not "ready"
        self.assertIsNotNone(restarted.proc)                                 # written again
        restarted.proc.wait(10)
        self.assertIn(["resummarize", str(ours), "--apply"], [a for _, a in self.sb.calls("minutes")])
        restarted.poll(processing=False)
        self.assertEqual(self.notices(), [ours.name])
        self.ap.MeetingRecord().poll(processing=False)
        self.assertEqual(self.notices(), [ours.name])

    def summary_fails(self, record, ours):
        record.poll(processing=False)
        record.proc.wait(10)
        record.poll(processing=False)

    def test_a_summary_that_fails_is_tried_again_and_then_said_so(self):
        """Fifth review: "notes ready" only when the summary was written."""
        ap = self.ap
        start = 1_650_001_200
        self.live(start)
        record = self.record()
        ours = self.meeting("2025-01-15-call.md", start + 1)
        self.sb.minutes(fail=["resummarize"])
        self.summary_fails(record, ours)
        self.assertEqual(self.notices(), [])
        self.assertIn("summary failed", self.sb.log())
        ap.time.t += record.RETRY_SECS + 1
        self.summary_fails(record, ours)                                    # the second try
        self.assertEqual(self.notices(), [])
        ap.time.t += record.RETRY_SECS + 1
        self.summary_fails(record, ours)                                    # the third: given up on
        self.assertEqual(self.notices(), [])                                # not "notes ready"
        told = [n for n in self.sb.notifications() if n[0] == ap.LANG.t("n_minutes_no_summary")]
        self.assertEqual(len(told), 1)
        self.assertIn(ours.name, told[0][1])
        self.assertEqual([a for _, a in self.sb.calls("minutes")].count(["resummarize", str(ours), "--apply"]), 3)

    def test_a_summary_that_fails_waits_for_the_model_and_then_is_ready(self):
        ap = self.ap
        start = 1_650_001_200
        self.live(start)
        record = self.record()
        ours = self.meeting("2025-01-15-call.md", start + 1)
        self.sb.minutes(fail=["resummarize"])
        self.summary_fails(record, ours)
        ap.MODEL_CHECK.problem = "Claude Code is not signed in"
        ap.time.t += record.RETRY_SECS + 1
        record.poll(processing=False)
        self.assertIsNone(record.proc)                                       # not tried while the model is away
        ap.MODEL_CHECK.problem = None
        self.sb.minutes(fail=[])
        self.summary_fails(record, ours)                                    # tried again, and it works
        self.assertEqual(self.notices(), [ours.name])

    def test_a_meeting_whose_transcript_is_still_being_written_waits(self):
        ap = self.ap
        start = 1_650_001_200
        live = self.live(start)
        record = self.record()
        ours = self.meeting("2025-01-15-call.md", start + 1)
        ap.LIVE_ASR.session, ap.LIVE_ASR.path = live.stem, live              # the transcriber drains its last seconds
        record.poll(processing=False)
        self.assertEqual(self.notices(), [])
        self.assertNotIn(ours.name, record.done)
        ap.LIVE_ASR.session = ap.LIVE_ASR.path = None
        record.look_again.clear()
        record.poll(processing=False)
        self.assertIn("好", ours.read_text().split("## Transcript")[1])     # our transcript went in
        record.proc.wait(10)
        record.poll(processing=False)
        self.assertEqual(self.notices(), [ours.name])

    def test_a_live_transcript_that_never_closes_holds_notes_ready_only_a_few_minutes(self):
        """Eighth review: a hung transcriber (or a pid used again) keeps LIVE_ASR.path; Minutes' banner is off."""
        ap = self.ap
        start = 1_650_001_200
        live = self.live(start)
        record = self.record()
        ours = self.meeting("2025-01-15-call.md", start + 1)
        ap.LIVE_ASR.session, ap.LIVE_ASR.path = live.stem, live              # the transcriber never ends
        record.poll(processing=False)
        self.assertEqual(self.notices(), [])
        ap.time.t += ap.dnd.TAIL_MAX_SECS + 1                                # no longer written since
        record.look_again.clear()
        record.poll(processing=False)
        self.assertIn("好", ours.read_text().split("## Transcript")[1])     # what there is went in
        record.proc.wait(10)
        record.poll(processing=False)
        self.assertEqual(self.notices(), [ours.name])

    def test_a_live_transcript_still_written_is_waited_for_and_a_stalled_one_is_not(self):
        """Ninth review: a slow transcriber that still writes is no hung one; the wait ends once it stops writing."""
        ap = self.ap
        start = 1_650_001_200
        live = self.live(start)
        record = self.record()
        ours = self.meeting("2025-01-15-call.md", start + 1)
        ap.LIVE_ASR.session, ap.LIVE_ASR.path = live.stem, live
        for _ in range(5):                                                   # 500 s, still writing
            ap.time.t += 100
            os.utime(live, (ap.time.t, ap.time.t))
            record.look_again.clear()
            record.poll(processing=False)
        self.assertEqual(self.notices(), [])
        self.assertNotIn(ours.name, record.done)
        ap.time.t += ap.dnd.TAIL_MAX_SECS                                    # no longer written
        for _ in range(3):
            record.look_again.clear()
            record.poll(processing=False)
            if record.proc:
                record.proc.wait(10)
        self.assertEqual(self.notices(), [ours.name])
        log = (ap.STATE / "autopilot.log").read_text()
        self.assertEqual(log.count("no longer written"), 1, log)            # said once for the file

    def test_a_meeting_in_parts_whose_last_part_never_gets_its_file_is_not_waited_for_for_good(self):
        """Ninth review: the last part, still the live transcript, never got a meeting file of its own."""
        ap = self.ap
        first, second = 1_650_001_200, 1_650_002_400
        self.live(first, "前半")
        last = self.live(second, "後半")
        ap.minutes_record.mark_part(last, ap.LIVE_TRANSCRIPTS / f"rec-{first}.jsonl")
        record = self.record()
        one = self.meeting("2025-01-20-call.md", first + 1)
        ap.LIVE_ASR.session, ap.LIVE_ASR.path = last.stem, last             # its transcriber is not running
        record.poll(processing=False)
        self.assertEqual(self.notices(), [])
        ap.time.t += record.PART_WAIT_SECS + 1
        for _ in range(3):
            record.look_again.clear()
            record.poll(processing=False)
            if record.proc:
                record.proc.wait(10)
        self.assertIn("後半", one.read_text())
        self.assertEqual(self.notices(), [one.name])

    def test_a_stalled_live_transcript_is_logged_once_per_file(self):
        """Ninth review: a meeting in parts waits for an earlier part's file: the give-up line came every pass."""
        ap = self.ap
        first, second = 1_650_001_200, 1_650_002_400
        self.live(first, "前半")                                             # its file is not there yet
        last = self.live(second, "後半")
        ap.minutes_record.mark_part(last, ap.LIVE_TRANSCRIPTS / f"rec-{first}.jsonl")
        record = self.record()
        self.meeting("2025-01-20-call-2.md", second + 1)
        ap.LIVE_ASR.session, ap.LIVE_ASR.path = last.stem, last
        ap.time.t += ap.dnd.TAIL_MAX_SECS + 1                                # no longer written
        for _ in range(4):
            record.look_again.clear()
            record.poll(processing=False)
        log = (ap.STATE / "autopilot.log").read_text()
        self.assertEqual(log.count("no longer written"), 1, log)

    def test_a_live_transcript_written_past_the_ceiling_is_used_and_said_so(self):
        """Tenth review: given up on at DRAIN_MAX_SECS while still written, the log said "no longer written"."""
        ap = self.ap
        start = 1_650_001_200
        live = self.live(start)
        record = self.record()
        ours = self.meeting("2025-01-15-call.md", start + 1)
        ap.LIVE_ASR.session, ap.LIVE_ASR.path = live.stem, live
        ap.time.t += record.DRAIN_MAX_SECS
        os.utime(live, (ap.time.t, ap.time.t))                               # written a moment ago
        for _ in range(3):
            record.look_again.clear()
            record.poll(processing=False)
            if record.proc:
                record.proc.wait(10)
        self.assertEqual(self.notices(), [ours.name])
        log = (ap.STATE / "autopilot.log").read_text()
        self.assertIn("still written", log)
        self.assertNotIn("no longer written", log)

    def test_a_summary_failed_on_a_file_gone_meanwhile_is_not_announced(self):
        """Twelfth review: exit != 0 on a file that no longer exists was announced as ready."""
        self.sb.minutes(fail=["resummarize"])
        start = 1_650_001_200
        self.live(start)
        record = self.record()
        md = self.meeting("2025-01-15-call.md", start + 1)
        record.poll(processing=False)
        self.assertIsNotNone(record.proc)                                    # our transcript in: `minutes resummarize`
        record.proc.wait(10)
        md.unlink()
        record.poll(processing=False)
        self.assertEqual(self.sb.notifications(), [])
        self.assertNotIn(md.name, record.pending)
        self.assertNotIn(md.name, self.ap.MeetingRecord().pending)

    def test_a_meeting_in_parts_is_announced_once_by_its_record(self):
        ap = self.ap
        first, second = 1_650_001_200, 1_650_002_400
        self.live(first, "前半")
        ap.minutes_record.mark_part(self.live(second, "後半"), ap.LIVE_TRANSCRIPTS / f"rec-{first}.jsonl")
        record = self.record()
        one, two = self.meeting("2025-01-20-call.md", first + 1), self.meeting("2025-01-20-call-2.md", second + 1)
        for md, age in ((one, 60), (two, 50)):                               # no transcript section: nothing goes in
            md.write_text(md.read_text().split("## Transcript")[0])
            os.utime(md, (time.time() - age, time.time() - age))
        record.poll(processing=False)
        self.assertEqual(self.notices(), [one.name])


if __name__ == "__main__":
    unittest.main()
