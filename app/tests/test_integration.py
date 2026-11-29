"""Integration tests: the real autopilot main loop, in this process, against the fake Minutes, Claude,
mic-users, launchctl and osascript in tests/fakes/bin. Time is a fake clock, so waiting periods pass
instantly; the fake transcriber and Claude are real child processes.

    cd app && asr-venv/bin/python -m unittest tests.test_integration -v
"""
import json
import os
import re
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import FakeClock, Sandbox  # noqa: E402


class AutoRecordingFlow(unittest.TestCase):
    """A call starts, is recorded, transcribed live, analysed, and ends."""

    @classmethod
    def setUpClass(cls):
        cls.sb = Sandbox(start_after=4, stop_after=6, tick_secs=5)
        cls.sb.transcript_fixture("live-transcript-zh.jsonl")
        cls.sb.tick_result()
        os.environ["MC_FAKE_TRANSCRIBER_INTERVAL"] = "0.005"
        cls.clock = FakeClock()
        cls.ap = cls.sb.import_autopilot(cls.clock)
        cls.ap.POLL_SECS = 1
        # A call app takes the microphone; the loop should start a recording after start_after_secs.
        cls.sb.mic_users("us.zoom.xos")
        cls.sb.run_main(cls.ap, loops=40, clock=cls.clock)
        cls.sb.wait_for(lambda: "其他人" in cls.sb.notes() and "Alex 你覺得" in cls.sb.notes(), timeout=15)
        cls.sb.wait_for(lambda: "## " in cls.sb.notes() and "📌" in cls.sb.notes() or "決定" in cls.sb.notes(), timeout=15)

    @classmethod
    def tearDownClass(cls):
        cls.sb.cleanup()

    def test_recording_was_started_through_minutes(self):
        records = [a for n, a in self.sb.calls("minutes") if a and a[0] == "record"]
        self.assertEqual(len(records), 1, self.sb.calls("minutes"))
        self.assertIn("--call", records[0])
        self.assertTrue(self.sb.status()["recording"])
        self.assertTrue(self.sb.status()["auto"])
        self.assertEqual(self.sb.status()["title"].split()[0], "Zoom")          # app label from the bundle id
        self.assertTrue((self.sb.state / "auto-recording").exists())

    def test_live_transcript_streams_into_the_notes(self):
        notes = self.sb.notes()
        self.assertIn("我｜好，我這邊先報告後端的部分。", notes)
        self.assertIn("其他人 A｜大家好", notes)                        # speakers are lettered until named
        self.assertRegex(notes, r"^# .*Zoom", msg=notes[:200])
        self.assertEqual(Path(self.sb.status()["notes"]).resolve(), (self.sb.meetings / "live" / "current.md").resolve())

    def test_live_transcriber_was_started_once_for_the_session(self):
        starts = [a for n, a in self.sb.calls("live_transcriber")]
        self.assertEqual(len(starts), 1, starts)
        self.assertTrue(starts[0][1].endswith(".jsonl"))
        self.assertRegex(Path(starts[0][1]).name, r"^rec-\d+\.jsonl$")

    def test_periodic_analysis_wrote_items_and_answers(self):
        notes = self.sb.notes()
        self.assertIn("排程功能下週二上線", notes)                      # a decision from the fake tick result
        self.assertIn("- 💡 **什麼是 WebSocket**", notes)
        self.assertIn("\n  - 由 HTTP 升級而來", notes)                   # multi-line answers stay indented
        ticks = [c for c in self.sb.claude_calls() if "--input-format" in c["args"]]
        self.assertGreaterEqual(len(ticks), 1)
        self.assertIn("Alex", ticks[0]["prompt"])                        # the user's name goes into the prompt

    def test_notifications_went_out(self):
        kinds = [n[0] for n in self.sb.notifications()]
        self.assertTrue(any("開始錄音" in k or "錄音" in k for k in kinds), kinds)

    def test_stop_when_the_call_ends(self):
        self.sb.mic_users()                                              # everyone hung up
        self.sb.run_main(self.ap, loops=30, clock=self.clock)
        stops = [a for n, a in self.sb.calls("minutes") if a and a[0] == "stop"]
        self.assertEqual(len(stops), 1, self.sb.calls("minutes"))
        self.assertFalse(self.sb.status()["recording"])
        self.assertFalse((self.sb.state / "auto-recording").exists())
        self.assertTrue(self.sb.wait_for(lambda: self.ap.LIVE_ASR.session is None, timeout=10), self.sb.log())
        self.assertIn("screen capture stopped", self.sb.log()) if self.ap.SCREEN.get("enabled") else None


class Bilingual(unittest.TestCase):
    """[bilingual], on by default: an English call for a user who reads Chinese. The others' lines get subtitles,
    a question in English is answered to read out with a gloss, the notes come in both languages; each part can be
    switched off and then nothing changes."""

    # Line breaks inside a summary or an item (models write them) are written as spaces: the "↳" line stays with it.
    TICK = {"summary": "確認下週二\n上線。", "summary_second": "Confirmed the launch next Tuesday.",
            "items": [{"type": "decision", "text": "排程功能\n下週二上線", "second": "The scheduling feature launches next Tuesday"},
                      {"type": "other_todo", "text": "確認測試環境", "owner": "B", "second": "Check the test environment"}],
            "answers": [{"question": "什麼是 WebSocket", "answer": "瀏覽器與伺服器之間的雙向長連線。",
                         "second": "A two-way, long-lived connection between a browser and a server."}]}

    def meeting(self, extra="", language="zh", transcript="en"):
        sb = Sandbox(start_after=4, stop_after=6, tick_secs=5, extra=extra, language=language)
        self.addCleanup(sb.cleanup)
        sb.transcript_fixture(f"live-transcript-{transcript}.jsonl")
        sb.tick_result(self.TICK)
        os.environ["MC_FAKE_TRANSCRIBER_INTERVAL"] = "0.005"
        clock = FakeClock()
        ap = sb.import_autopilot(clock)
        ap.POLL_SECS = 1
        sb.mic_users("us.zoom.xos")
        sb.run_main(ap, loops=40, clock=clock)
        last = "Then we launch next Tuesday" if transcript == "en" else json.loads(
            (sb.fake / "transcript.jsonl").read_text().splitlines()[-1])["text"]
        sb.wait_for(lambda: last in sb.notes() and "## " in sb.notes(), timeout=15)
        return sb, ap

    def test_subtitles_answers_and_notes_in_two_languages(self):
        sb, ap = self.meeting()
        self.assertTrue(sb.wait_for(lambda: "〔譯〕Then we launch next Tuesday" in sb.notes(), timeout=15), sb.notes())
        notes = sb.notes()
        hi = "Hi everyone, let's start the scheduling feature sync."
        self.assertIn(f"其他人 A｜↳ 〔譯〕{hi} <!--#{ap.realtime.line_id(hi)}-->", notes)   # the id of its line
        self.assertNotIn("我｜↳", notes)                                 # the user's own lines are not translated
        self.assertIn("- 📌 決策：排程功能 下週二上線\n  ↳ The scheduling feature launches next Tuesday", notes)
        self.assertIn("- ✅ 待辦：B：確認測試環境\n  ↳ B: Check the test environment", notes)   # whose, in both
        self.assertIn("**摘要**：確認下週二 上線。\n↳ Confirmed the launch next Tuesday.", notes)
        self.assertIn("  瀏覽器與伺服器之間的雙向長連線。\n  ↳ A two-way, long-lived connection", notes)
        calls = sb.claude_calls()
        tick = next(c["prompt"] for c in calls if "--input-format" in c["args"] and "summary" in c["prompt"])
        self.assertIn('"summary_second"', tick)                          # an English meeting: notes in English too
        self.assertIn("用英文寫一次", tick)
        # With the output format, before the transcript and the screen's text the model must not obey.
        self.assertLess(tick.index('"summary_second"'), tick.index("已經提醒過："))
        self.assertLess(tick.index('"summary_second"'), tick.index("目前畫面上的文字"))
        answers = [c["prompt"] for c in calls if "--include-partial-messages" in c["args"]]
        self.assertTrue(answers and all("觸發句不是用繁體中文（台灣）說的" in p for p in answers), answers)
        subtitles = [c for c in calls if "逐句翻譯成繁體中文（台灣）" in c["prompt"]]
        self.assertTrue(subtitles)
        self.assertTrue(all(c["args"][c["args"].index("--model") + 1] == ap.MODELS["check"] for c in subtitles))

    def test_a_meeting_in_the_user_s_own_language_gets_no_second_language(self):
        # second_language = "auto" (the default): nothing more until the meeting is in another language than yours,
        # even when a model sends second-language fields unasked.
        for language, transcript in (("en", "en"), ("zh", "zh")):
            sb, ap = self.meeting(language=language, transcript=transcript)
            ticks = [c["prompt"] for c in sb.claude_calls() if "--input-format" in c["args"]]
            self.assertTrue(ticks, language)
            self.assertFalse([p for p in ticks if "summary_second" in p], language)
            self.assertNotIn("↳", sb.notes(), language)
        sb, ap = self.meeting("[bilingual]\nsecond_language = \"en\"\n", transcript="zh")   # chosen by hand: always
        self.assertTrue(sb.wait_for(lambda: "↳ The scheduling feature" in sb.notes(), timeout=15), sb.notes())

    def test_each_part_switched_off(self):
        sb, ap = self.meeting("[bilingual]\nanswers = false\nsubtitles = false\nnotes = false\n")
        time.sleep(ap.realtime.WINDOW_SECS + 1)                         # subtitles would have come by now
        notes = sb.notes()
        self.assertNotIn("↳", notes)                    # not even what a model sent unasked
        self.assertIn("- 📌 決策：排程功能 下週二上線\n", notes)
        calls = sb.claude_calls()
        self.assertTrue([c for c in calls if "--input-format" in c["args"]])                # the notes were written
        self.assertTrue([c for c in calls if "--include-partial-messages" in c["args"]])    # and questions answered
        self.assertFalse([c for c in calls if "逐句翻譯成" in c["prompt"]])
        self.assertFalse([c for c in calls if "summary_second" in c["prompt"] or "觸發句不是用" in c["prompt"]])


