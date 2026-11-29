"""Unit tests for the parts of app/bin/autopilot.py that the integration tests only touch in passing:
transcript reading, process helpers, the live-ASR and screen-capture controllers, the notes writer and
the periodic analysis. The module is imported inside a Sandbox, so every external command is a fake."""
import json
import os
import struct
import subprocess
import sys
import threading
import time
import unittest
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import FIXTURES, FakeClock, FakeOpenAI, Sandbox  # noqa: E402


class Base(unittest.TestCase):
    def setUp(self):
        self.sb = Sandbox()
        self.sb.tick_result()
        self.clock = FakeClock()
        self.ap = self.sb.import_autopilot(self.clock)

    def tearDown(self):
        self.sb.cleanup()

    def stems(self):
        self.sb.stems(True)


class ReadRows(Base):
    def test_incremental_and_torn_lines(self):
        p = self.sb.state / "t.jsonl"
        p.write_text('{"a": 1}\n{"a": 2}\n{"a": 3')
        self.assertEqual([r["a"] for r in self.ap.read_rows(p)], [1, 2])      # the torn line waits
        with open(p, "a") as f:
            f.write('}\nnot json\n{"a": 4}\n')
        self.assertEqual([r["a"] for r in self.ap.read_rows(p)], [1, 2, 3, 4])
        p.write_text('{"a": 9}\n')                                               # a new, shorter file
        self.assertEqual([r["a"] for r in self.ap.read_rows(p)], [9])
        self.assertEqual(self.ap.read_rows(self.sb.state / "missing.jsonl"), [])
        self.ap.forget_rows(Path("/other"))
        self.assertEqual(self.ap._ROWS_CACHE, {})

    def test_rows_are_copies(self):
        p = self.sb.state / "t.jsonl"
        p.write_text('{"a": 1}\n')
        rows = self.ap.read_rows(p)
        rows.append("x")
        self.assertEqual(len(self.ap.read_rows(p)), 1)


class ProcessHelpers(Base):
    def test_app_label(self):
        ap = self.ap
        self.assertEqual(ap.app_label(["us.zoom.xos"]), "Zoom")
        self.assertEqual(ap.app_label(["com.google.Chrome.helper"]), "Chrome")
        self.assertEqual(ap.app_label(["com.example.someapp"]), "someapp")
        self.assertEqual(ap.app_label([]), ap.LANG.t("call"))

    def test_mic_users_filters_system_and_own_processes(self):
        self.sb.mic_users("us.zoom.xos", "com.apple.Sound-Settings", "/Applications/Minutes.app/Contents/MacOS/minutes",
                          "corespeechd", "com.meeting-copilot.app",
                          "com.apple.CoreSpeech", "com.apple.VoiceOver",     # as macOS reports them (issue #8)
                          "/Applications/zoom.us.app/Contents/MacOS/zoom.us")   # a path: still a call
        self.assertEqual(self.ap.mic_users(), ["us.zoom.xos", "/Applications/zoom.us.app/Contents/MacOS/zoom.us"])
        self.sb.flag("mic-users.txt", False)
        self.assertEqual(self.ap.mic_users(), [])
        self.sb.flag("mic-users-fail")
        self.assertIsNone(self.ap.mic_users())                  # no answer is not "nobody"

    def test_status_and_run_failures(self):
        self.assertFalse(self.ap.status()["recording"])
        self.sb.minutes(fail=["status"])
        self.assertEqual(self.ap.status(), {})
        self.assertIsNone(self.ap.run(["/nonexistent/binary"]))
        self.assertIn("run failed", self.sb.log())

    def test_notify_respects_types_and_gap(self):
        ap = self.ap
        ap.NOTIFY_TYPES = {"decision"}
        ap.NOTIFY_MIN_GAP = 0
        ap.notify("t", "x", kind="risk")                                     # not enabled
        ap.notify("t", "y", kind="decision")
        ap.notify("sys", "z")                                                # system messages always go out
        ap.NOTIFY_MIN_GAP = 1000
        ap.notify("t", "too soon", kind="decision")
        self.assertEqual([n[1] for n in self.sb.notifications()], ["y", "z"])

    def test_recording_started_at(self):
        before = time.time()
        self.assertGreaterEqual(self.ap.recording_started_at(), before - 1)    # no stem: now
        self.stems()
        self.assertLessEqual(abs(self.ap.recording_started_at() - time.time()), 5)

    def test_screen_image_block_and_ask_model(self):
        from PIL import Image
        img = self.sb.root / "f.png"
        Image.new("RGB", (2000, 1000), "white").save(img)
        block = self.ap.screen_image_block(img)
        self.assertEqual(block["source"]["media_type"], "image/jpeg")
        self.assertGreater(len(block["source"]["data"]), 100)
        out = self.ap.ask_model("hello", [img, self.sb.root / "missing.png"])
        self.assertIn("items", json.loads(out))
        self.assertEqual(self.sb.claude_calls()[-1]["images"], 1)
        self.sb.flag("claude-fail")
        self.assertIsNone(self.ap.ask_model("hello"))
        self.assertIn("claude failed", self.sb.log())

    def test_a_speaking_name_is_read_again_at_full_size(self):
        from PIL import Image
        ap = self.ap
        img = self.sb.root / "frame.png"
        Image.new("RGB", (2560, 1440), "black").save(img)
        box = [0.36, 0.19, 0.40, 0.20]
        crop = ap.name_crop(img, box)                    # a ~102 x 14 px label, widened and enlarged
        self.assertEqual((crop.width, crop.height), (205 * 4, 43 * 4))     # enlarged 4 times at most
        self.assertIsNone(ap.name_crop(img, None))
        self.assertIsNone(ap.name_crop(img, [0.5, 0.2, 0.4, 0.3]))
        replies = {"Pip 石錨貓": '{"name": "Pip 石貓貓"}', "諸葛蘑菇": '{"name": "南瓜湯..."}'}
        asked = []
        real = ap.ask_model
        try:
            ap.ask_model = lambda prompt, images, **kw: (asked.append(prompt), next(
                (r for n, r in replies.items() if f'"{n}"' in prompt), None))[1]
            ap.SPELLED.clear()
            self.assertEqual(ap.spelled_name(img, "Pip 石錨貓", box), "Pip 石貓貓")
            self.assertEqual(ap.spelled_name(img, "Pip 石錨貓", box), "Pip 石貓貓")
            self.assertEqual(len(asked), 1)                                  # each reading is checked once
            self.assertEqual(ap.spelled_name(img, "諸葛蘑菇", box), "諸葛蘑菇")                # a neighbour's
            self.assertEqual(ap.spelled_name(img, "番茄蛋", None), "番茄蛋")                 # no box: as read
            self.assertEqual(ap.spelled_name(img, "Bob", box), "Bob")        # no answer: tried again later
            self.assertNotIn("bob", ap.SPELLED)
        finally:
            ap.ask_model = real
            ap.SPELLED.clear()
        self.assertIn("reads Pip 石貓貓 at full size", self.sb.log())
        self.assertIn("another label, not taken", self.sb.log())

    def test_notifications_go_through_the_app_while_it_runs(self):
        ap = self.ap
        notes = ap.LIVE_DIR / "2025-01-15-0930-Demo.md"
        ap.LIVE_DIR.mkdir(parents=True, exist_ok=True)
        notes.write_text("# notes\n")
        (ap.LIVE_DIR / "current.md").symlink_to(notes.name)
        ap.control.HEARTBEAT.touch()
        ap.notify("紀錄完成", "x" * 300, sound="Ping")
        files = list(ap.control.NOTIFICATIONS.iterdir())
        self.assertEqual(len(files), 1)
        self.assertEqual(json.loads(files[0].read_text()), {"title": "紀錄完成", "text": "x" * 240, "sound": "Ping",
                                                            "open": str(notes.resolve())})
        self.assertEqual(self.sb.notifications(), [])                        # not sent a second time

    def test_notifications_fall_back_to_script_without_the_app(self):
        ap = self.ap
        ap.notify("a", "no app")
        ap.control.HEARTBEAT.touch()
        ap.control.NOTIFICATIONS.write_text("not a folder")                  # the hand-over fails
        ap.notify("b", "cannot write")
        self.assertEqual([n[0] for n in self.sb.notifications()], ["a", "b"])

    def test_open_viewer_is_skipped_while_the_app_runs(self):
        self.ap.control.HEARTBEAT.touch()
        self.ap.open_viewer()
        self.assertEqual(self.sb.notifications(), [])
        os.utime(self.ap.control.HEARTBEAT, (0, 0))
        self.ap.open_viewer()
        self.assertTrue(any("tail -n 200" in x[0] for x in self.sb.notifications()), self.sb.notifications())


class ModelCheck(Base):
    def settle(self, auth):
        """Let the provider's background checks end and the next recheck take their verdict, as the main loop
        does a moment later."""
        for _ in range(5):
            for thread in (self.ap.LLM.probe, self.ap.LLM.reader):
                if thread is not None:
                    thread.join()
            auth.recheck()
            if not auth.pending:
                return

    def test_one_warning_per_meeting_and_recheck(self):
        ap = self.ap
        auth = ap.ModelCheck()
        self.sb.flag("claude-signed-out")
        auth.check("m1")
        self.settle(auth)                                                    # checked in the background
        self.assertIsNotNone(auth.problem)
        self.assertEqual(len(self.sb.notifications()), 1)
        auth.checked_at = 0
        auth.check("m1")                                                     # re-checked, not re-notified
        self.assertEqual(len(self.sb.notifications()), 1)
        auth.check("m2")
        self.assertEqual(len(self.sb.notifications()), 2)
        auth.recheck()                                                       # too soon: nothing
        self.sb.flag("claude-signed-out", False)
        auth.checked_at = 0
        ap.LLM.status_at = 0
        auth.recheck()
        self.settle(auth)
        self.assertIsNone(auth.problem)
        self.assertIn("ok again", self.sb.log())

    def test_a_slow_check_never_holds_up_the_main_loop(self):
        # Every 30 s while a problem shows: `claude auth status` (up to 20 s) must not run on the main loop.
        ap = self.ap
        auth = ap.ModelCheck()
        self.sb.flag("claude-signed-out")
        auth.check("m1")
        self.settle(auth)
        self.assertIsNotNone(auth.problem)
        self.sb.flag("claude-delay", text="2")
        auth.checked_at = self.clock.t - auth.PROBLEM_RECHECK_SECS
        ap.LLM.status_at = 0
        t0 = time.time()
        auth.recheck()
        self.assertLess(time.time() - t0, 1)
        self.assertTrue(ap.LLM.checking())
        self.sb.flag("claude-delay", False)
        self.settle(auth)

    def test_two_threads_warn_once(self):
        # The notes' thread (check) and the main loop (recheck) share it.
        ap = self.ap
        auth = ap.ModelCheck()
        ap.model_problem = lambda wait=False: (time.sleep(0.2), "the model is away")[1]
        threads = [threading.Thread(target=auth.check, args=("m1",)) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(self.sb.notifications()), 1)
        auth.clear()
        self.assertIsNone(auth.problem)

    def test_a_keychain_locked_at_startup_is_looked_at_again(self):
        ap = self.ap
        auth = ap.ModelCheck()
        self.sb.flag("keychain-locked")                                      # just after a wake
        self.sb.flag("keychain-token", text="sk-ant-oat01-test\n")
        self.sb.flag("token-rejected")
        auth.check("startup")
        self.settle(auth)
        self.assertIsNone(auth.problem)                                      # nothing known yet
        self.sb.flag("keychain-locked", False)                               # unlocked: no meeting on
        self.clock.t += auth.PROBLEM_RECHECK_SECS
        ap.LLM.token_read = 0                                                # its next read is due
        auth.recheck()
        self.settle(auth)
        self.assertEqual(auth.problem, ap.LANG.t("n_claude_token_rejected"))

    def test_a_locked_keychain_is_said_only_when_calls_fail(self):
        # Claude Code's own sign-in works meanwhile: no "notes paused", no banner.
        ap = self.ap
        auth = ap.ModelCheck()
        self.sb.flag("keychain-locked")
        (self.sb.home / ".config" / "meeting-copilot" / "claude-token-saved").touch()     # a token was saved
        for _ in range(ap.LLM.KEYCHAIN_TRIES):
            ap.LLM.token_read = 0
            ap.LLM.env(wait=True)
        ap.LLM.complete("x", "fake")                                         # the notes come through
        auth.check("m1")
        self.settle(auth)
        self.assertIsNone(auth.problem)
        self.assertEqual(self.sb.notifications(), [])
        self.sb.flag("auth-fails")                                           # now its sign-in lapses too
        with self.assertRaises(ap.llm.LLMError):
            ap.LLM.complete("x", "fake")
        auth.check("m1")
        self.assertEqual(auth.problem, ap.LANG.t("n_claude_keychain_locked"))   # the keychain, not the sign-in
        if ap.LLM.probe:
            ap.LLM.probe.join()

    def test_a_new_refusal_after_a_call_worked_shows_again(self):
        ap = self.ap
        auth = ap.ModelCheck()
        self.sb.flag("auth-fails")
        with self.assertRaises(ap.llm.LLMError):
            ap.LLM.complete("x", "fake")
        auth.check("m1")
        self.assertIsNotNone(auth.problem)
        auth.clear()                                                         # a note came through meanwhile
        with self.assertRaises(ap.llm.LLMError):
            ap.LLM.complete("x", "fake")                                     # ... and the next is refused
        auth.check("m1")                                                     # same meeting, a minute later
        self.assertEqual(auth.problem, ap.LANG.t("n_claude_signed_out"))     # shown again at once
        self.assertEqual(len(self.sb.notifications()), 1)                   # told once per meeting

    def test_a_token_refused_at_startup_shows_once_its_check_ends(self):
        ap = self.ap
        auth = ap.ModelCheck()
        self.sb.flag("keychain-token", text="sk-ant-oat01-test\n")
        self.sb.flag("token-rejected")
        self.sb.flag("probe-delay", text="0.5")
        auth.check("startup")                                                # checked in the background
        self.assertIsNone(auth.problem)
        auth.recheck()                                                       # still checking: nothing yet
        self.assertIsNone(auth.problem)
        self.settle(auth)                                                    # its verdict, no meeting needed
        self.assertEqual(auth.problem, ap.LANG.t("n_claude_token_rejected"))
        self.assertEqual(len(self.sb.notifications()), 1)
        auth.recheck()
        self.assertEqual(len(self.sb.notifications()), 1)                   # told once

    def test_a_sign_in_mended_clears_on_the_next_try(self):
        ap = self.ap
        auth = ap.ModelCheck()
        self.sb.flag("auth-fails")                                           # a lapsed sign-in
        with self.assertRaises(ap.llm.LLMError):
            ap.LLM.complete("x", "fake")
        auth.check("m1")
        self.assertEqual(auth.problem, ap.LANG.t("n_claude_signed_out"))
        if ap.LLM.probe:
            ap.LLM.probe.join()                                              # the check the warning started
        self.sb.flag("auth-fails", False)                                    # the user signs in again
        self.clock.t += 45
        ap.LLM.probed[""] = time.time() - 360
        auth.recheck()                                                       # looks again, checks in the background
        self.settle(auth)
        self.assertIsNone(auth.problem)
        self.assertIn("ok again", self.sb.log())

    def test_missing_cli(self):
        self.ap.LLM.path = "/nonexistent/claude"
        self.assertEqual(self.ap.model_problem(), self.ap.LANG.t("n_claude_missing"))


