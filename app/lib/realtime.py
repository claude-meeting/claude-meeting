"""Real-time layer of the meeting copilot.

- Finding questions, three ways at once (measured on two recorded meetings: keywords alone
  found 4 of 9 questions, the batch check 7 of 9, together 8 of 9):
  the user's name -> answered at once; a question keyword -> answered at once;
  every other line -> QuestionWindow sends the last few seconds of lines to the fast model in one
  call, and the lines it marks are answered. One call per line was tried and was less accurate.
- An urgent explanation worker: asks the answer model and streams the answer
  into the live notes as it is generated; a question to the user gets a suggested
  reply direction. Optional background verification with web search appends a
  correction or addition only when it adds something.
"""
import queue
import re
import threading
import time
from collections import deque
from datetime import datetime

import i18n
import llm

WORKERS = 3
ANSWER_TIMEOUT_SECS = 90   # a hung call to the model is stopped; otherwise it would hold the stream lock forever
STREAM_WAIT_SECS = 0.5     # an answer waits this long for the notes before it is held back and written whole
STALE_SECS = 60          # a question still queued after this is dropped: the moment has passed
# Questions answered this long ago or less go into the prompt, so a question asked again in other words is skipped:
# a restatement can score well under the similar() thresholds and would otherwise be answered again.
JUST_ANSWERED_SECS = 180
WINDOW_SECS = 4          # QuestionWindow: how long lines are collected before one check
WINDOW_MAX_LINES = 8     # ... or check as soon as this many lines are waiting
MIN_CHARS = 4            # shorter lines ("嗯", "對對") are not sent unless a pattern matches

# Where the model is reached, and how Claude Code is called: llm.py. The names stay here for the tools that use them.
SANDBOX, SYSTEM_PROMPT, BASE_ARGS, WEB_TOOLS, sandbox = llm.SANDBOX, llm.SYSTEM_PROMPT, llm.BASE_ARGS, llm.WEB_TOOLS, llm.sandbox


QUESTION_RE = re.compile(
    r"[?？]|嗎|吗|呢$|什麼|什么|甚麼|啥|怎麼|怎么|怎樣|怎样|為什麼|为什么|為何|为何|差在哪|差別|差别|哪裡|哪里|哪個|哪个|"
    r"哪些|是不是|有沒有|有没有|能不能|可不可以|要不要|對不對|对不对|好不好|多少|多久|幾個|几个|幾天|几天|誰|谁|"
    r"(?<![A-Za-z0-9])(?:what|why|how|which|when|where|who|difference|vs\.?)(?![A-Za-z0-9])",
    re.IGNORECASE)   # not \b: Chinese characters count as word characters, so "這個why" has no boundary

def tag_of(line):
    """The speaker tag of a "[tag] text" line, or None."""
    m = re.match(r"\[([^\]]+)\]", line or "")
    return m.group(1) if m else None


PREVIOUS_LINES = 6     # how far back the one who spoke before the trigger line's speaker is looked for


def previous_speaker(context, line, unknown=None):
    """The tag of the last one to speak before the trigger line's speaker, within the PREVIOUS_LINES lines before
    it, or None. Lines tagged `unknown` are passed over: a short line whose voice was not told is anyone but the
    user, the trigger line's speaker included, so it says nothing about who spoke."""
    own = tag_of(line)
    for earlier in reversed((context or "").splitlines()[-PREVIOUS_LINES:]):
        tag = tag_of(earlier)
        if tag and tag not in (own, unknown):
            return tag
    return None


def previous_hint(lang, user, context, line, table=None):
    """The prompt's note on who spoke last before the trigger line ("" when that is not known): a bare "you" is
    mostly said to them (otherwise questions put to the one who has just finished speaking are shown as asked of
    the user). `table` is another version's i18n.PREVIOUS_HINT, for the evaluation tools."""
    prev = previous_speaker(context, line, unknown=lang.speaker(i18n.OTHERS))
    if prev is None:
        return ""
    key = "previous_me" if prev == lang.speaker(i18n.SELF) else "previous_other"
    return (table or i18n.PREVIOUS_HINT)[lang.family][key].format(prev=prev, name=user)