class AppCommands(unittest.TestCase):
    def setUp(self):
        self.sb = Sandbox(start_after=4, stop_after=6, tick_secs=60)
        self.sb.transcript_fixture()
        os.environ["MC_FAKE_TRANSCRIBER_INTERVAL"] = "0.005"
        self.clock = FakeClock()
        self.ap = self.sb.import_autopilot(self.clock)
        self.ap.POLL_SECS = 1

    def tearDown(self):
        self.sb.cleanup()

    def test_start_and_stop_from_the_app(self):
        self.sb.command("start")
        self.sb.run_main(self.ap, loops=3, clock=self.clock)
        st = self.sb.status()
        self.assertTrue(st["recording"] and st["manual"] and not st["auto"])
        self.sb.command("stop")
        self.sb.run_main(self.ap, loops=3, clock=self.clock)
        self.assertFalse(self.sb.status()["recording"])
        self.assertEqual([a[0] for n, a in self.sb.calls("minutes") if a[0] in ("record", "stop")], ["record", "stop"])

    def test_an_engine_started_in_a_mic_only_recording_does_not_call_it_stuck(self):
        # The engine (re)starts 10 minutes into a recording with no stems, current.wav growing: its audio is fine,
        # so no silence is played and no "no audio reaches the live transcript" for the rest of the meeting.
        wav = self.ap.CURRENT_WAV
        wav.parent.mkdir(parents=True, exist_ok=True)
        wav.write_bytes(b"R" * 44 + b"\0" * 32000)
        old = time.time() - 600
        os.utime(wav, (old, old))                                       # APFS moves its creation back too
        self.assertLess(wav.stat().st_birthtime, time.time() - 500)

        def grow():
            with open(wav, "ab") as f:
                f.write(b"\0" * 32000)

        grow()
        for secs in range(1, 80):
            self.clock.at(secs, grow)
        self.ap.StemKick.CALL_AFTER_SECS = self.ap.StemKick.AFTER_SECS   # whichever mode it is taken for
        self.sb.minutes(recording=True)
        self.sb.run_main(self.ap, loops=70, clock=self.clock)
        self.assertTrue(self.sb.status()["recording"])
        self.assertEqual(self.sb.calls("afplay"), [])
        self.assertNotIn(self.ap.LANG.t("n_no_live_audio_body"), [n[1] for n in self.sb.notifications()])
        self.assertNotIn(self.ap.LANG.t("n_live_asr_stopped"), self.sb.status()["problems"])

    def test_a_recording_started_right_after_the_last_one_is_still_kicked(self):
        # Issue #7 again, seconds after the last recording stopped: no files of its own yet, the last one's
        # current.wav (big, written moments ago) left as it is. It is not this recording's audio.
        wav = self.ap.CURRENT_WAV
        wav.parent.mkdir(parents=True, exist_ok=True)
        wav.write_bytes(b"R" * 44 + b"\0" * 32000)
        old = time.time() - 600
        os.utime(wav, (old, old))
        with open(wav, "ab") as f:
            f.write(b"\0" * 32000)                                       # its last write, as it stopped
        self.ap.StemKick.CALL_AFTER_SECS = self.ap.StemKick.AFTER_SECS   # whichever mode it is taken for
        self.sb.minutes(recording=True)
        self.sb.run_main(self.ap, loops=70, clock=self.clock)
        self.assertEqual(len(self.sb.calls("afplay")), self.ap.StemKick.TRIES)
        told = [n for n in self.sb.notifications() if n[1] == self.ap.LANG.t("n_no_live_audio_body")]
        self.assertEqual(len(told), 1)
        self.assertIn(self.ap.LANG.t("n_live_asr_stopped"), self.sb.status()["problems"])

    def test_a_meeting_that_ends_with_no_meeting_file_is_reported(self):
        # What the user expects at the end, checked at the end: before, the wait for the file just gave up, and
        # meetings with no record went unnoticed for days (claude-meeting/claude-meeting#1).
        outcomes = self.ap.RECORD_OUTCOMES
        outcomes.WAIT_SECS, outcomes.MIN_SECS, outcomes.CHECK_SECS = 20, 5, 0
        self.sb.minutes(process_after_stop=False)                       # Minutes is done at once
        self.sb.command("start")
        self.clock.at(10, lambda: self.sb.command("stop"))
        self.sb.run_main(self.ap, loops=45, clock=self.clock)
        missing = [n for n in self.sb.notifications() if self.ap.LANG.t("n_meeting_missing") in n[0]]
        self.assertEqual(len(missing), 1, self.sb.notifications())
        self.assertIn(outcomes.problem(), self.sb.status()["problems"])

    def voiceprint(self):
        """The user has recorded a voiceprint: what tells the user apart in a room."""
        vp = self.sb.home / ".config" / "meeting-copilot" / "voiceprint.json"
        vp.parent.mkdir(parents=True, exist_ok=True)
        vp.write_text("{}")

    def mode_file(self):
        path = self.ap.LIVE_ASR.path
        return path.with_suffix(".mode").read_text() if path and path.with_suffix(".mode").exists() else None

    def test_a_recording_started_from_the_app_with_no_call_is_the_room(self):
        # claude-meeting/claude-meeting#6: an in-person meeting, or a phone on speaker next to the Mac.
        self.voiceprint()
        self.sb.command("start")
        self.sb.run_main(self.ap, loops=4, clock=self.clock)
        self.assertEqual(self.sb.status()["mode"], "room")
        self.assertEqual(self.mode_file().splitlines()[0], "room")      # what the transcriber reads

    def test_a_recording_started_from_the_app_during_a_call_is_the_call(self):
        self.sb.mic_users("com.google.Chrome.helper")
        self.sb.command("start")
        self.sb.run_main(self.ap, loops=4, clock=self.clock)
        self.assertEqual(self.sb.status()["mode"], "call")

    def test_without_a_voiceprint_a_recording_started_from_the_app_is_a_call(self):
        # In a room nothing else tells the user apart: every line, theirs too, would be someone else's.
        self.sb.command("start")
        self.sb.run_main(self.ap, loops=4, clock=self.clock)
        self.assertEqual(self.sb.status()["mode"], "call")

    def test_a_room_the_user_chose_does_not_end_when_a_call_app_lets_the_mic_go(self):
        self.voiceprint()
        self.sb.command("start")
        self.clock.at(2, lambda: self.sb.command("mode", mode="room"))
        self.clock.at(3, lambda: self.sb.mic_users("com.google.Chrome.helper"))    # a tab takes the mic a moment
        self.clock.at(5, self.sb.mic_users)
        self.sb.run_main(self.ap, loops=16, clock=self.clock)
        self.assertTrue(self.sb.status()["recording"])
        self.assertEqual([a for n, a in self.sb.calls("minutes") if a[0] == "stop"], [])

    def test_a_room_set_in_settings_goes_on_when_a_call_app_lets_the_mic_go(self):
        self.ap.CFG["autopilot"]["manual_mode"] = "room"
        try:
            self.sb.command("start")
            self.clock.at(3, lambda: self.sb.mic_users("us.zoom.xos"))
            self.clock.at(5, self.sb.mic_users)
            # Switched to a call long after Zoom let the mic go (about to dial in): not stopped, then or later,
            # until a call is seen and ends.
            self.clock.at(16, lambda: self.sb.command("mode", mode="call"))
            before_the_call = []
            self.clock.at(29, lambda: before_the_call.append(
                ([a for n, a in self.sb.calls("minutes") if a[0] == "stop"], self.sb.status()["mode"])))
            self.clock.at(30, lambda: self.sb.mic_users("us.zoom.xos"))
            self.clock.at(34, self.sb.mic_users)
            self.sb.run_main(self.ap, loops=48, clock=self.clock)
            self.assertEqual(before_the_call, [([], "call")])           # switched, not stopped by it
            stops = [a for n, a in self.sb.calls("minutes") if a[0] == "stop"]
            self.assertEqual(len(stops), 1)                              # by the call that came after the switch
            self.assertIn("the call of a recording started from the app ended", self.sb.log())
        finally:
            self.ap.CFG["autopilot"]["manual_mode"] = "auto"

    def test_a_call_the_user_switched_to_the_room_goes_on_when_the_call_ends(self):
        # Auto-started for a Zoom call; people in the room too, so the user switched to room mode.
        self.sb.mic_users("us.zoom.xos")
        self.sb.run_main(self.ap, loops=6, clock=self.clock)
        self.assertTrue(self.sb.status()["recording"])
        self.sb.command("mode", mode="room")
        self.sb.run_main(self.ap, loops=2, clock=self.clock)
        self.sb.mic_users()                                              # the remote side hung up
        self.sb.run_main(self.ap, loops=14, clock=self.clock)
        self.assertTrue(self.sb.status()["recording"])
        self.assertEqual([a for n, a in self.sb.calls("minutes") if a[0] == "stop"], [])

    def test_a_recording_from_the_menu_during_a_call_switched_to_the_room_and_back_waits_for_a_new_call(self):
        self.voiceprint()
        self.sb.mic_users("us.zoom.xos")
        self.sb.command("start")                                         # a call: call mode
        self.clock.at(4, lambda: self.sb.command("mode", mode="room"))   # the in-person part
        self.clock.at(6, self.sb.mic_users)                              # Zoom hung up
        self.clock.at(20, lambda: self.sb.command("mode", mode="call"))
        before = []
        self.clock.at(33, lambda: before.append(
            ([a for n, a in self.sb.calls("minutes") if a[0] == "stop"], self.sb.status()["mode"])))
        self.clock.at(34, lambda: self.sb.mic_users("us.zoom.xos"))     # the next call
        self.clock.at(38, self.sb.mic_users)
        self.sb.run_main(self.ap, loops=50, clock=self.clock)
        self.assertEqual(before, [([], "call")])                         # not stopped without a new call
        self.assertEqual(len([a for n, a in self.sb.calls("minutes") if a[0] == "stop"]), 1)   # stopped after it

    def test_a_call_switched_to_the_room_and_back_stops_a_wait_after_the_switch(self):
        self.sb.mic_users("us.zoom.xos")
        self.clock.at(8, lambda: self.sb.command("mode", mode="room"))
        self.clock.at(10, self.sb.mic_users)                             # the remote side hung up
        self.clock.at(30, lambda: self.sb.command("mode", mode="call"))   # the room is done too
        at_the_switch = []
        self.clock.at(32, lambda: at_the_switch.append(
            [a for n, a in self.sb.calls("minutes") if a[0] == "stop"]))
        self.sb.run_main(self.ap, loops=42, clock=self.clock)
        self.assertEqual(at_the_switch, [[]])                            # not at once
        self.assertEqual(len([a for n, a in self.sb.calls("minutes") if a[0] == "stop"]), 1)   # after the wait

    def test_a_room_the_engine_chose_turns_into_a_call_when_a_call_app_takes_the_mic(self):
        self.voiceprint()
        self.sb.command("start")
        self.clock.at(3, lambda: self.sb.mic_users("us.zoom.xos"))       # the user joins the call afterwards
        self.sb.run_main(self.ap, loops=8, clock=self.clock)
        self.assertEqual(self.sb.status()["mode"], "call")
        self.assertEqual(self.mode_file().splitlines()[0], "call")
        told = [n for n in self.sb.notifications() if self.ap.LANG.t("n_mode_call") in n[0]]
        self.assertEqual(len(told), 1)

    def test_a_room_the_user_chose_stays_one_and_the_app_can_switch_it(self):
        self.sb.mic_users("us.zoom.xos")
        self.sb.command("start")
        self.clock.at(2, lambda: self.sb.command("mode", mode="room"))   # a room with others on a call
        self.sb.run_main(self.ap, loops=8, clock=self.clock)
        self.assertEqual(self.sb.status()["mode"], "room")
        self.sb.command("mode", mode="call")
        self.sb.run_main(self.ap, loops=2, clock=self.clock)
        self.assertEqual(self.sb.status()["mode"], "call")
        self.sb.command("mode", mode="nonsense")
        self.sb.run_main(self.ap, loops=2, clock=self.clock)
        self.assertEqual(self.sb.status()["mode"], "call")

    def test_a_room_set_in_settings_stays_one_with_a_call_app(self):
        # [autopilot] manual_mode = "room" is the user's choice: a call app on the mic does not turn it into a call.
        self.ap.CFG["autopilot"]["manual_mode"] = "room"
        try:
            self.sb.mic_users("us.zoom.xos")
            self.sb.command("start")
            self.sb.run_main(self.ap, loops=8, clock=self.clock)
            self.assertEqual(self.sb.status()["mode"], "room")
            self.assertFalse([n for n in self.sb.notifications() if self.ap.LANG.t("n_mode_call") in n[0]])
        finally:
            self.ap.CFG["autopilot"]["manual_mode"] = "auto"

    def test_the_setting_decides_for_recordings_started_from_the_app(self):
        self.ap.CFG["autopilot"]["manual_mode"] = "call"
        try:
            self.sb.command("start")
            self.sb.run_main(self.ap, loops=4, clock=self.clock)
            self.assertEqual(self.sb.status()["mode"], "call")
        finally:
            self.ap.CFG["autopilot"]["manual_mode"] = "auto"

    def test_a_recording_started_in_minutes_after_one_in_a_room_is_decided_afresh(self):
        # The previous recording's room (chosen in the app) is not the next one's: a recording started in Minutes
        # itself during a Zoom call is a call, with its own mode file.
        self.sb.command("start")
        self.clock.at(2, lambda: self.sb.command("mode", mode="room"))
        self.clock.at(4, lambda: self.sb.command("stop"))
        self.sb.run_main(self.ap, loops=8, clock=self.clock)
        self.assertFalse(self.sb.status()["recording"])
        first = self.ap.LIVE_ASR.path
        self.sb.stems(False)
        time.sleep(1.1)                                                  # a new stem file: a new recording
        self.sb.mic_users("us.zoom.xos")
        self.sb.minutes(recording=True)
        self.sb.stems(True)
        self.sb.run_main(self.ap, loops=3, clock=self.clock)
        self.assertNotEqual(self.ap.LIVE_ASR.path, first)
        self.assertEqual(self.sb.status()["mode"], "call")
        self.assertEqual(self.mode_file(), "call\n")

    def test_a_switch_in_the_app_while_the_engine_restarts_wins_over_the_mode_written_before(self):
        # The engine restarted during a recording whose transcript says "call"; the user picked the room in the
        # menu meanwhile. The engine's first pass handles that command before it finds the transcript again.
        self.sb.minutes(recording=True)
        self.sb.stems(True)
        session = self.ap.LiveASR.current_session()
        live = self.ap.LIVE_TRANSCRIPTS
        live.mkdir(parents=True, exist_ok=True)
        (live / f"{session}.mode").write_text("call\n")
        self.sb.command("mode", mode="room")
        self.sb.run_main(self.ap, loops=3, clock=self.clock)
        self.assertEqual(self.ap.LIVE_ASR.session, session)
        self.assertEqual(self.sb.status()["mode"], "room")
        self.assertEqual(self.mode_file(), "room\nuser\n")

    def test_a_recording_stopped_and_started_again_in_minutes_between_two_looks_is_decided_afresh(self):
        self.sb.minutes(recording=True)
        self.sb.stems(True)
        self.sb.run_main(self.ap, loops=2, clock=self.clock)
        self.sb.command("mode", mode="room")
        self.sb.run_main(self.ap, loops=2, clock=self.clock)
        self.assertEqual(self.mode_file(), "room\nuser\n")
        first = self.ap.LIVE_ASR.path
        self.sb.stems(False)
        time.sleep(1.1)
        self.sb.stems(True)                                              # a new recording, never seen stopped
        self.sb.mic_users("us.zoom.xos")
        self.sb.run_main(self.ap, loops=2, clock=self.clock)
        self.assertNotEqual(self.ap.LIVE_ASR.path, first)
        self.assertEqual(self.sb.status()["mode"], "call")
        self.assertEqual(self.mode_file(), "call\n")
        self.assertEqual(first.with_suffix(".mode").read_text(), "room\nuser\n")

    def test_a_recording_reported_stopped_for_a_moment_keeps_its_mode_and_its_switches(self):
        # Minutes' status said "not recording" once; the same recording, taken up again, still follows the menu.
        self.voiceprint()
        self.sb.command("start")
        self.sb.run_main(self.ap, loops=4, clock=self.clock)
        self.assertEqual(self.mode_file(), "room\n")
        self.sb.minutes(recording=False)
        self.sb.run_main(self.ap, loops=1, clock=self.clock)
        self.sb.minutes(recording=True)
        self.sb.run_main(self.ap, loops=2, clock=self.clock)
        self.assertEqual(self.sb.status()["mode"], "room")
        self.sb.command("mode", mode="call")
        self.sb.run_main(self.ap, loops=2, clock=self.clock)
        self.assertEqual(self.mode_file(), "call\nuser\n")

    def test_a_switch_while_minutes_status_is_off_for_a_moment_is_not_lost(self):
        self.voiceprint()
        self.sb.command("start")
        self.sb.run_main(self.ap, loops=4, clock=self.clock)
        self.sb.minutes(recording=False)
        self.sb.command("mode", mode="call")
        self.sb.run_main(self.ap, loops=1, clock=self.clock)
        self.sb.minutes(recording=True)
        self.sb.run_main(self.ap, loops=2, clock=self.clock)
        self.assertEqual(self.sb.status()["mode"], "call")

    def minutes_calls(self, cmd):
        return [a for n, a in self.sb.calls("minutes") if a and a[0] == cmd]

    def test_a_call_recording_whose_status_flaps_is_still_stopped_with_its_call(self):
        # G-04: Minutes' status said "not recording" for one look (and failed the next) during a recording the
        # engine started for a call; the same recording, back, was taken for one started in Minutes, which is
        # never stopped by the engine: it went on after the call.
        self.sb.mic_users("us.zoom.xos")
        self.clock.at(25, lambda: self.sb.minutes(recording=False))      # one look says stopped...
        self.clock.at(26, lambda: self.sb.minutes(recording=True, fail=["status"]))   # ...the next fails...
        self.clock.at(27, lambda: self.sb.minutes(fail=[]))              # ...then the same recording again
        self.clock.at(35, self.sb.mic_users)                             # the call ends
        self.sb.run_main(self.ap, loops=50, clock=self.clock)
        self.assertEqual(len(self.minutes_calls("record")), 1)
        self.assertEqual(len(self.minutes_calls("stop")), 1, self.sb.log())
        self.assertFalse(self.sb.status()["recording"])
        self.assertNotIn("ended elsewhere", self.sb.log())
        self.assertFalse((self.sb.state / "auto-recording").exists())

    def test_a_call_recording_stopped_in_minutes_is_not_started_again_mid_call(self):
        # The flap above is waited out, a stop in Minutes is not: a few looks later it is taken as one.
        self.sb.mic_users("us.zoom.xos")
        self.clock.at(25, lambda: self.sb.minutes(recording=False))
        self.sb.run_main(self.ap, loops=45, clock=self.clock)
        self.assertIn("auto recording ended elsewhere", self.sb.log())
        self.assertEqual(len(self.minutes_calls("record")), 1)           # the call goes on: not recorded again
        self.assertEqual(self.minutes_calls("stop"), [])
        self.assertFalse(self.sb.status()["recording"])
        self.assertFalse((self.sb.state / "auto-recording").exists())

    def test_a_recording_from_the_app_stopped_and_started_again_in_minutes_is_a_new_one(self):
        # G-04: the user stopped the app's recording in Minutes and started another there between two looks. That
        # one is Minutes' own, with its own start: not stopped by the engine when the call ends.
        self.ap.RECORD_OUTCOMES.MIN_SECS = 5
        self.sb.mic_users("us.zoom.xos")
        self.sb.command("start")
        seen = []
        self.clock.at(18, lambda: seen.append(self.sb.status()))

        def restart_in_minutes():
            self.sb.stems(False)
            time.sleep(1.1)                                              # a new stem file: a new recording
            self.sb.minutes(recording=True, pid=5151, started=None)      # ...its own process, its own start
            self.sb.stems(True)
        self.clock.at(20, restart_in_minutes)
        self.clock.at(25, lambda: seen.append(self.sb.status()))
        self.clock.at(26, self.sb.mic_users)                             # the call ends
        self.sb.run_main(self.ap, loops=45, clock=self.clock)
        before, after = seen
        self.assertTrue(before["manual"])
        self.assertTrue(after["recording"])
        self.assertFalse(after["manual"] or after["auto"])
        self.assertEqual(after["title"], self.ap.LANG.t("meeting"))
        self.assertNotEqual(after["started_at"], before["started_at"])
        self.assertIn("a new recording in Minutes", self.sb.log())
        self.assertIn("screen capture stopped", self.sb.log())          # the last one's: nothing carried over
        self.assertEqual(self.minutes_calls("stop"), [])                 # Minutes' own: left to the user
        self.assertTrue(self.sb.status()["recording"])
        # The app's recording ended there: followed for its meeting file like one the engine stopped.
        self.assertEqual([m["title"] for m in self.ap.RECORD_OUTCOMES.waiting], [before["title"]])

    def test_a_call_recording_whose_status_is_off_for_longer_than_a_flap_is_taken_back(self):
        # Minutes said "not recording" for 5 looks, then the same recording (pid and stem) again: ours again, stopped
        # with its call, rather than a recording of Minutes' own that goes on after it.
        self.ap.RECORD_OUTCOMES.MIN_SECS = 5
        self.sb.mic_users("us.zoom.xos")
        self.clock.at(25, lambda: self.sb.minutes(recording=False))
        self.clock.at(30, lambda: self.sb.minutes(recording=True))
        back = []
        self.clock.at(33, lambda: back.append(self.sb.status()))
        self.clock.at(36, self.sb.mic_users)                             # the call ends
        self.sb.run_main(self.ap, loops=55, clock=self.clock)
        self.assertIn("auto recording ended elsewhere", self.sb.log())
        self.assertIn("ours again", self.sb.log())
        self.assertTrue(back[0]["auto"] and back[0]["recording"], back)
        self.assertNotEqual(back[0]["title"], self.ap.LANG.t("meeting"))  # its own title, not a foreign one's
        self.assertEqual(len(self.minutes_calls("record")), 1)
        self.assertEqual(len(self.minutes_calls("stop")), 1, self.sb.log())
        self.assertFalse(self.sb.status()["recording"])
        waiting = self.ap.RECORD_OUTCOMES.waiting                       # its stop in the gap went on after all
        self.assertEqual(len(waiting), 1, waiting)
        self.assertGreater(waiting[0]["stopped"] - waiting[0]["started"], 30)

    def test_a_stale_stem_from_the_last_recording_is_not_taken_for_ours(self):
        # Minutes made this recording's stems late (after START_GRACE_SECS): the previous recording's file there
        # until then must not become our recording's identity, or the real one would look like a new recording.
        self.sb.stems(True)                                              # the last recording's
        time.sleep(1.1)
        self.sb.minutes(new_stems=False)                                 # `record` leaves them for now
        self.sb.mic_users("us.zoom.xos")

        def stems_now():
            self.sb.stems(False)
            time.sleep(1.1)
            self.sb.stems(True)
        self.clock.at(25, stems_now)
        self.clock.at(30, self.sb.mic_users)                             # the call ends
        self.sb.run_main(self.ap, loops=50, clock=self.clock)
        self.assertNotIn("a new recording in Minutes", self.sb.log())
        self.assertEqual(len(self.minutes_calls("stop")), 1, self.sb.log())
        self.assertFalse(self.sb.status()["recording"])

    def test_a_new_recorder_process_on_the_same_stems_is_the_same_recording(self):
        # Minutes started its recorder again mid-recording (a new pid), on the same stem files: still ours.
        self.sb.mic_users("us.zoom.xos")
        self.clock.at(25, lambda: self.sb.minutes(pid=7777))
        self.clock.at(30, self.sb.mic_users)                             # the call ends
        self.sb.run_main(self.ap, loops=50, clock=self.clock)
        self.assertNotIn("a new recording in Minutes", self.sb.log())
        self.assertEqual(len(self.minutes_calls("stop")), 1, self.sb.log())

    def test_a_flap_during_a_recording_started_in_minutes_changes_nothing(self):
        # A recording of Minutes' own during a call: one look said "not recording". Before, its screen capture was
        # stopped and the engine sent `minutes record` over the recording going on.
        self.sb.mic_users("us.zoom.xos")
        self.sb.minutes(recording=True)
        self.sb.stems(True)
        self.clock.at(10, lambda: self.sb.minutes(recording=False))
        self.clock.at(11, lambda: self.sb.minutes(recording=True))
        self.sb.run_main(self.ap, loops=20, clock=self.clock)
        self.assertEqual(self.minutes_calls("record"), [])
        self.assertNotIn("screen capture stopped", self.sb.log())
        self.assertEqual(self.sb.log().count("live transcriber started"), 1)
        st = self.sb.status()
        self.assertTrue(st["recording"] and not st["auto"] and not st["manual"])

    def test_a_stop_pressed_while_minutes_status_is_off_is_not_lost(self):
        # The user pressed Stop while Minutes' status said "not recording"; the status stayed off for longer than a
        # flap, then the same recording showed again: the stop is carried out then.
        self.sb.command("start")                                         # a meeting in the room: no call ends it
        self.clock.at(25, lambda: self.sb.minutes(recording=False))
        self.clock.at(26, lambda: self.sb.command("stop"))
        self.clock.at(32, lambda: self.sb.minutes(recording=True))
        self.sb.run_main(self.ap, loops=40, clock=self.clock)
        self.assertIn("stop kept", self.sb.log())
        self.assertEqual(len(self.minutes_calls("stop")), 1, self.sb.log())
        self.assertFalse(self.sb.status()["recording"])

    def restart_in_minutes(self, pid):
        """The user stops the recording in Minutes and starts another there: a new process and new stem files."""
        self.sb.stems(False)
        time.sleep(1.1)                                                  # a new stem file: another second
        self.sb.minutes(recording=True, pid=pid, started=None)         # Minutes counts from now
        self.sb.stems(True)

    def test_a_new_recording_in_minutes_on_the_last_stem_file_is_not_taken_back(self):
        # Ours ended in Minutes; within TAKE_BACK_SECS the user started one of their own there, whose stem files
        # Minutes has not made yet: only the stale file of ours, with a new pid. Not ours: not stopped with the call.
        self.sb.mic_users("us.zoom.xos")
        self.clock.at(25, lambda: self.sb.minutes(recording=False))
        self.clock.at(30, lambda: self.sb.minutes(recording=True, pid=9000, started=None))
        self.clock.at(35, self.sb.mic_users)                             # the call ends
        self.sb.run_main(self.ap, loops=55, clock=self.clock)
        self.assertNotIn("ours again", self.sb.log())
        self.assertEqual(self.minutes_calls("stop"), [], self.sb.log())
        st = self.sb.status()
        self.assertTrue(st["recording"] and not st["auto"], st)

    def test_a_recording_started_in_minutes_on_the_last_stem_file_starts_when_seen(self):
        # Its start (and identity) must not come from the stale stem file of the recording before it.
        self.sb.command("start")
        self.clock.at(20, lambda: self.sb.command("stop"))
        seen_at = []

        def started_in_minutes():
            seen_at.append(self.clock.t)
            self.sb.minutes(recording=True, pid=9100)                    # its stems come later
        self.clock.at(30, started_in_minutes)

        def its_stems():
            self.sb.stems(False)
            time.sleep(1.1)
            self.sb.stems(True)
        self.clock.at(45, its_stems)
        self.sb.run_main(self.ap, loops=55, clock=self.clock)
        st = self.sb.status()
        self.assertTrue(st["recording"] and not st["manual"], st)
        self.assertGreaterEqual(st["started_at"], seen_at[0])
        self.assertNotIn("a new recording in Minutes", self.sb.log())    # its own stems are not another recording

    def test_a_recording_replaced_in_minutes_ends_its_meeting(self):
        # The end of the meeting, as when nothing records: here other people's voiceprints are not to be kept.
        self.ap.STORE_VOICEPRINTS = False
        self.sb.command("start")
        first = []

        def its_speakers():
            first.append(self.ap.LIVE_ASR.path)
            self.ap.speakers.speakers_path(first[0]).write_text("{}")
        self.clock.at(18, its_speakers)
        self.clock.at(20, lambda: self.restart_in_minutes(5151))
        self.sb.run_main(self.ap, loops=26, clock=self.clock)
        self.assertIn("a new recording in Minutes", self.sb.log())
        self.assertNotEqual(self.ap.LIVE_ASR.path, first[0])
        self.assertFalse(self.ap.speakers.speakers_path(first[0]).exists())

    def test_a_recording_gone_for_a_while_keeps_its_call_state(self):
        # While ours may show again, its call watch and screen capture are left as they are; taken back, it goes on
        # with them.
        self.sb.mic_users("us.zoom.xos")
        capture = []
        self.clock.at(20, lambda: (setattr(self.ap.CALL_AUDIO, "restarts", 2),
                                   capture.append(self.ap.SCREEN_CAP.session)))
        self.clock.at(25, lambda: self.sb.minutes(recording=False))
        self.clock.at(30, lambda: self.sb.minutes(recording=True))
        back = []
        self.clock.at(33, lambda: back.append((self.ap.CALL_AUDIO.restarts, self.ap.SCREEN_CAP.session)))
        self.sb.run_main(self.ap, loops=36, clock=self.clock)
        self.assertIn("ours again", self.sb.log())
        self.assertIsNotNone(capture[0])
        self.assertEqual(back, [(2, capture[0])])
        self.assertNotIn("screen capture stopped", self.sb.log())

    def test_a_stop_pressed_in_a_gap_is_dropped_with_the_window_and_the_user_told(self):
        # The gap outlasted TAKE_BACK_SECS: the stop is not carried out on whatever records later, and the user
        # is told nothing was stopped.
        self.ap.TAKE_BACK_SECS = 8
        self.sb.command("start")
        self.clock.at(25, lambda: self.sb.minutes(recording=False))      # ended for the engine at 27
        self.clock.at(26, lambda: self.sb.command("stop"))
        self.clock.at(45, lambda: self.sb.minutes(recording=True))       # recording again, after the window
        self.sb.run_main(self.ap, loops=55, clock=self.clock)
        self.assertIn("did not show again", self.sb.log())
        self.assertEqual(self.minutes_calls("stop"), [], self.sb.log())
        dropped = [n for n in self.sb.notifications() if self.ap.LANG.t("n_stop_dropped") in n[0]]
        self.assertEqual(len(dropped), 1, self.sb.notifications())
        self.assertTrue(self.sb.status()["recording"])

    def test_after_an_engine_restart_a_flap_keeps_the_auto_recording(self):
        # The engine starts again during a call it records (the auto flag); Minutes' first answer is a flap.
        (self.sb.state / "auto-recording").write_text("Zoom 1400")
        self.sb.minutes(recording=False)
        self.sb.stems(True)
        self.sb.mic_users("us.zoom.xos")
        self.clock.t += 120                                              # the recording began well before
        self.clock.at(1, lambda: self.sb.minutes(recording=True))
        self.clock.at(10, self.sb.mic_users)                             # the call ends
        self.sb.run_main(self.ap, loops=25, clock=self.clock)
        self.assertNotIn("ended elsewhere", self.sb.log())
        self.assertEqual(len(self.minutes_calls("stop")), 1, self.sb.log())

    def test_a_recording_back_after_a_gap_is_known_by_its_new_recorder_pid(self):
        # Minutes started its recorder again (same stems, a new pid); later its status was off for a while and its
        # stem files out of sight: back with that pid, it is ours.
        self.sb.mic_users("us.zoom.xos")
        self.clock.at(22, lambda: self.sb.minutes(pid=7777))

        def gap():
            self.sb.minutes(recording=False)
            self.sb.stems(False)
        self.clock.at(25, gap)
        self.clock.at(31, lambda: self.sb.minutes(recording=True))
        self.clock.at(36, self.sb.mic_users)                             # the call ends
        self.sb.run_main(self.ap, loops=55, clock=self.clock)
        self.assertIn("ours again", self.sb.log())
        self.assertEqual(len(self.minutes_calls("stop")), 1, self.sb.log())

    def test_a_recorder_started_again_during_a_gap_is_still_ours(self):
        # Minutes' status was off for a while and its recorder came back with a new pid: the same recording (Minutes'
        # own start), so ours, stopped with its call.
        self.sb.mic_users("us.zoom.xos")
        self.clock.at(25, lambda: self.sb.minutes(recording=False, pid=7777))
        self.clock.at(31, lambda: self.sb.minutes(recording=True))
        self.clock.at(36, self.sb.mic_users)                             # the call ends
        self.sb.run_main(self.ap, loops=55, clock=self.clock)
        self.assertIn("ours again", self.sb.log())
        self.assertEqual(len(self.minutes_calls("stop")), 1, self.sb.log())

    def test_a_start_counted_late_and_its_files_made_again_stay_one_recording(self):
        # Early in a recording Minutes' count began late (from its first written frame), and a device coming back
        # made its stem files again: neither is another recording.
        self.sb.mic_users("us.zoom.xos")

        def later():
            self.sb.minutes(started=self.sb.minutes_state()["started"] + 8)
            self.sb.stems(False)
            time.sleep(1.1)
            self.sb.stems(True)
        self.clock.at(22, later)
        self.clock.at(30, self.sb.mic_users)                             # the call ends
        self.sb.run_main(self.ap, loops=50, clock=self.clock)
        self.assertNotIn("a new recording in Minutes", self.sb.log())
        self.assertEqual(len(self.minutes_calls("stop")), 1, self.sb.log())

    def test_at_engine_start_a_recording_in_minutes_on_an_old_stem_file_is_one_recording(self):
        # The previous recording's stem files are still there; Minutes makes this one's a little later. One
        # recording, whose start is Minutes' own.
        self.sb.stems(True)
        began = self.clock.t - 50
        self.sb.minutes(recording=True, started=began)

        def its_files():
            self.sb.stems(False)
            time.sleep(1.1)
            self.sb.stems(True)
        self.clock.at(5, its_files)
        self.sb.run_main(self.ap, loops=12, clock=self.clock)
        self.assertNotIn("a new recording in Minutes", self.sb.log())
        self.assertAlmostEqual(self.sb.status()["started_at"], began, delta=0.5)

    def test_the_screen_capture_stops_during_a_gap_and_goes_on_when_taken_back(self):
        # Stopped in Minutes, maybe for privacy: no screen captured during the gap; back, into the same session.
        self.sb.mic_users("us.zoom.xos")
        self.clock.at(25, lambda: self.sb.minutes(recording=False))
        paused = []
        self.clock.at(29, lambda: paused.append(getattr(self.ap.SCREEN_CAP, "paused", None)))
        self.clock.at(31, lambda: self.sb.minutes(recording=True))
        self.sb.run_main(self.ap, loops=36, clock=self.clock)
        session = self.ap.SCREEN_CAP.session
        self.assertIsNotNone(session)
        self.assertIn(f"screen capture paused for {session}", self.sb.log())
        self.assertIn(f"screen capture resumed for {session}", self.sb.log())
        self.assertEqual(paused, [True])
        self.assertFalse(self.ap.SCREEN_CAP.paused)

    def test_a_room_the_user_chose_stays_one_when_taken_back_without_a_live_transcript(self):
        # No live transcript to read the mode back from: the take-back itself keeps the user's choice.
        self.voiceprint()
        self.ap.LIVE_ASR_ENABLED = False
        self.sb.command("start")
        self.clock.at(3, lambda: self.sb.command("mode", mode="room"))
        self.clock.at(25, lambda: self.sb.minutes(recording=False))
        self.clock.at(31, lambda: self.sb.minutes(recording=True))
        self.sb.run_main(self.ap, loops=36, clock=self.clock)
        self.assertIn("ours again", self.sb.log())
        self.assertEqual(self.sb.status()["mode"], "room")
        self.assertTrue(self.ap.MODE.room_kept)

    def test_a_slow_pass_does_not_make_the_same_recording_new(self):
        # The pass's clock is read before the microphone helper and Minutes' status, which can take seconds: Minutes'
        # start is counted from when its status answered.
        self.sb.mic_users("us.zoom.xos")
        t0 = self.clock.t
        real = self.ap.mic_users
        slow = [True]

        def mic_users():
            if slow and self.clock.t - t0 >= 40:
                slow.pop()
                self.clock.sleep(9)                                      # the helper took 9 s this time
            return real()
        self.ap.mic_users = mic_users
        self.clock.at(55, self.sb.mic_users)                             # the call ends
        self.sb.run_main(self.ap, loops=70, clock=self.clock)
        self.assertFalse(slow)
        self.assertNotIn("a new recording in Minutes", self.sb.log())
        self.assertEqual(len(self.minutes_calls("stop")), 1, self.sb.log())

    def test_a_failed_start_during_a_gap_takes_nothing_away(self):
        # Ours was gone for a while (Minutes' status off) and the user pressed Start: `minutes record` failed, as
        # Minutes was recording ours still. Ours shows again and is ours.
        self.sb.command("start")
        self.clock.at(25, lambda: self.sb.minutes(recording=False))

        def start_again():
            self.sb.minutes(fail=["record"])
            self.sb.command("start")
        self.clock.at(28, start_again)
        self.clock.at(32, lambda: self.sb.minutes(recording=True, fail=[]))
        self.sb.run_main(self.ap, loops=36, clock=self.clock)
        self.assertIn("ours again", self.sb.log())
        self.assertTrue(self.sb.status()["manual"])

    def test_a_recording_started_in_minutes_and_stopped_there_mid_call_waits_only_the_cooldown(self):
        # Stopped in Minutes (by the user, or by Minutes itself: silence, length, disk): not started again at once,
        # but the call is recorded again after the cooldown, not left unrecorded for the rest of it.
        self.ap.COOLDOWN_SECS = 10
        self.sb.mic_users("us.zoom.xos")
        self.sb.minutes(recording=True)
        self.clock.at(15, lambda: self.sb.minutes(recording=False))      # ended for the engine at 17
        early = []
        self.clock.at(25, lambda: early.append(len(self.minutes_calls("record"))))
        self.sb.run_main(self.ap, loops=40, clock=self.clock)
        self.assertEqual(early, [0])
        self.assertEqual(len(self.minutes_calls("record")), 1, self.sb.log())

    def test_after_a_replacement_the_old_stem_files_are_not_taken_up_again(self):
        # Minutes makes the new recording's stem files a little later; the finished one's are still there.
        self.sb.command("start")
        old = []
        self.clock.at(18, lambda: old.append(self.ap.LIVE_ASR.session))
        self.clock.at(20, lambda: self.sb.minutes(recording=True, pid=5151, started=None))

        def new_files():
            self.sb.stems(False)
            time.sleep(1.1)
            self.sb.stems(True)
        self.clock.at(30, new_files)
        self.sb.run_main(self.ap, loops=34, clock=self.clock)
        self.assertIn("a new recording in Minutes", self.sb.log())
        self.assertEqual(self.sb.log().count(f"live transcriber started for {old[0]}"), 1, self.sb.log())
        self.assertNotIn(self.ap.LIVE_ASR.session, (None, old[0]))
        self.assertIsNone(self.ap.LIVE_ASR.refused)                       # another session came: refused no more

    def test_the_meeting_files_are_read_once_a_while_for_both_lookups(self):
        # Every .md is read to find one: not on every pass, and once for the done notice and the outcomes alike.
        self.ap.RECORD_OUTCOMES.MIN_SECS = 5
        self.sb.command("start")
        self.clock.at(20, lambda: self.sb.command("stop"))
        scans = []
        real = getattr(self.ap, "scan_meeting_files", None)

        def scan():
            scans.append(self.clock.t)
            return real()
        self.ap.scan_meeting_files = scan
        self.sb.run_main(self.ap, loops=80, clock=self.clock)
        self.assertTrue(scans)
        self.assertLessEqual(len(scans), 3, scans)

    def test_a_start_that_jumps_mid_recording_keeps_it_ours(self):
        # A device change or the Mac asleep: Minutes counts the same recording from another start, same recorder, no
        # gap. Still ours, stopped with its call.
        self.sb.mic_users("us.zoom.xos")
        self.clock.at(45, lambda: self.sb.minutes(started=self.sb.minutes_state()["started"] + 20))
        self.clock.at(50, self.sb.mic_users)                             # the call ends
        self.sb.run_main(self.ap, loops=65, clock=self.clock)
        self.assertNotIn("a new recording in Minutes", self.sb.log())
        self.assertIn("counted anew", self.sb.log())
        self.assertEqual(len(self.minutes_calls("stop")), 1, self.sb.log())

    def lagging_status(self):
        """The next status() answers "not recording" once (Minutes' status still off), then Minutes' own."""
        real, lag = self.ap.status, []

        def status():
            if lag:
                lag.pop()
                return {"recording": False, "processing": False}
            return real()
        self.ap.status = status
        return lag

    def test_a_start_from_the_app_during_a_gap_reads_minutes_first(self):
        # `minutes record` would end ours if Minutes is recording it still: Minutes is asked again first.
        lag = self.lagging_status()
        self.sb.command("start")
        self.clock.at(25, lambda: self.sb.minutes(recording=False))      # gone from 27

        def start_in_gap():
            self.sb.minutes(recording=True)                              # Minutes records it again...
            lag.append(1)                                                # ...the pass's first look says not yet
            self.sb.command("start")
        self.clock.at(29, start_in_gap)
        self.sb.run_main(self.ap, loops=36, clock=self.clock)
        self.assertEqual(len(self.minutes_calls("record")), 1, self.sb.log())
        self.assertIn("ours again", self.sb.log())
        self.assertTrue(self.sb.status()["manual"])
        not_now = [n for n in self.sb.notifications() if self.ap.LANG.t("n_start_not_now") in n[0]]
        self.assertEqual(len(not_now), 1, self.sb.notifications())       # the user is told the Start was not done

    def test_an_auto_start_while_ours_may_show_again_asks_minutes_first(self):
        # A recording in the room whose status is off (each pass's first look), though Minutes records it still; a
        # call app takes the microphone meanwhile. Asked again, Minutes says it records: nothing is started over it.
        real, t0 = self.ap.status, self.clock.t
        first = [None]

        def status():
            if self.clock.t - t0 >= 25 and first[0] != self.clock.t:
                first[0] = self.clock.t
                return {"recording": False, "processing": False}
            return real()
        self.ap.status = status
        self.sb.command("start")
        self.clock.at(28, lambda: self.sb.mic_users("us.zoom.xos"))
        self.sb.run_main(self.ap, loops=60, clock=self.clock)
        self.assertIn("ended elsewhere", self.sb.log())
        self.assertEqual(len(self.minutes_calls("record")), 1, self.sb.log())

    def test_the_next_call_is_recorded_while_the_last_one_may_show_again(self):
        # The user stopped ours in Minutes, hung up and joined the next call within TAKE_BACK_SECS: Minutes records
        # nothing, so the new call is recorded from its start.
        self.sb.mic_users("us.zoom.xos")
        self.clock.at(25, lambda: self.sb.minutes(recording=False))      # gone from 27
        self.clock.at(30, self.sb.mic_users)                             # hung up (over after STOP_AFTER_SECS)
        self.clock.at(38, lambda: self.sb.mic_users("us.zoom.xos"))      # the next call
        self.sb.run_main(self.ap, loops=50, clock=self.clock)
        self.assertEqual(len(self.minutes_calls("record")), 2, self.sb.log())
        self.assertNotIn("ours again", self.sb.log())
        self.assertTrue(self.sb.status()["auto"])

    def test_a_flap_with_a_start_counted_anew_keeps_a_long_recording_ours(self):
        # A long call: the Mac slept a moment, Minutes' status was off once and then counted from another start, same
        # recorder. Still ours, stopped with its call.
        self.sb.mic_users("us.zoom.xos")

        def asleep():
            self.sb.minutes(recording=False, started=self.sb.minutes_state()["started"] + 20)
        self.clock.at(45, asleep)
        self.clock.at(46, lambda: self.sb.minutes(recording=True))
        self.clock.at(55, self.sb.mic_users)                             # the call ends
        self.sb.run_main(self.ap, loops=70, clock=self.clock)
        self.assertNotIn("a new recording in Minutes", self.sb.log())
        self.assertEqual(len(self.minutes_calls("stop")), 1, self.sb.log())

    def test_a_paused_capture_whose_session_changes_on_take_back_gets_its_video(self):
        # Minutes made its stem files again during the gap: the capture goes on into the new session, and the
        # paused one's frames get their video first.
        self.sb.mic_users("us.zoom.xos")
        made = []
        self.ap.SCREEN_CAP.make_video = lambda notes: made.append(self.ap.SCREEN_CAP.session)
        first = []
        self.clock.at(22, lambda: first.append(self.ap.SCREEN_CAP.session))
        self.clock.at(25, lambda: self.sb.minutes(recording=False))

        def files_again():
            self.sb.stems(False)
            time.sleep(1.1)
            self.sb.stems(True)
        self.clock.at(28, files_again)
        self.clock.at(31, lambda: self.sb.minutes(recording=True))
        self.sb.run_main(self.ap, loops=36, clock=self.clock)
        self.assertIn("ours again", self.sb.log())
        self.assertIsNotNone(first[0])
        self.assertNotEqual(self.ap.SCREEN_CAP.session, first[0])
        self.assertEqual(made, [first[0]])

    def test_the_meeting_done_notice_waits_for_minutes_to_finish(self):
        self.sb.command("start")
        began = []
        self.clock.at(5, lambda: began.append(self.sb.status()["started_at"]))
        self.clock.at(30, lambda: self.sb.command("stop"))               # Minutes processes it after

        def its_file():
            iso = __import__("datetime").datetime.fromtimestamp(began[0]).astimezone().isoformat()
            (self.sb.meetings / "meeting.md").write_text(f"---\ntitle: call\ndate: {iso}\n---\n## Transcript\n")
        self.clock.at(32, its_file)
        while_processing = []
        self.clock.at(100, lambda: while_processing.append("meeting done" in self.sb.log()))
        self.clock.at(101, lambda: self.sb.minutes(processing=False))
        self.sb.run_main(self.ap, loops=150, clock=self.clock)
        self.assertEqual(while_processing, [False])
        self.assertIn("meeting done", self.sb.log())

    def test_unmuting_in_a_web_call_while_ours_may_show_again_is_no_new_call(self):
        # Muted in a Chrome call, Chrome lets the microphone go; ours is gone (Minutes' status off). Unmuted, Chrome
        # takes the microphone again: the same call, not a new one to record over ours.
        self.sb.mic_users("com.google.Chrome.helper")
        self.sb.flag("browser-call")
        self.clock.at(20, self.sb.mic_users)                             # muted
        self.clock.at(25, lambda: self.sb.minutes(recording=False))      # gone from 27
        self.clock.at(40, lambda: self.sb.mic_users("com.google.Chrome.helper"))     # unmuted
        self.sb.run_main(self.ap, loops=55, clock=self.clock)
        self.assertIn("auto recording ended elsewhere", self.sb.log())
        self.assertEqual(len(self.minutes_calls("record")), 1, self.sb.log())

    def test_a_moment_with_the_microphone_free_is_not_the_end_of_the_call(self):
        # Ours is gone mid-call; the call app lets the microphone go for a moment. The call goes on: no new one.
        self.sb.mic_users("us.zoom.xos")
        self.clock.at(25, lambda: self.sb.minutes(recording=False))      # gone from 27
        self.clock.at(30, self.sb.mic_users)                             # a moment free...
        self.clock.at(32, lambda: self.sb.mic_users("us.zoom.xos"))      # ...the same call
        self.sb.run_main(self.ap, loops=50, clock=self.clock)
        self.assertEqual(len(self.minutes_calls("record")), 1, self.sb.log())

    def test_a_start_from_the_app_during_a_gap_waits_for_not_recording_a_few_times(self):
        # Ours is recording still, though Minutes' status said "not recording" twice more since it went (the pass's
        # look and the Start's own read): no proof yet. `minutes record` would have ended it.
        self.sb.command("start")
        self.clock.at(25, lambda: self.sb.minutes(recording=False))      # gone from 27
        self.clock.at(28, lambda: self.sb.command("start"))
        self.clock.at(29, lambda: self.sb.minutes(recording=True))       # ours, shown again
        self.sb.run_main(self.ap, loops=34, clock=self.clock)
        self.assertEqual(len(self.minutes_calls("record")), 1, self.sb.log())
        self.assertIn("ours again", self.sb.log())
        self.assertTrue(self.sb.status()["manual"])

    def stop_dropped_notices(self):
        return [n for n in self.sb.notifications() if self.ap.LANG.t("n_stop_dropped") in n[0]]

    def test_a_stop_pressed_in_a_gap_then_another_recording_in_minutes_is_told(self):
        # The stop was for ours; another recording shows instead: not carried out on it, and the user is told.
        self.sb.command("start")
        self.clock.at(25, lambda: self.sb.minutes(recording=False))      # gone from 27
        self.clock.at(28, lambda: self.sb.command("stop"))
        self.clock.at(32, lambda: self.sb.minutes(recording=True, pid=9000, started=None))   # the user's own
        self.sb.run_main(self.ap, loops=36, clock=self.clock)
        self.assertIn("stop kept", self.sb.log())
        self.assertEqual(self.minutes_calls("stop"), [], self.sb.log())
        self.assertEqual(len(self.stop_dropped_notices()), 1, self.sb.notifications())
        self.assertTrue(self.sb.status()["recording"])

    def test_a_stop_pressed_in_a_gap_then_a_start_is_told(self):
        self.sb.command("start")
        self.clock.at(25, lambda: self.sb.minutes(recording=False))      # gone from 27
        self.clock.at(28, lambda: self.sb.command("stop"))
        self.clock.at(33, lambda: self.sb.command("start"))              # Minutes said "not recording" since
        self.sb.run_main(self.ap, loops=36, clock=self.clock)
        self.assertEqual(len(self.minutes_calls("record")), 2, self.sb.log())
        self.assertEqual(len(self.stop_dropped_notices()), 1, self.sb.notifications())

    def meeting_file(self, name, started, mtime):
        iso = __import__("datetime").datetime.fromtimestamp(started).astimezone().isoformat()
        path = self.sb.meetings / name
        path.write_text(f"---\ntitle: call\ndate: {iso}\n---\n## Transcript\n")
        os.utime(path, (mtime, mtime))

    def meetings_done(self):
        """The meeting files main() found for the recordings that ended (logged with their full path)."""
        return [Path(p).name for p in re.findall(r"meeting done: (/\S+)", self.sb.log())]

    def test_the_done_notice_of_ours_is_not_the_next_recording_s_file(self):
        # Ours ended in Minutes, and the user started one of their own there: the newest meeting file is that one's,
        # not ours.
        self.sb.command("start")
        self.clock.at(25, lambda: self.sb.minutes(recording=False))      # gone from 27
        theirs = []

        def their_own():
            theirs.append(self.clock.t)
            self.sb.minutes(recording=True, pid=9000, started=None)
        self.clock.at(32, their_own)
        self.clock.at(60, lambda: self.sb.minutes(recording=False, processing=False))     # theirs ends
        self.clock.at(64, lambda: self.meeting_file("theirs.md", theirs[0], self.clock.t))
        self.sb.run_main(self.ap, loops=90, clock=self.clock)
        self.assertIn("another recording in Minutes", self.sb.log())
        self.assertEqual(self.meetings_done(), [], self.sb.log())

    def test_the_done_notice_finds_the_file_by_the_recording_s_first_start(self):
        # Minutes counted the recording from a later start (the Mac asleep) and dates its file from the first: the
        # notice names that file, not the newest one.
        self.sb.command("start")
        began = []
        self.clock.at(5, lambda: began.append(self.sb.minutes_state()["started"]))
        self.clock.at(60, lambda: self.sb.minutes(started=self.sb.minutes_state()["started"] + 45))
        self.clock.at(70, lambda: self.sb.command("stop"))

        def files():
            self.meeting_file("ours.md", began[0], self.clock.t)
            self.meeting_file("older.md", began[0] - 3600, self.clock.t + 1)   # processed again meanwhile
        self.clock.at(75, files)
        self.clock.at(80, lambda: self.sb.minutes(processing=False))
        self.sb.run_main(self.ap, loops=100, clock=self.clock)
        self.assertIn("counted anew", self.sb.log())
        self.assertEqual(self.meetings_done(), ["ours.md"], self.sb.log())

    def test_a_paused_capture_that_ends_on_take_back_gets_its_notes_in_its_video(self):
        # As meeting_over() makes a video: with the meeting's live notes.
        self.sb.mic_users("us.zoom.xos")
        made = []
        self.ap.SCREEN_CAP.make_video = lambda notes: made.append(notes)
        notes = []
        self.clock.at(22, lambda: notes.append(self.sb.status()["notes"]))
        self.clock.at(25, lambda: self.sb.minutes(recording=False))

        def files_again():
            self.sb.stems(False)
            time.sleep(1.1)
            self.sb.stems(True)
        self.clock.at(28, files_again)
        self.clock.at(31, lambda: self.sb.minutes(recording=True))
        self.sb.run_main(self.ap, loops=36, clock=self.clock)
        self.assertIn("ours again", self.sb.log())
        self.assertTrue(notes[0])
        self.assertEqual([str(n) if n else n for n in made], [notes[0]])

    def its_speakers(self, into):
        """The recording's speakers file (other people's voiceprints), noted in `into`."""
        def write():
            into.append(self.ap.LIVE_ASR.path)
            self.ap.speakers.speakers_path(into[0]).write_text("{}")
        return write

    def test_a_recording_in_minutes_as_ours_runs_out_ends_our_meeting_first(self):
        # Seventh review: the take-back window ran out in the very pass another recording showed in Minutes. Our
        # meeting is ended then (here: other people's voiceprints are not kept), not left open.
        self.ap.STORE_VOICEPRINTS = False
        self.ap.TAKE_BACK_SECS = 8
        self.sb.command("start")
        first = []
        self.clock.at(18, self.its_speakers(first))
        self.clock.at(25, lambda: self.sb.minutes(recording=False))      # gone from 27, over at 35
        self.clock.at(35, lambda: self.restart_in_minutes(9000))         # the user's own, in that pass
        self.sb.run_main(self.ap, loops=40, clock=self.clock)
        self.assertIn("did not show again", self.sb.log())
        self.assertFalse(self.ap.speakers.speakers_path(first[0]).exists(), self.sb.log())
        self.assertTrue(self.sb.status()["recording"])

    def test_an_auto_start_as_ours_runs_out_ends_our_meeting_first(self):
        # Seventh review: the same, with the auto start (held while ours was gone) in that pass.
        self.ap.STORE_VOICEPRINTS = False
        self.ap.TAKE_BACK_SECS = 8
        self.ap.COOLDOWN_SECS = 0
        self.sb.mic_users("us.zoom.xos")
        first = []
        self.clock.at(18, self.its_speakers(first))
        self.clock.at(25, lambda: self.sb.minutes(recording=False))      # gone from 27, over at 35
        self.clock.at(28, self.sb.mic_users)                             # a moment free: the same call goes on
        self.clock.at(30, lambda: self.sb.mic_users("us.zoom.xos"))
        self.sb.run_main(self.ap, loops=40, clock=self.clock)
        self.assertEqual(len(self.minutes_calls("record")), 2, self.sb.log())
        self.assertFalse(self.ap.speakers.speakers_path(first[0]).exists(), self.sb.log())

    def test_the_next_recording_s_files_taken_up_a_pass_early_are_not_refused(self):
        # Seventh review: Minutes made the next recording's stem files a pass before its status showed it; the live
        # transcript moved on to them then. Ending the last meeting must not refuse them. (Minutes makes a
        # recording's files after it began: the fake clock is set back so that the files' real times come after
        # the recordings' starts, as they do.)
        self.clock = FakeClock(time.time() - 1000)
        self.sb.command("start")
        old = []
        self.clock.at(18, lambda: old.append(self.ap.LIVE_ASR.session))

        def new_files():
            self.sb.stems(False)
            time.sleep(1.1)
            self.sb.stems(True)
        self.clock.at(20, new_files)
        self.clock.at(21, lambda: self.sb.minutes(recording=True, pid=5151, started=None))
        self.sb.run_main(self.ap, loops=30, clock=self.clock)
        self.assertIn("a new recording in Minutes", self.sb.log())
        new = self.ap.LIVE_ASR.session
        self.assertNotIn(new, (None, old[0]), self.sb.log())
        self.assertNotEqual(self.ap.LIVE_ASR.refused, new)

    def test_a_mode_chosen_during_a_gap_stays_when_taken_back(self):
        # Seventh review: the user picked the room while ours was gone; back, it stays a room, in memory and in the
        # transcript's mode file alike.
        self.sb.command("start")
        before = []
        self.clock.at(20, lambda: before.append(self.ap.MODE.now))
        self.clock.at(25, lambda: self.sb.minutes(recording=False))      # gone from 27
        self.clock.at(28, lambda: self.sb.command("mode", mode="room"))
        self.clock.at(31, lambda: self.sb.minutes(recording=True))
        self.sb.run_main(self.ap, loops=36, clock=self.clock)
        self.assertIn("ours again", self.sb.log())
        self.assertEqual(before, ["call"])
        self.assertEqual((self.ap.MODE.now, self.ap.MODE.by_user), ("room", True))
        mode_file = self.ap.speakers.mode_path(self.ap.LIVE_ASR.path)
        self.assertEqual(mode_file.read_text().split(), ["room", "user"])
        self.assertEqual(self.sb.status()["mode"], "room")

    def test_a_recording_whose_status_lagged_past_the_grace_is_taken_back(self):
        # Seventh review: Minutes said "not recording" for ~20 s after our start, so ours ended before its start
        # or recorder was known. When it shows, it is ours again (stopped with its call), not one of Minutes' own.
        real, t0 = self.ap.status, self.clock.t

        def status():
            if self.clock.t - t0 < 25:
                return {"recording": False, "processing": False}
            return real()
        self.ap.status = status
        self.sb.mic_users("us.zoom.xos")
        seen = []
        self.clock.at(28, lambda: seen.append(self.sb.status()))
        self.clock.at(30, self.sb.mic_users)                             # the call ends
        self.sb.run_main(self.ap, loops=45, clock=self.clock)
        self.assertIn("ours again", self.sb.log())
        self.assertTrue(seen[0]["recording"] and seen[0]["auto"], seen)
        self.assertEqual(len(self.minutes_calls("record")), 1, self.sb.log())
        self.assertEqual(len(self.minutes_calls("stop")), 1, self.sb.log())

    def test_a_recording_the_user_starts_well_after_our_lagging_one_is_not_taken_back(self):
        # Eighth review: ours ended before Minutes ever reported it; 40 s after our `minutes record` the user starts one
        # in Minutes. That one is theirs (not stopped with the call), however close in time.
        real, t0 = self.ap.status, self.clock.t

        def status():
            if self.clock.t - t0 < 50:
                return {"recording": False, "processing": False}
            return real()
        self.ap.status = status
        self.sb.mic_users("us.zoom.xos")                                 # ours: `minutes record` at 4
        self.clock.at(44, lambda: self.sb.minutes(pid=9000, started=self.clock.t))     # the user's, at 44
        self.clock.at(55, self.sb.mic_users)                             # the call ends
        self.sb.run_main(self.ap, loops=70, clock=self.clock)
        self.assertIn("ended elsewhere", self.sb.log())
        self.assertNotIn("ours again", self.sb.log())
        self.assertEqual(self.minutes_calls("stop"), [], self.sb.log())
        st = self.sb.status()
        self.assertTrue(st["recording"] and not st["auto"], st)

    def test_a_recording_started_in_minutes_while_ours_still_drains_gets_its_own_session(self):
        # Eighth review: the window ran out while ours' transcript was still being written; a recording started in
        # Minutes then (its files come a little later) must not take up ours' session, mode or capture.
        self.ap.TAKE_BACK_SECS = 8
        self.sb.command("start")
        old = []
        self.clock.at(18, lambda: old.append(self.ap.LIVE_ASR.session))
        self.clock.at(25, lambda: self.sb.minutes(recording=False))      # gone from 27, over at 35
        self.clock.at(26, lambda: setattr(self.ap.LIVE_ASR, "running", lambda: True))   # still draining
        self.clock.at(38, lambda: self.sb.minutes(recording=True, pid=9000, started=None))   # the user's own
        between = []
        self.clock.at(42, lambda: between.append((self.ap.LIVE_ASR.session, self.ap.SCREEN_CAP.session,
                                                  self.ap.MODE.session)))

        def its_files():
            self.sb.stems(False)
            time.sleep(1.1)
            self.sb.stems(True)
        self.clock.at(43, its_files)
        self.sb.run_main(self.ap, loops=48, clock=self.clock)
        self.assertNotIn(old[0], between[0], self.sb.log())
        self.assertNotIn(self.ap.LIVE_ASR.session, (None, old[0]), self.sb.log())

    def test_the_recording_that_ended_is_the_one_whose_files_are_refused(self):
        # Eighth review: A stopped; B (ours) got its own files only late, then went in a gap and is kept; then the
        # user starts one in Minutes. B's session is the one refused and its transcriber stopped, not A's.
        self.sb.command("start")                                         # A
        self.clock.at(20, lambda: self.sb.command("stop"))
        self.clock.at(25, lambda: self.sb.command("start"))              # B, on A's files for now

        def b_files():
            self.sb.stems(False)
            time.sleep(1.1)
            self.sb.stems(True)
        self.clock.at(41, b_files)                                       # past B's START_GRACE_SECS
        b = []
        self.clock.at(42, lambda: (b.append(self.ap.LIVE_ASR.session), self.sb.minutes(recording=False)))
        self.clock.at(50, lambda: self.sb.minutes(recording=True, pid=9000, started=None))   # not B's files
        self.sb.run_main(self.ap, loops=55, clock=self.clock)
        self.assertIn("another recording in Minutes", self.sb.log())
        self.assertEqual(self.ap.LIVE_ASR.refused, b[0], self.sb.log())
        self.assertIsNone(self.ap.LIVE_ASR.session)
        self.assertNotIn("already", self.sb.log())

    def new_files(self):
        self.sb.stems(False)
        time.sleep(1.1)
        self.sb.stems(True)

    def test_the_next_recording_counted_late_keeps_its_files(self):
        # Ninth review: Minutes counted the next recording from 12 s after it made its files (its first frame); the
        # live transcript moved on to them a pass before the status showed it. They are still that one's.
        self.sb.command("start")
        old = []
        self.clock.at(18, lambda: old.append(self.ap.LIVE_ASR.session))
        self.clock.at(20, self.new_files)
        self.clock.at(21, lambda: self.sb.minutes(recording=True, pid=5151, started=self.ap.stem_born() + 12))
        self.sb.run_main(self.ap, loops=30, clock=self.clock)
        self.assertIn("a new recording in Minutes", self.sb.log())
        new = self.ap.LIVE_ASR.session
        self.assertNotIn(new, (None, old[0]), self.sb.log())
        self.assertNotEqual(self.ap.LIVE_ASR.refused, new)

    def test_a_refusal_holds_when_a_later_meeting_ends_without_files(self):
        # Ninth review: A's files were refused; B (ours, which never got files of its own) went and was not taken
        # back. Ending B must not drop A's refusal: C, started in Minutes before its own files exist, does not get A's.
        self.ap.TAKE_BACK_SECS = 8
        self.sb.command("start")                                         # A
        a = []
        self.clock.at(18, lambda: a.append(self.ap.LIVE_ASR.session))
        self.clock.at(25, lambda: self.sb.minutes(recording=False))      # A gone from 27, over at 35: refused
        self.clock.at(30, lambda: self.sb.minutes(new_stems=False))      # B's `minutes record` makes no files
        self.clock.at(36, lambda: self.sb.command("start"))              # B, on A's files: no session
        self.clock.at(38, lambda: self.sb.minutes(recording=False))      # B gone after its grace, over 8 s later
        self.clock.at(64, lambda: self.sb.minutes(recording=True, pid=9000, started=None))   # C, files to come
        seen = []
        self.clock.at(68, lambda: seen.append(self.ap.LIVE_ASR.session))
        self.sb.run_main(self.ap, loops=70, clock=self.clock)
        self.assertGreaterEqual(self.sb.log().count("did not show again"), 2, self.sb.log())
        self.assertNotEqual(seen[0], a[0], self.sb.log())
        self.assertEqual(self.ap.LIVE_ASR.refused, a[0])

    def test_without_minutes_count_the_next_recording_keeps_its_files_taken_up_early(self):
        # Ninth review: a Minutes whose status has no `duration_secs`: the next recording is told by its recorder after
        # a gap, and the files the transcript moved on to a pass before are its.
        real = self.ap.status

        def status():
            st = real()
            st.pop("duration_secs", None)
            return st
        self.ap.status = status
        self.sb.command("start")
        old = []
        self.clock.at(18, lambda: old.append(self.ap.LIVE_ASR.session))
        self.clock.at(20, self.new_files)
        self.clock.at(21, lambda: self.sb.minutes(recording=False))      # a flap...
        self.clock.at(22, lambda: self.sb.minutes(recording=True, pid=5151, started=None))   # ...then another one
        self.sb.run_main(self.ap, loops=30, clock=self.clock)
        self.assertIn("a new recording in Minutes", self.sb.log())
        new = self.ap.LIVE_ASR.session
        self.assertNotIn(new, (None, old[0]), self.sb.log())
        self.assertNotEqual(self.ap.LIVE_ASR.refused, new)

    def test_a_recording_replaced_while_the_meeting_before_drains_is_the_one_ended(self):
        # Tenth review: M0's transcript still drained when A began (the transcript moved from M0 to A then); B
        # replaced A 20 s later. A's transcriber is stopped and A's files refused, not M0's. (The fake clock is set
        # back so that the files' real times come after the recordings' starts, as they do.)
        self.clock = FakeClock(time.time() - 1000)
        self.sb.command("start")                                         # M0
        self.clock.at(18, lambda: setattr(self.ap.LIVE_ASR, "running", lambda: True))   # its tail drains on
        self.clock.at(20, lambda: self.sb.command("stop"))
        self.clock.at(24, lambda: self.sb.command("start"))              # A, its own files
        a = []

        def b_replaces_a():
            a.append(self.ap.LIVE_ASR.session)
            self.sb.minutes(recording=True, pid=9000, started=None)      # B, its files to come
        self.clock.at(44, b_replaces_a)
        self.sb.run_main(self.ap, loops=50, clock=self.clock)
        self.assertIn("a new recording in Minutes", self.sb.log())
        self.assertNotIn("already", self.sb.log())
        self.assertEqual(self.ap.LIVE_ASR.refused, a[0], self.sb.log())
        self.assertIsNone(self.ap.LIVE_ASR.session)

    def test_a_start_after_ours_went_right_after_new_files_ends_ours(self):
        # Tenth review: Minutes made ours' files anew in the last pass it was seen, then it went; the user presses
        # Start. Those files are ours' (made before our `minutes record`), not the new recording's.
        self.clock = FakeClock(time.time() - 20)                         # the files' real times about the passes'
        self.sb.command("start")
        self.clock.at(20, self.new_files)                                # ours' files made anew...
        self.clock.at(21, lambda: self.sb.minutes(recording=False))      # ...then it went: gone from 23
        ours = []

        def start():
            ours.append(self.ap.LIVE_ASR.session)
            self.sb.minutes(new_stems=False)
            self.sb.command("start")
        self.clock.at(30, start)
        self.sb.run_main(self.ap, loops=34, clock=self.clock)
        self.assertEqual(len(self.minutes_calls("record")), 2, self.sb.log())
        self.assertNotIn("already", self.sb.log())
        self.assertEqual(self.ap.LIVE_ASR.refused, ours[0], self.sb.log())

    def test_no_heavy_jobs_while_ours_may_show_again(self):
        # While ours is gone it may be recording still: no retention run, no call-gap fill beside it.
        self.sb.mic_users("us.zoom.xos")
        t0 = self.clock.t
        due = t0 + 27 - 86400
        self.ap.RETENTION_STAMP.write_text(str(due))                    # the daily run falls due in the gap
        polls = []
        real = self.ap.MEETING_RECORD.poll

        def poll(processing, recording=False):
            polls.append((self.clock.t, recording))
            return real(processing, recording)
        self.ap.MEETING_RECORD.poll = poll
        self.clock.at(25, lambda: self.sb.minutes(recording=False))      # gone from 27
        self.clock.at(33, lambda: self.sb.minutes(recording=True))
        self.sb.run_main(self.ap, loops=36, clock=self.clock)
        self.assertIn("auto recording ended elsewhere", self.sb.log())
        self.assertEqual(float(self.ap.RETENTION_STAMP.read_text()), due)   # not run
        gap = [busy for t, busy in polls if t0 + 28 <= t <= t0 + 32]
        self.assertTrue(gap and all(gap), polls)

    def test_a_recording_started_while_muted_in_a_web_call_is_the_call(self):
        # 2026-11-25: muted in a Chrome call, no app held the microphone; the recording became a room.
        self.voiceprint()
        self.sb.flag("browser-call")
        self.sb.command("start")
        self.sb.run_main(self.ap, loops=4, clock=self.clock)
        self.assertEqual(self.sb.status()["mode"], "call")

    def test_muting_in_a_web_call_does_not_stop_its_recording(self):
        # 2026-11-25: the user muted in a Chrome call, Chrome let the microphone go, and the recording was stopped
        # as if the call had ended.
        self.sb.mic_users("com.google.Chrome.helper")
        self.sb.flag("browser-call")
        self.sb.command("start")
        self.clock.at(3, self.sb.mic_users)                              # muted: Chrome lets the microphone go
        muted = []
        self.clock.at(16, lambda: muted.append([a for n, a in self.sb.calls("minutes") if a[0] == "stop"]))
        self.clock.at(17, lambda: self.sb.flag("browser-call", False))   # the call ends
        self.sb.run_main(self.ap, loops=30, clock=self.clock)
        self.assertEqual(muted, [[]])                                    # not stopped while muted
        self.assertEqual(len([a for n, a in self.sb.calls("minutes") if a[0] == "stop"]), 1)   # stopped at the end

    def test_a_zoom_call_ends_its_recording_whatever_a_browser_holds(self):
        # The web-call sign keeps only a call in a browser going: an open WebRTC tab must not keep a Zoom recording.
        self.sb.mic_users("us.zoom.xos")
        self.sb.flag("browser-call")
        self.sb.command("start")
        self.clock.at(3, self.sb.mic_users)                              # the Zoom call ends
        self.sb.run_main(self.ap, loops=16, clock=self.clock)
        self.assertEqual(len([a for n, a in self.sb.calls("minutes") if a[0] == "stop"]), 1)

    def test_no_mode_when_not_recording(self):
        self.sb.run_main(self.ap, loops=2, clock=self.clock)
        self.assertEqual(self.sb.status()["mode"], "")

    def test_a_recording_started_from_the_app_ends_with_its_call(self):
        # The user stopped and started again mid-call; when the call ends, the recording must end too.
        self.sb.mic_users("com.google.Chrome.helper")
        self.sb.command("start")
        self.clock.at(3, self.sb.mic_users)                              # the call ends
        self.sb.run_main(self.ap, loops=13, clock=self.clock)
        self.assertFalse(self.sb.status()["recording"])
        self.assertIn("the call of a recording started from the app ended", self.sb.log())

    def test_a_recording_started_from_the_app_without_a_call_goes_on(self):
        self.sb.command("start")                                         # a meeting in the room
        self.sb.run_main(self.ap, loops=12, clock=self.clock)
        self.assertTrue(self.sb.status()["recording"])
        self.assertEqual([a for n, a in self.sb.calls("minutes") if a[0] == "stop"], [])

    def test_user_stop_suppresses_auto_start_until_the_call_ends(self):
        self.sb.mic_users("us.zoom.xos")
        self.sb.run_main(self.ap, loops=10, clock=self.clock)
        self.assertTrue(self.sb.status()["recording"])
        self.sb.command("stop")
        self.sb.run_main(self.ap, loops=20, clock=self.clock)          # the call is still on: no restart
        self.assertEqual(len([a for n, a in self.sb.calls("minutes") if a[0] == "record"]), 1)
        self.assertFalse(self.sb.status()["recording"])
        self.sb.mic_users()
        self.sb.run_main(self.ap, loops=3, clock=self.clock)
        self.sb.mic_users("us.zoom.xos")                                 # a new call: recorded again
        self.sb.run_main(self.ap, loops=10, clock=self.clock)
        self.assertEqual(len([a for n, a in self.sb.calls("minutes") if a[0] == "record"]), 2)

    def test_pause_and_resume(self):
        self.sb.command("pause_auto")
        self.sb.mic_users("us.zoom.xos")
        self.sb.run_main(self.ap, loops=10, clock=self.clock)
        self.assertTrue(self.sb.status()["paused"])
        self.assertEqual([a for n, a in self.sb.calls("minutes") if a[0] == "record"], [])
        self.sb.command("resume_auto")
        self.sb.run_main(self.ap, loops=10, clock=self.clock)
        self.assertFalse(self.sb.status()["paused"])
        self.assertEqual(len([a for n, a in self.sb.calls("minutes") if a[0] == "record"]), 1)

    def test_restart_when_idle_exits_only_when_idle(self):
        import threading
        self.sb.command("start")
        self.sb.run_main(self.ap, loops=2, clock=self.clock)
        self.sb.command("restart_when_idle")
        self.sb.minutes(process_after_stop=False)
        # The request is remembered inside main(): the stop arrives while that same run is going.
        threading.Timer(0.3, lambda: self.sb.command("stop")).start()
        code = self.sb.run_main(self.ap, loops=400, clock=self.clock)
        log = self.sb.log()
        self.assertEqual(code, 0, log)                                   # exited once idle, for launchd to restart
        self.assertLess(log.index("app command: stop"), log.index("restarting on the app's request"))
        self.assertGreater(log.count("app command"), 1)                  # it kept looping while recording

    def test_minutes_unresponsive_keeps_start_stop_for_later(self):
        self.sb.minutes(fail=["status"])
        self.sb.command("start")
        self.sb.command("pause_auto")
        self.sb.run_main(self.ap, loops=2, clock=self.clock)
        self.assertTrue(self.sb.status()["paused"])                      # pause needs no Minutes
        self.assertTrue(any("Minutes" in p for p in self.sb.status()["problems"]), self.sb.status())
        self.assertTrue(list((self.sb.state / "commands").glob("*start.json")))   # start waits
        self.sb.minutes(fail=[])
        self.sb.run_main(self.ap, loops=3, clock=self.clock)
        self.assertTrue(self.sb.status()["recording"])
        self.assertEqual(self.sb.status()["problems"], [])