class AnotherService(unittest.TestCase):
    """[llm] provider = "openai": the notes, the checks and the answers go to the service the user names."""

    def setUp(self):
        self.fake = FakeOpenAI(reply='{"summary": "", "items": [], "answers": []}')
        self.sandboxes = []

    def tearDown(self):
        self.fake.close()
        for sb in self.sandboxes:
            sb.cleanup()

    def autopilot(self, llm):
        sb = Sandbox(extra=f"[llm]\nprovider = \"openai\"\n{llm}")
        self.sandboxes.append(sb)
        (sb.home / ".config" / "meeting-copilot" / "api_key").write_text("sk-test\n")
        return sb, sb.import_autopilot()

    def test_notes_checks_and_answers_go_to_it(self):
        from PIL import Image
        sb, ap = self.autopilot(f'base_url = "{self.fake.url}"\nmodel = "big"\nfast_model = "small"\n')
        self.assertEqual((ap.LLM.name, ap.MODELS["notes"], ap.MODELS["check"]), ("openai", "big", "small"))
        self.assertIsNone(ap.model_problem())
        img = sb.root / "frame.png"
        Image.new("RGB", (64, 48), "black").save(img)
        self.assertIn("items", ap.ask_model("整理一下", [img]))
        sent = self.fake.requests[-1]
        self.assertEqual((sent["auth"], sent["body"]["model"]), ("Bearer sk-test", "big"))
        self.assertEqual(sent["body"]["messages"][1]["content"], "整理一下")      # no image: the model was not said to read them
        self.assertFalse(ap.NAME_FROM_SCREEN)                                    # nor are frames read for who speaks
        cp = ap.Copilot()
        self.assertEqual((ap.FEED._window(cp).model, ap.FEED.explainer.model, ap.FEED.explainer.llm), ("small", "big", ap.LLM))
        self.fake.status = 401
        self.assertIsNone(ap.ask_model("整理一下"))
        self.assertIn("openai failed: (401)", sb.log())
        self.assertEqual(ap.model_problem(), ap.LANG.t("n_llm_rejected"))

    def test_a_model_that_reads_images_gets_the_frames(self):
        from PIL import Image
        sb, ap = self.autopilot(f'base_url = "{self.fake.url}"\nmodel = "big"\nvision = true\n')
        img = sb.root / "frame.png"
        Image.new("RGB", (64, 48), "black").save(img)
        ap.ask_model("整理一下", [img])
        kinds = [part["type"] for part in self.fake.requests[-1]["body"]["messages"][1]["content"]]
        self.assertEqual(kinds, ["image_url", "text"])
        self.assertTrue(ap.NAME_FROM_SCREEN)

    def test_what_is_missing_is_said(self):
        _, ap = self.autopilot("")
        self.assertEqual(ap.model_problem(), ap.LANG.t("n_llm_no_url"))
        _, ap = self.autopilot(f'base_url = "{self.fake.url}"\n')
        self.assertEqual(ap.model_problem(), ap.LANG.t("n_llm_no_model"))

    def test_calls_that_keep_failing_are_said_with_the_services_words(self):
        sb, ap = self.autopilot(f'base_url = "{self.fake.url}"\nmodel = "no-such-model"\n')
        self.fake.status = 404
        self.assertIsNone(ap.ask_model("整理一下"))
        self.assertIsNone(ap.model_problem())                                    # once may be a hiccup
        self.assertIsNone(ap.ask_model("整理一下"))
        self.assertTrue(ap.model_problem().startswith(ap.LANG.t("n_llm_failing") + " (404)"), ap.model_problem())

    def test_a_provider_that_is_neither_is_a_problem_not_claude(self):
        sb = Sandbox(extra='[llm]\nprovider = "ollama"\n')
        self.sandboxes.append(sb)
        ap = sb.import_autopilot()
        self.assertEqual(ap.model_problem(), ap.LANG.t("n_llm_unknown"))
        self.assertIsNone(ap.ask_model("整理一下"))
        self.assertEqual(sb.claude_calls(), [])


class LiveFilesKick(Base):
    """StemKick: Minutes writes no live files until its system source delivers a frame (issue #7)."""

    HEADER = b"R" * 44                                                 # a WAV header, no audio

    class Proc:
        pid = 4242

        def __init__(self, code=None):
            self.code = code

        def poll(self):
            return self.code

        @property
        def returncode(self):
            return self.code

    def setUp(self):
        super().setUp()
        ap = self.ap
        self.wav, self.stem = ap.CURRENT_WAV, ap.CURRENT_WAV.with_suffix(".voice.wav")
        self.wav.parent.mkdir(parents=True, exist_ok=True)
        for f in (self.wav, self.stem):
            f.unlink(missing_ok=True)
        self.plays, self.transcribers, self.notes = [], [], []
        self.on_start = None                                           # runs as a live transcriber is started
        popen, notify = ap.subprocess.Popen, ap.notify

        def fake_popen(args, **kw):
            if args[0] == ap.AFPLAY:
                self.plays.append(args)
                return self.Proc(0)
            if self.on_start:
                self.on_start()
            self.transcribers.append(self.Proc())                     # the live transcriber, running
            return self.transcribers[-1]

        ap.subprocess.Popen = fake_popen
        ap.notify = lambda title, text, **kw: self.notes.append(text)
        self.addCleanup(setattr, ap.subprocess, "Popen", popen)
        self.addCleanup(setattr, ap, "notify", notify)
        ap.MODE.now = "room"
        self.t0 = time.time()

    def run_kick(self, kick, start, stop):
        for t in range(start, stop, 2):
            kick.check(self.t0 + t, self.t0)

    def test_empty_live_files_are_kicked_with_silence(self):
        ap, t0, kick = self.ap, self.t0, self.ap.STEM_KICK
        self.stem.write_bytes(self.HEADER)
        self.wav.write_bytes(self.HEADER)
        kick.check(t0 + 2, t0)
        self.assertEqual(self.plays, [])                                   # a recording just begun: wait
        kick.check(t0 + 10, t0)
        self.assertEqual([c[0] for c in self.plays], [ap.AFPLAY])          # still empty: a second of silence
        self.assertEqual((ap.STATE / "silence.wav").stat().st_size, 44 + 32000)
        kick.check(t0 + 11, t0)
        self.assertEqual(len(self.plays), 1)                               # not again at once
        self.run_kick(kick, 12, 80)
        self.assertEqual((len(self.plays), kick.stuck, kick.warned), (ap.StemKick.TRIES, True, True))
        self.assertEqual(self.notes, [ap.LANG.t("n_no_live_audio_body")])  # told once
        self.stem.write_bytes(b"R" * 4096)                                 # a video played: it flows at last
        kick.check(t0 + 90, t0)
        self.assertEqual((kick.stuck, kick.warned), (False, True))        # no live transcriber yet: still told
        ap.LIVE_ASR.ensure()
        self.assertEqual(len(self.transcribers), 1)
        kick.check(t0 + 92, t0)
        self.assertFalse(kick.warned)                                      # one runs: the warning is over
        later = t0 + 1000                                                  # the next recording, its files not
        kick.check(later + 8, later)                                       # made yet (these are the last one's)
        self.assertEqual((len(self.plays), kick.warned), (ap.StemKick.TRIES, False))
        ap.LIVE_ASR_ENABLED, enabled = False, ap.LIVE_ASR_ENABLED          # no live transcript wanted
        self.addCleanup(setattr, ap, "LIVE_ASR_ENABLED", enabled)
        self.stem.write_bytes(self.HEADER)
        fresh = ap.StemKick()
        self.run_kick(fresh, 4, 60)
        self.assertEqual(len(self.plays), ap.StemKick.TRIES)               # nothing played for it

    def test_a_transcriber_that_gave_up_on_the_empty_files_is_started_again(self):
        # It exits (3) after two minutes of stems that do not grow, and was never started again for the recording.
        ap, t0, kick = self.ap, self.t0, self.ap.STEM_KICK
        self.stem.write_bytes(self.HEADER)
        self.wav.write_bytes(self.HEADER)
        ap.LIVE_ASR.ensure()
        self.run_kick(kick, 4, 60)
        self.assertTrue(kick.warned)
        self.transcribers[0].code = 3                                      # gave up on the empty stems
        self.assertFalse(ap.LIVE_ASR.healthy())
        self.assertEqual(self.notes, [ap.LANG.t("n_no_live_audio_body")])  # said already: not a second warning
        self.stem.write_bytes(b"R" * 4096)
        kick.check(t0 + 130, t0)
        self.assertTrue(kick.warned)                                       # not withdrawn before one runs again
        self.assertFalse(ap.LIVE_ASR.healthy())
        ap.LIVE_ASR.ensure()
        self.assertEqual(len(self.transcribers), 2)                        # started again, same transcript
        kick.check(t0 + 132, t0)
        self.assertFalse(kick.warned)
        self.assertTrue(ap.LIVE_ASR.healthy())
        self.assertEqual(len(self.notes), 1)
        self.transcribers[1].code = 3                                      # stems stopped much later: a real fault
        kick.check(t0 + 400, t0)
        ap.LIVE_ASR.ensure()
        self.assertEqual(len(self.transcribers), 2)                        # not started again for that
        self.assertFalse(ap.LIVE_ASR.healthy())
        self.assertEqual(self.notes[1:], [ap.LANG.t("n_live_asr_stopped_body")])

    def gave_up_and_flowing(self):
        """A transcriber that gave up on the empty live files (exit 3), which have audio now: to be started again."""
        ap, t0, kick = self.ap, self.t0, self.ap.STEM_KICK
        self.stem.write_bytes(self.HEADER)
        ap.LIVE_ASR.ensure()
        self.run_kick(kick, 4, 60)
        self.transcribers[0].code = 3
        self.assertFalse(ap.LIVE_ASR.healthy())
        self.stem.write_bytes(b"R" * 4096)
        kick.check(t0 + 130, t0)
        self.assertTrue(ap.LIVE_ASR.revive)

    def test_healthy_meanwhile_does_not_fail_the_restarted_transcriber(self):
        # The copilot's tick (healthy) runs on its own thread: while ensure() starts the transcriber again...
        ap, kick = self.ap, self.ap.STEM_KICK
        self.gave_up_and_flowing()
        seen = []
        self.on_start = lambda: seen.append((ap.LIVE_ASR.healthy(), ap.LIVE_ASR.failed_notified))
        ap.LIVE_ASR.ensure()                                               # ...between its reset and the new one
        self.assertEqual((seen, len(self.transcribers)), ([(False, False)], 2))
        kick.check(self.t0 + 132, self.t0)
        self.assertTrue(ap.LIVE_ASR.healthy())
        self.assertFalse(ap.LIVE_ASR.failed_notified or kick.warned)       # the menu: not "stopped"
        self.assertEqual(len(self.notes), 1)

    def test_healthy_that_read_the_old_transcriber_leaves_the_new_ones_flag(self):
        # healthy() read the old process (exit 3), then ensure() reset the flags before healthy() set one.
        import threading
        ap = self.ap
        self.gave_up_and_flowing()
        with ap.LIVE_ASR.lock:
            th = threading.Thread(target=ap.LIVE_ASR.healthy)
            th.start()
            th.join(0.3)
            self.assertTrue(th.is_alive())                                 # has the old one, waits for the lock
            ap.LIVE_ASR.proc = None                                        # what ensure() does under it
            ap.LIVE_ASR.revive = ap.LIVE_ASR.failed_notified = False
        th.join(5)
        self.assertFalse(ap.LIVE_ASR.failed_notified)

    def test_no_live_file_at_all_is_kicked_too(self):
        ap, t0, kick = self.ap, self.t0, self.ap.STEM_KICK
        kick.check(t0 + 9, t0)
        self.assertEqual(self.plays, [])                                   # Minutes may still be setting it up
        kick.check(t0 + 10, t0)
        self.assertEqual(len(self.plays), 1)                               # none made: as stuck as an empty one
        self.run_kick(kick, 12, 80)
        self.assertEqual((len(self.plays), kick.warned), (ap.StemKick.TRIES, True))
        self.assertEqual(self.notes, [ap.LANG.t("n_no_live_audio_body")])

    def test_another_file_of_the_same_recording_keeps_the_tries(self):
        ap, t0, kick = self.ap, self.t0, self.ap.STEM_KICK
        self.wav.write_bytes(self.HEADER)                                  # current.wav first, empty
        self.run_kick(kick, 4, 16)
        self.assertEqual(len(self.plays), 2)
        self.stem.write_bytes(self.HEADER)                                 # then the voice stem, empty too
        self.run_kick(kick, 16, 120)
        self.assertEqual(len(self.plays), ap.StemKick.TRIES)
        self.assertEqual(self.notes, [ap.LANG.t("n_no_live_audio_body")])

    def test_the_kick_and_the_transcriber_check_tell_one_warning(self):
        # LiveASR.healthy() runs on the copilot's thread: each side decides under LIVE_ASR.lock.
        import threading
        ap, t0, kick = self.ap, self.t0, self.ap.STEM_KICK
        self.stem.write_bytes(self.HEADER)
        self.run_kick(kick, 4, 35)
        self.assertEqual((len(self.plays), kick.warned), (ap.StemKick.TRIES, False))
        with ap.LIVE_ASR.lock:
            th = threading.Thread(target=kick.check, args=(t0 + 36, t0))
            th.start()
            th.join(0.3)
            self.assertTrue(th.is_alive())                                 # waits for healthy() to have told
            ap.LIVE_ASR.failed_notified = True                             # a real failure, told meanwhile
        th.join(5)
        self.assertEqual((kick.warned, self.notes), (True, []))           # no second warning
        self.stem.write_bytes(b"R" * 4096)
        kick.check(t0 + 40, t0)
        self.assertTrue(ap.LIVE_ASR.failed_notified)                       # the failure's flag is not ours to wipe

    def test_a_growing_file_made_before_a_wrong_start_has_audio(self):
        # An engine restarted mid-meeting may take its own start for the recording's: current.wav, made long
        # before it, must not look like no file at all (kicked, and warned for the rest of the meeting).
        ap, t0, kick = self.ap, self.t0, self.ap.STEM_KICK
        self.wav.write_bytes(self.HEADER + b"\0" * 3200)
        old = time.time() - 600
        os.utime(self.wav, (old, old))
        self.assertLess(self.wav.stat().st_birthtime, time.time() - 500)
        for t in range(2, 80, 2):
            with open(self.wav, "ab") as f:
                f.write(b"\0" * 3200)                                    # Minutes goes on writing it
            kick.check(t0 + t, t0)
        self.assertEqual((self.plays, self.notes, kick.warned), ([], [], False))
        self.assertIsNotNone(kick.flowing_since)

    def test_the_last_recordings_file_does_not_count_as_this_ones(self):
        # A recording started within seconds of the last one: Minutes has not written its files yet, and the last
        # one's current.wav, big and written moments ago, stays as it is. Still kicked, and told.
        ap, t0, kick = self.ap, self.t0, self.ap.STEM_KICK
        self.wav.write_bytes(self.HEADER + b"\0" * 3200)
        old = time.time() - 600
        os.utime(self.wav, (old, old))
        with open(self.wav, "ab") as f:
            f.write(b"\0" * 3200)                                         # its last write, as it stopped
        self.assertLess(time.time() - self.wav.stat().st_mtime, 5)
        self.assertGreaterEqual(ap.recording_started_at(), t0 - 1)         # its start is not the last one's
        self.run_kick(kick, 2, 80)
        self.assertEqual((len(self.plays), kick.warned), (ap.StemKick.TRIES, True))
        self.assertEqual(self.notes, [ap.LANG.t("n_no_live_audio_body")])

    def test_a_call_is_kicked_only_after_a_longer_wait(self):
        # Playing wakes the default output: Bluetooth headphones can switch to the Mac as a call starts.
        ap, t0, kick = self.ap, self.t0, self.ap.STEM_KICK
        ap.MODE.now = "call"
        self.stem.write_bytes(self.HEADER)
        self.run_kick(kick, 4, 30)
        self.assertEqual(self.plays, [])
        kick.check(t0 + 30, t0)
        self.assertEqual(len(self.plays), 1)
        ap.MODE.now = "room"                                               # a room now (the user chose it)
        kick2 = ap.StemKick()
        kick2.check(t0 + 4, t0)
        self.assertEqual(len(self.plays), 2)