def mentions(text, names):
    """Does the line address one of these names? ASCII names must stand on their own ("Al" is not "also"). Chinese
    names match in either script: a name typed 陳偉 is heard in a Simplified transcript as 陈伟."""
    low = i18n.fold_script(text).lower()
    for n in names:
        if not n:
            continue
        n = i18n.fold_script(n)
        if n.isascii():
            if re.search(rf"(?<![A-Za-z0-9]){re.escape(n.lower())}(?![A-Za-z0-9])", low):
                return True
        elif n.lower() in low:
            return True
    return False


def looks_like_question(text):
    return bool(QUESTION_RE.search(text))


# A line made only of these says nothing in the notes ("對", "呃", "好好", "對然後", "ok ok"), and such lines are
# common. Lines with anything else ("就這樣", "聽得到嗎", "在樓上") are kept.
FILLER_RE = re.compile(
    r"(?:對|对|好的|好啦|好|是的|是|呃|哦|喔|噢|嗯|恩|啊|呀|欸|誒|诶|唉|哎|呵|哈|喂|啦|然後|然后|就是|那個|那个|那|"
    r"okay|ok|yeah|yes|yep|uhm|uh|um|hmm|mm|oh|ah)+")


def filler_only(text):
    """Only filler words, ignoring spaces and punctuation; an empty line is not filler."""
    bare = re.sub(r"[\W_]+", "", text).lower()
    return bool(bare) and bool(FILLER_RE.fullmatch(bare))


def worth_asking(text):
    """Send a line to the fast model unless it is too short to hold a question."""
    return looks_like_question(text) or len(re.sub(r"[\W_]+", "", text)) >= MIN_CHARS


class QuestionWindow:
    """Batch check for questions without a keyword: every few seconds, one fast-model call over the new
    lines (with the lines before them as context); each marked line goes to the explainer."""

    def __init__(self, llm, model, user, aliases, lang, explainer, log):
        self.llm, self.model, self.user, self.aliases = llm, model, user, aliases
        self.lang, self.explainer, self.log = lang, explainer, log
        self.pending = []            # (line, context, screen)
        self.recent = deque(maxlen=20)
        self.lock = threading.Lock()
        threading.Thread(target=self._loop, daemon=True).start()

    def add(self, line, screen):
        """A line not already sent to the explainer."""
        with self.lock:
            self.pending.append((line, "\n".join(self.recent), screen))
            self.recent.append(line)

    def seen(self, line):
        """A line handled elsewhere (name or keyword): context only."""
        with self.lock:
            self.recent.append(line)

    def reset(self):
        """A new meeting: forget the previous one's lines."""
        with self.lock:
            self.pending.clear()
            self.recent.clear()

    def _loop(self):
        first_at = None
        while True:
            time.sleep(0.5)
            with self.lock:
                if not self.pending:
                    first_at = None
                    continue
                first_at = first_at or time.time()
                if time.time() - first_at < WINDOW_SECS and len(self.pending) < WINDOW_MAX_LINES:
                    continue
                batch, self.pending, first_at = self.pending, [], None
            try:
                self._check(batch)
            except Exception as e:  # noqa: BLE001 - never kill the loop
                self.log(f"question window error: {e!r}")

    def _check(self, batch):
        none = self.lang.t("none")
        prompt = i18n.WINDOW_PROMPT[self.lang.family].format(
            name=self.user, aliases=self.lang.t("list_sep").join(self.aliases), context=batch[0][1] or none,
            new="\n".join(f"{n} {line}" for n, (line, _, _) in enumerate(batch, 1)))
        t0 = time.time()
        try:
            out = self.llm.complete(prompt, self.model, timeout=60)
        except llm.LLMError as e:
            self.log(f"question window: the model failed {e}")
            return
        marked = []
        for out_line in out.splitlines():
            parts = out_line.strip().split()
            if len(parts) == 2 and parts[0].isdigit() and parts[1].upper() in ("M", "Q") \
                    and 1 <= int(parts[0]) <= len(batch):
                line, context, screen = batch[int(parts[0]) - 1]
                marked.append(line)
                self.explainer.submit(0 if parts[1].upper() == "M" else 1, line, context, screen, judged=True)
        self.log(f"question window: {len(batch)} lines, {len(marked)} marked, {time.time() - t0:.1f}s"
                 + (f": {marked[0][:40]}" if marked else ""))


def text_of(line):
    """The words of a "[tag] text" line."""
    return re.sub(r"^\[[^\]]*\]\s*", "", line or "")


