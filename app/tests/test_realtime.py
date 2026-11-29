"""Unit tests for app/lib/realtime.py: question detection, the batch question window and the instant
explainer, run against the fake `claude` in tests/fakes/bin."""
import os
import sys
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import FAKES_BIN, FakeOpenAI, Sandbox  # noqa: E402


class Collectors:
    """write/notify/log/remember targets for the explainer."""

    def __init__(self):
        self.written, self.notified, self.logged, self.remembered = [], [], [], []
        self.lock = threading.Lock()

    def write(self, text):
        self.written.append(text)

    def notify(self, title, text, **kw):
        self.notified.append((title, text, kw))

    def log(self, msg):
        self.logged.append(msg)

    def remember(self, entry):
        self.remembered.append(entry)

    @property
    def notes(self):
        return "".join(self.written)


class Helpers(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sb = Sandbox()
        cls.rt = cls.sb.import_module("realtime")

    @classmethod
    def tearDownClass(cls):
        cls.sb.cleanup()

    def test_question_detection(self):
        rt = self.rt
        for text in ("這要怎麼做", "為什麼會這樣", "what's the difference", "A vs B", "有沒有人知道", "可以嗎？"):
            self.assertTrue(rt.looks_like_question(text), text)
        for text in ("我下午寄出去", "somewhat later", "whoever did it", "好的沒問題"):
            self.assertFalse(rt.looks_like_question(text), text)

    def test_worth_asking_and_similar(self):
        rt = self.rt
        self.assertTrue(rt.worth_asking("這個你們那邊會不會拖到交貨日"))
        self.assertFalse(rt.worth_asking("嗯"))
        self.assertTrue(rt.similar("排程功能下週二上線", "排程功能下週二要上線"))
        self.assertFalse(rt.similar("排程功能下週二上線", "請假單系統改版"))
        self.assertTrue(rt.similar("a", "a"))
        self.assertFalse(rt.similar("a", "b"))

    def test_filler_only(self):
        rt = self.rt
        for text in ("對", "好。", "呃", "對對對", "喔對啊", "對然後", "那個", "是的。", "ok ok", "OK.", "Yeah, um", "哦好好"):
            self.assertTrue(rt.filler_only(text), text)
        for text in ("", "。", "就這樣", "聽得到嗎", "以上", "在樓上", "we did", "哦，下雨", "好天氣", "ok然後吃飯", "okra"):
            self.assertFalse(rt.filler_only(text), text)

    def test_answer_header(self):
        header = self.rt.i18n.Lang.header
        everyone, alex = "對象：大家，在說明進度", "對象：Alex，在提問"
        self.assertIsNone(header([everyone]))                                      # the kind comes next
        self.assertEqual(header([everyone, "略過"]), ("skip", "", 2, everyone))
        self.assertIsNone(header([alex, "問我"]))                                  # the question comes next
        self.assertEqual(header([alex, "問我", "問進度"]), ("to_me", "問進度", 3, alex))
        self.assertEqual(header(["Addressee: everyone", "QUESTION", "why"]), ("question", "why", 3, "Addressee: everyone"))
        self.assertEqual(header(["問題", "什麼是 gRPC"]), ("question", "什麼是 gRPC", 2, ""))   # kind first still reads
        self.assertEqual(header(["略過"]), ("skip", "", 1, ""))
        self.assertEqual(header(["什麼是 gRPC", "答案"]), ("skip", "", 1, ""))                # no kind: off the format
        english = 'Quinn wonders aloud "晚餐要煮什麼" and names nobody, not even Alex. Verdict: 略過'
        self.assertEqual(header([english, "Quinn 在想晚餐，沒人問 Alex，略過。"]), ("skip", "", 1, ""))
        self.assertEqual(header([alex, "2. 問我", "問進度"]), ("to_me", "問進度", 3, alex))

    def test_stamp_and_known_terms(self):
        rt = self.rt
        self.assertEqual(rt.stamp("2001-02-03T04:05:06"), "04:05:06")
        self.assertRegex(rt.stamp("bad"), r"^\d\d:\d\d:\d\d$")
        p = self.sb.root / "known.txt"
        p.write_text("# comment\nKubernetes\n\n  gRPC  \n")
        self.assertEqual(rt.load_known_terms(p), ["Kubernetes", "gRPC"])
        self.assertEqual(rt.load_known_terms(self.sb.root / "missing.txt"), [])

    def test_sandbox_dir_is_created_under_home(self):
        path = Path(self.rt.sandbox())
        self.assertTrue(path.is_dir())
        self.assertTrue(str(path).startswith(str(self.sb.home)))


class FakeExplainer:
    def __init__(self):
        self.submitted = []

    def submit(self, priority, line, context, screen, judged=False):
        self.submitted.append((priority, line, context, screen, judged))


class Window(unittest.TestCase):
    def setUp(self):
        self.sb = Sandbox()
        self.rt = self.sb.import_module("realtime")
        import i18n
        self.lang = i18n.Lang({"user": {"language": "zh-TW"}})
        self.explainer = FakeExplainer()
        self.logs = []
        self.window = self.rt.QuestionWindow(llm=self.rt.llm.ClaudeCLI(str(FAKES_BIN / "claude")), model="fake",
                                             user="Alex", aliases=("alex",), lang=self.lang,
                                             explainer=self.explainer, log=self.logs.append)

    def tearDown(self):
        self.sb.cleanup()

    def test_a_check_by_another_service(self):
        fake = FakeOpenAI(reply="1 Q\n")
        try:
            self.window.llm, self.window.model = self.rt.llm.OpenAICompatible(fake.url, model="small"), "small"
            self.window._check([("[其他人 A] 這個要怎麼接", "[我] 前文", "")])
            self.assertEqual([s[:2] for s in self.explainer.submitted], [(1, "[其他人 A] 這個要怎麼接")])
            self.assertEqual(fake.requests[0]["body"]["model"], "small")
            fake.status = 500
            self.window._check([("[其他人 A] 那這個呢", "", "")])
            self.assertTrue(any("the model failed (500)" in m for m in self.logs), self.logs)
        finally:
            fake.close()

    def test_check_submits_marked_lines_only(self):
        self.sb.flag("window-reply", text="2 M\n1 q\nnonsense\n9 Q\n0 M\n")
        batch = [("[其他人 A] 第一句", "ctx", ""), ("[其他人 B] Alex 第二句", "ctx", "screen")]
        self.window._check(batch)
        self.assertEqual([(p, l, j) for p, l, _, _, j in self.explainer.submitted],
                         [(0, "[其他人 B] Alex 第二句", True), (1, "[其他人 A] 第一句", True)])
        self.assertTrue(any("2 marked" in m for m in self.logs), self.logs)
        prompt = self.sb.claude_calls()[-1]["prompt"]
        self.assertIn("1 [其他人 A] 第一句", prompt)
        self.assertIn("alex", prompt)

    def test_check_logs_a_failed_claude(self):
        self.sb.flag("claude-fail")
        self.window._check([("x", "", "")])
        self.assertEqual(self.explainer.submitted, [])
        self.assertTrue(any("the model failed" in m for m in self.logs), self.logs)

    def test_batching_loop_flushes_after_the_window(self):
        self.rt.WINDOW_SECS = 0.3
        self.sb.flag("window-reply", text="1 Q\n")
        self.window.seen("[我] 前文")
        self.window.add("[其他人 A] 這是什麼", "")
        self.assertTrue(self.sb.wait_for(lambda: self.explainer.submitted, timeout=5))
        self.assertEqual(self.explainer.submitted[0][1], "[其他人 A] 這是什麼")
        self.assertIn("[我] 前文", self.explainer.submitted[0][2])       # earlier lines travel as context
        self.window.reset()
        self.assertEqual((self.window.pending, list(self.window.recent)), ([], []))


class Explainer(unittest.TestCase):
    def setUp(self):
        self.sb = Sandbox()
        self.rt = self.sb.import_module("realtime")
        import i18n
        self.lang = i18n.Lang({"user": {"language": "zh-TW"}})
        self.c = Collectors()
        self.lock = threading.Lock()

    def tearDown(self):
        self.sb.cleanup()

    def explainer(self, **kw):
        args = dict(llm=self.rt.llm.ClaudeCLI(str(FAKES_BIN / "claude")), model="fake", verify_model="fake-big",
                    user="Alex", aliases=("alex",), detail="medium", known_terms=["gRPC"], web_verify=False, max_per_minute=2,
                    write=self.c.write, notify=self.c.notify, log=self.c.log, remember=self.c.remember,
                    stream_lock=self.lock, lang=self.lang)
        args.update(kw)
        return self.rt.UrgentExplainer(**args)

    def test_submit_dedupes_and_orders_by_priority(self):
        ex = self.explainer()
        ex.q = type("Q", (), {"items": [], "put": lambda s, x: s.items.append(x)})()   # no worker drains it
        ex.submit(1, "line a", "", "")
        ex.submit(0, "line b", "", "")
        ex.answered.add("line a")
        ex.submit(1, "line a", "", "")                                     # already answered: ignored
        self.assertEqual([(i[0], i[2]) for i in ex.q.items], [(1, "line a"), (0, "line b")])
        self.assertEqual(ex.q.items[0][-1], ex.generation)

    def test_claim_and_rate_limit(self):
        ex = self.explainer()
        self.assertTrue(ex._claim("q1"))
        self.assertFalse(ex._claim("q1"))
        self.assertTrue(ex._count_question())
        self.assertTrue(ex._count_question())
        self.assertFalse(ex._count_question())                            # max_per_minute = 2
        ex.reset()
        self.assertTrue(ex._claim("q1"))                                    # a new meeting may ask again
        self.assertTrue(ex._count_question())

    def test_answer_streams_into_the_notes(self):
        ex = self.explainer()
        ex._answer(1, "[其他人 B] 什麼是 WebSocket", "ctx", "", time.time(), judged=False, gen=ex.generation)
        notes = self.c.notes
        self.assertIn("### 💡", notes)
        self.assertIn("這是假的回答第一句", notes)
        self.assertNotIn("對象", notes)                                     # whom it was said to stays out
        self.assertTrue(notes.endswith("\n"))
        self.assertEqual(len(self.c.notified), 2, self.c.notified)         # "generating" then the answer
        self.assertTrue(self.c.remembered[0].startswith("answered: "))
        self.assertTrue(any("explain: question" in m for m in self.c.logged), self.c.logged)
        prompt = self.sb.claude_calls()[-1]["prompt"]
        self.assertIn("gRPC", prompt)                                       # known terms reach the prompt
        self.assertIn("什麼是 WebSocket", prompt)

    def test_to_me_label_and_skip(self):
        ex = self.explainer()
        self.sb.flag("urgent-kind", text="問我")
        ex._answer(0, "[其他人 A] Alex 你覺得呢", "", "", time.time(), gen=ex.generation)
        self.assertIn(self.lang.t("answer_to_me"), self.c.notes)
        self.c.written.clear()
        self.sb.flag("urgent-addressee", text="Bella")         # "問我" for a line said to someone else
        ex._answer(0, "[其他人 A] Bella 你覺得呢", "", "", time.time(), gen=ex.generation)
        self.assertNotIn(self.lang.t("answer_to_me"), self.c.notes)
        self.assertIn("### 💡", self.c.notes)
        self.sb.flag("urgent-addressee", False)
        self.c.written.clear()
        self.sb.flag("urgent-kind", text="略過")
        ex._answer(1, "[其他人 A] 好的", "", "", time.time(), gen=ex.generation)
        self.assertEqual(self.c.notes, "")
        self.assertTrue(any("skipped" in m for m in self.c.logged))

    def test_the_one_who_spoke_last_is_named_in_the_prompt(self):
        # "你" in a question right after someone's update is mostly said to that person, not to the user: the prompt
        # names who spoke last.
        rt = self.rt
        context = "[Bella] 我把花圃的土翻好了\n[Bella] 明天開始播種\n[Carl] 好"
        self.assertEqual(rt.previous_speaker(context, "[Carl] 那你打算種哪幾種"), "Bella")
        self.assertEqual(rt.previous_speaker("[我] 我做完了", "[Carl] 你那邊呢"), "我")
        self.assertIsNone(rt.previous_speaker("[Carl] 第一句\nno tag", "[Carl] 第二句"))
        self.assertIsNone(rt.previous_speaker("", "[Carl] 你呢"))
        # A short line whose voice was not told ("其他人") may be anyone, the asker included: it is passed over.
        self.assertEqual(rt.previous_speaker("[我] 我做完了\n[其他人] 好", "[Carl] 那你下一步呢", unknown="其他人"), "我")
        self.assertEqual(rt.previous_speaker("[Bella] 我在翻土\n[其他人] 嗯", "[其他人] 那你打算種哪幾種", unknown="其他人"),
                         "Bella")
        self.assertIsNone(rt.previous_speaker("[其他人] 好\n[其他人] 對", "[Carl] 你呢", unknown="其他人"))
        # Only the lines just before count: after a long turn of the asker's own, nobody "just spoke".
        long_turn = "[我] 我先說\n" + "[Carl] 接著我報告\n" * rt.PREVIOUS_LINES
        self.assertIsNone(rt.previous_speaker(long_turn, "[Carl] 那你們這邊呢"))
        self.assertEqual(rt.previous_speaker(long_turn.split("\n", 2)[0] + "\n[Carl] 好", "[Carl] 那你呢"), "我")
        self.assertIsNone(rt.tag_of("no tag"))
        ex = self.explainer()
        self.sb.flag("urgent-kind", text="問我")
        ex._answer(1, "[Carl] 那你打算種哪幾種", context, "", time.time(), gen=ex.generation)
        prompt = self.sb.claude_calls()[-1]["prompt"]
        self.assertIn("最後一位發言的是 [Bella]，不是 Alex", prompt)
        self.assertTrue(any("explain: to_me" in m and "(對象：Alex" in m for m in self.c.logged), self.c.logged)
        ex._answer(1, "[Carl] 你那邊呢", "[我] 我做完了", "", time.time(), gen=ex.generation)
        self.assertIn("最後一位發言的是 [我]，也就是 Alex 本人", self.sb.claude_calls()[-1]["prompt"])
        ex._answer(1, "[Carl] 那你下一步呢", "[我] 我做完了\n[其他人] 好", "", time.time(), gen=ex.generation)
        self.assertIn("最後一位發言的是 [我]，也就是 Alex 本人", self.sb.claude_calls()[-1]["prompt"])
        ex._answer(1, "[Carl] 大家有問題嗎", "", "", time.time(), gen=ex.generation)
        self.assertNotIn("最後一位發言的是", self.sb.claude_calls()[-1]["prompt"])

    def test_an_answer_from_another_service(self):
        # [llm] provider = "openai": the same prompt, streamed back in the OpenAI chat format; no check online.
        fake = FakeOpenAI(reply="對象：大家，在提問\n問題\n什麼是 WebSocket\n一種雙向連線的協定。\n")
        try:
            service = self.rt.llm.OpenAICompatible(fake.url, key="k", model="some-model")
            ex = self.explainer(llm=service, model="some-model", web_verify=True)
            ex._answer(1, "[其他人 B] 什麼是 WebSocket", "[我] 前文", "", time.time(), gen=ex.generation)
            self.assertIn("什麼是 WebSocket\n一種雙向連線的協定。", self.c.notes)
            sent, = fake.requests                                            # one call: the answer, not checked online
            self.assertEqual((sent["body"]["model"], sent["body"]["stream"]), ("some-model", True))
            self.assertIn("觸發句：\n[其他人 B] 什麼是 WebSocket", sent["body"]["messages"][1]["content"])
            self.assertTrue(any("explain: question" in m for m in self.c.logged), self.c.logged)
            fake.status = 401
            ex._answer(1, "[其他人 B] 什麼是 gRPC 串流", "", "", time.time(), gen=ex.generation)
            self.assertTrue(any("explain: the model failed (401)" in m for m in self.c.logged), self.c.logged)
            self.assertNotIn("gRPC 串流", self.c.notes)
        finally:
            fake.close()

    def test_questions_just_answered_go_into_the_next_prompt(self):
        ex = self.explainer()
        ex._answer(1, "[其他人 B] 週五的聚餐可以改到週六嗎", "", "", time.time(), gen=ex.generation)
        (_, question), = ex.answers
        ex._answer(1, "[其他人 B] 我是說聚餐延一天", "", "", time.time(), gen=ex.generation)
        self.assertIn(f"剛回答過（最近幾分鐘）：{question}\n", self.sb.claude_calls()[-1]["prompt"])
        ex.answers.clear()
        ex.answers.append((time.time() - self.rt.JUST_ANSWERED_SECS - 1, question))  # long ago: left out
        self.assertEqual(ex.just_answered(), "")
        ex.answers.append((time.time(), question))
        ex.reset()                                                          # a new meeting
        self.assertEqual(ex.just_answered(), "")

    def test_old_generation_never_writes_into_the_new_meeting(self):
        ex = self.explainer()
        old = ex.generation
        ex.reset()
        ex._answer(1, "[其他人 B] 什麼是 WebSocket", "", "", time.time(), gen=old)
        self.assertEqual(self.c.notes, "")

    def test_duplicate_claim_and_rate_limit_stop_the_answer(self):
        ex = self.explainer(max_per_minute=1)
        ex.answered.add("[其他人 B] 什麼是 WebSocket")
        ex._answer(1, "[其他人 B] 什麼是 WebSocket", "", "", time.time(), gen=ex.generation)
        self.assertEqual(self.c.notes, "")
        ex.answered.clear()
        ex.recent.extend([time.time()])                                     # the cap for this minute is used up
        ex._answer(1, "[其他人 B] 什麼是 gRPC", "", "", time.time(), gen=ex.generation)
        self.assertEqual(self.c.notes, "")
        self.assertTrue(any("rate limit" in m for m in self.c.logged), self.c.logged)

    def test_a_subtitle_written_at_that_moment_does_not_stop_the_answer_streaming(self):
        # The lock is busy for an instant (a subtitle or transcript line being written): the answer waits for it
        # and streams, rather than being held back and written whole.
        real = threading.Lock()

        class Instant:
            def acquire(self, blocking=True, timeout=-1):
                return False if not blocking else real.acquire(timeout=timeout)

            def release(self):
                real.release()

            def __enter__(self):
                real.acquire()

            def __exit__(self, *a):
                real.release()
        ex = self.explainer(stream_lock=Instant())
        ex._answer(1, "[其他人 B] 什麼是 WebSocket", "", "", time.time(), gen=ex.generation)
        self.assertIn("### 💡", self.c.notes)
        self.assertGreater(len(self.c.written), 2)                          # streamed piece by piece

    def test_answer_waits_for_a_streaming_answer_then_writes_whole(self):
        ex = self.explainer()
        seen_while_held = []
        self.lock.acquire()                                                 # another answer is streaming

        def release_later():
            time.sleep(0.8)
            seen_while_held.append(self.c.notes)
            self.lock.release()
        threading.Thread(target=release_later).start()
        ex._answer(1, "[其他人 B] 什麼是 WebSocket", "", "", time.time(), gen=ex.generation)
        self.assertEqual(seen_while_held, [""])                             # nothing while the lock was held
        self.assertIn("### 💡", self.c.notes)                                 # then the whole answer at once
        self.assertEqual(self.c.notes.count("### 💡"), 1)

    def test_watchdog_kills_a_stuck_claude(self):
        self.rt.ANSWER_TIMEOUT_SECS = 1
        self.sb.flag("claude-delay", text="5")
        ex = self.explainer()
        t0 = time.time()
        ex._answer(1, "[其他人 B] 什麼是 WebSocket", "", "", time.time(), gen=ex.generation)
        self.assertLess(time.time() - t0, 4)
        self.assertEqual(self.c.notes, "")

    def test_verify_writes_only_corrections(self):
        ex = self.explainer(web_verify=True)
        ex._verify("什麼是 WebSocket", "一個答案")
        self.assertEqual(self.c.notes, "")                                  # "OK": nothing to add
        self.sb.flag("verify-reply", text="WebSocket 不是 HTTP/2 的一部分")
        ex._verify("什麼是 WebSocket", "一個答案")
        self.assertIn("WebSocket 不是 HTTP/2", self.c.notes)
        self.assertIn(self.lang.t("verify_label") if "verify_label" in self.lang.s else "", self.c.notes)
        self.sb.flag("claude-fail")
        self.c.written.clear()
        ex._verify("q", "a")
        self.assertEqual(self.c.notes, "")
        self.assertTrue(any("verify failed" in m for m in self.c.logged))

    def test_workers_process_submitted_lines(self):
        ex = self.explainer()
        ex.submit(1, "[其他人 B] 什麼是 WebSocket", "ctx", "")
        self.assertTrue(self.sb.wait_for(lambda: "### 💡" in self.c.notes, timeout=10), self.c.logged)
        self.rt.STALE_SECS = 0
        ex.submit(1, "[其他人 B] 什麼是 gRPC", "", "")                      # queued "long ago": dropped
        self.assertTrue(self.sb.wait_for(lambda: any("stale" in m for m in self.c.logged), timeout=5))

    def test_a_question_in_another_language_gets_an_answer_to_read_out_and_a_gloss(self):
        ex = self.explainer(bilingual=True)
        ex._answer(1, "[Bella] What is the SLA for this API?", "", "", time.time(), gen=ex.generation)
        prompt = self.sb.claude_calls()[-1]["prompt"]
        self.assertIn("觸發句不是用繁體中文（台灣）說的", prompt)
        self.assertIn("先用觸發句的語言寫", prompt)                           # the model tells which language it is
        self.assertIn("「> 」開頭", prompt)                                   # the gloss lines the App shows apart
        self.assertIn("繁體中文（台灣）", prompt)
        self.assertRegex(self.c.notes, r"\n### 💡 .* ⇄\n")                   # the App splits only marked answers
        # The notification of a two-language answer is its gloss, without the marks.
        self.sb.flag("urgent-answer", text="Yes, we can ship it on Tuesday.\n> 可以，週二能出貨。\n> 測試都過了。\n")
        ex._answer(1, "[Bella] Can we ship it on Tuesday?", "", "", time.time(), gen=ex.generation)
        self.assertEqual(self.c.notified[-1][1], "可以，週二能出貨。 測試都過了。")
        self.sb.flag("urgent-answer", False)
        # One rule on the answer's language: the base prompt's fixed one gives way to the hint's.
        self.assertNotIn("用台灣繁體中文，專有名詞", prompt)
        self.assertIn("第四行起照最後的說明用兩種語言寫回答", prompt)
        self.c.written.clear()
        ex._answer(1, "[Bella] 這個 API 的 SLA 是多少", "", "", time.time(), gen=ex.generation)
        self.assertNotIn("觸發句不是用", self.sb.claude_calls()[-1]["prompt"])   # the user's own language: one answer
        self.assertIn("第四行起寫回答。用台灣繁體中文，", self.sb.claude_calls()[-1]["prompt"])   # as before
        for family in ("zh", "zh-hans", "en"):                              # every language's prompt has the rule
            self.assertIn(self.rt.i18n.ANSWER_LANGUAGE[family], self.rt.i18n.URGENT_PROMPT[family], family)
        self.assertNotIn("⇄", self.c.notes)
        off = self.explainer(bilingual=False)
        off._answer(1, "[Bella] What is the SLA for this API?", "", "", time.time(), gen=off.generation)
        self.assertNotIn("觸發句不是用", self.sb.claude_calls()[-1]["prompt"])   # switched off: as before
        self.assertNotIn("⇄", self.c.notes)
        en = self.explainer(bilingual=True, lang=self.rt.i18n.Lang({"user": {"language": "en"}}))
        en._answer(1, "[Bella] 這個 API 的 SLA 是多少", "", "", time.time(), gen=en.generation)
        prompt = self.sb.claude_calls()[-1]["prompt"]
        self.assertIn("The trigger line was not said in English", prompt)
        self.assertIn("in the language the question was asked in", prompt)
        self.assertNotIn("Chinese", prompt.split("Trigger:")[-1])           # no language named


class TwoLanguages(unittest.TestCase):
    """[bilingual]: which language a line is in, the second language, live subtitles and the notes' second line."""

    def setUp(self):
        self.sb = Sandbox()
        self.rt = self.sb.import_module("realtime")
        self.i18n = self.rt.i18n
        self.lang = self.i18n.Lang({"user": {"language": "zh-TW"}})
        self.c = Collectors()

    def tearDown(self):
        self.sb.cleanup()

    def test_the_language_of_a_line(self):
        tl = self.i18n.text_language
        self.assertEqual(tl("我們下週二上線"), "zh")
        self.assertEqual(tl("Can we ship it on Tuesday?"), "en")
        self.assertEqual(tl("這個 deadline 是 next Friday 嗎"), "zh")     # Chinese with English words in it
        self.assertEqual(tl("Can we 改 the schedule"), "en")
        self.assertEqual(tl("這 PR 的 CI pipeline failed 了嗎"), "zh")       # a Taiwanese tech meeting's Chinese
        self.assertEqual(tl("Kubernetes Docker Terraform"), "en")
        # ・ and ー are used in Chinese names too: not kana.
        self.assertEqual((tl("麥可・喬丹"), tl("布萊恩・陳")), ("zh", "zh"))
        # Neither Chinese nor English: another language, not named.
        self.assertEqual((tl("ミーティングを始めます"), tl("회의를 시작하겠습니다"), tl("Привет всем")),
                         ("other", "other", "other"))
        self.assertEqual((tl(""), tl("123 !?")), ("", ""))

    def test_a_line_in_neither_language_is_foreign_to_both_and_gets_a_subtitle(self):
        # Bilingual features work between Chinese and English; a Japanese or Spanish line in a Chinese user's meeting
        # is still another language: it is translated into the user's, and no language is named.
        sub = self.subtitler()
        japanese, spanish = "ミーティングを始めましょう", "¿Podemos lanzar la versión el martes?"
        self.assertTrue(sub.wants(japanese) and sub.wants(spanish))
        sub._translate([("10:00:03", "其他人 A", japanese, ""), ("10:00:04", "其他人 B", spanish, "")])
        self.assertEqual(self.c.notes.count("↳"), 2)
        prompt = self.sb.claude_calls()[-1]["prompt"]
        self.assertIn("逐句翻譯成繁體中文（台灣）", prompt)
        self.assertNotIn("日文", prompt)
        self.assertNotIn("西班牙", prompt)
        en = self.subtitler(lang=self.i18n.Lang({"user": {"language": "en"}}))
        self.assertTrue(en.wants(japanese))                                  # foreign to an English user too
        self.assertFalse(en.wants(spanish))                                  # Latin letters: the English side

    def test_the_second_language(self):
        second = self.i18n.second_language
        self.assertEqual(second("auto", "zh"), "en")                         # Chinese and English for each other
        self.assertEqual(second("auto", "zh-hans"), "en")
        self.assertEqual(second("auto", "en"), "zh-TW")
        self.assertEqual(second("zh-CN", "zh"), "zh-CN")                    # the other Chinese script, by hand
        self.assertEqual(second("zh-TW", "zh-hans"), "zh-TW")
        self.assertEqual(second("zh-CN", "en"), "zh-CN")
        self.assertEqual(second("zh-TW", "zh"), "en")                        # the user's own: as auto
        self.assertEqual(second("en", "en"), "zh-TW")
        self.assertEqual(second("ja", "zh"), "en")                           # not offered: as auto
        self.assertTrue(self.i18n.chosen_by_hand("zh-CN", "zh"))
        self.assertFalse(self.i18n.chosen_by_hand("zh-TW", "zh") or self.i18n.chosen_by_hand("auto", "zh"))
        self.assertEqual(self.i18n.language_name("zh", "en"), "Chinese")

    def test_the_notes_hint_and_second_line(self):
        rt = self.rt
        hint = rt.notes_hint(self.lang, "auto", ["Can we ship it on Tuesday?", "The tests are green."])
        self.assertIn('"second"', hint)
        self.assertIn("用英文寫一次", hint)            # an English meeting: the notes in Chinese, then English
        # The others' lines decide, line by line: the user saying a third of it in Chinese keeps it an English call.
        call = ["[其他人 A] Can we ship the release on Tuesday next week",
                "[我] 我覺得週二可以上線沒有問題，測試都過了",
                "[其他人 B] The tests are all green so I think we are fine"]
        self.assertIn("用英文寫一次", rt.notes_hint(self.lang, "auto", call))
        self.assertEqual(self.i18n.majority_language(["好", "Can we go", "那就這樣", "我們走吧"]), "zh")
        # Greetings and fillers have no vote: a few English hellos do not make a Chinese meeting foreign.
        hellos = ["[其他人 A] Hello", "[其他人 B] Hi everyone", "[其他人 A] OK", "[其他人 B] 我們開始今天的排程會議"]
        self.assertEqual(rt.notes_hint(self.lang, "auto", hellos), "")
        self.assertEqual(rt.notes_hint(self.lang, "auto", ["[其他人 A] Hello", "[其他人 B] OK"]), "")   # nothing left
        en = self.i18n.Lang({"user": {"language": "en"}})
        # auto: nothing more for a meeting in the user's own language, or before anything was said.
        self.assertEqual(rt.notes_hint(self.lang, "auto", ["我們下週二上線"]), "")
        self.assertEqual(rt.notes_hint(en, "auto", ["Can we ship it on Tuesday?"]), "")
        self.assertEqual(rt.notes_hint(self.lang, "auto", []), "")
        # A meeting in neither Chinese nor English gets no Chinese-English notes, unless asked for by hand.
        japanese = ["[其他人 A] 来週の火曜日にリリースします", "[其他人 B] テストは全部通りました"]
        self.assertEqual(rt.notes_hint(en, "auto", japanese), "")
        self.assertEqual(rt.notes_hint(self.lang, "auto", japanese), "")
        self.assertIn("用英文寫一次", rt.notes_hint(self.lang, "en", japanese))
        self.assertEqual(rt.notes_hint(self.lang, "auto", ["Can we ship it?"], asr_language="zh"), "")   # [asr] fixed
        self.assertIn("in Traditional Chinese (Taiwan)", rt.notes_hint(en, "auto", ["我們下週二上線"]))
        # Chosen by hand: always, whatever the meeting's language.
        self.assertIn("用簡體中文寫一次", rt.notes_hint(self.lang, "zh-CN", ["我們下週二上線"]))
        self.assertIn("用英文寫一次", rt.notes_hint(self.lang, "en", ["我們下週二上線"]))
        self.assertEqual(rt.notes_hint(self.lang, "ja", ["我們下週二上線"]), "")       # not offered: as auto
        self.assertEqual(rt.second_line("  Launch on\n Tuesday "), "\n  ↳ Launch on Tuesday")
        self.assertEqual(rt.second_line(None), "")
        self.assertEqual((rt.second_line(["Launch", "Tuesday"]), rt.second_line({"en": "x"}), rt.second_line(3)),
                         ("", "", ""))                                       # text only, never a repr
        self.assertEqual(rt.second_line("x", ""), "\n↳ x")

    def subtitler(self, **kw):
        # The open notes are "notes.md"; what is appended to it is in self.c.notes.
        args = dict(llm=self.rt.llm.ClaudeCLI(str(FAKES_BIN / "claude")), model="fast", user="Alex", lang=self.lang,
                    log=self.c.log, where=lambda: "notes.md", append=lambda path, text: self.c.write(text),
                    stream_lock=threading.Lock())
        args.update(kw)
        return self.rt.Subtitler(**args)

    def test_only_the_others_lines_in_another_language_are_translated(self):
        sub = self.subtitler()
        sub.add("10:00:03", "其他人 A", "Can we ship it on Tuesday?")
        sub.add("10:00:05", "我", "Sure, I think so.", own=True)             # the user's own: context only
        sub.add("10:00:06", "其他人 B", "我們下週二上線")                      # already in the user's language
        sub.add("10:00:07", "其他人 B", "OK")                                 # too short to need it
        sub.add("10:00:08", "其他人 A", "uh yeah okay")                       # fillers
        self.assertEqual([(t, w) for _, (t, w, _, _) in sub.pending], [("10:00:03", "其他人 A")])
        batch = [line for _, line in sub.pending] + [("10:00:09", "其他人 A", "The tests are green.",
                                                      "[我] Sure, I think so.")]
        sub.pending = []
        sub._translate(batch)
        ship, green = (self.rt.line_id(t) for t in ("Can we ship it on Tuesday?", "The tests are green."))
        # The id in an HTML comment, which Markdown hides.
        self.assertEqual(self.c.notes, f"10:00:03 其他人 A｜↳ 〔譯〕Can we ship it on Tuesday? <!--#{ship}-->\n"
                                       f"10:00:09 其他人 A｜↳ 〔譯〕The tests are green. <!--#{green}-->\n")
        # The id the App finds the line by: FNV-1a 32 of the line's text (the same in NotesParserTests).
        self.assertEqual(self.rt.line_id(" Can we ship it on Tuesday? "), ship)
        self.assertEqual(self.rt.line_id(""), "811c9dc5")
        self.assertEqual(self.rt.line_id("a"), "e40c292c")
        self.assertEqual(self.rt.line_id("　a\t "), "e40c292c")       # the same spaces the App trims
        self.assertEqual(self.rt.line_id("\x1ca"), "68a8bd8e")                # not other characters str.strip() takes
        # Every Unicode space the App's whole-line trim drops (the same list in NotesParserTests).
        self.assertEqual(self.rt.line_id("      a　  "), "e40c292c")
        call = self.sb.claude_calls()[-1]
        self.assertIn("逐句翻譯成繁體中文（台灣）", call["prompt"])
        self.assertIn("1 [其他人 A] Can we ship it on Tuesday?", call["prompt"])
        self.assertIn("「#行號 譯文」", call["prompt"])                       # a strict format: "#2 ..."
        self.assertIn("--model", call["args"])
        self.assertEqual(call["args"][call["args"].index("--model") + 1], "fast")   # the fast model
        self.assertTrue(any("subtitles: 2 lines, 2 translated" in m for m in self.c.logged), self.c.logged)

    def test_replies_are_read_strictly(self):
        sub = self.subtitler()
        self.sb.flag("translate-reply", text="#9 不存在的行\nnonsense\n1. 我們可以週二出貨嗎？\n#2 [其他人 B] 測試都過了\n"
                                             "3：好\n#4 [WIP] 排程功能\n")
        batch = [("10:00:03", "其他人 A", "Can we ship it on Tuesday?", ""),
                 ("10:00:04", "其他人 B", "The tests are green.", ""), ("10:00:05", "其他人 B", "Fine by me.", ""),
                 ("10:00:06", "其他人 B", "[WIP] the scheduling feature", "")]
        sub._translate(batch)
        ids = [self.rt.line_id(text) for _, _, text, _ in batch]
        self.assertEqual(self.c.notes, f"10:00:03 其他人 A｜↳ 我們可以週二出貨嗎？ <!--#{ids[0]}-->\n"
                                       f"10:00:04 其他人 B｜↳ 測試都過了 <!--#{ids[1]}-->\n"   # its tag, not twice
                                       f"10:00:05 其他人 B｜↳ 好 <!--#{ids[2]}-->\n"            # however numbered
                                       f"10:00:06 其他人 B｜↳ [WIP] 排程功能 <!--#{ids[3]}-->\n")   # other brackets stay
        # A translation that starts with a number is not a line number, and numbers only go up.
        self.c.written.clear()
        self.sb.flag("translate-reply", text="#1 第一句\n3 個 bug 已修好\n#2 第二句\n#1 又是第一句\n")
        sub._translate(batch)
        self.assertEqual([l.split("｜↳ ")[1].split(" <!--")[0] for l in self.c.notes.splitlines()], ["第一句", "第二句"])
        self.c.written.clear()

        waited = []

        class Busy:                                                           # an answer streams on and on
            def acquire(self, timeout=-1):
                waited.append(timeout)
                return False

            def release(self):
                raise AssertionError("not taken")
        self.sb.flag("translate-reply", False)
        self.subtitler(stream_lock=Busy())._translate(batch)
        self.assertEqual(self.c.notes, "")                                    # never into the middle of the answer
        self.assertTrue(any("4 dropped" in m for m in self.c.logged), self.c.logged)
        self.assertGreaterEqual(waited[0], self.rt.ANSWER_TIMEOUT_SECS)    # as long as any answer may stream
        self.sb.flag("claude-fail")
        sub._translate(batch)
        self.assertTrue(any("subtitles: the model failed" in m for m in self.c.logged), self.c.logged)

    def test_the_last_lines_of_a_meeting_get_their_subtitles_in_its_own_notes(self):
        # The transcript drains, the meeting's notes close (None), or the next meeting begins: the lines still
        # waiting, and a batch being translated, go into the notes they were said into, and nowhere else.
        self.rt.WINDOW_SECS = 30                                              # only a closed meeting sends them now
        notes, appended = ["a.md"], []
        sub = self.subtitler(where=lambda: notes[0], append=lambda path, text: appended.append((path, text)))
        sub.add("10:59:58", "其他人 A", "Thanks everyone, see you next week")
        sub.add("10:59:59", "其他人 B", "Bye, have a good weekend")
        notes[0] = None                                                       # the meeting is over
        self.assertTrue(self.sb.wait_for(lambda: appended, timeout=5), self.c.logged)
        (path, text), = appended
        self.assertEqual(path, "a.md")
        self.assertEqual(text.count("↳"), 2)
        # A batch taken for a.md while b.md opened goes to a.md; b.md gets none of it.
        appended.clear()
        notes[0] = "b.md"
        sub._translate([("10:59:57", "其他人 A", "One more thing about the release", "")], "a.md")
        self.assertEqual([p for p, _ in appended], ["a.md"])
        sub.add("11:00:05", "其他人 A", "Welcome to the planning meeting")       # the next meeting's own line
        with sub.lock:
            self.assertEqual(sub._take()[1], "b.md")
        # a.md is still the open one when the batch is checked, and b.md opens while it waits for a streaming answer:
        # the subtitles go to a.md, never into whatever is open by the time they are written.
        appended.clear()
        notes[0] = "a.md"

        class SwapWhileWaiting:
            def acquire(self, timeout=-1):
                notes[0] = "b.md"                                              # the next meeting began meanwhile
                return True

            def release(self):
                pass
        late = self.subtitler(where=lambda: notes[0], append=lambda path, text: appended.append((path, text)),
                              stream_lock=SwapWhileWaiting())
        late._translate([("10:59:56", "其他人 A", "Last thing before we go", "")], "a.md")
        self.assertEqual([p for p, _ in appended], ["a.md"])
        appended_to = []
        self.rt.append_to(self.sb.root / "notes.md", "x\n")                     # the default: appends to the file
        appended_to.append((self.sb.root / "notes.md").read_text())
        self.assertEqual(appended_to, ["x\n"])

    def test_either_chinese_script_counts_chinese_as_the_users_own(self):
        english = "Can we ship the release on Tuesday?"
        for code in ("zh-TW", "zh-CN"):
            zh = self.i18n.Lang({"user": {"language": code}})
            self.assertFalse(self.subtitler(lang=zh).wants("我們下週二上線"), code)
            self.assertTrue(self.subtitler(lang=zh).wants(english), code)

    def test_a_backlog_is_translated_a_window_at_a_time(self):
        sub = self.subtitler()
        for i in range(self.rt.WINDOW_MAX_LINES * 2 + 3):
            sub.add(f"10:00:{i:02d}", "其他人 A", f"Line number {i} of the backlog")
        with sub.lock:
            first, _ = sub._take()
            self.assertEqual(len(first), self.rt.WINDOW_MAX_LINES)
            self.assertEqual(len(sub.pending), self.rt.WINDOW_MAX_LINES + 3)      # left for the next rounds
            self.assertEqual(first[0][2], "Line number 0 of the backlog")
            sub.pending.clear()                         # its thread would translate the rest into the next test

    def test_lines_are_translated_together_after_the_window(self):
        self.rt.WINDOW_SECS = 0.3
        sub = self.subtitler()
        sub.add("10:00:03", "其他人 A", "Can we ship it on Tuesday?")
        sub.add("10:00:04", "其他人 A", "The tests are green.")
        self.assertTrue(self.sb.wait_for(lambda: self.c.notes.count("↳") == 2, timeout=5), self.c.logged)
        self.assertEqual(len([c for c in self.sb.claude_calls() if "逐句翻譯成" in c["prompt"]]), 1)   # one call
        sub.reset()
        self.assertEqual((sub.pending, list(sub.recent)), ([], []))          # the next meeting's context is its own
        en = self.subtitler(lang=self.i18n.Lang({"user": {"language": "en"}}))
        self.assertTrue(en.wants("我們下週二上線"))
        self.assertFalse(en.wants("Can we ship it on Tuesday?"))
        self.assertEqual(en.target, "English")


if __name__ == "__main__":
    unittest.main()