class LiveASRController(Base):
    def test_stems_pending_and_ensure(self):
        ap = self.ap
        asr = ap.LiveASR()
        self.assertTrue(asr.stems_pending())                                 # never looked yet
        asr.ensure()
        self.assertIsNotNone(asr.waiting_since)
        self.assertTrue(asr.stems_pending())
        asr.waiting_since -= ap.STEMS_GRACE_SECS + 1
        self.assertFalse(asr.stems_pending())
        self.sb.transcript_fixture()
        self.sb.minutes(recording=True)
        self.stems()
        asr.ensure()
        self.assertRegex(asr.session, r"^rec-\d+$")
        self.assertIsNone(asr.waiting_since)
        pid = asr.proc.pid
        asr.ensure()                                                         # same session: nothing happens
        self.assertEqual(asr.proc.pid, pid)
        self.assertTrue(self.sb.wait_for(lambda: asr.path.exists() and len(ap.read_rows(asr.path)) >= 9, 10))
        self.assertTrue(asr.healthy() and asr.running())
        finals = asr.finals(60)
        self.assertEqual(finals[0]["line"], 1)
        self.assertTrue(finals[0]["text"].startswith("[其他人 A]"))
        self.assertEqual(asr.finals(-1), [])                                 # nothing newer than the future
        self.sb.minutes(recording=False)
        self.assertTrue(self.sb.wait_for(lambda: not asr.running(), 10))
        self.assertTrue(asr.healthy())                                       # exit 0 is fine

    def test_failed_transcriber_is_reported_once(self):
        ap = self.ap
        os.environ["MC_FAKE_TRANSCRIBER_EXIT"] = "3"
        try:
            asr = ap.LiveASR()
            self.sb.minutes(recording=False)
            self.stems()
            asr.ensure()
            self.assertTrue(self.sb.wait_for(lambda: asr.proc.poll() is not None, 10))
            self.assertFalse(asr.healthy())
            self.assertFalse(asr.healthy())
            self.assertTrue(asr.failed_notified)
            self.assertEqual(len([n for n in self.sb.notifications() if ap.LANG.t("n_live_asr_stopped") in n[0]]), 1)
        finally:
            os.environ.pop("MC_FAKE_TRANSCRIBER_EXIT")

    def test_missing_model_is_named_in_the_notification(self):
        ap = self.ap
        os.environ["MC_FAKE_TRANSCRIBER_EXIT"] = "5"
        try:
            asr = ap.LiveASR()
            self.sb.minutes(recording=False)
            self.stems()
            asr.ensure()
            self.assertTrue(self.sb.wait_for(lambda: asr.proc.poll() is not None, 10))
            self.assertFalse(asr.healthy())                                   # Minutes' transcript takes over
            stopped = [n for n in self.sb.notifications() if ap.LANG.t("n_live_asr_stopped") in n[0]]
            self.assertEqual(len(stopped), 1)
            self.assertNotEqual(stopped[0][1], ap.LANG.t("n_live_asr_stopped_body"))   # says the model is missing
        finally:
            os.environ.pop("MC_FAKE_TRANSCRIBER_EXIT")

    def test_deferred_to_an_older_transcriber(self):
        ap = self.ap

        class Proc:
            pid = 1

            def poll(self):
                return 4

        asr = ap.LiveASR()
        asr.proc = Proc()
        asr.path = self.sb.state / "live" / "rec-1.jsonl"
        asr.path.parent.mkdir(parents=True)
        asr.path.with_suffix(".pid").write_text(str(os.getpid()))          # alive
        self.assertTrue(asr.running() and asr.healthy())
        asr.path.with_suffix(".pid").write_text("999999")                   # gone
        self.assertFalse(asr.running())
        self.assertFalse(asr.healthy())

    def test_ensure_replaces_a_transcriber_from_the_previous_recording(self):
        ap = self.ap
        self.sb.transcript_fixture()
        os.environ["MC_FAKE_TRANSCRIBER_MAX_SECS"] = "30"
        try:
            asr = ap.LiveASR()
            self.sb.minutes(recording=True)
            self.stems()
            asr.ensure()
            old = asr.proc
            time.sleep(1.1)
            self.sb.stems(False)
            self.stems()                                                     # a new recording: new stem files
            asr.ensure()
            self.assertIsNot(asr.proc, old)
            self.assertIsNotNone(old.poll())
            self.assertIn("still running; stopping it", self.sb.log())
        finally:
            os.environ.pop("MC_FAKE_TRANSCRIBER_MAX_SECS")

    def test_names_and_name_speakers(self):
        ap = self.ap
        asr = ap.LiveASR()
        self.assertEqual(asr.names(), {})
        asr.path = self.sb.state / "live" / "rec-2.jsonl"
        asr.path.parent.mkdir(parents=True)
        asr.path.write_text("")
        ap.speakers.speakers_path(asr.path).write_text(json.dumps(
            {"A": {"vector": [0.9, 0.1, 0, 0], "count": 6}, "B": {"vector": [0, 0, 1, 0], "count": 1}}))
        written = []
        asr.name_speakers({"A": "毛毛蟲", "": "x", "Z": "nobody"}, written.append)
        self.assertEqual(asr.names().get("A"), "毛毛蟲")
        self.assertTrue(written and "毛毛蟲" in written[0])
        self.assertFalse(ap.PEOPLE.path.exists())                            # naming is not saving: learn_voices


class SpeakerNaming(Base):
    def live(self, rows, snap):
        ap = self.ap
        ap.LIVE_ASR.session = "rec-1000000"
        ap.LIVE_ASR.path = self.sb.state / "live" / "rec-1000000.jsonl"
        ap.LIVE_ASR.path.parent.mkdir(parents=True, exist_ok=True)
        ap.LIVE_ASR.path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows))
        ap.speakers.speakers_path(ap.LIVE_ASR.path).write_text(json.dumps(snap))
        return ap.LIVE_ASR

    def test_never_the_users_name(self):
        asr = self.live([], {"B": {"vector": [0, 1, 0, 0], "count": 6}, "C": {"vector": [0, 0, 1, 0], "count": 6}})
        asr.name_speakers({"B": "alex", "C": "Dan"}, [].append)
        self.assertEqual(asr.names(), {"C": "Dan"})
        asr.name_speakers({"B": "Alex Chen"}, [].append)                     # the user's tile, full name
        self.assertNotIn("B", asr.names())
        self.assertIn("the user's own name", self.sb.log())

    def test_the_voice_vetoes_a_screen_vote_for_a_saved_person(self):
        ap = self.ap
        ap.PEOPLE.learn("Alice", [1, 0, 0, 0], count=6)
        asr = self.live([], {"A": {"vector": [1, 0, 0, 0], "count": 6}, "C": {"vector": [0, 0, 1, 0], "count": 2}})
        check = ap.voice_not_them(asr.path)
        self.assertFalse(check("A", "Alice"))
        self.assertTrue(check("C", "Alice"))
        self.assertFalse(check("C", "Bella"))                               # nobody saved by that name
        self.assertFalse(check("Z", "Alice"))                               # a group not heard yet
        ap.speakers.speakers_path(asr.path).write_text("{")
        self.assertFalse(check("C", "Alice"))                               # being rewritten
        ap.STORE_VOICEPRINTS = False
        try:
            self.assertIsNone(ap.voice_not_them(asr.path))
        finally:
            ap.STORE_VOICEPRINTS = True

    def test_no_note_when_the_voice_already_gave_the_name(self):
        # A note "👤 其他人 A 是 Alice" is redundant when A's lines already show Alice by voice.
        ap = self.ap
        ap.PEOPLE.learn("Alice", [1, 0, 0, 0], count=6)
        asr = self.live([], {"A": {"vector": [1, 0, 0, 0], "count": 6}, "B": {"vector": [0, 1, 0, 0], "count": 6}})
        notes = []
        asr.name_speakers({"A": "Alice", "B": "Bella"}, notes.append)
        self.assertEqual(asr.names(), {"A": "Alice", "B": "Bella"})
        self.assertEqual(len(notes), 1)
        self.assertIn("Bella", notes[0])
        self.assertIn("speaker A named Alice, as the voice already said", self.sb.log())

    def test_line_voices_for_the_screen(self):
        ap = self.ap
        asr = self.live([], {})
        get = ap.voice_of_line(asr.path)
        self.assertIsNone(get(1.0))                                          # no vectors yet
        vectors = ap.speakers.vectors_path(asr.path)
        vectors.write_text(json.dumps({"start": 1.0, "v": [1, 0]}) + "\n")
        self.assertEqual(list(get(1.0)), [1, 0])
        with vectors.open("a") as f:
            f.write(json.dumps({"start": 2.5, "v": [0, 1]}) + "\n")
        self.assertEqual(list(get(2.5)), [0, 1])                             # re-read when the file grew
        ap.STORE_VOICEPRINTS = False
        try:
            self.assertIsNone(ap.voice_of_line(asr.path))
        finally:
            ap.STORE_VOICEPRINTS = True

    def test_the_screen_outranks_a_saved_voice(self):
        ap = self.ap
        ap.PEOPLE.learn("Alice", [1, 0, 0, 0], count=6)
        asr = self.live([], {"A": {"vector": [1, 0, 0, 0], "count": 6}})
        self.assertEqual(asr.names(), {"A": "Alice"})                         # the saved voice, for now
        asr.name_speakers({"A": "Carl"}, [].append)
        self.assertEqual(asr.names(), {"A": "Carl"})

    def test_a_name_the_screen_takes_back_leaves_the_saved_voice(self):
        # Taking back a wrong screen name must not hide the voice's clear match as well.
        ap = self.ap
        ap.PEOPLE.learn("Alice", [1, 0, 0, 0], count=6)
        asr = self.live([], {"A": {"vector": [1, 0, 0, 0], "count": 6}})
        notes = []
        asr.name_speakers({"A": "Bella"}, notes.append)
        self.assertEqual(asr.names(), {"A": "Bella"})                         # the screen outranks the voice
        asr.name_speakers({"A": ""}, notes.append)
        self.assertEqual(asr.names(), {"A": "Alice"})                         # taken back: the voice again
        self.assertIn("不一定是 Bella", notes[-1])
        asr.name_speakers({"A": "Carl"}, notes.append)                        # the screen agrees again
        self.assertEqual(asr.names(), {"A": "Carl"})

    def test_a_saved_voice_does_not_give_back_the_name_taken_back(self):
        ap = self.ap
        ap.PEOPLE.learn("Alice", [1, 0, 0, 0], count=6)
        asr = self.live([], {"A": {"vector": [1, 0, 0, 0], "count": 6}})
        asr.name_speakers({"A": "Alice"}, [].append)
        asr.name_speakers({"A": ""}, [].append)
        self.assertEqual(asr.names(), {})

    def teacher(self, votes):
        t = self.ap.screen_speakers.ScreenSpeakers(None, ())
        for who, (name, counts) in votes.items():
            t.decided[who] = name
            t.votes[who] = self.ap.screen_speakers.Counter(counts)
        return t

    def test_voices_are_saved_only_on_agreement_through_the_meeting(self):
        ap = self.ap
        asr = self.live([], {"A": {"vector": [1, 0, 0, 0], "count": 9}, "B": {"vector": [0, 1, 0, 0], "count": 9},
                             "C": {"vector": [0, 0, 1, 0], "count": 9}})
        ap.learn_voices(self.teacher({"A": ("Alice", {"Alice": 6}), "B": ("Bella", {"Bella": 5, "Dan": 1}),
                                      "C": ("Carl", {"Carl": 2})}), asr.path)
        self.assertEqual(list(json.loads(self.sb.people.read_text())), ["Alice"])
        self.assertIn("speaker B (Bella): not learnt", self.sb.log())

    def test_a_voice_on_file_as_someone_else_is_not_saved_under_a_new_name(self):
        ap = self.ap
        ap.PEOPLE.learn("Alice", [1, 0, 0, 0], count=6)
        asr = self.live([], {"A": {"vector": [1, 0, 0, 0], "count": 9}})
        ap.learn_voices(self.teacher({"A": ("Carl", {"Carl": 6})}), asr.path)
        self.assertNotIn("Carl", json.loads(self.sb.people.read_text()))
        self.assertIn("the voice is Alice's", self.sb.log())

    def test_a_voice_is_saved_from_the_lines_the_screen_confirmed(self):
        ap = self.ap
        rows = [{"start": float(s), "end": s + 2.0, "speaker": "其他人", "who": "A", "text": "好", "ts": "x"}
                for s in range(0, 14, 2)]
        asr = self.live(rows, {"A": {"vector": [0.6, 0.8, 0, 0], "count": 7}})
        vectors = [[1, 0, 0, 0]] * 5 + [[0, 1, 0, 0]] * 2               # the last two lines: someone else
        ap.speakers.vectors_path(asr.path).write_text("".join(
            json.dumps({"start": r["start"], "v": v}) + "\n" for r, v in zip(rows, vectors)))
        t = self.teacher({"A": ("Alice", {"Alice": 5})})
        t.seen_as = {r["start"]: "Alice" for r in rows[:5]}
        ap.learn_voices(t, asr.path)
        saved = json.loads(self.sb.people.read_text())["Alice"]
        self.assertEqual((saved["vector"], saved["count"]), ([1.0, 0.0, 0.0, 0.0], 5))
        self.assertIn("voice saved as Alice from 5 lines", self.sb.log())
        t.seen_as = {r["start"]: "Alice" for r in rows[:4]}
        t.decided, t.votes = {"A": "Bella"}, {"A": ap.screen_speakers.Counter({"Bella": 5})}
        ap.learn_voices(t, asr.path)                                        # no line showed Bella
        self.assertIn("speaker A (Bella): not learnt, 0 lines", self.sb.log())

    def test_moved_turns_and_unsure_lines_in_the_notes(self):
        ap = self.ap
        cp = ap.Copilot()
        rows = [{"ts": f"2025-01-15T09:30:0{i}", "start": float(i), "end": i + 0.9, "speaker": "其他人", "who": "A",
                 "text": f"第{i}句"} for i in range(3)]
        asr = self.live(rows, {"A": {"vector": [1, 0, 0, 0], "count": 3}})
        ap.LIVE_ASR.names = lambda: {"A": "Alice"}
        ap.FEED.poll(cp, "m")
        self.assertIn("Alice｜第2句", cp.notes.read_text())
        with open(asr.path, "a") as f:
            f.write(json.dumps(ap.speakers.relabel_row("A", "B", [1.0, 2.0])) + "\n")
            f.write(json.dumps(dict(rows[2], start=3.0, who="B", text="第3句"), ensure_ascii=False) + "\n")
        ap.FEED.poll(cp, "m")
        notes = cp.notes.read_text()
        self.assertIn("👤 09:30:01 起那段的聲音和 Alice 不同，改標為 其他人 B", notes)
        self.assertIn("其他人 B｜第3句", notes)
        self.assertEqual([r["who"] for r in ap.read_rows(asr.path)], ["A", "B", "B", "B"])
        self.assertEqual(cp.relabels_seen, 1)
        written = []
        ap.mark_unsure(asr.path, ap.read_rows(asr.path), [(0.0, "Carl", "Alice")], written.append)
        self.assertIn("09:30:00 那句畫面上是 Carl 在說，不標成 Alice", written[0])
        self.assertTrue(ap.read_rows(asr.path)[0]["unsure"])
        self.assertIn("[其他人] 第0句", ap.LIVE_ASR.finals(10 ** 7)[0]["text"])
        self.assertEqual(ap.speakers.unsure_starts(asr.path), {0.0})
        ap.forget_rows(None)                                                # an autopilot restart re-reads the file
        self.assertTrue(ap.read_rows(asr.path)[0].get("unsure"))

    def test_voices_are_learnt_when_the_recording_ends(self):
        ap = self.ap
        asr = self.live([], {"A": {"vector": [1, 0, 0, 0], "count": 9}})
        ap.SCREEN_NAMER.teacher, ap.SCREEN_NAMER.path = self.teacher({"A": ("Alice", {"Alice": 6})}), asr.path
        ap.SCREEN_NAMER.finish()
        ap.SCREEN_NAMER.learning.join(10)
        self.assertIn("Alice", json.loads(self.sb.people.read_text()))
        self.assertIsNone(ap.SCREEN_NAMER.teacher)

    def test_a_voice_matched_group_is_still_read_from_the_screen(self):
        from PIL import Image
        ap = self.ap
        ap.PEOPLE.learn("Alice", [0, 0, 0, 1], count=6)
        rows = [{"start": s, "end": s + 3, "speaker": "其他人", "who": "A", "text": "好"} for s in (1, 5)]
        asr = self.live(rows, {"A": {"vector": [0, 0, 0, 1], "count": 6}})
        self.assertEqual(asr.names(), {"A": "Alice"})
        ap.SCREEN_CAP.session = asr.session
        ap.SCREEN_CAP.out_dir = self.sb.state / "screens" / asr.session
        (ap.SCREEN_CAP.out_dir / "display-1").mkdir(parents=True)
        Image.new("RGB", (64, 36)).save(ap.SCREEN_CAP.out_dir / "display-1" / "frame-1000000000.jpg")
        (self.sb.fake / "speaking.json").write_text(json.dumps(
            {"layout": "grid", "speaking": "Carl Stone", "confidence": "high"}))
        copilot = ap.Copilot()
        copilot.notes = self.sb.state / "notes.md"
        ap.SCREEN_NAMER.poll(copilot)
        ap.SCREEN_NAMER.thread.join(20)
        self.assertEqual(asr.names(), {"A": "Carl Stone"})

    def test_names_from_the_screen(self):
        from PIL import Image
        ap = self.ap
        rows = [{"start": s, "end": s + 3, "speaker": "其他人", "who": "A", "text": "好"} for s in (1, 5)]
        asr = self.live(rows, {"A": {"vector": [0, 0, 0, 1], "count": 6}})
        ap.SCREEN_CAP.session = asr.session
        ap.SCREEN_CAP.out_dir = self.sb.state / "screens" / asr.session
        (ap.SCREEN_CAP.out_dir / "display-1").mkdir(parents=True)
        Image.new("RGB", (64, 36)).save(ap.SCREEN_CAP.out_dir / "display-1" / "frame-1000000000.jpg")
        (self.sb.fake / "speaking.json").write_text(json.dumps(
            {"layout": "grid", "speaking": "Alice Wong", "confidence": "high"}))
        copilot = ap.Copilot()
        copilot.notes = self.sb.state / "notes.md"
        ap.SCREEN_NAMER.poll(copilot)
        ap.SCREEN_NAMER.thread.join(20)
        self.assertEqual(asr.names(), {"A": "Alice Wong"})
        self.assertIn("Alice Wong", copilot.notes.read_text())
        calls = [json.loads(l) for l in (self.sb.fake / "claude.log").read_text().splitlines()]
        self.assertEqual(len(calls), 1)                                      # one frame, read once
        self.assertEqual(calls[0]["images"], 1)
        self.assertIn("claude-sonnet-5-5", calls[0]["args"])
        self.assertNotIn("WebSearch", calls[0]["args"])
        self.assertFalse(self.sb.people.exists())                            # two lines name it, not enough to save it

    def test_nothing_without_this_recordings_frames(self):
        ap = self.ap
        self.live([], {})
        ap.SCREEN_CAP.session = "rec-other"
        ap.SCREEN_CAP.out_dir = self.sb.state / "screens" / "rec-other"
        ap.SCREEN_NAMER.poll(ap.Copilot())
        self.assertIsNone(ap.SCREEN_NAMER.thread)