def foreign(text, lang):
    """Is a line in another language than the user's? Its side ("en" / "zh" / "other") when it is, else "". For a
    Chinese user, a line of Latin letters, kana or another script; for an English user, a line with Chinese
    characters, kana or hangul."""
    spoken = i18n.text_language(text)
    return spoken if spoken and spoken != i18n.base(i18n.own_language(lang.family)) else ""


def bilingual_hint(lang, user, line):
    """The prompt's note for a question asked in another language than the user's: answer in the language it was
    asked in (the model tells which), to read out, then the same in the user's ("" for a question in the user's own
    language: one answer is enough)."""
    if not foreign(text_of(line), lang):
        return ""
    return i18n.BILINGUAL_ANSWER_HINT[lang.family].format(
        name=user, own=i18n.language_name(i18n.own_language(lang.family), lang.family))


def gloss_of(answer):
    """A two-language answer's gloss: its last ">" lines, without the marks ("" without any)."""
    lines = [l.strip() for l in (answer or "").strip().splitlines()]
    gloss = []
    while lines and (lines[-1].startswith(">") or (gloss and not lines[-1])):
        line = lines.pop()
        if line.startswith(">") and line[1:].strip():
            gloss.insert(0, line[1:].strip())
    return " ".join(gloss)


def line_space(c):
    """Trimmed off a line before its id, as the App trims it (Swift's whitespacesAndNewlines): Unicode spaces and
    line or paragraph separators (Zs, Zl, Zp), tab to carriage return, and next-line (U+0085)."""
    import unicodedata
    return unicodedata.category(c) in ("Zs", "Zl", "Zp") or "\t" <= c <= "\r" or c == "\x85"


def trim_line(text):
    """The text without line_space characters at either end."""
    text = text or ""
    a, b = 0, len(text)
    while a < b and line_space(text[a]):
        a += 1
    while b > a and line_space(text[b - 1]):
        b -= 1
    return text[a:b]


def line_id(text):
    """Which line a subtitle is for: FNV-1a (32 bits) of the line's text, trimmed (trim_line), in UTF-8, as 8 hex
    digits. The App finds the line by it (Bilingual.lineID): one speaker's lines in the same second are told apart."""
    h = 0x811C9DC5
    for b in trim_line(text).encode():
        h = ((h ^ b) * 0x01000193) & 0xFFFFFFFF
    return f"{h:08x}"


def second_line(text, indent="  "):
    """The notes' line under an item, explanation or summary that says it in the second language ("" without, or
    when the model sent something else than text: never a list's or a dict's repr)."""
    text = " ".join(text.split()) if isinstance(text, str) else ""
    return f"\n{indent}{i18n.SECOND_MARK} {text}" if text else ""


def notes_hint(lang, setting, texts, asr_language="auto"):
    """The periodic analysis prompt's addition asking for every note once more in the second language
    (i18n.second_language: Chinese and English for each other). `texts`: the transcript's "[tag] text" lines. The meeting's language is [asr] language when
    that is fixed, else the language most of the others' lines are in (all lines while no one else has spoken): the
    user talking a third of an English call in Chinese does not make it a Chinese meeting. With second_language
    "auto", only once the meeting is in another language than the user's ("" until then: a meeting in the user's own
    language costs nothing more); a second language chosen by hand is always written."""
    mine = lang.speaker(i18n.SELF)

    def says(t):                       # as Subtitler.wants: greetings and fillers ("Hi everyone", "OK") have no vote
        return i18n.text_size(t) >= SUBTITLE_MIN_SIZE and not filler_only(t)
    lines = [(tag_of(t), text_of(t)) for t in texts]
    others = [x for tag, x in lines if tag not in (None, mine) and says(x)]
    meeting = asr_language if asr_language in ("zh", "en") else \
        i18n.majority_language(others or [x for _, x in lines if says(x)])
    own = i18n.own_language(lang.family)
    # A meeting in neither Chinese nor English ("other") gets no Chinese-English notes unless asked for by hand.
    if not i18n.chosen_by_hand(setting, lang.family) and i18n.base(meeting) in ("", "other", i18n.base(own)):
        return ""
    return i18n.BILINGUAL_NOTES[lang.family].format(
        second=i18n.language_name(i18n.second_language(setting, lang.family), lang.family),
        own=i18n.language_name(own, lang.family))


def append_to(path, text):
    """Append to a notes file (Subtitler's default; the engine passes one that holds its notes' write lock)."""
    with open(path, "a", encoding="utf-8") as f:
        f.write(text)