class CallAudioLost(unittest.TestCase):
    """Minutes records, but the call's audio stem gets only zeros: the recording is restarted once, then the
    user is told; a recording started in Minutes itself is never restarted by us."""
    RATE = 16000

    def setUp(self):
        self.sb = Sandbox(start_after=4, stop_after=6)
        self.clock = FakeClock()
        self.ap = self.sb.import_autopilot(self.clock)
        self.ap.POLL_SECS = 5
        self.ap.COPILOT_ENABLED = False
        self.minutes_dir = self.sb.home / ".minutes"

    def tearDown(self):
        self.sb.cleanup()

    def add(self, secs, sound):
        n = int(secs * self.RATE)
        with open(self.minutes_dir / "current.system.wav", "ab") as f:
            f.write(os.urandom(n * 2) if sound else b"\0" * n * 2)
        with open(self.minutes_dir / "current.voice.wav", "ab") as f:
            f.write(bytes(b | 1 for b in os.urandom(n * 2)))             # the microphone's noise floor

    def minutes(self, cmd):
        return [a for n, a in self.sb.calls("minutes") if a and a[0] == cmd]

    def talk(self):
        """The user says something (a line of the live transcript, now)."""
        path = self.ap.LIVE_ASR.path
        if path:
            ts = __import__("datetime").datetime.fromtimestamp(self.clock.time()).isoformat(timespec="seconds")
            with open(path, "a") as f:
                f.write(json.dumps({"ts": ts, "speaker": "我", "track": "voice", "text": "大家聽得到嗎"},
                                   ensure_ascii=False) + "\n")

    def overload(self):
        """Minutes warns of audio input overload, now."""
        log = self.sb.home / ".minutes" / "logs" / "minutes.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        at = __import__("datetime").datetime.fromtimestamp(self.clock.time()).astimezone().isoformat()
        with open(log, "a") as f:
            f.write('{"level":"warn","message":"audio input overload: possible audio gaps","ts":"%s"}\n' % at)

    def lost_notices(self):
        return [n for n in self.sb.notifications() if "錄不到通話聲音" in n[0]]

    def test_a_start_after_the_restarted_meeting_was_stopped_in_minutes_ends_its_last_part(self):
        # Tenth review: restarted after lost call audio (part 1 -> part 2), then stopped in Minutes and kept for
        # take-back; the user presses Start. Part 2 is the meeting's: stopped and finished, not taken on by the new
        # recording (whose files Minutes makes a little later).
        self.ap.CALL_AUDIO_RESTARTS = 1
        self.sb.mic_users("com.google.Chrome.helper")
        self.clock.at(20, lambda: self.add(30, sound=True))

        def lost():
            time.sleep(1.1)                     # recordings are named by the second their stems were made
            self.add(130, sound=False)
        self.clock.at(45, lost)
        part2 = []

        def stopped_in_minutes():
            part2.append(self.ap.LIVE_ASR.session)
            self.sb.minutes(recording=False)
        self.clock.at(100, stopped_in_minutes)                             # gone from 110

        def start():
            self.sb.minutes(new_stems=False)
            self.sb.command("start")
        self.clock.at(118, start)
        self.sb.run_main(self.ap, loops=27, clock=self.clock)
        self.assertEqual(len(self.minutes("record")), 3, self.sb.log())     # the restart, then the Start
        self.assertIn("ended elsewhere", self.sb.log())
        self.assertIn(f"screen capture stopped for {part2[0]}", self.sb.log())
        self.assertNotIn(f"screen capture resumed for {part2[0]}", self.sb.log())
        self.assertNotEqual(self.ap.LIVE_ASR.session, part2[0])
        self.assertEqual(self.ap.LIVE_ASR.refused, part2[0])

    def test_a_restart_whose_stop_failed_leaves_nothing_for_the_next_recording(self):
        # Eleventh review: the restart after lost call audio could not stop the recording, which went on; later the
        # user replaced it in Minutes, whose files the transcript took up a pass early. Those are the new recording's
        # (not "the same meeting's next part"): it keeps its transcript. (The fake clock is set back so that the
        # files' real times come after the recordings' starts, as they do.)
        self.clock = FakeClock(time.time() - 1000)
        self.ap.CALL_AUDIO_RESTARTS = 1
        self.sb.mic_users("com.google.Chrome.helper")
        self.clock.at(20, lambda: self.add(30, sound=True))
        self.clock.at(40, lambda: self.sb.minutes(fail=["stop"]))

        def lost():
            time.sleep(1.1)
            self.add(130, sound=False)
        self.clock.at(45, lost)

        def new_files():
            self.sb.stems(False)
            time.sleep(1.1)
            self.sb.stems(True)
        self.clock.at(100, new_files)
        self.clock.at(101, lambda: self.sb.minutes(recording=True, pid=5151, started=None))
        self.sb.run_main(self.ap, loops=25, clock=self.clock)
        self.assertIn("call audio restart failed", self.sb.log())
        self.assertIn("a new recording in Minutes", self.sb.log())
        new = self.ap.LIVE_ASR.session
        self.assertIsNotNone(new, self.sb.log())
        self.assertNotEqual(self.ap.LIVE_ASR.refused, new)
        self.assertIn(f"live transcriber started for {new}", self.sb.log())

    def test_the_notice_of_a_restarted_meeting_waits_for_its_last_part(self):
        # Restarted after lost call audio: the first part's meeting file is there long before the last part's. The
        # "minutes done" notice is for the recording that just ended, not for part 1.
        self.ap.CALL_AUDIO_RESTARTS = 1
        self.sb.mic_users("com.google.Chrome.helper")
        first = []
        self.clock.at(20, lambda: self.add(30, sound=True))

        def lost():
            first.append(self.sb.status()["started_at"])
            time.sleep(1.1)                     # recordings are named by the second their stems were made
            self.add(130, sound=False)
        self.clock.at(45, lost)

        def part_one_done():
            iso = __import__("datetime").datetime.fromtimestamp(first[0]).astimezone().isoformat()
            (self.sb.meetings / "part-1.md").write_text(f"---\ntitle: call\ndate: {iso}\n---\n## Transcript\n")
        self.clock.at(80, part_one_done)
        self.clock.at(85, self.sb.mic_users)                               # the call ends
        self.sb.run_main(self.ap, loops=45, clock=self.clock)
        self.assertEqual(len(self.minutes("record")), 2, self.sb.log())     # restarted once
        self.assertFalse(self.sb.status()["recording"])
        self.assertNotIn("meeting done", self.sb.log())

    def test_restarted_once_then_the_user_is_told(self):
        self.ap.CALL_AUDIO_RESTARTS = 1                                    # one restart allowed here
        self.sb.mic_users("com.google.Chrome.helper")
        self.sb.run_main(self.ap, loops=3, clock=self.clock)              # the call is recorded
        self.assertEqual(len(self.minutes("record")), 1)
        title = self.sb.status()["title"]
        self.add(30, sound=True)
        self.sb.run_main(self.ap, loops=4, clock=self.clock)
        self.assertEqual(self.minutes("stop"), [])                         # the call is heard
        first = self.ap.LIVE_ASR.path
        sp = self.ap.speakers
        sp.speakers_path(first).write_text(json.dumps({"A": {"vector": [0.1] * 4, "count": 9}}))
        sp.names_path(first).write_text(json.dumps({"A": "Alice Wong"}))
        time.sleep(1.1)                         # recordings are named by the second their stems were made
        self.add(130, sound=False)                                         # its audio stops reaching Minutes
        self.sb.run_main(self.ap, loops=4, clock=self.clock)
        self.assertEqual(len(self.minutes("stop")), 1)
        second = self.ap.LIVE_ASR.path
        self.assertNotEqual(second, first)
        # The same call goes on: its speakers and the names given so far carry over to the new recording.
        self.assertEqual(json.loads(sp.names_path(second).read_text()), {"A": "Alice Wong"})
        self.assertEqual(json.loads(sp.speakers_path(second).read_text())["A"]["count"], 9)
        records = self.minutes("record")
        self.assertEqual(len(records), 2)
        self.assertEqual(records[1][records[1].index("--title") + 1], title)   # the same meeting
        self.assertIn("已重新開始錄音", self.lost_notices()[-1][1])
        self.assertTrue(self.sb.status()["recording"])
        self.assertEqual(self.sb.status()["problems"], [])

        self.add(130, sound=False)                                         # the new recording did not help
        self.sb.run_main(self.ap, loops=6, clock=self.clock)
        self.assertEqual(len(self.minutes("stop")), 1)                     # no second restart
        self.assertIn("停止錄音", self.lost_notices()[-1][1])
        self.assertEqual(len(self.lost_notices()), 2)
        self.assertIn("⚠️ 錄不到通話聲音", self.sb.status()["problems"])
        self.add(130, sound=False)
        self.sb.run_main(self.ap, loops=6, clock=self.clock)
        self.assertEqual(len(self.lost_notices()), 2)                      # told once per call

        self.sb.mic_users()                                                # the call ends
        self.sb.run_main(self.ap, loops=4, clock=self.clock)
        self.assertFalse(self.sb.status()["recording"])
        self.assertEqual(self.sb.status()["problems"], [])

    def test_a_call_lost_for_good_keeps_the_others_on_the_microphone_until_it_is_back(self):
        # G-10: no restart left, the call's audio still lost: room mode for now (the microphone keeps the others
        # it hears from the speakers), and call mode again once the call's audio returns.
        self.ap.CALL_AUDIO_RESTARTS = 0
        vp = self.sb.home / ".config" / "meeting-copilot" / "voiceprint.json"
        vp.parent.mkdir(parents=True, exist_ok=True)
        vp.write_text("{}")                                              # room mode tells the user apart
        self.sb.mic_users("com.google.Chrome.helper")
        self.sb.run_main(self.ap, loops=3, clock=self.clock)
        self.assertEqual(self.sb.status()["mode"], "call")
        self.add(30, sound=True)
        self.add(130, sound=False)
        for at in (12, 22, 32, 42):
            self.clock.at(at, lambda: self.add(10, sound=True))          # the call's audio comes back, and stays
        modes = []
        self.clock.at(11, lambda: modes.append(self.sb.status()["mode"]))
        self.sb.run_main(self.ap, loops=12, clock=self.clock)
        self.assertEqual(modes, ["room"])                                # while lost: room mode for now
        self.assertIn("現場模式", self.lost_notices()[-1][1])
        self.assertEqual(self.sb.status()["mode"], "call")                # back to call mode
        self.assertTrue([n for n in self.sb.notifications() if "通話聲音回來了" in n[0]])
        self.assertEqual(self.minutes("stop"), [])

    def test_a_call_never_heard_is_restarted_and_tried_again_later(self):
        # 2026-11-25: the call's audio never reached Minutes, while the user talked; then a restart that does not
        # help is tried again, after a longer wait.
        self.sb.mic_users("com.google.Chrome.helper")
        self.sb.run_main(self.ap, loops=3, clock=self.clock)
        self.talk()
        self.overload()
        self.add(130, sound=False)
        self.sb.run_main(self.ap, loops=4, clock=self.clock)
        self.assertEqual(len(self.minutes("stop")), 1)                     # restarted, never heard
        self.assertEqual(len(self.minutes("record")), 2)
        time.sleep(1.1)
        self.add(130, sound=False)                                         # still nothing
        self.sb.run_main(self.ap, loops=6, clock=self.clock)
        self.talk()
        self.assertEqual(len(self.minutes("stop")), 1)                     # not yet: the wait grows
        self.add(130, sound=False)
        self.clock.at(60, self.talk)
        self.clock.at(60, self.overload)
        self.sb.run_main(self.ap, loops=30, clock=self.clock)
        self.assertEqual(len(self.minutes("stop")), 2)                     # tried again later
        self.assertTrue(self.sb.status()["recording"])

    def test_silence_after_the_call_ends_restarts_nothing(self):
        # Once the call has ended, its silence must not be taken for lost audio (no restart).
        self.sb.mic_users("com.google.Chrome.helper")
        self.sb.command("start")
        self.clock.at(10, lambda: self.add(30, sound=True))
        self.clock.at(25, lambda: (self.sb.mic_users(), self.add(130, sound=False)))   # the call ends
        self.sb.run_main(self.ap, loops=12, clock=self.clock)
        self.assertEqual(len(self.minutes("record")), 1)
        self.assertEqual(len(self.minutes("stop")), 1)                     # ended with the call
        self.assertEqual(self.lost_notices(), [])
        self.assertNotIn("call audio silent", self.sb.log())

    def test_a_recording_started_in_minutes_is_only_reported(self):
        self.sb.mic_users("com.google.Chrome.helper")
        self.sb.minutes(recording=True)
        self.sb.stems(True)
        self.sb.run_main(self.ap, loops=2, clock=self.clock)
        self.add(30, sound=True)
        self.sb.run_main(self.ap, loops=3, clock=self.clock)
        self.add(130, sound=False)
        self.sb.run_main(self.ap, loops=4, clock=self.clock)
        self.assertEqual(self.minutes("stop"), [])
        self.assertEqual(self.minutes("record"), [])
        self.assertEqual(len(self.lost_notices()), 1)
        self.assertIn("停止錄音", self.lost_notices()[0][1])

    def test_a_slow_mic_helper_does_not_end_the_call(self):
        # mic-users can time out on a Mac too busy to answer; that must not read as "nobody on the call", or
        # an automatic recording would be stopped after stop_after_secs.
        self.sb.mic_users("com.google.Chrome.helper")
        self.sb.run_main(self.ap, loops=3, clock=self.clock)
        self.assertTrue(self.sb.status()["recording"])
        self.sb.flag("mic-users-fail")
        self.sb.run_main(self.ap, loops=10, clock=self.clock)              # 50 s without an answer
        self.assertEqual(self.minutes("stop"), [])
        self.assertTrue(self.sb.status()["recording"])
        self.sb.flag("mic-users-fail", False)
        self.sb.mic_users()                                                # it answers again: the call ended
        self.sb.run_main(self.ap, loops=10, clock=self.clock)
        self.assertEqual(len(self.minutes("stop")), 1)

    def test_a_failed_restart_is_reported(self):
        self.sb.mic_users("com.google.Chrome.helper")
        self.sb.run_main(self.ap, loops=3, clock=self.clock)
        self.add(30, sound=True)
        self.sb.run_main(self.ap, loops=3, clock=self.clock)
        self.sb.minutes(fail=["record"])
        self.add(130, sound=False)
        self.sb.run_main(self.ap, loops=4, clock=self.clock)
        self.assertEqual(len(self.minutes("stop")), 1)
        self.assertIn("停止錄音", self.lost_notices()[0][1])
        self.assertIn("call audio restart failed", self.sb.log())


if __name__ == "__main__":
    unittest.main()