class ScreenCapture(Base):
    def test_ensure_running_stop_and_video(self):
        ap = self.ap
        cap = ap.ScreenCap()
        cap.ensure("rec-7")
        plist = ap.STATE / f"{cap.LABEL}.plist"
        self.assertTrue(plist.exists())
        import plistlib
        args = plistlib.loads(plist.read_bytes())["ProgramArguments"]
        self.assertEqual(args[0], ap.SCREEN_CAPTURE)
        self.assertIn("--displays", args)
        self.assertTrue(cap.running())                                       # "xpcproxy" counts too
        self.assertEqual([a[0] for n, a in self.sb.calls("launchctl") if a[0] != "print"][-2:], ["bootout", "bootstrap"])
        cap.ensure("rec-7")                                                  # same session: no new bootstrap
        self.assertEqual(len([a for n, a in self.sb.calls("launchctl") if a[0] == "bootstrap"]), 1)
        d = cap.out_dir / "display-1"
        d.mkdir()
        for ms in (1000, 2000, 3000):
            (d / f"frame-{ms}.jpg").write_bytes(b"x")
        cap.stop()
        self.assertTrue((cap.out_dir / "STOP").exists())
        notes = self.sb.meetings / "n.md"
        notes.write_text("# n\n")
        cap.make_video(notes)
        self.assertTrue(self.sb.wait_for(lambda: not cap.video_running(), 20))
        self.assertTrue(any(n == "frames-to-video" for n, a in self.sb.calls()), self.sb.calls())
        self.assertIn("display-1", notes.read_text())                        # the link was appended

    def test_a_new_session_makes_the_last_one_s_video(self):
        # Eighth review: switching sessions (Minutes made its files anew) left the last session's frames without one.
        cap = self.ap.ScreenCap()
        made = []
        cap.make_video = lambda notes: made.append((cap.session, notes))
        cap.ensure("rec-1")
        cap.ensure("rec-1")
        self.assertEqual(made, [])
        notes = self.sb.meetings / "n.md"
        cap.ensure("rec-2", notes)
        self.assertEqual(made, [("rec-1", notes)])

    def test_a_new_session_waits_for_the_old_job_and_retries(self):
        # A recording restarted within a call lost its screen capture: launchd refused the new job while it
        # still held the old one, and the bootstrap was never tried again.
        cap = self.ap.ScreenCap()
        cap.ensure("rec-1")
        (self.sb.fake / "bootstrap-fails").write_text("2")
        cap.ensure("rec-2")
        self.assertEqual(len([a for n, a in self.sb.calls("launchctl") if a[0] == "bootstrap"]), 4)
        self.assertIn("screen capture started for rec-2: ok (attempt 3)", self.sb.log())
        self.assertTrue(cap.running())                                       # "xpcproxy" counts too
        (self.sb.fake / "bootstrap-fails").write_text("9")
        cap.ensure("rec-3")
        self.assertIn("screen capture started for rec-3: failed", self.sb.log())

    def test_a_job_loaded_despite_a_bootstrap_error_counts_as_started(self):
        # Real launchd can answer "5: Input/output error" and still load the job, which then says "xpcproxy",
        # not "running", for a moment: loaded counts (claude-meeting/claude-meeting#4, tests/contracts.py).
        cap = self.ap.ScreenCap()
        (self.sb.fake / "bootstrap-fails").write_text("9")
        (self.sb.fake / "loads-anyway").write_text("")
        cap.ensure("rec-1")
        self.assertIn("screen capture started for rec-1: ok", self.sb.log())
        self.assertNotIn("(attempt", self.sb.log())

    def test_target_app_and_permission_warning(self):
        ap = self.ap
        ap.SCREEN["target"] = "app:us.zoom.xos"
        cap = ap.ScreenCap()
        cap.ensure("rec-8")
        import plistlib
        args = plistlib.loads((ap.STATE / f"{cap.LABEL}.plist").read_bytes())["ProgramArguments"]
        self.assertEqual(args[args.index("--app") + 1], "us.zoom.xos")
        (cap.out_dir / "capture.err").write_text("error: TCC denied screen capture\n")
        cap.check_permission()
        cap.check_permission()
        self.assertTrue(cap.warned)
        self.assertEqual(len([n for n in self.sb.notifications() if ap.LANG.t("n_screen_denied") in n[0]]), 1)
        ap.SCREEN["enabled"] = False
        cap2 = ap.ScreenCap()
        cap2.ensure("rec-9")
        self.assertIsNone(cap2.session)

    def test_the_permission_warning_is_judged_again_for_each_recording(self):
        # Issue #2: one refused capture kept "no permission" in the menu for every later meeting, after the
        # permission had been granted, until the engine restarted.
        ap = self.ap
        cap = ap.ScreenCap()
        cap.ensure("rec-1")
        (cap.out_dir / "capture.err").write_text("error: TCC denied screen capture\n")
        cap.check_permission()
        self.assertTrue(cap.warned)
        cap.stop()
        cap.ensure("rec-2")                                                  # granted meanwhile: no TCC error
        cap.check_permission()
        self.assertFalse(cap.warned)

    def test_capture_watch_reports_device_changes(self):
        ap = self.ap
        err = ap.STATE / "capture.err"
        err.write_text("starting\n")
        watch = ap.CaptureWatch()
        watch.check()
        with open(err, "a") as f:
            f.write("capture reconnected: USB Mic -> Built-in\n")
        watch.check()
        self.assertTrue(any("USB Mic" in n[1] for n in self.sb.notifications()))
        err.write_text("new\n")                                              # truncated by a new recording
        watch.check()
        self.assertEqual(watch.offset, 4)


class CopilotNotes(Base):
    def copilot(self):
        return self.ap.Copilot()

    def test_reset_creates_notes_and_current_symlink(self):
        cp = self.copilot()
        cp.reset("rec-1", "Zoom 通話 / 測試: 1")
        self.assertTrue(cp.notes.exists())
        self.assertNotIn("/", cp.notes.name[16:])
        current = self.sb.meetings / "live" / "current.md"
        self.assertEqual(current.resolve(), cp.notes.resolve())
        self.assertIn("Zoom 通話", cp.notes.read_text())
        first = cp.notes
        cp.reset("rec-1", "ignored")                                         # same session: no-op
        self.assertIs(cp.notes, first)
        cp.pending_lines.append("12:00:00 我｜留在舊筆記\n")
        cp.reset("rec-2", "second")
        self.assertIn("留在舊筆記", first.read_text())                        # flushed into the old meeting
        self.assertEqual(cp.pending_lines, [])
        self.assertNotEqual(cp.notes, first)

    def test_lines_held_for_a_streaming_answer_go_into_the_meeting_that_ended(self):
        cp = self.copilot()
        cp.reset("rec-7", "a")
        first = cp.notes
        cp.stream_lock.acquire()                                             # an answer is streaming
        cp.pending_lines.append("12:00:00 其他人 A｜最後一句還沒寫進去\n")
        writer = cp.close()                                                  # the meeting ends meanwhile
        self.assertIsNone(cp.notes)                                          # at once: the main loop goes on
        self.assertNotIn("最後一句", first.read_text())                       # not into the middle of the answer
        cp.stream_lock.release()                                             # the answer is done
        writer.join(5)
        self.assertIn("最後一句還沒寫進去", first.read_text())
        cp.reset("rec-8", "b")
        self.assertNotIn("最後一句", cp.notes.read_text())                     # not the next meeting's
        self.assertIsNone(self.copilot().close())                            # nothing held: nothing to write

    def test_session_is_restored_after_a_restart(self):
        cp = self.copilot()
        cp.reset("rec-3", "m")
        cp.last_line, cp.source, cp.feed_seen = 7, "live", 5
        cp.already.append("decision: x")
        cp._save_session()
        cp2 = self.copilot()
        cp2.reset("rec-3", "m")
        self.assertEqual((cp2.last_line, cp2.source, cp2.feed_seen, cp2.already), (7, "live", 5, ["decision: x"]))
        self.assertEqual(cp2.notes, cp.notes)

    def test_deliver_items_answers_and_dedup(self):
        ap = self.ap
        cp = self.copilot()
        cp.reset("rec-4", "m")
        result = json.loads((FIXTURES / "tick-result.json").read_text())
        cp.already.append("answered: 下週二上線來得及嗎")                       # the instant answer covered it
        cp._deliver(result, "m")
        notes = cp.notes.read_text()
        self.assertIn("排程功能下週二上線", notes)
        self.assertIn(f"B{ap.LANG.t('colon')}確認測試環境", notes)             # owner prefix
        self.assertNotIn("來得及嗎", notes.split("##")[-1].split("💡")[0])    # question_to_me deduped
        self.assertIn("- 💡 **什麼是 WebSocket**\n  WebSocket", notes)
        self.assertIn("\n  - 適合即時推送", notes)
        self.assertIn(ap.LANG.t("summary", text="").strip("：: "), notes)
        before = len(cp.already)
        cp._deliver(result, "m")                                             # every item is a duplicate now
        self.assertEqual(len(cp.already), before)
        decision = f"{ap.ITEM_LABELS['decision']}{ap.LANG.t('colon')}排程功能下週二上線"
        self.assertEqual(cp.notes.read_text().count(decision), 1)
        self.assertEqual(cp.notes.read_text().count("什麼是 WebSocket"), 1)
        cp._deliver({"items": ["junk", {"type": "decision"}, {"type": "weird", "text": "x"}],
                     "answers": [1, {"question": "q"}]}, "m")
        self.assertIn("x", cp.notes.read_text())                             # unknown types use the default label

    def test_tick_live_source(self):
        ap = self.ap
        cp = self.copilot()
        ap.LIVE_ASR.session = "rec-5"
        ap.LIVE_ASR.path = ap.STATE / "live" / "rec-5.jsonl"
        ap.LIVE_ASR.path.parent.mkdir(parents=True)
        rows = [json.loads(l) for l in (FIXTURES / "live-transcript-zh.jsonl").read_text().splitlines()]
        from datetime import datetime
        now = datetime.now().isoformat(timespec="seconds")
        ap.LIVE_ASR.path.write_text("".join(json.dumps({**r, "ts": now}, ensure_ascii=False) + "\n" for r in rows))

        class Proc:
            def poll(self):
                return None
        ap.LIVE_ASR.proc = Proc()
        cp._tick("m")
        self.assertEqual(cp.session, "rec-5")
        self.assertEqual(cp.source, "live")
        self.assertEqual(cp.last_line, 9)
        self.assertIn("## ", cp.notes.read_text())
        prompt = self.sb.claude_calls()[-1]["prompt"]
        self.assertIn("[其他人 A] 大家好", prompt)
        self.assertIn("alex", prompt)
        cp._tick("m")                                                        # nothing new: no second call
        self.assertEqual(len([c for c in self.sb.claude_calls() if "--input-format" in c["args"]]), 1)

    def test_tick_waits_for_stems_then_falls_back_to_minutes(self):
        ap = self.ap
        cp = self.copilot()
        ap.LIVE_ASR.waiting_since = time.time()
        cp._tick("m")
        self.assertIsNone(cp.session)
        self.assertEqual(self.sb.claude_calls(), [])
        ap.LIVE_ASR.waiting_since -= ap.STEMS_GRACE_SECS + 1
        finals = json.loads((FIXTURES / "minutes-transcript.json").read_text())["finals"]
        self.sb.minutes(finals=finals, session_id="0123456789abcdef0123456789abcdef")
        cp._tick("m")
        self.assertEqual(cp.session, "0123456789abcdef0123456789abcdef")
        self.assertEqual(cp.source, "minutes")
        prompt = self.sb.claude_calls()[-1]["prompt"]
        self.assertIn("排程 API 已經完成", prompt)
        self.assertNotIn("] 好\n", prompt)                                   # Minutes' one-word filler dropped

    def test_tick_handles_claude_failures(self):
        ap = self.ap
        cp = self.copilot()
        ap.LIVE_ASR.waiting_since = time.time() - ap.STEMS_GRACE_SECS - 1
        self.sb.minutes(finals=[{"line": 1, "ts": "2025-01-15T09:30:00", "text": "hello"}], session_id="s1")
        self.sb.flag("claude-fail")
        cp._tick("m")
        self.assertIn("claude failed", self.sb.log())
        self.sb.flag("claude-fail", False)
        self.sb.tick_result({"nonsense": True})
        cp._tick("m")
        self.assertNotIn("tick error", self.sb.log())                         # an object without items is fine
        self.sb.flag("tick-result.json", text="[1, 2]")
        cp.last_line = 0
        cp._tick("m")
        self.assertIn("tick error", self.sb.log())

    def test_screen_text_and_images(self):
        ap = self.ap
        cp = self.copilot()
        cap = ap.SCREEN_CAP
        cap.ensure("rec-6")
        from PIL import Image, ImageDraw
        d = cap.out_dir / "display-1"
        d.mkdir()
        for i, box in enumerate(((0, 0, 20, 64), (40, 0, 64, 64), (40, 0, 64, 64))):   # the last two look alike
            img = Image.new("RGB", (64, 64), "white")
            ImageDraw.Draw(img).rectangle(box, fill="black")
            img.save(d / f"frame-{1000 + i}.jpg")
        os.utime(d / "frame-1000.jpg", (time.time() - 1, time.time() - 1))
        os.utime(d / "frame-1001.jpg", (time.time() - 1, time.time() - 1))
        os.utime(d / "frame-1002.jpg", (time.time() - 1, time.time() - 1))
        text, images = cp._new_screen_text()
        self.assertIn("OCR frame-1001.jpg", text)                             # only the newest changed frame is read
        self.assertNotIn("frame-1000", text)
        self.assertEqual([Path(p).name for p in images], ["frame-1001.jpg"])   # the frame read (the third equals it)
        text, images = cp._new_screen_text()
        self.assertEqual((text, images), ("", []))                           # nothing changed since
        ap.SCREEN["enabled"] = False
        self.assertEqual(cp._new_screen_text(), ("", []))