SUBTITLE_MIN_SIZE = 3  # characters or words: shorter lines ("OK", "right") are not translated
CONTEXT_LINES = 6        # earlier lines sent with a batch to translate, so half sentences read right


class Subtitler:
    """Live subtitles: the other participants' lines said in another language than the user's are translated into
    the user's, a few at a time (one fast-model call every WINDOW_SECS, or once WINDOW_MAX_LINES wait, as
    QuestionWindow), and each translation is written into the notes under its line ("HH:MM:SS who｜↳ text
    <!--#id-->", the id an HTML comment Markdown hides: line_id; the App draws it under that line). The user's own
    lines and lines already in the user's language are never sent."""

    def __init__(self, llm, model, user, lang, log, where, append=None, stream_lock=None):
        """where(): the notes open now. Each line keeps the notes it was said into, and its subtitle is appended to
        that file (append(path, text)), also once the meeting has ended or the next one begun; while it is the open
        one, only between streaming answers (stream_lock)."""
        self.llm, self.model, self.user, self.lang = llm, model, user, lang
        self.log, self.stream_lock, self.where = log, stream_lock, where
        self.append = append or append_to
        self.target = i18n.language_name(i18n.own_language(lang.family), lang.family)
        self.pending = []            # (notes, (time, who, text, context))
        self.recent = deque(maxlen=CONTEXT_LINES)
        self.lock = threading.Lock()
        threading.Thread(target=self._loop, daemon=True).start()

    def wants(self, text):
        """Is this line worth a subtitle: another language than the user's, and more than a word or two."""
        return bool(foreign(text, self.lang)) and i18n.text_size(text) >= SUBTITLE_MIN_SIZE \
            and not filler_only(text)

    def add(self, time_, who, text, own=False):
        """A transcript line as written into the notes (its time and speaker label); the user's own lines (own)
        are context only."""
        with self.lock:
            if not own and self.wants(text):
                self.pending.append((self.where(), (time_, who, text, "\n".join(self.recent))))
            self.recent.append(f"[{who}] {text}")

    def reset(self):
        """A new meeting: its lines are not the previous one's context. The previous one's lines still waiting are
        translated into its own notes on the next round."""
        with self.lock:
            self.recent.clear()

    def _take(self):
        """The next batch to translate and the notes it goes to: lines of one meeting, at most WINDOW_MAX_LINES,
        the rest left for the next call (a backlog after a slow model is not sent all at once). Called with the
        lock held."""
        notes = self.pending[0][0] if self.pending else None
        n = 0
        while n < len(self.pending) and n < WINDOW_MAX_LINES and self.pending[n][0] == notes:
            n += 1
        batch, self.pending = [line for _, line in self.pending[:n]], self.pending[n:]
        return batch, notes

    def _loop(self):
        first_at = None
        while True:
            time.sleep(0.5)
            with self.lock:
                if not self.pending:
                    first_at = None
                    continue
                first_at = first_at or time.time()
                # The window, or a full batch, or the meeting's notes closed (its last lines go now).
                if time.time() - first_at < WINDOW_SECS and len(self.pending) < WINDOW_MAX_LINES \
                        and self.pending[0][0] == self.where():
                    continue
                batch, notes = self._take()
                # Lines left over have waited already: they go on the next round.
                first_at = time.time() - WINDOW_SECS if self.pending else None
            try:
                self._translate(batch, notes)
            except Exception as e:  # noqa: BLE001 - never kill the loop
                self.log(f"subtitles error: {e!r}")

    def _translate(self, batch, notes=...):
        """Translate a batch and write it into `notes`, the notes its lines were said into (default: the open ones;
        None: nowhere)."""
        notes = self.where() if notes is ... else notes
        prompt = i18n.TRANSLATE_PROMPT[self.lang.family].format(
            name=self.user, target=self.target, context=batch[0][3] or self.lang.t("none"),
            new="\n".join(f"{n} [{who}] {text}" for n, (_, who, text, _) in enumerate(batch, 1)))
        t0 = time.time()
        try:
            out = self.llm.complete(prompt, self.model, timeout=60)
        except llm.LLMError as e:
            self.log(f"subtitles: the model failed {e}")
            return
        lines = []
        tags = {f"[{who}]" for _, who, _, _ in batch}
        last = 0
        for out_line in out.splitlines():
            # "#2 text" as asked, or "2. text" / "2：text"; never "3 個 bug 已修好" (a translation that starts with a
            # number), and only numbers that go up. A speaker tag the model copied back ("#2 [Bella] text") is
            # dropped, but not other brackets the translation starts with ("[WIP] ...").
            m = re.match(r"\s*(?:#\s*(\d+)\s*[.)、:：]?|(\d+)\s*[.)、:：])\s*(.+)", out_line)
            n = int(m.group(1) or m.group(2)) if m else 0
            if not m or not last < n <= len(batch):
                continue
            last = n
            time_, who, said, _ = batch[n - 1]
            translation = m.group(3).strip()
            tag = re.match(r"\[[^\]]*\]", translation)
            if tag and tag.group(0) in tags:
                translation = translation[tag.end():]
            translation = " ".join(translation.split())
            if translation:
                lines.append(f"{time_} {who}｜{i18n.SECOND_MARK} {translation} <!--#{line_id(said)}-->\n")
        self.log(f"subtitles: {len(batch)} lines, {len(lines)} translated, {time.time() - t0:.1f}s")
        if not lines:
            return
        text = "".join(lines)
        if notes is None:
            return
        if notes != self.where():          # that meeting is over: its notes, where no answer streams any more
            self.append(notes, text)
            return
        # The open notes: never inside a streaming answer; wait for it as long as an answer may take (its watchdog
        # stops it then).
        if self.stream_lock and not self.stream_lock.acquire(timeout=ANSWER_TIMEOUT_SECS + 5):
            self.log(f"subtitles: an answer kept the notes for {ANSWER_TIMEOUT_SECS + 5} s, {len(lines)} dropped")
            return
        try:
            self.append(notes, text)       # its own file, whatever is open by now (a new meeting may have begun)
        finally:
            if self.stream_lock:
                self.stream_lock.release()