class Feed(Base):
    def test_poll_streams_lines_and_triggers(self):
        ap = self.ap
        cp = ap.Copilot()
        ap.LIVE_ASR.session = "rec-9"
        ap.LIVE_ASR.path = ap.STATE / "live" / "rec-9.jsonl"
        ap.LIVE_ASR.path.parent.mkdir(parents=True)
        rows = [json.loads(l) for l in (FIXTURES / "live-transcript-zh.jsonl").read_text().splitlines()]
        ap.LIVE_ASR.path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows[:6]))
        ap.FEED.poll(cp, "m")
        notes = cp.notes.read_text()
        self.assertIn("其他人 A｜大家好", notes)
        self.assertIn("我｜好，我這邊先報告", notes)
        self.assertEqual(cp.feed_seen, 6)
        self.assertTrue(self.sb.wait_for(lambda: "### " in cp.notes.read_text(), 10), self.sb.log())  # instant answer
        self.assertTrue(any("有人提到你" in n[0] or "Alex" in n[1] for n in self.sb.notifications()))
        with open(ap.LIVE_ASR.path, "a") as f:
            f.write("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows[6:] + [dict(rows[0], text="對對對。")]))
        ap.FEED.poll(cp, "m")
        self.assertEqual(cp.feed_seen, 10)
        self.assertNotIn("對對對", cp.notes.read_text() + "".join(cp.pending_lines))   # filler stays out of the notes
        ap.FEED.new_meeting()
        self.assertEqual(ap.FEED.explainer.answered, set())

    def test_the_answer_has_its_own_model(self):
        # The fast model can take a question put to whoever spoke last as one asked of the user; the stronger
        # model tells them apart. Checking the lines stays with the fast model.
        ap = self.ap
        cp = ap.Copilot()
        self.assertEqual((ap.FEED._window(cp).model, ap.FEED.explainer.model), ("fake-haiku", "claude-sonnet-5-5"))
        ap.MODELS["answer"] = "fake-big"
        self.assertEqual(ap.TranscriptFeed()._explainer(cp).model, "fake-big")


class CallAudio(Base):
    """CallAudioWatch: Minutes records, but the call's audio stem gets only digital zeros."""
    RATE = 16000

    def setUp(self):
        super().setUp()
        self.sb.stems(True)
        self.system = self.sb.home / ".minutes" / "current.system.wav"
        self.voice = self.sb.home / ".minutes" / "current.voice.wav"
        self.watch = self.ap.CallAudioWatch()
        self.now = 1_000_000.0
        self.watch.since = self.now                                        # the call began (the main loop sets it)

    def add(self, secs, kind="zero", mic="noise"):
        """Append to the call stem (sound, zeros, or shreds: 11 ms of sound in every 55) and to the microphone
        stem (its noise floor, or zeros when the recording is paused)."""
        n = int(secs * self.RATE)
        with open(self.system, "ab") as f:
            if kind == "shreds":
                burst = int(0.011 * self.RATE)
                pattern = bytes(b | 1 for b in os.urandom(burst * 2)) + b"\0" * burst * 8
                f.write((pattern * (n // (burst * 5) + 1))[:n * 2])
            else:
                f.write(os.urandom(n * 2) if kind == "sound" else b"\0" * n * 2)
        with open(self.voice, "ab") as f:
            f.write(bytes(b | 1 for b in os.urandom(n * 2)) if mic == "noise" else b"\0" * n * 2)

    def check(self, transcript=None, step=10, call_on=None):
        self.now += step
        return self.watch.silent_secs(self.now, transcript, call_on)

    def test_lost_after_the_call_was_heard(self):
        self.add(30, "sound")
        self.assertEqual(self.check(), 0)
        self.add(60)
        self.assertEqual(self.check(), 0)                      # 60 s of zeros: not yet
        self.add(65)
        self.assertGreaterEqual(self.check(), 120)

    def test_in_a_room_the_silent_call_is_no_fault(self):
        # claude-meeting/claude-meeting#6: in room mode the call's audio is empty by nature.
        self.add(30, "sound")
        self.assertEqual(self.check(), 0)                         # the call was heard
        self.add(125)
        self.ap.MODE.now = "room"
        try:
            self.assertEqual(self.check(), 0)                     # silent, but in a room that is no fault
        finally:
            self.ap.MODE.now = "call"
        self.assertEqual(self.check(), 0)                         # a call after the room: not heard yet
        self.add(30, "sound")
        self.assertEqual(self.check(), 0)
        self.add(125)
        self.assertGreaterEqual(self.check(), 120)                # heard, then silent: lost

    def test_shreds_of_the_call_are_lost_too(self):
        # Shreds: a fifth of the samples at normal level, in runs of 10-12 ms: nothing to transcribe.
        self.add(30, "sound")
        self.assertEqual(self.check(), 0)
        self.add(125, "shreds")
        self.assertGreaterEqual(self.check(), 120)

    def test_never_heard_is_not_lost(self):
        # A call whose audio never reached the stem (or a call nobody has spoken in yet) is left alone.
        self.add(300)
        self.assertEqual(self.check(), 0)

    def test_a_stray_system_sound_does_not_hide_the_loss(self):
        self.add(30, "sound")
        self.check()
        for _ in range(13):
            self.add(9.95)
            self.add(0.05, "sound")                            # 0.5 % of the window: a notification sound
        self.assertGreaterEqual(self.check(), 120)

    def test_quiet_stretches_of_a_working_call_are_not_lost(self):
        # A working call: up to ~15 s of zeros at a time while nobody speaks, never minutes.
        self.add(30, "sound")
        self.check()
        for _ in range(10):
            self.add(15)
            self.add(3, "sound")
        self.assertEqual(self.check(), 0)

    def test_not_lost_while_the_call_is_transcribed(self):
        transcript = self.sb.state / "rec.jsonl"
        self.add(30, "sound")
        self.check(transcript)
        self.add(130)
        ts = __import__("datetime").datetime.fromtimestamp(self.now - 30).isoformat(timespec="seconds")
        transcript.write_text(json.dumps({"ts": ts, "speaker": "其他人", "track": "system", "text": "好"}) + "\n")
        self.assertEqual(self.check(transcript), 0)
        self.assertGreaterEqual(self.check(transcript, step=200), 120)   # nothing new for 120 s: lost

    def user_line(self, transcript, ago=30):
        ts = __import__("datetime").datetime.fromtimestamp(self.now - ago).isoformat(timespec="seconds")
        transcript.write_text(json.dumps({"ts": ts, "speaker": "我", "track": "voice", "text": "接下來看第二頁"}) + "\n")

    def overload(self, ago):
        log = self.sb.home / ".minutes" / "logs" / "minutes.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        at = __import__("datetime").datetime.fromtimestamp(self.now - ago).astimezone().isoformat()
        log.write_text('{"level":"warn","message":"audio input overload: possible audio gaps","ts":"%s"}\n' % at)

    def test_the_user_presenting_to_a_quiet_call_is_no_fault_unless_minutes_overloaded(self):
        # Others muted while the user presents: the call stem is quiet, nothing is lost. Every lost capture seen
        # (2026-11-24/25) came with Minutes' audio input overload warnings.
        transcript = self.sb.state / "rec.jsonl"
        self.add(30, "sound")
        self.check(transcript)
        self.add(130)
        self.user_line(transcript)
        self.assertEqual(self.check(transcript), 0)
        self.overload(ago=5)                                               # during this call
        self.assertGreaterEqual(self.check(transcript), 120)

    def test_a_call_never_heard_is_lost_after_minutes_overloaded(self):
        # 2026-11-25: the call's audio never reached Minutes from the very start, with overloads in its first half
        # minute. Presenting to a call whose others are muted from the start shows the same silence, no overload.
        transcript = self.sb.state / "rec.jsonl"
        self.add(130)
        self.user_line(transcript)
        self.assertEqual(self.check(transcript, call_on=lambda: True), 0)  # presenting, no overload: no fault
        self.overload(ago=5)                                               # during this call
        self.assertEqual(self.check(transcript), 0)                        # no call going on: nothing lost
        self.assertGreaterEqual(self.check(transcript, call_on=lambda: True), 120)   # a call app or a web call
        self.assertEqual(self.check(transcript, call_on=lambda: False), 0)

    def test_an_overload_before_this_call_does_not_count(self):
        transcript = self.sb.state / "rec.jsonl"
        self.overload(ago=30)                                              # 30 s before this call began
        self.add(130)
        self.user_line(transcript)
        self.assertEqual(self.check(transcript, call_on=lambda: True), 0)

    def test_alone_in_a_call_waiting_for_the_others_is_no_fault(self):
        transcript = self.sb.state / "rec.jsonl"
        transcript.write_text("")
        self.add(130)
        self.assertEqual(self.check(transcript, call_on=lambda: True), 0)
        self.overload(ago=5)                                               # 2026-11-25: overloads from the start
        self.assertGreaterEqual(self.check(transcript, call_on=lambda: True), 120)

    def test_minutes_overload_is_read_from_its_log(self):
        ap = self.ap
        log = self.sb.home / ".minutes" / "logs" / "minutes.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        self.assertFalse(ap.minutes_overloaded())                          # no log
        at = __import__("datetime").datetime.fromtimestamp(1000.0).astimezone().isoformat()
        log.write_text('{"level":"info","message":"started","ts":"%s"}\n' % at
                       + '{"level":"warn","message":"audio input overload: possible audio gaps","step":'
                       '"audio_input_overload","ts":"%s","xruns":2}\n' % at)
        self.assertTrue(ap.minutes_overloaded(now=1030.0))
        self.assertFalse(ap.minutes_overloaded(now=1000.0 + ap.OVERLOAD_SECS + 1))

    def test_no_room_for_now_without_a_voiceprint(self):
        # A room without the user's voiceprint counts the user as someone else.
        ap = self.ap
        ap.MODE.start("call")
        self.assertFalse(self.watch.fall_back())
        self.assertEqual(ap.MODE.now, "call")
        vp = self.sb.home / ".config" / "meeting-copilot" / "voiceprint.json"
        vp.parent.mkdir(parents=True, exist_ok=True)
        vp.write_text("{}")
        self.assertTrue(self.watch.fall_back())
        self.assertEqual(ap.MODE.now, "room")
        self.watch.sound_reads = 1
        self.assertFalse(self.watch.back())                                # one read back is not back
        self.assertFalse(self.watch.back())                                # nor the same read again
        self.watch.sound_reads = 3
        self.assertTrue(self.watch.back())                                 # three reads in a row
        self.assertEqual(ap.MODE.now, "call")
        self.assertFalse(self.watch.quiet)                                 # alerts on the switches so far
        for _ in range(ap.CallAudioWatch.MAX_BACKS):                       # a capture that keeps breaking
            self.watch.fall_back()
            self.watch.back()
        self.assertTrue(self.watch.quiet)                                  # no alert on the last back, nor after
        self.assertEqual(ap.MODE.now, "room")                              # no more quick flips
        self.assertFalse(self.watch.back())
        self.watch.sound_reads = ap.CallAudioWatch.LONG_BACK_READS
        self.assertTrue(self.watch.back())                                 # back for good: call mode again
        self.assertEqual(ap.MODE.now, "call")

    def test_only_a_browser_holding_webrtc_is_a_web_call(self):
        # Discord, Slack and other apps on Chromium hold the same assertion: they must not keep a recording going.
        ap = self.ap
        saved = ap.run
        line = '   pid 1({}): [0x1] 00:01:00 NoIdleSleepAssertion named: "WebRTC has active PeerConnections"'
        try:
            for owner, expected in (("Google Chrome", True), ("Microsoft Edge Helper", True), ("Vivaldi", True),
                                    ("Arc", True), ("Dia", True), ("Discord", False), ("Slack", False),
                                    ("Dialpad", False), ("Arcade", False)):    # whole names, not their letters
                ap.run = lambda *a, **k: type("R", (), {"returncode": 0, "stdout": line.format(owner)})()
                self.assertEqual(ap.browser_call(browsers_only=True), expected, owner)   # keeps a muted call going
                self.assertTrue(ap.browser_call(), owner)                  # a call all the same (mode, lost audio)
            ap.run = lambda *a, **k: None                                  # pmset timed out (a busy Mac)
            self.assertIsNone(ap.browser_call(browsers_only=True))         # unknown: the auto stop waits
        finally:
            ap.run = saved

    def test_each_restart_waits_longer(self):
        ap = self.ap
        self.watch.restarted(1000.0)
        self.assertEqual((self.watch.restarts, self.watch.next_try), (1, 1000.0 + ap.CALL_AUDIO_LOST_SECS))
        self.watch.restarted(2000.0)
        self.assertEqual(self.watch.next_try, 2000.0 + 2 * ap.CALL_AUDIO_LOST_SECS)
        self.watch.end_call()
        self.assertEqual((self.watch.restarts, self.watch.next_try), (0, 0.0))

    def test_isolated_spikes_are_not_sound(self):
        # A broken capture can deliver ~16 isolated 2 ms spikes a second (6-10 % non-zero samples), which kept
        # the old check quiet for two extra minutes.
        self.add(30, "sound")
        self.check()
        spike = os.urandom(64)                                 # 32 samples: 2 ms
        second = (spike + b"\0" * (1000 * 2 - 64)) * 16      # 16 spikes in 16000 samples
        with open(self.system, "ab") as f:
            f.write(second * 125)
        with open(self.voice, "ab") as f:
            f.write(bytes(b | 1 for b in os.urandom(125 * 16000 * 2)))
        self.assertGreaterEqual(self.check(), 120)

    def test_a_paused_recording_is_not_lost(self):
        # A paused recording: both stems all zeros for minutes at a time, then they come back by themselves.
        self.add(30, "sound")
        self.check()
        self.add(130, mic="zero")
        self.assertEqual(self.check(), 0)

    def test_reads_at_most_every_ten_seconds(self):
        self.add(30, "sound")
        self.check()
        self.add(130)
        self.assertEqual(self.check(step=5), 0)                # too soon: not even read
        self.assertGreaterEqual(self.check(step=5), 120)

    def test_a_restarted_recording_keeps_what_the_call_showed(self):
        # The restart did not help: the new (all-zero) recording is still noticed. A new call starts over.
        self.add(30, "sound")
        self.check()
        self.add(130)
        self.assertGreaterEqual(self.check(), 120)
        self.sb.stems(True)                                    # Minutes started a new recording
        self.add(60)
        self.assertEqual(self.check(), 0)
        self.add(70)
        self.assertGreaterEqual(self.check(), 120)
        self.watch.end_call()
        self.sb.stems(True)
        self.add(200)
        self.assertEqual(self.check(), 0)

    def test_off_and_missing_or_odd_files(self):
        self.add(30, "sound")
        self.add(130)
        self.ap.CALL_AUDIO_LOST_SECS = 0
        self.assertEqual(self.check(), 0)
        self.ap.CALL_AUDIO_LOST_SECS = 120
        self.system.unlink()
        self.assertEqual(self.check(), 0)
        self.system.write_bytes(b"not a wav file at all, but long enough to have a header....")
        self.assertEqual(self.check(), 0)
        self.voice.write_bytes(b"not a wav file at all, but long enough to have a header....")
        self.assertEqual(self.check(), 0)


class RestartedRecording(Base):
    def test_the_notes_go_on_in_the_same_file(self):
        ap = self.ap
        cp = ap.Copilot()
        first_epoch, later_epoch = 1_650_001_200, 1_650_002_400               # made-up recordings, 20 min apart
        last_line = datetime.fromtimestamp(first_epoch + 1000)               # the last line before the gap
        first = ap.LIVE_TRANSCRIPTS / f"rec-{first_epoch}.jsonl"
        first.parent.mkdir(parents=True, exist_ok=True)
        first.write_text(json.dumps({"ts": last_line.isoformat(timespec="seconds"), "start": 1.0, "end": 2,
                                     "speaker": "我", "text": "好"}) + "\n")
        cp.reset(f"rec-{first_epoch}", "Chrome 通話")
        cp.already = ["decision: x"]
        cp._save_session()
        notes = cp.notes
        later = ap.LIVE_TRANSCRIPTS / f"rec-{later_epoch}.jsonl"
        ap.minutes_record.mark_part(later, first)
        cp.reset(f"rec-{later_epoch}", "Chrome 通話")
        self.assertEqual(cp.notes, notes)
        self.assertEqual((cp.already, cp.feed_seen, cp.last_line), (["decision: x"], 0, 0))
        gap = datetime.fromtimestamp(later_epoch).strftime("%H:%M")
        self.assertIn(f"⚠️ {last_line:%H:%M}–{gap} 通話聲音中斷，已重新錄音；這段沒有錄到", notes.read_text())
        self.assertIn(f"continues the notes of rec-{first_epoch}", self.sb.log())
        cp.reset("rec-1650004000", "next")                                    # a recording of its own
        self.assertNotEqual(cp.notes, notes)


class MeetingRecordFromOurTranscript(Base):
    START = 1_650_001_200

    def meeting(self, name, start):
        md = self.sb.meetings / name
        md.write_text(f"---\ntitle: t\ntype: meeting\ndate: {datetime.fromtimestamp(start).astimezone().isoformat()}\n"
                      "---\n\n## Summary\n\n- s\n\n## Transcript\n\n[SPEAKER_1 0:00] whisper\n")
        old = time.time() - 60
        os.utime(md, (old, old))
        return md

    def test_the_transcript_is_ours_and_the_summary_is_redone(self):
        ap = self.ap
        live = ap.LIVE_TRANSCRIPTS / f"rec-{self.START}.jsonl"
        live.parent.mkdir(parents=True, exist_ok=True)
        live.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in (
            {"start": 1.2, "speaker": "其他人", "who": "A", "text": "大家好"}, {"start": 64, "speaker": "我", "text": "好"})))
        ap.speakers.speakers_path(live).write_text(json.dumps({"A": {"vector": [1, 0, 0, 0], "count": 3}}))
        ap.speakers.names_path(live).write_text(json.dumps({"A": "Alice"}))
        record = ap.MeetingRecord()
        record.since = time.time() - 120
        ours = self.meeting("2025-01-15-call.md", self.START + 1)
        other = self.meeting("2025-01-15-memo.md", self.START + 900)            # no transcript of ours
        record.poll(processing=True)
        self.assertIn("whisper", ours.read_text())                              # Minutes is still at work
        record.poll(processing=False)
        text = ours.read_text()
        self.assertIn("## Summary\n\n- s", text)
        self.assertTrue(text.endswith("## Transcript\n\n[Alice 0:01] 大家好\n[Alex 1:04] 好\n"), text)
        record.proc.wait(10)
        record.poll(processing=False)
        self.assertIsNone(record.proc)
        self.assertIn(["resummarize", str(ours), "--apply"], [a for _, a in self.sb.calls("minutes")])
        self.assertIn("whisper", other.read_text())
        self.assertEqual(set(ap.MeetingRecord().done), {ours.name, other.name})    # remembered across restarts

    def test_a_fill_is_stopped_when_a_recording_begins(self):
        ap = self.ap
        record = ap.MeetingRecord()
        part = ap.LIVE_TRANSCRIPTS / f"rec-{self.START}.jsonl"
        part.parent.mkdir(parents=True, exist_ok=True)
        part.write_text("")
        md = self.meeting("2025-01-18-call.md", self.START + 1)
        record.proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        record.filling, record.target, record.filling_key = md, md, part.name
        record.filled.add(part.name)
        proc = record.proc
        record.poll(processing=False, recording=True)
        self.assertIsNone(record.proc)
        self.assertIsNotNone(proc.wait(5))                                 # stopped
        self.assertNotIn(part.name, record.filled)                         # looked at again later

    def test_a_fill_that_cannot_start_does_not_hold_the_record_up(self):
        ap = self.ap
        part = ap.LIVE_TRANSCRIPTS / f"rec-{self.START}.jsonl"
        part.parent.mkdir(parents=True, exist_ok=True)
        part.write_text(json.dumps({"start": 1.0, "end": 2, "speaker": "我", "text": "有人嗎"}, ensure_ascii=False) + "\n")
        saved, popen = ap.minutes_record.saved_stem, ap.subprocess.Popen
        ap.minutes_record.saved_stem = lambda meetings, epoch, suffix=".system.wav": self.sb.root / "x.system.wav"

        def broken(args, **kw):
            if any(str(ap.FILL_CALL_GAPS) == str(a) for a in args):
                raise OSError("no such file")
            return popen(args, **kw)
        try:
            record = ap.MeetingRecord()
            record.since = time.time() - 120
            md = self.meeting("2025-01-16-call.md", self.START + 1)
            ap.subprocess.Popen = broken
            record.poll(processing=False)                                  # tried once, then the record
            self.assertEqual(record.filled, {part.name})
            self.assertIn("有人嗎", md.read_text())
        finally:
            ap.minutes_record.saved_stem, ap.subprocess.Popen = saved, popen
            if record.proc:
                record.proc.wait(10)

    def test_a_meeting_in_parts_is_filled_at_once_and_again_for_a_part_added_later(self):
        ap = self.ap
        a, b, c = (ap.LIVE_TRANSCRIPTS / f"rec-{self.START + i * 600}.jsonl" for i in range(3))
        a.parent.mkdir(parents=True, exist_ok=True)
        for t in (a, b, c):
            t.write_text("")
        ap.minutes_record.mark_part(b, a)
        first = self.meeting("2025-01-19-call.md", self.START + 1)
        saved, fill = ap.minutes_record.saved_stem, ap.FILL_CALL_GAPS
        ap.minutes_record.saved_stem = lambda meetings, epoch, suffix=".system.wav": self.sb.root / "x.system.wav"
        ap.FILL_CALL_GAPS = self.sb.root / "noop.py"
        ap.FILL_CALL_GAPS.write_text("import sys\nprint(sys.argv[1])\n")
        try:
            record = ap.MeetingRecord()
            record.since = time.time() - 120
            self.assertTrue(record._fill(first, time.time()))
            self.assertEqual(record.filled, {f"{a.name},{b.name}"})        # both parts, one run
            self.assertEqual(record.target, first)                          # from the first part's file
            record.proc.wait(10)
            record.poll(processing=False)
            self.assertIsNone(record._fill(first, time.time()))             # filled already
            ap.minutes_record.mark_part(c, a)                               # a part added later
            record.proc = None
            self.assertTrue(record._fill(first, time.time()))
            self.assertIn(f"{a.name},{b.name},{c.name}", record.filled)
            record.proc.wait(10)
        finally:
            ap.minutes_record.saved_stem, ap.FILL_CALL_GAPS = saved, fill

    def test_beside_a_recording_the_record_is_written_and_filled_after_it(self):
        # The speech models beside a recording overload Minutes, which then loses the call's audio; the meeting
        # before (back-to-back calls) still gets its record at once.
        ap = self.ap
        live = ap.LIVE_TRANSCRIPTS / f"rec-{self.START}.jsonl"
        live.parent.mkdir(parents=True, exist_ok=True)
        live.write_text(json.dumps({"start": 1.0, "end": 2, "speaker": "我", "text": "有人嗎"}, ensure_ascii=False) + "\n")
        wrote = self.sb.root / "wrote"
        filler = self.sb.root / "fill.py"                    # adds its line once, then takes long (stopped there)
        filler.write_text("import json, pathlib, time\n"
                          f"live = pathlib.Path({str(live)!r})\n"
                          "if '補上的話' not in live.read_text():\n"
                          "    with live.open('a') as f:\n"
                          "        f.write(json.dumps({'start': 5.0, 'end': 7, 'speaker': '其他人', 'track': 'system', "
                          "'text': '補上的話', 'recovered': True}, ensure_ascii=False) + '\\n')\n"
                          f"    pathlib.Path({str(wrote)!r}).touch()\n"
                          "    time.sleep(30)\n")
        saved, fill = ap.minutes_record.saved_stem, ap.FILL_CALL_GAPS
        ap.minutes_record.saved_stem = lambda meetings, epoch, suffix=".system.wav": self.sb.root / "x.system.wav"
        ap.FILL_CALL_GAPS = filler
        record = None
        try:
            record = ap.MeetingRecord()
            record.since = time.time() - 120
            md = self.meeting("2025-01-17-call.md", self.START + 1)
            before = live.stat().st_size
            record.poll(processing=False, recording=True)                 # the record now, without filling
            self.assertIn("有人嗎", md.read_text())
            self.assertIsNone(record.filling)
            self.assertEqual(record.target, md)                            # being resummarized
            record.proc.wait(10)
            record.poll(processing=False, recording=True)
            self.assertIsNone(record.proc)                                 # nothing more while it records
            os.utime(md, (time.time() - 60, time.time() - 60))
            record.poll(processing=False)                                  # the recording ended: the gaps
            self.assertEqual(record.filling, md)
            for _ in range(100):                                           # it added its line, then
                if wrote.exists():
                    break
                time.sleep(0.1)
            self.assertTrue(wrote.exists())
            record.poll(processing=False, recording=True)                  # another recording stopped it
            self.assertIsNone(record.proc)
            self.assertEqual(list(record.deferred.values())[0][1], {live: before})   # the sizes from before
            record.poll(processing=False)                                  # after that one: run again, adds
            self.assertEqual(record.filling, md)                           # nothing this time
            record.proc.wait(10)
            record.poll(processing=False)                                  # the first run's line: written
            self.assertIn("補上的話", md.read_text())
            record.proc.wait(10)
            record.poll(processing=False)
            self.assertEqual(record.deferred, {})
        finally:
            ap.minutes_record.saved_stem, ap.FILL_CALL_GAPS = saved, fill
            if record and record.proc and record.proc.poll() is None:
                record.proc.kill()                                         # a failed check: no process left over
                record.proc.wait()

    def test_the_calls_missed_speech_is_filled_in_before_the_record(self):
        # G-10: the live call stem was silent while the call went on; the stem Minutes saved has it.
        ap = self.ap
        live = ap.LIVE_TRANSCRIPTS / f"rec-{self.START}.jsonl"
        live.parent.mkdir(parents=True, exist_ok=True)
        live.write_text(json.dumps({"start": 1.0, "end": 2, "speaker": "我", "text": "有人嗎"}, ensure_ascii=False) + "\n")
        filler = self.sb.root / "fill.py"                                  # stands for tools/fill_call_gaps.py
        filler.write_text("import json, sys\nassert '--no-record' in sys.argv and '--stems-only' in sys.argv\n"
                          f"open({str(live)!r}, 'a').write(json.dumps({{'start': 5.0, 'end': 7, 'speaker': '其他人', "
                          "'track': 'system', 'text': '補上的話', 'recovered': True}, ensure_ascii=False) + '\\n')\n")
        saved, fill = ap.minutes_record.saved_stem, ap.FILL_CALL_GAPS
        ap.minutes_record.saved_stem = lambda meetings, epoch, suffix=".system.wav": self.sb.root / "x.system.wav"
        ap.FILL_CALL_GAPS = filler
        try:
            record = ap.MeetingRecord()
            record.since = time.time() - 120
            md = self.meeting("2025-01-16-call.md", self.START + 1)
            record.poll(processing=False)                                 # filling first
            self.assertIn("whisper", md.read_text())
            record.proc.wait(10)
            record.poll(processing=False)                                 # then the record, with the filled line
            self.assertIn("補上的話", md.read_text())
            record.proc.wait(10)
            record.poll(processing=False)
            self.assertEqual(record.filled, {live.name})
        finally:
            ap.minutes_record.saved_stem, ap.FILL_CALL_GAPS = saved, fill

    def test_a_restarted_recording_is_one_meeting_record(self):
        # The call's audio was lost and the recording restarted: one meeting must not get two records.
        ap = self.ap
        first, second = self.START, self.START + 1200
        for epoch, rows in ((first, [{"start": 1.0, "end": 2, "speaker": "其他人", "who": "A", "text": "前半"}]),
                            (second, [{"start": 3.0, "end": 4, "speaker": "其他人", "who": "A", "text": "後半"}])):
            t = ap.LIVE_TRANSCRIPTS / f"rec-{epoch}.jsonl"
            t.parent.mkdir(parents=True, exist_ok=True)
            t.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows))
            ap.speakers.speakers_path(t).write_text(json.dumps({"A": {"vector": [1, 0, 0, 0], "count": 3}}))
        later = ap.LIVE_TRANSCRIPTS / f"rec-{second}.jsonl"
        ap.speakers.names_path(later).write_text(json.dumps({"A": "Alice"}))
        ap.minutes_record.mark_part(later, ap.LIVE_TRANSCRIPTS / f"rec-{first}.jsonl")
        record = ap.MeetingRecord()
        record.since = time.time() - 120
        one = self.meeting("2025-01-20-call.md", first + 1)
        ap.LIVE_ASR.path = later                                              # the call goes on
        record.poll(processing=False)
        self.assertIn("whisper", one.read_text())
        self.assertNotIn(one.name, record.done)
        ap.LIVE_ASR.path = None
        record.poll(processing=False)                                         # the second file is not written yet
        self.assertIn("whisper", one.read_text())
        two = self.meeting("2025-01-20-call-2.md", second + 1)
        record.poll(processing=False)
        text = one.read_text()
        self.assertTrue(text.endswith("[Alice 0:01] 前半\n（通話聲音中斷，約 1198 秒沒有錄到）\n[Alice 20:03] 後半\n"), text)
        self.assertFalse(two.exists())
        self.assertTrue((self.sb.meetings / ".parts" / two.name).exists())
        self.assertEqual(ap.MeetingRecord.meeting_of(self.sb.meetings / ".parts" / two.name), one)
        self.assertEqual(ap.MeetingRecord.meeting_of(one), one)
        record.proc.wait(10)
        self.assertIn(["resummarize", str(one), "--apply"], [a for _, a in self.sb.calls("minutes")])
        self.assertTrue({one.name, two.name} <= set(ap.MeetingRecord().done))

    def test_a_part_whose_file_never_comes_is_given_up_on(self):
        ap = self.ap
        first, second = self.START, self.START + 600
        for epoch in (first, second):
            t = ap.LIVE_TRANSCRIPTS / f"rec-{epoch}.jsonl"
            t.parent.mkdir(parents=True, exist_ok=True)
            t.write_text(json.dumps({"start": 1.0, "end": 2, "speaker": "我", "text": "好"}) + "\n")
            os.utime(t, (time.time() - 4000, time.time() - 4000))
        ap.minutes_record.mark_part(ap.LIVE_TRANSCRIPTS / f"rec-{second}.jsonl",
                                    ap.LIVE_TRANSCRIPTS / f"rec-{first}.jsonl")
        record = ap.MeetingRecord()
        record.since = time.time() - 120
        one = self.meeting("2025-01-20-call.md", first)
        record.poll(processing=False)
        self.assertIn("[Alex 0:01] 好\n（通話聲音中斷", one.read_text())

    def test_without_the_first_parts_file_the_earliest_file_stays_the_record(self):
        ap = self.ap
        epochs = (self.START, self.START + 600, self.START + 1200)
        parts = [ap.LIVE_TRANSCRIPTS / f"rec-{e}.jsonl" for e in epochs]
        parts[0].parent.mkdir(parents=True, exist_ok=True)
        for i, t in enumerate(parts):
            t.write_text(json.dumps({"start": 1.0, "end": 2, "speaker": "我", "text": f"第{i}段"},
                                    ensure_ascii=False) + "\n")
            os.utime(t, (time.time() - 4000, time.time() - 4000))
        ap.minutes_record.mark_part(parts[1], parts[0])                    # the first part's file never came
        record = ap.MeetingRecord()
        record.since = time.time() - 120
        one = self.meeting("2025-01-21-call.md", epochs[1])
        record.poll(processing=False)
        record.proc.wait(10)
        record.poll(processing=False)
        ap.minutes_record.mark_part(parts[2], parts[0])                    # a later part
        two = self.meeting("2025-01-21-call-2.md", epochs[2])
        record.poll(processing=False)
        record.proc.wait(10)
        self.assertTrue(one.exists())                                       # still the record
        self.assertIn("第2段", one.read_text())
        self.assertTrue((self.sb.meetings / ".parts" / two.name).exists())

    def test_meeting_files_from_before_are_left_alone(self):
        live = self.ap.LIVE_TRANSCRIPTS / f"rec-{self.START}.jsonl"
        live.parent.mkdir(parents=True, exist_ok=True)
        live.write_text(json.dumps({"start": 1, "speaker": "我", "text": "好"}) + "\n")
        md = self.meeting("2025-01-15-call.md", self.START)
        record = self.ap.MeetingRecord()                                        # started after the file was written
        record.poll(processing=False)
        self.assertIn("whisper", md.read_text())


class MinutesPostMeetingJob(Base):
    """Issue #1: Minutes' job after a recording failed every time (its model was missing) and nobody was told."""

    def job(self, state, job_id, created, error=None):
        j = {"id": job_id, "mode": "meeting", "title": f"Call {job_id}", "state": state, "created_at": created}
        if error:
            j["error"] = error
        return j

    def test_a_failed_job_is_a_problem_until_a_later_one_succeeds(self):
        ap = self.ap
        error = 'Transcription model not found. Expected model file "ggml-small.bin" in ~/.minutes/models.\n\nTo fix ...'
        self.sb.minutes(jobs=[self.job("complete", "j1", "2026-01-15T10:00:00"),
                              self.job("failed", "j2", "2026-01-15T11:00:00", error)])
        jobs = ap.MinutesJobs()
        jobs.poll(False, False)
        self.assertIn('Expected model file "ggml-small.bin"', jobs.problem)
        self.assertIn("Call j2", jobs.problem)
        notes = [n for n in self.sb.notifications() if ap.LANG.t("n_minutes_job_failed") in n[0]]
        self.assertEqual(len(notes), 1)
        jobs.poll(False, True)                                               # processing again, then idle
        self.clock.sleep(31)
        jobs.poll(False, False)
        self.assertEqual(len([n for n in self.sb.notifications() if ap.LANG.t("n_minutes_job_failed") in n[0]]), 1)
        self.assertEqual(ap.MinutesJobs().reported, ["j2"])                  # remembered across restarts
        self.sb.minutes(jobs=[self.job("failed", "j2", "2026-01-15T11:00:00", error),
                              self.job("complete", "j3", "2026-01-15T12:00:00")])
        jobs.poll(False, True)
        self.clock.sleep(31)
        jobs.poll(False, False)
        self.assertIsNone(jobs.problem)

    def test_a_job_still_under_way_is_read_again_until_it_ends(self):
        # A quick recording: no poll saw Minutes processing, and its job was still running at the first look.
        ap = self.ap
        jobs = ap.MinutesJobs()
        self.sb.minutes(jobs=[])
        jobs.poll(False, False)                                              # the look at start
        jobs.poll(True, False)                                               # a recording, then it stops
        self.sb.minutes(jobs=[self.job("running", "j1", "2026-01-15T10:00:00")])
        self.clock.sleep(31)
        jobs.poll(False, False)
        self.assertTrue(jobs.pending)
        self.assertIsNone(jobs.problem)
        self.sb.minutes(jobs=[self.job("failed", "j1", "2026-01-15T10:00:00", "boom")])
        jobs.poll(False, False)                                              # too soon: not asked again yet
        self.assertIsNone(jobs.problem)
        self.clock.sleep(31)
        jobs.poll(False, False)
        self.assertIn("boom", jobs.problem)
        self.assertFalse(jobs.pending)
        self.sb.minutes(jobs=[{"mode": "meeting", "state": "failed", "created_at": "2026-01-15T11:00:00"}])
        jobs.poll(True, False)
        self.clock.sleep(31)
        jobs.poll(False, False)                                              # no id: still reported once
        self.assertEqual(jobs.reported, ["j1", "2026-01-15T11:00:00"])

    def test_jobs_are_read_once_processing_ends_not_while_recording(self):
        ap = self.ap
        self.sb.minutes(jobs=[self.job("failed", "j1", "2026-01-15T10:00:00", "boom")])
        jobs = ap.MinutesJobs()
        jobs.poll(True, False)                                               # recording: not yet
        self.assertIsNone(jobs.problem)
        jobs.poll(False, False)
        self.assertEqual(jobs.problem, ap.LANG.t("n_minutes_job_failed_body", title="Call j1", error="boom"))
        self.sb.minutes(jobs="not a list")
        jobs.poll(False, True)
        self.clock.sleep(31)
        jobs.poll(False, False)                                              # unreadable answer: kept as it was
        self.assertIsNotNone(jobs.problem)
        self.assertTrue(jobs.pending)                                        # and asked again later

    def test_the_model_our_recordings_use_is_fetched_while_idle(self):
        ap = self.ap
        model = self.sb.home / ".minutes" / "models" / "ggml-small.bin"
        self.assertFalse(model.exists())
        jobs = ap.MinutesJobs()
        jobs.poll(True, False)                                               # never during a recording
        self.assertFalse([a for n, a in self.sb.calls("minutes") if a[:1] == ["setup"]])
        jobs.poll(False, False)
        self.assertTrue(self.sb.wait_for(lambda: jobs.download.poll() is not None, 20))
        self.assertIn(["setup", "--model", "small", "--download-only"],
                      [a for n, a in self.sb.calls("minutes") if a[:1] == ["setup"]])
        self.assertTrue(model.exists())
        jobs.poll(False, False)
        self.assertIn("minutes model download ended (exit 0)", self.sb.log())

    def test_a_download_stops_when_a_recording_starts(self):
        ap = self.ap

        class Proc:
            terminated = False

            def poll(self):
                return None

            def terminate(self):
                Proc.terminated = True

        jobs = ap.MinutesJobs()
        jobs.download = Proc()
        jobs.partial = self.sb.home / ".minutes" / "models" / "ggml-small.bin"
        jobs.partial.parent.mkdir(parents=True, exist_ok=True)
        with open(jobs.partial, "wb") as f:
            f.truncate(80_000_000)                                           # big enough to look installed
        jobs.poll(True, False)
        self.assertTrue(Proc.terminated)
        self.assertIsNone(jobs.download)
        self.assertFalse((self.sb.home / ".minutes" / "models" / "ggml-small.bin").exists())
        self.assertIn("minutes model download stopped", self.sb.log())