class UrgentExplainer:
    """Priority worker: questions to the user first, then other questions. Streams into the notes."""

    def __init__(self, llm, model, verify_model, user, aliases, detail, known_terms, web_verify,
                 max_per_minute, write, notify, log, remember, stream_lock, lang, bilingual=False):
        self.llm, self.model, self.verify_model = llm, model, verify_model
        self.lang = lang
        self.bilingual = bilingual   # [bilingual] answers: a question in another language gets two (bilingual_hint)
        self.user, self.aliases, self.detail = user, aliases, lang.detail(detail)
        self.known_terms, self.web_verify = known_terms, web_verify
        self.max_per_minute = max_per_minute
        self.write, self.notify, self.log, self.remember = write, notify, log, remember
        self.stream_lock = stream_lock       # one answer streams at a time; others are written whole
        self.q = queue.PriorityQueue()
        self.recent = deque()        # times of meeting questions answered (for the per-minute cap)
        self.answered = set()        # trigger lines already answered: the batch check may send them again
        self.answers = deque()       # (time, restated question) answered, for just_answered()
        self.seq = 0
        self.working = 0             # answers being written now (do not disturb waits for them: busy())
        self._lock = threading.Lock()   # recent, answered and seq are touched by the feed and the workers
        for _ in range(WORKERS):      # several at once, so a question to the user never waits behind another
            threading.Thread(target=self._loop, daemon=True).start()

    def submit(self, priority, line, context, screen, judged=False):
        """priority 0 = names the user, 1 = a question.
        judged: QuestionWindow already marked it, so the answer step does not second-guess it."""
        with self._lock:
            if line in self.answered:
                return
            self.seq += 1
            seq = self.seq
        self.q.put((priority, seq, line, context, screen, time.time(), judged, self.generation))

    generation = 0     # bumped by reset(): an answer still streaming for the old meeting stops writing

    def reset(self):
        """A new meeting: previous questions may be asked again, and queued answers are dropped."""
        with self._lock:
            self.answered.clear()
            self.answers.clear()
            self.recent.clear()
            self.generation += 1
        try:
            while True:
                self.q.get_nowait()
        except queue.Empty:
            pass

    def _claim(self, line):
        """True once per line, whichever path (fast or batch check) gets there first."""
        with self._lock:
            if line in self.answered:
                return False
            self.answered.add(line)
            return True

    def just_answered(self):
        """The questions answered in the last JUST_ANSWERED_SECS, for the prompt ("" when none)."""
        with self._lock:
            now = time.time()
            while self.answers and now - self.answers[0][0] > JUST_ANSWERED_SECS:
                self.answers.popleft()
            return self.lang.t("list_sep").join(q for _, q in self.answers)

    def _count_question(self):
        """Count a meeting question towards the per-minute cap; False when the cap is reached."""
        with self._lock:
            now = time.time()
            while self.recent and now - self.recent[0] > 60:
                self.recent.popleft()
            if len(self.recent) >= self.max_per_minute:
                return False
            self.recent.append(now)
            return True

    def _loop(self):
        while True:
            priority, _, line, context, screen, queued_at, judged, gen = self.q.get()
            if gen != self.generation:
                continue                      # queued for a meeting that has ended
            if priority >= 1 and time.time() - queued_at > STALE_SECS:
                self.log(f"explain: dropped stale question ({time.time() - queued_at:.0f}s): {line[:40]}")
                continue
            with self._lock:
                self.working += 1
            try:
                self._answer(priority, line, context, screen, queued_at, judged, gen)
            except Exception as e:  # noqa: BLE001 - never kill the worker
                self.log(f"explain error: {e!r}")
            finally:
                with self._lock:
                    self.working -= 1

    def busy(self):
        """An answer is queued or being written (its notice may still come)."""
        return self.working > 0 or not self.q.empty()

    def _answer(self, priority, line, context, screen, queued_at, judged=False, gen=None):
        none = self.lang.t("none")
        two = bilingual_hint(self.lang, self.user, line) if self.bilingual else ""
        prompt = i18n.URGENT_PROMPT[self.lang.family].format(
            name=self.user, detail=self.detail, known=self.lang.t("list_sep").join(self.known_terms) or none,
            context=context or none, screen=screen or none, line=line, answered=self.just_answered() or none,
            hint=(i18n.JUDGED_HINT[self.lang.family] if judged else "") + self._previous_hint(context, line) + two)
        if two:                                  # the answer's language: the hint's rule only
            fam = self.lang.family
            prompt = prompt.replace(i18n.ANSWER_LANGUAGE[fam], i18n.TWO_LANGUAGE_ANSWER[fam], 1)
        t0 = time.time()
        # streaming: set by _stream the moment it takes the lock; two: the heading says the answer has a gloss
        state = {"streaming": False, "two": bool(two)}
        try:
            stream = self.llm.stream(prompt, self.model)
        except llm.LLMError as e:
            self.log(f"explain: the model failed {e}")
            return
        buf, header_done, kind, question, answer = "", False, None, "", ""
        first_token = header_at = None
        watchdog = threading.Timer(ANSWER_TIMEOUT_SECS, stream.close)
        watchdog.start()
        try:
            header_done, kind, question, answer, first_token, header_at, _ = self._stream(stream, t0, line, state, gen)
        finally:
            watchdog.cancel()
            if state["streaming"]:
                self.stream_lock.release()
            stream.close()
        if not header_done or (gen is not None and gen != self.generation):
            return
        self.log(f"explain: {kind} first token {first_token:.1f}s, header {header_at:.1f}s, "
                 f"done {time.time() - t0:.1f}s (queued {t0 - queued_at:.1f}s): {question[:40]}"
                 + (f" ({state['addressee'][:40]})" if kind == "to_me" and state.get("addressee") else ""))
        # A two-language answer is told in the user's language: its gloss, without the "> " marks.
        shown = gloss_of(answer) if state.get("two") else ""
        self.notify(f"{self.label(kind)} {question}", (shown or answer.strip())[:200], kind="explain")
        if self.web_verify and self.llm.web and kind == "question":
            threading.Thread(target=self._verify, args=(question, answer), daemon=True).start()

    def _previous_hint(self, context, line):
        return previous_hint(self.lang, self.user, context, line)

    def _stream(self, stream, t0, line, state, gen=None):
        """Read the model's streamed reply: header first, then the answer (streamed if no other answer is)."""
        buf, header_done, kind, question, answer = "", False, None, "", ""
        first_token = header_at = None
        streaming = False

        def write(text):
            if gen is None or gen == self.generation:    # never into the next meeting's notes
                self.write(text)
        for text in stream:
            first_token = first_token or time.time() - t0
            buf += text
            if not header_done:
                # Header = whom the line was said to, the kind, and the restated question (i18n.Lang.header).
                complete = [l.strip() for l in buf.split("\n")[:-1] if l.strip()]
                head = i18n.Lang.header(complete)
                if head is None:
                    continue
                kind, question, used, addressee = head
                state["addressee"] = addressee
                if kind == "to_me" and addressee and not mentions(addressee, (self.user, *self.aliases)):
                    kind = "question"          # said to someone else, whatever the kind line says
                if kind == "skip":
                    stream.close()
                    self.log(f"explain: skipped in {time.time() - t0:.1f}s: {line[:40]}")
                    return False, None, "", "", first_token, None, False
                if not self._claim(line):          # the same line, sent by two paths at once
                    stream.close()
                    return False, None, "", "", first_token, None, False
                if kind == "question" and not self._count_question():
                    stream.close()
                    self.log(f"explain: rate limit, skipped: {question[:40]}")
                    return False, None, "", "", first_token, None, False
                self.remember(f"answered: {question}")   # register now so the periodic tick sees it
                with self._lock:
                    self.answers.append((time.time(), question))
                label = self.label(kind)
                # A moment's wait: subtitles and transcript lines hold the lock only while they write a few lines;
                # another answer streaming holds it longer, and this one is then written whole after it.
                streaming = self.stream_lock.acquire(timeout=STREAM_WAIT_SECS)
                state["streaming"] = streaming
                held = [] if not streaming else None
                out = write if streaming else held.append
                mark = f" {i18n.GLOSS_MARK}" if state.get("two") else ""   # its "> " lines are the gloss
                out(f"\n### {label} {question}{mark}\n")
                self.notify(f"{label} {question}", self.lang.t("answer_generating"), kind="explain")
                header_at = time.time() - t0
                rest = buf.split("\n")
                idx = [i for i, l in enumerate(rest) if l.strip()][used - 1] + 1     # after the question line
                header_done, buf = True, "\n".join(rest[idx:]).lstrip("\n")
            if header_done and buf:
                out(buf)
                answer += buf
                buf = ""
        if not header_done:
            return False, kind, question, answer, first_token, header_at, False
        out("\n")
        if not streaming:
            with self.stream_lock:
                write("".join(held))
        return header_done, kind, question, answer, first_token, header_at, streaming

    def label(self, kind):
        return self.lang.t("answer_to_me") if kind == "to_me" else self.lang.t("answer_heading")

    def _verify(self, question, answer):
        try:
            out = self.llm.complete(i18n.VERIFY_PROMPT[self.lang.family].format(question=question, answer=answer),
                                    self.verify_model, web=True, timeout=180).strip()
        except llm.LLMError as e:
            self.log(f"verify failed {e}")
            return
        if not out or out.upper().startswith("OK"):
            return
        label = i18n.VERIFY_LABEL[self.lang.family]
        if i18n.chinese(self.lang.family):
            text, title = f"  {label}（{question[:20]}）：{out}\n", f"{label}：{question[:30]}"
        else:
            text, title = f"  {label} ({question[:20]}): {out}\n", f"{label}: {question[:30]}"
        held = self.stream_lock.acquire(timeout=30)      # not in the middle of a streaming answer
        try:
            self.write(text)
        finally:
            if held:
                self.stream_lock.release()
        self.notify(title, out[:200], kind="explain")


def _norm(text):
    return re.sub(r"[\W_]+", "", text.lower())


def similar(a, b):
    """True if two items/questions say the same thing. Deliberately conservative: a missed duplicate
    costs one extra line, a false match hides a real item. Thresholds tuned on hand-labelled item pairs:
    duplicates ratio >= 0.64 and bigram overlap >= 0.43; distinct items sharing names <= 0.59 / 0.39."""
    from difflib import SequenceMatcher
    a, b = _norm(a), _norm(b)
    if len(a) < 2 or len(b) < 2:
        return a == b
    ga = {a[i:i + 2] for i in range(len(a) - 1)}
    gb = {b[i:i + 2] for i in range(len(b) - 1)}
    jaccard = len(ga & gb) / len(ga | gb)
    return SequenceMatcher(None, a, b).ratio() >= 0.62 and jaccard >= 0.4


def load_known_terms(path):
    try:
        with open(path) as f:
            return [t.strip() for t in f if t.strip() and not t.startswith("#")]
    except OSError:
        return []


def stamp(ts):
    """'2001-02-03T04:05:06' -> '04:05:06'."""
    return ts[11:19] if len(ts) >= 19 else datetime.now().strftime("%H:%M:%S")