class RecordOutcomesAtTheEnd(Base):
    """After a meeting the user expects its file in ~/meetings: one that never comes is reported."""

    def setUp(self):
        super().setUp()
        self.out = self.ap.RecordOutcomes()
        self.out.WAIT_SECS, self.out.CHECK_SECS = 100, 0

    def meeting_file(self, started, name="m.md"):
        iso = self.ap.datetime.fromtimestamp(started).astimezone().isoformat()
        (self.sb.meetings / name).write_text(f"---\ntitle: call\ndate: {iso}\n---\n## Transcript\n")

    def missing_notes(self):
        return [n for n in self.sb.notifications() if self.ap.LANG.t("n_meeting_missing") in n[0]]

    def test_a_meeting_with_no_file_is_reported_once_and_cleared_when_it_turns_up_late(self):
        now = self.clock.time()
        self.out.add(now - 600, now, "Weekly")
        self.out.poll(False, False)
        self.assertIsNone(self.out.problem())                            # not yet: within WAIT_SECS
        self.clock.sleep(101)
        self.out.poll(False, False)
        self.assertIn("Weekly", self.out.problem())
        self.out.poll(False, False)
        self.assertEqual(len(self.missing_notes()), 1)
        self.assertEqual(self.ap.RecordOutcomes().missing[0]["title"], "Weekly")   # kept across restarts
        self.meeting_file(now - 600)                                     # Minutes was late, not lost
        self.out.poll(False, False)
        self.assertIsNone(self.out.problem())

    def test_another_meeting_s_file_does_not_count(self):
        now = self.clock.time()
        self.out.add(now - 600, now, "Weekly")
        self.meeting_file(now - 86400, "yesterday.md")                   # touched now, but another meeting's
        self.clock.sleep(101)
        self.out.poll(False, False)
        self.assertIn("Weekly", self.out.problem())

    def test_it_waits_while_minutes_is_busy_and_a_short_recording_is_not_followed(self):
        now = self.clock.time()
        self.out.add(now - 30, now, "Oops")                              # under MIN_SECS
        self.out.add(now - 600, now, "Weekly")
        self.clock.sleep(101)
        self.ap.MINUTES_JOBS.busy = True                                 # its job is queued behind another
        self.out.poll(False, False)
        self.out.poll(True, False)
        self.assertIsNone(self.out.problem())
        self.ap.MINUTES_JOBS.busy = False
        self.out.poll(False, False)
        self.assertIn("Weekly", self.out.problem())
        self.assertEqual([m["title"] for m in self.out.missing], ["Weekly"])

    def test_a_failed_job_already_told_is_not_told_twice(self):
        now = self.clock.time()
        self.ap.MINUTES_JOBS.problem = self.ap.LANG.t("n_minutes_job_failed_body", title="Weekly", error="x")
        self.out.add(now - 600, now, "Weekly")
        self.clock.sleep(101)
        self.out.poll(False, False)
        self.assertEqual(self.missing_notes(), [])
        self.assertIn("Weekly", self.out.problem())                      # still shown
        self.ap.MINUTES_JOBS.problem = None

    def test_a_recording_that_went_on_after_all_is_withdrawn(self):
        now = self.clock.time()
        self.out.add(now - 600, now - 300, "Earlier")
        self.out.add(now - 200, now, "Weekly")                           # Minutes' status was off for a while
        self.out.withdraw(now - 200, now)
        self.assertEqual([m["title"] for m in self.ap.RecordOutcomes().waiting], ["Earlier"])

    def test_the_closest_meeting_file_is_the_recording_s_own(self):
        # Two files within MATCH_SECS of the start (a recording right after a short one): the closer start is its own,
        # whatever order the folder lists them in.
        now = self.clock.time()
        near, far = self.sb.meetings / "near.md", self.sb.meetings / "far.md"
        self.ap.scan_meeting_files = lambda: [(now - 600 + 20, far), (now - 600 + 1, near)]
        self.assertEqual(self.out.find(now - 600), near)
        self.assertIsNone(self.out.find(now - 6000))

    def test_a_file_that_turned_up_since_the_last_scan_is_not_reported_missing(self):
        # The meeting-done notice read the folder a moment before the file came: the outcome check reads it again.
        self.out.CHECK_SECS = 30
        now = self.clock.time()
        self.out.add(now - 600, now - 200, "Weekly")                     # past WAIT_SECS already
        self.assertIsNone(self.out.find(now - 600))                      # main()'s lookup: no file yet
        self.clock.sleep(5)
        self.meeting_file(now - 600)
        self.out.poll(False, False)
        self.assertEqual(self.missing_notes(), [])
        self.assertIsNone(self.out.problem())
        self.assertEqual(self.out.waiting, [])


class RecordingIdentity(Base):
    """What tells Minutes' recording now from the one seen before (G-04)."""

    def test_minutes_start_decides_and_the_pid_is_a_hint(self):
        match = self.ap.recording_match
        old = {"start": 1000.0, "pid": 1, "longest": 600}
        self.assertTrue(match(old, 1002.0, 2))                                   # jitter; recorder started again
        self.assertFalse(match(old, 1600.0, 2))                                  # a new start and a new pid
        self.assertTrue(match(old, 1600.0, 1))                                   # same pid, no gap: counted anew
        self.assertTrue(match(old, 990.0, None))
        self.assertTrue(match(old, 1600.0, 1, gap=True))                         # same pid after a gap: anew
        self.assertTrue(match(old, 990.0, 1, gap=True))
        self.assertFalse(match(old, 1600.0, None, gap=True))                     # a gap and no pid to tell
        young = {"start": 1000.0, "pid": 1, "longest": 3}
        self.assertTrue(match(young, 1012.0, None, gap=True))                    # counted from its first frame
        self.assertFalse(match(young, 1012.0, 2, gap=True))                      # ...not with another recorder
        self.assertFalse(match(young, 990.0, None, gap=True))
        self.assertTrue(match({"pid": 1}, None, 1, gap=True))                    # no start known: the pid
        self.assertFalse(match({"pid": 1}, None, 2, gap=True))
        self.assertIsNone(match({"pid": 1}, None, 2))                            # ...a new pid alone: can't tell
        self.assertIsNone(match({}, 1000.0, 1))                                  # nothing known: can't tell
        self.assertTrue(match(old, 1008.0, None, slack=6.0, gap=True))           # a slow status call: its slack
        self.assertFalse(match(old, 1008.0, None, gap=True))

    def test_after_a_gap_a_later_start_is_the_same_recording_only_where_it_can_be(self):
        match = self.ap.recording_match
        young = {"start": 1000.0, "pid": 1, "longest": 3}
        self.assertTrue(match(young, 1000.0 + self.ap.EARLY_SECS, None, gap=True))    # counted from its first frame
        self.assertFalse(match(young, 1100.0, None, gap=True))                   # too late for that: another one
        old = {"start": 1000.0, "pid": 1, "longest": 600}
        self.assertTrue(match(old, 1590.0, 1, gap=True))                         # same recorder, counted anew
        self.assertFalse(match(old, 1700.0, 1, gap=True))                        # began after it was last seen
        self.assertTrue(match(old, 1700.0, 1))                                   # ...no gap: counted anew

    def test_minutes_start_comes_from_its_duration_when_the_status_returned(self):
        start = self.ap.minutes_start
        self.assertEqual(start({"recording": True, "duration_secs": 30.5}, 1000.0), (969.5, 0.0))
        # Asked at 1000, answered at 1007 (a slow Minutes): counted from the answer, off by up to 7 s.
        slow = {"recording": True, "duration_secs": 30.5, "_asked_at": 1000.0, "_read_at": 1007.0}
        self.assertEqual(start(slow, 990.0), (976.5, 7.0))
        self.assertEqual(start({"recording": True, "duration_secs": None}, 1000.0), (None, 0.0))
        self.assertEqual(start({"recording": False, "duration_secs": 3}, 1000.0), (None, 0.0))


class RecordingTrackerRules(Base):
    """RecordingTracker on its own: Minutes' status, look after look (G-04)."""

    def setUp(self):
        super().setUp()
        self.t = self.ap.RecordingTracker()

    @staticmethod
    def st(start=None, now=0.0, pid=4242):
        if start is None:
            return {"recording": False, "pid": None, "duration_secs": None}
        return {"recording": True, "pid": pid, "duration_secs": now - start}

    def ours_for_a_while(self, start=100.0, until=200.0):
        self.t.started(start)
        for now in range(int(start) + 2, int(until), 2):
            self.assertEqual(self.t.look(self.st(start, now), now).state, "ours")

    def test_a_flap_is_unknown_and_three_looks_end_it(self):
        self.ours_for_a_while()
        for now in (202, 204):
            seen = self.t.look(self.st(), now)
            self.assertEqual((seen.state, seen.flap), ("unknown", True))
        self.assertEqual(self.t.look(self.st(100.0, 206), 206).state, "ours")    # back: nothing ended
        for now in (208, 210):
            self.t.look(self.st(), now)
        seen = self.t.look(self.st(), 212)
        self.assertEqual((seen.state, seen.ended, seen.followed), ("none", "ours", True))

    def test_the_same_start_after_a_gap_is_taken_back_even_with_a_new_recorder(self):
        self.ours_for_a_while()
        for now in (202, 204, 206):
            self.t.look(self.st(), now)
        self.t.keep({"title": "Zoom"}, 206)
        seen = self.t.look(self.st(100.0, 230, pid=7777), 230)
        self.assertEqual((seen.state, seen.back), ("ours", {"title": "Zoom"}))
        self.assertEqual(self.t.id["pid"], 7777)

    def test_a_new_start_after_a_gap_is_another_recording(self):
        self.ours_for_a_while()
        for now in (202, 204, 206):
            self.t.look(self.st(), now)
        self.t.keep({"title": "Zoom"}, 206)
        seen = self.t.look(self.st(228.0, 230, pid=9000), 230)
        self.assertEqual((seen.state, seen.new, seen.finalize, seen.start), ("foreign", True, True, 228.0))
        self.assertIsNone(self.t.gone)

    def test_a_start_that_jumps_is_another_recording_only_on_evidence(self):
        self.t.started(100.0)
        self.t.look(self.st(100.0, 102), 102)
        self.assertEqual(self.t.look(self.st(112.0, 120), 120).state, "ours")     # counted from its first frame
        self.assertEqual(self.t.id["start"], 112.0)
        self.assertEqual(self.t.look(self.st(112.0, 150), 150).state, "ours")
        self.assertEqual(self.t.look(self.st(135.0, 160), 160).state, "ours")     # the same pid, no gap: anew
        self.assertEqual(self.t.id["start"], 135.0)
        seen = self.t.look(self.st(170.0, 180, pid=9000), 180)                    # a new pid too: a restart
        self.assertEqual((seen.ended, seen.replaced, seen.state, seen.new), ("ours", True, "foreign", True))

    def test_after_a_flap_a_new_start_is_another_recording_only_with_a_new_pid(self):
        self.ours_for_a_while()
        self.assertTrue(self.t.look(self.st(), 202).flap)
        seen = self.t.look(self.st(160.0, 204), 204)                              # the Mac asleep, a device: anew
        self.assertEqual((seen.ended, seen.state), (None, "ours"))
        self.assertEqual(self.t.id["start"], 160.0)
        self.assertTrue(self.t.look(self.st(), 206).flap)
        seen = self.t.look(self.st(205.0, 208, pid=9000), 208)                    # stopped and started again
        self.assertEqual((seen.ended, seen.state), ("ours", "foreign"))

    def test_a_recording_seen_in_the_grace_window_is_followed(self):
        self.t.started(100.0)
        self.assertEqual(self.t.look(self.st(), 102).state, "ours")              # status lags: no stop
        seen = self.t.look(self.st(100.5, 104), 104)
        self.assertTrue(seen.first_start)
        for now in (120, 122):
            self.t.look(self.st(), now)
        seen = self.t.look(self.st(), 124)
        self.assertEqual((seen.ended, seen.followed), ("ours", True))

    def test_a_recording_reported_from_before_our_start_is_not_learnt(self):
        self.t.started(100.0)
        self.t.look(self.st(40.0, 102), 102)                                      # the one before, still reported
        self.assertNotIn("start", self.t.id)

    def test_the_auto_flag_s_recording_never_seen_ends_unseen(self):
        t = self.ap.RecordingTracker(ours=True)
        for now in (2, 4):
            self.assertEqual(t.look(self.st(), now).state, "unknown")
        seen = t.look(self.st(), 6)
        self.assertEqual((seen.ended, seen.followed), ("ours", False))

    def test_a_stop_pressed_in_a_gap_is_dropped_with_the_window(self):
        self.ours_for_a_while()
        for now in (202, 204, 206):
            self.t.look(self.st(), now)
        self.t.keep({"title": "Zoom"}, 206)
        self.assertTrue(self.t.want_stop())
        seen = self.t.look(self.st(), 206 + self.ap.TAKE_BACK_SECS + 2)           # the window is over
        self.assertIsNone(self.t.gone)
        self.assertEqual(seen.stop_dropped, "Zoom")                               # told: nothing was stopped
        seen = self.t.look(self.st(100.0, 400), 400)
        self.assertEqual((seen.state, seen.stop), ("foreign", False))            # never a later recording

    def gone_for_a_while(self):
        self.ours_for_a_while()
        for now in (202, 204, 206):
            self.t.look(self.st(), now)
        self.t.keep({"title": "Zoom"}, 206)

    def test_a_new_recording_over_ours_waits_for_minutes_to_say_not_recording_a_few_times(self):
        self.gone_for_a_while()
        self.assertFalse(self.t.quiet_since_gone())
        self.t.look(self.st(), 208)
        self.assertFalse(self.t.quiet_since_gone({"recording": False}))          # two in a row: may be a flap
        self.assertTrue(self.t.quiet_since_gone({"recording": False}))           # three
        self.t.look({}, 210)                                                     # no answer: start again
        self.assertFalse(self.t.quiet_since_gone())
        for now in (212, 214):
            self.t.look(self.st(), now)
        self.assertFalse(self.t.quiet_since_gone({"recording": True, "pid": 1, "duration_secs": 9}))
        self.assertFalse(self.t.quiet_since_gone({}))
        self.assertTrue(self.ap.RecordingTracker().quiet_since_gone({"recording": True}))   # nothing kept

    def test_a_stop_pressed_in_a_gap_and_another_recording_is_told_not_carried_out(self):
        self.gone_for_a_while()
        self.assertTrue(self.t.want_stop())
        seen = self.t.look(self.st(228.0, 230, pid=9000), 230)                    # another recording
        self.assertEqual((seen.state, seen.stop, seen.stop_dropped), ("foreign", False, "Zoom"))

    def test_a_stop_pressed_in_a_gap_and_a_recording_of_ours_started_is_told_not_carried_out(self):
        self.gone_for_a_while()
        self.assertTrue(self.t.want_stop())
        self.assertEqual(self.t.started(230), "Zoom")
        self.gone_for_a_while()
        self.assertIsNone(self.t.started(400))                                   # no stop pressed: nothing to tell

    def test_the_recording_s_first_start_is_kept_when_counted_anew(self):
        self.t.started(100.0)
        self.t.look(self.st(100.0, 102), 102)
        self.t.look(self.st(100.0, 150), 150)
        self.t.look(self.st(130.0, 160), 160)                                     # counted anew (the Mac asleep)
        self.assertEqual((self.t.id["start"], self.t.id["first_start"]), (130.0, 100.0))
        for now in (162, 164):
            self.t.look(self.st(), now)
        seen = self.t.look(self.st(), 166)
        self.assertEqual((seen.ended, seen.ended_start), ("ours", 100.0))        # its meeting file's start

    def test_a_recording_kept_before_it_was_known_is_taken_back_by_when_we_started_it(self):
        for began, state in ((100.5, "ours"), (125.0, "ours"), (50.0, "foreign"), (140.0, "foreign")):
            self.t = self.ap.RecordingTracker()
            self.t.started(100.0)
            for now in (116, 118, 120):                                         # status lagged past the grace
                self.t.look(self.st(), now)
            self.t.keep({"title": "Zoom"}, 120)
            self.assertEqual(self.t.gone["id"], {})
            seen = self.t.look(self.st(began, 125), 125)
            self.assertEqual(seen.state, state, began)            # one from before ours, or the user's since: not it
        self.t = self.ap.RecordingTracker()
        self.t.started(100.0)
        for now in (116, 118, 120):
            self.t.look(self.st(), now)
        self.t.keep({"title": "Zoom"}, 120)
        seen = self.t.look({"recording": True, "pid": 7, "duration_secs": None}, 125)
        self.assertEqual(seen.state, "foreign")                                  # no start to tell by: not it

    def test_the_window_running_out_is_told(self):
        self.gone_for_a_while()
        self.assertFalse(self.t.look(self.st(), 208).expired)
        seen = self.t.look(self.st(300.0, 206 + self.ap.TAKE_BACK_SECS), 206 + self.ap.TAKE_BACK_SECS)
        self.assertEqual((seen.expired, seen.state, seen.finalize), (True, "foreign", False))

    def test_minutes_start_of_a_recording_started_there(self):
        seen = self.t.look(self.st(55.0, 100), 100)
        self.assertEqual((seen.state, seen.new, seen.start), ("foreign", True, 55.0))



class RoomModeInTheEngine(Base):
    """claude-meeting/claude-meeting#6: what the engine does differently while the microphone is the room."""

    def test_the_mode_goes_next_to_the_recording_s_own_transcript_only(self):
        ap = self.ap
        live = self.sb.state / "live"
        live.mkdir(parents=True, exist_ok=True)
        ap.LIVE_ASR.session, ap.LIVE_ASR.path = "rec-1", live / "rec-1.jsonl"   # the previous recording
        ap.MODE.start("room")
        ap.MODE.set("call", by_user=True)                                 # before the new transcript exists
        self.assertFalse((live / "rec-1.mode").exists())                  # the previous one is left alone
        ap.LIVE_ASR.session, ap.LIVE_ASR.path = "rec-2", live / "rec-2.jsonl"
        ap.MODE.attach("rec-2", ap.LIVE_ASR.path)
        self.assertEqual((live / "rec-2.mode").read_text(), "call\nuser\n")
        self.assertFalse(ap.MODE.set("call", by_user=True))
        self.assertTrue(ap.MODE.set("room", by_user=False))
        self.assertEqual((live / "rec-2.mode").read_text(), "room\n")
        self.assertFalse(ap.MODE.set("party", by_user=True))
        ap.MODE.start("party")                                            # unknown: a call
        self.assertEqual(ap.MODE.now, "call")

    def test_an_engine_restarted_during_a_recording_keeps_its_mode(self):
        ap = self.ap
        live = self.sb.state / "live"
        live.mkdir(parents=True, exist_ok=True)
        (live / "rec-3.mode").write_text("room\nuser\n")                 # written before the restart
        ap.MODE.start("call", file_wins=True)                             # the restarted engine's first guess
        ap.MODE.attach("rec-3", live / "rec-3.jsonl")
        self.assertEqual((ap.MODE.now, ap.MODE.by_user), ("room", True))
        self.assertTrue(ap.MODE.room_kept)                                # still goes on when a call ends
        fresh = ap.RecordingMode()                                        # a recording it took up as its own
        fresh.attach("rec-3", live / "rec-3.jsonl")
        self.assertEqual((fresh.now, fresh.by_user), ("room", True))
        (live / "rec-7.mode").write_bytes(b"\xff\xfe")                     # not text: written anew, no crash
        ap.LIVE_ASR.session, ap.LIVE_ASR.path = "rec-7", live / "rec-7.jsonl"
        ap.MODE.start("call", file_wins=True)
        ap.MODE.attach("rec-7", ap.LIVE_ASR.path)
        self.assertEqual((live / "rec-7.mode").read_text(), "call\n")
        self.assertEqual((live / "rec-3.mode").read_text(), "room\nuser\n")

    def test_a_switch_in_the_app_before_the_restarted_engine_finds_the_transcript_wins(self):
        ap = self.ap
        live = self.sb.state / "live"
        live.mkdir(parents=True, exist_ok=True)
        (live / "rec-4.mode").write_text("call\n")                       # written before the restart
        ap.MODE.start("call")
        ap.LIVE_ASR.session, ap.LIVE_ASR.path = None, None                # not found again yet
        ap.MODE.set("room", by_user=True)
        ap.LIVE_ASR.session, ap.LIVE_ASR.path = "rec-4", live / "rec-4.jsonl"
        ap.MODE.attach("rec-4", ap.LIVE_ASR.path)
        self.assertEqual((ap.MODE.now, ap.MODE.by_user), ("room", True))
        self.assertEqual((live / "rec-4.mode").read_text(), "room\nuser\n")

    def test_a_recording_that_began_elsewhere_leaves_the_previous_one_alone(self):
        # What is recording may still be the previous recording (a stop Minutes still reports, its stem not yet
        # replaced, its transcriber finishing): the new mode, or a switch in the app, is never written into it.
        ap = self.ap
        live = self.sb.state / "live"
        live.mkdir(parents=True, exist_ok=True)
        ap.MODE.start("room", by_user=True)
        ap.LIVE_ASR.session, ap.LIVE_ASR.path = "rec-5", live / "rec-5.jsonl"
        ap.MODE.attach("rec-5", ap.LIVE_ASR.path)
        ap.MODE.start("call", file_wins=True)
        self.assertEqual((ap.MODE.now, ap.MODE.by_user), ("call", False))         # shown, and used, at once
        ap.MODE.set("room", by_user=True)
        self.assertEqual((live / "rec-5.mode").read_text(), "room\nuser\n")       # untouched
        ap.LIVE_ASR.session, ap.LIVE_ASR.path = "rec-6", live / "rec-6.jsonl"
        ap.MODE.attach("rec-6", ap.LIVE_ASR.path)
        self.assertEqual((live / "rec-6.mode").read_text(), "room\nuser\n")
        ap.MODE.start("call")                                             # the next one: no choice carried over
        self.assertEqual((ap.MODE.now, ap.MODE.by_user), ("call", False))

    def test_the_manual_choice(self):
        ap = self.ap
        self.assertEqual(ap.RecordingMode.for_manual_start([]), ("call", False))     # no voiceprint: a call
        vp = self.sb.home / ".config" / "meeting-copilot" / "voiceprint.json"
        vp.parent.mkdir(parents=True, exist_ok=True)
        vp.write_text("{}")
        self.assertEqual(ap.RecordingMode.for_manual_start([]), ("room", False))
        self.assertEqual(ap.RecordingMode.for_manual_start(["us.zoom.xos"]), ("call", False))
        self.sb.flag("browser-call")                                       # muted in a web call
        self.assertEqual(ap.RecordingMode.for_manual_start([]), ("call", False))
        self.sb.flag("browser-call", False)
        ap.CFG["autopilot"]["manual_mode"] = "room"
        try:
            self.assertEqual(ap.RecordingMode.for_manual_start(["us.zoom.xos"]), ("room", True))   # the user's
        finally:
            ap.CFG["autopilot"]["manual_mode"] = "auto"

    def test_in_a_room_the_call_s_audio_is_read_on(self):
        # So that a switch to a call does not read a whole room meeting's backlog at once.
        ap = self.ap
        reads = []
        watch = ap.CallAudioWatch()
        watch.call.read = watch.mic.read = lambda secs: reads.append(secs) or []
        ap.MODE.now = "room"
        try:
            self.assertEqual(watch.silent_secs(10_000), 0)
        finally:
            ap.MODE.now = "call"
        self.assertEqual(len(reads), 2)

    def test_the_screen_names_no_one_in_a_room(self):
        ap = self.ap
        ap.LIVE_ASR.session, ap.LIVE_ASR.path = "rec-1", self.sb.state / "rec-1.jsonl"
        ap.SCREEN_CAP.session, ap.SCREEN_CAP.out_dir = "rec-1", self.sb.state
        namer = ap.ScreenNamer()
        ap.MODE.now, saved, ap.NAME_FROM_SCREEN = "room", ap.NAME_FROM_SCREEN, True     # only the room stops it
        try:
            namer.poll(None)
            self.assertIsNone(namer.thread)
        finally:
            ap.MODE.now, ap.NAME_FROM_SCREEN = "call", saved


if __name__ == "__main__":
    unittest.main()
