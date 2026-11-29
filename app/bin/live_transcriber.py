#!/usr/bin/env python3
"""Live per-speaker transcription of an in-progress Minutes recording.

Minutes writes <base>.voice.wav (the user's microphone) and <base>.system.wav (call
audio) while it records: 16 kHz mono 16-bit PCM with a 44-byte header whose sizes
are only filled in at the end. This follows both files as they grow, cuts speech with
streaming Silero VAD, transcribes each finished utterance with app/lib/asr.py, and
appends one JSON line per utterance to the output file:

  {"ts": "2026-01-15T09:31:35", "start": 95.2, "end": 99.8,
   "speaker": "我"|"其他人", "text": "...", "engine": "primary"|"fallback",
    "who": "A",   (other participants only: which voice, see lib/speakers.py)
    "track": "voice"|"system"}   (which stem it came from)

Two modes, read from <out>.mode ("call" when there is none), watched while the meeting goes on (ModeWatch):
  call  the microphone is the user: other voices on it are dropped (call echo, people nearby), and the other
        participants come from the call's system audio.
  room  the microphone is the room (an in-person meeting, a phone on speaker next to the Mac): every voice on
        it is kept; the user's voiceprint picks out the user's lines, the rest are grouped into A, B, C like the
        call's voices.

Exits after the recording stops (files stop growing and `minutes status` says
not recording) and the remaining speech has been transcribed.

Usage: live_transcriber.py <recording.wav> <out.jsonl>
"""
import bisect
import json
import os
import queue
import sys
import threading
import time
from array import array
from datetime import datetime
from pathlib import Path

import numpy as np
from silero_vad import VADIterator, load_silero_vad

APP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP / "lib"))
# Never download a model during a meeting: a missing one used to be fetched while the meeting went on
# without a transcript, and a download can take minutes. Set before huggingface_hub is imported (via asr).
os.environ["HF_HUB_OFFLINE"] = "1"
import asr  # noqa: E402
import i18n  # noqa: E402
import speakers  # noqa: E402
import voiceprint  # noqa: E402

HEADER_BYTES = 44
POLL_SECS = 0.5
VAD_CHUNK = 512                     # Silero streaming window at 16 kHz
VAD_PAD_SECS = 0.2                  # the VAD's padding around speech
MAX_IDLE_SECS = 120      # no growth at all for this long: the recording is over, whatever `status` says
IDLE_EXIT_SECS = 20                 # no growth this long after recording stopped -> finish
MEMORY_LOG_SECS = 300               # how often the model's memory goes to the log
TRACKS = (("voice", i18n.SELF), ("system", i18n.OTHERS))
MODES = ("call", "room")


SHORT_SECS = 0.5                    # shorter: too short for a voiceprint score (voiceprint.Voiceprint.score)
KEEP_GAP_SECS = 3.0                 # a short line goes with the previous microphone line if it ended this recently


class MicJoin:
    """TrackFollower.join_check for the microphone. Short lines are joined only in a call, where the microphone is one
    voice, the user's: in a room it holds several, and a short "好" from one person must not go into another's reply
    under one label and one voiceprint (the call track, with several voices too, joins nothing); both parts must be
    in call mode. What the call says leaks into the microphone: no join while the call track has sound anywhere from
    the short line's start on (echo; the worker also checks each part on its own). Undecided (None) until the call
    track has been read COVER_SECS into the speech after the short line, unless the call track has stopped growing
    (Minutes pauses it while the call is silent): then what was read decides. Never undecided for more than
    MAX_UNDECIDED_SECS of speech, nor once that speech ends."""

    COVER_SECS = 0.3
    MAX_UNDECIDED_SECS = 2.0
    CALL_STALLED_SECS = 1.0             # the call track not written for this long: silent

    def __init__(self, watch, call):
        self.watch, self.call = watch, call

    def __call__(self, start, end, went_on, now, final=False):
        if self.watch.at(start) != "call" or (went_on is not None and self.watch.at(went_on) != "call"):
            return False
        if went_on is None:
            return True                       # hold the short line: one voice, the speaker may go on
        need = min(went_on + self.COVER_SECS, now) if final else went_on + self.COVER_SECS
        known = self.call.samples_read / asr.SAMPLE_RATE
        stalled = time.time() - self.call.last_growth >= self.CALL_STALLED_SECS
        if now < need or (known < need and not stalled):
            return False if final or now - went_on > self.MAX_UNDECIDED_SECS else None
        return self.call.rms_between(start, min(now, known)) <= asr.CALL_ACTIVE_RMS


def users_parts(parts, call, voice, threshold, self_gate, wait_for_call):
    """Call mode: the parts of a microphone line that are the user, not call echo or someone near the mic (logged);
    [] when what is left is under 0.3 s (too little to transcribe). parts: [(start, end, audio)], one for a line
    that was not joined. Waits once for the call track to catch up to the line's end, for the echo check."""
    wait_for_call(parts[-1][1])
    joined = len(parts) > 1
    kept = [p for p in parts if _users_part(*p, call, voice, threshold, self_gate, joined)]
    return kept if sum(len(p[2]) for p in kept) >= asr.SAMPLE_RATE * 0.3 else []


def _users_part(start, end, audio, call, voice, threshold, self_gate, joined):
    level = asr.rms(audio)
    scored = audio
    if voice and joined and len(audio) < asr.SAMPLE_RATE * SHORT_SECS:
        # A short part of a joined line ("對"): scored with the pause after it, else the lenient level rule below
        # would let anyone near the mic into the user's line.
        scored = np.pad(audio, (0, int(asr.SAMPLE_RATE * SHORT_SECS) - len(audio)))
    score = voice.score(scored) if voice else None
    if score is not None:
        # Voiceprint first: echo only carries other people's voices, so a match is the user even while they talk
        # over the call, where the level rule would drop them (in offline replays of call echo over the user's
        # speech it kept far more of them).
        self_gate.levels.append(level)
        if score < threshold:
            log(f"我 {start:.1f}-{end:.1f}s dropped (voiceprint {score:.2f} < {threshold}: "
                "not the user, or call echo)")
            return False
    elif voice and joined:
        log(f"我 {start:.1f}-{end:.1f}s dropped (part of a joined line the voiceprint cannot score)")
        return False
    elif asr.is_echo(level, call.rms_between(start, end)):
        log(f"我 {start:.1f}-{end:.1f}s dropped (call echo)")
        return False
    elif not self_gate.accept(level):
        log(f"我 {start:.1f}-{end:.1f}s dropped (rms {level:.3f} < {self_gate.threshold():.3f}: "
            "likely someone near the mic)")
        return False
    return True


def room_speaker(audio, voice, threshold, last_mic):
    """Who said a microphone line in room mode: (speaker, embedding to group it with or None, letter it keeps or
    None, whether the voiceprint decided). The user's voiceprint decides; a line too short to score ("好", "對") goes
    with the previous line on the microphone (`last_mic`: SELF, another participant's letter, OTHERS for one with no
    letter, or None when there is none, see MicHistory.previous: then it is someone else, not given to the user without
    a sign), and so does someone else's line too short to group by voice; with no voiceprint everyone is someone
    else."""
    if voice is None:
        return i18n.OTHERS, None, None, False
    letter = None if last_mic in (None, i18n.SELF, i18n.OTHERS) else last_mic
    if len(audio) < asr.SAMPLE_RATE * SHORT_SECS:
        if last_mic == i18n.SELF:
            return i18n.SELF, None, None, False
        return i18n.OTHERS, None, letter, False         # nothing says it is the user: not theirs
    vector = voice.embed(audio)                       # once: scored here, grouped by voice afterwards
    if float(np.dot(vector, voice.enrolled)) >= threshold:
        return i18n.SELF, None, None, True
    if letter and len(audio) < asr.SAMPLE_RATE * speakers.MIN_SECS:
        return i18n.OTHERS, None, letter, True
    return i18n.OTHERS, vector, None, True


CALL_GONE_SECS = 10                 # the call track not written for this long: no call to wait for
CALL_SOUND_SECS = 5                 # a call going on: its track had this much sound
CALL_WINDOW_SECS = 120              # in the last this many seconds


def window_rms(pcm):
    """The RMS of each whole VAD_CHUNK window of int16 `pcm` (as asr.rms of each, in TrackFollower.poll)."""
    n = len(pcm) // VAD_CHUNK
    chunks = pcm[:n * VAD_CHUNK].astype(np.float32).reshape(n, VAD_CHUNK) / 32768.0
    return np.sqrt(np.mean(np.square(chunks), axis=1))


def room_waits_for_call(call, now):
    """Room mode: whether a microphone line waits for the call track (up to 2 s, as in call mode) before the echo
    check. Only during a call (CALL_SOUND_SECS of sound on its track in the last CALL_WINDOW_SECS, not a few
    notification sounds) whose track is still written: an in-person meeting or a phone on speaker never waits."""
    recent = np.frombuffer(call.chunk_rms[-int(CALL_WINDOW_SECS * asr.SAMPLE_RATE / VAD_CHUNK):], dtype=np.float32)
    loud = int(np.count_nonzero(recent > asr.CALL_ACTIVE_RMS)) * VAD_CHUNK
    return loud >= CALL_SOUND_SECS * asr.SAMPLE_RATE and now - call.last_growth < CALL_GONE_SECS


class MicHistory:
    """Room mode's memory of the microphone lines: who said the last one and when it ended (room_speaker's
    `last_mic`), and the short lines kept with someone's letter, which move with their turn when check_turn() gives
    it a new voice. Built from the transcript rows as they are written, so a restarted transcriber rebuilds it."""

    KEPT_MAX = 50

    def __init__(self):
        self.who = self.start = self.end = None
        self.kept = []                    # (start, letter) of short lines kept with a letter

    def add(self, row):
        """One transcript row as written (relabels included); rows of the call track do not count."""
        if "relabel" in row:
            r = row["relabel"]
            self.moved(r.get("from"), r.get("to"), r.get("starts") or [])
        elif row.get("track", "voice" if row.get("speaker") == i18n.SELF else "system") == "voice":
            self.line(row["start"], row["end"],
                      i18n.SELF if row.get("speaker") == i18n.SELF else (row.get("who") or i18n.OTHERS),
                      kept=bool(row.get("kept")))

    def line(self, start, end, who, kept=False):
        """A microphone line; `kept`: it has the previous speaker's letter (room_speaker), not one of its own."""
        self.start, self.end, self.who = start, end, who
        if kept:
            self.kept = (self.kept + [(start, who)])[-self.KEPT_MAX:]

    def previous(self, start):
        """`last_mic` for a line starting at `start`: None when the previous microphone line ended too long ago to
        say the same person went on."""
        if self.end is None or start - self.end > KEEP_GAP_SECS:
            return None
        return self.who

    def in_turn(self, old, starts, upto):
        """The short lines kept with `old` in the turn check_turn() just gave a new voice (`starts`, up to `upto`)."""
        return [x for x, w in self.kept if w == old and starts[0] <= x <= upto]

    def split(self, old, new, starts, upto):
        """check_turn() gave the turn at `starts` (up to the line at `upto`) a new voice: the earlier lines to move
        from `old` to `new`, the short lines kept with it included."""
        earlier = sorted({x for x in starts if x != upto} | set(self.in_turn(old, starts, upto)))
        self.moved(old, new, earlier)
        return earlier

    def moved(self, old, new, starts):
        """The lines at `starts` went from voice `old` to `new`."""
        starts = set(starts)
        self.kept = [(x, new if w == old and x in starts else w) for x, w in self.kept]
        if self.who == old and self.start in starts:
            self.who = new


class ModeWatch:
    """The recording's mode as the app switches it: each rewrite of <out>.mode is a switch at the time it was
    written, mapped onto the microphone track, so a line keeps the mode it was said in. Checked by the main loop
    every poll and by the worker before each line (both threads: locked)."""

    def __init__(self, out_path, mic):
        self.out_path, self.mic = out_path, mic
        self.now, self.stamp, self.changes = read_mode(out_path), None, []    # changes: (track second, mode)
        self.lock = threading.Lock()

    def check(self):
        with self.lock:
            try:
                with speakers.open_mode(self.out_path) as f:   # the time and the text of one and the same write
                    stamp = os.fstat(f.fileno()).st_mtime
                    if stamp == self.stamp:
                        return
                    text = f.read()
            except OSError:
                return
            self.stamp, new = stamp, parse_mode(text)
            if new != self.now:
                at = self.mic.seconds_at(stamp)
                log(f"mode: {self.now} -> {new} (microphone lines from {at:.1f}s)")
                self.changes = (self.changes or [(0.0, self.now)]) + [(at, new)]
                self.now = new

    def at(self, start):
        """The mode for a microphone line that began at `start`: lines said before a switch keep the old one."""
        self.check()
        with self.lock:
            return next((m for at, m in reversed(self.changes) if start >= at), self.now)


def parse_mode(text):
    mode = (text.splitlines() or [""])[0].strip()
    return mode if mode in MODES else "call"


def read_mode(out_path):
    """The recording's mode (see the module docstring): "call" unless the first line of <out>.mode says "room"."""
    try:
        with speakers.open_mode(out_path) as f:
            return parse_mode(f.read())
    except OSError:
        return "call"


def log(msg):
    print(f"{datetime.now():%H:%M:%S} {msg}", file=sys.stderr, flush=True)


class TrackFollower:
    """Reads new PCM from a growing WAV and emits finished speech segments."""

    def __init__(self, path, speaker, vad_model, out_q, end_silence_ms=None, join_secs=None, join_gap_secs=None,
                 join_check=None):
        """end_silence_ms, join_secs, join_gap_secs: how speech is cut into lines (asr.END_SILENCE_MS, JOIN_SECS,
        JOIN_GAP_SECS by default; join_secs 0: never joined). join_check(start, end, went_on, now, final): whether a
        short line (track seconds `start`-`end`) is held for more speech (went_on None), and then whether it stays one
        line with the speech that went on at `went_on`, read up to `now`: True, False, or None for not yet (asked again
        with each chunk; final: that speech ended, so no answer means no). None: always.

        A segment goes to out_q as (speaker, start, end, audio), or for one joined from several parts as (speaker,
        start, end, audio, parts): parts [(start, end, audio)], each up to where its speech stopped (the pause between
        them cut to the VAD's padding), audio the parts one after another. The worker checks each part on its own."""
        self.path, self.speaker, self.out_q = path, speaker, out_q
        self.offset = HEADER_BYTES
        self.inode = None                 # the stem file's identity: a new recording means a new file
        self.finished = False
        self.samples_read = 0
        self.base_chunk = 0               # VAD chunks before chunk_rms[0] when resuming mid-file
        self.pending = np.zeros(0, dtype=np.float32)
        end_silence_ms = asr.END_SILENCE_MS if end_silence_ms is None else end_silence_ms
        self.vad = VADIterator(vad_model, sampling_rate=asr.SAMPLE_RATE,
                               min_silence_duration_ms=end_silence_ms, speech_pad_ms=int(VAD_PAD_SECS * 1000))
        self.join_secs = asr.JOIN_SECS if join_secs is None else join_secs
        self.join_gap_secs = asr.JOIN_GAP_SECS if join_gap_secs is None else join_gap_secs
        self.join_check = join_check
        self.held = None                  # (end sample, chunks, part) of a short line waiting for the speaker to go on
        self.joined = None                # (end sample, chunks, chunk index, sample, part): a short line and the
                                          # speech that went on after it, until join_check decides
        self.parts = []                   # earlier parts of the current line: (from chunk, to chunk, start, end sample)
        self.after_cut = False            # the current line began where long speech was cut, not at a VAD start
        self.part_from, self.part_start = 0, 0   # where the current part began: chunk index, sample
        self.vad_samples = 0              # samples the VAD has seen (its own count: from 0 when resuming mid-file)
        self.speech = []                  # chunks of the current utterance
        self.speech_start = None          # seconds from track start
        self.last_growth = time.time()
        self.chunk_rms = array("f")       # RMS per VAD_CHUNK, for echo checks against the other track
        # (samples in file, wall time when we saw them). Minutes pauses or pads the stems when
        # the call is silent or the mic switches, so file offsets drift from the clock; these
        # anchors map a sample back to when it was written.
        self.anchor_samples = array("q")
        self.anchor_times = array("d")

    def seconds_at(self, wall):
        """The track's second at wall-clock time `wall` (epoch), from when its audio was read (wall_time's inverse)."""
        i = bisect.bisect_left(self.anchor_times, wall)
        if i >= len(self.anchor_times):
            return self.samples_read / asr.SAMPLE_RATE
        sample = self.anchor_samples[i] - (self.anchor_times[i] - wall) * asr.SAMPLE_RATE
        return max(self.anchor_samples[i - 1] if i else 0, sample) / asr.SAMPLE_RATE   # not before audio read earlier

    def wall_time(self, seconds):
        sample = seconds * asr.SAMPLE_RATE
        i = bisect.bisect_left(self.anchor_samples, sample)
        if i < len(self.anchor_samples):
            idx, at = self.anchor_samples[i], self.anchor_times[i]
            return datetime.fromtimestamp(at - (idx - sample) / asr.SAMPLE_RATE)
        return datetime.now()

    SCAN_BLOCK = VAD_CHUNK * 2048       # samples read at a time by scan()

    def scan(self):
        """Resuming at samples_read: the levels of the audio before it (echo checks against this track, and
        room_waits_for_call), read in blocks (a restart can come hours into a meeting), and when the track last
        grew. A stem shorter than that leaves silence after its end."""
        self.chunk_rms, self.base_chunk = array("f"), 0
        try:
            with open(self.path, "rb") as stem:
                stem.seek(HEADER_BYTES)
                for at in range(0, self.samples_read, self.SCAN_BLOCK):
                    raw = stem.read(min(self.SCAN_BLOCK, self.samples_read - at) * 2)
                    levels = window_rms(np.frombuffer(raw[:len(raw) // 2 * 2], dtype="<i2"))
                    self.chunk_rms.frombytes(levels.astype(np.float32).tobytes())
                    if len(raw) < self.SCAN_BLOCK * 2:
                        break
            self.last_growth = os.path.getmtime(self.path)
        except OSError:
            pass
        missing = self.samples_read // VAD_CHUNK - len(self.chunk_rms)
        self.chunk_rms.extend([0.0] * missing)

    def rms_between(self, start, end):
        a = max(0, int(start * asr.SAMPLE_RATE) // VAD_CHUNK - self.base_chunk)
        b = max(0, int(end * asr.SAMPLE_RATE) // VAD_CHUNK + 1 - self.base_chunk)
        window = self.chunk_rms[a:b]
        return float(np.sqrt(np.mean(np.square(window)))) if window else 0.0

    def _pausing(self):
        """The speaker has stopped for at least PAUSE_SECS (too short for the VAD to end the speech)."""
        since = getattr(self.vad, "temp_end", 0)          # VADIterator: where the current dip below threshold began
        return bool(since) and (getattr(self.vad, "current_sample", 0) - since) / asr.SAMPLE_RATE >= asr.PAUSE_SECS

    def _emit(self, end_sample, upto=None):
        """The current line, up to end_sample (and chunk `upto`): in parts if it was joined from several."""
        if self.speech_start is None:
            return
        upto = len(self.speech) if upto is None else upto
        pieces = None
        if self.parts:
            marks = self.parts + [(self.part_from, upto, self.part_start, end_sample)]
            pieces = [(s / asr.SAMPLE_RATE, e / asr.SAMPLE_RATE, np.concatenate(self.speech[a:b]))
                      for a, b, s, e in marks if b > a]
            audio = np.concatenate([p[2] for p in pieces])
        else:
            audio = np.concatenate(self.speech[:upto]) if upto else np.zeros(0, dtype=np.float32)
        start = self.speech_start
        self.speech, self.speech_start, self.parts, self.part_from = [], None, [], 0
        if len(audio) >= asr.SAMPLE_RATE * 0.3:
            item = (self.speaker, start, end_sample / asr.SAMPLE_RATE, audio)
            self.out_q.put(item + (pieces,) if pieces else item)

    def poll(self):
        """Read whatever was appended since the last call. Returns True if the file grew."""
        if self.finished or not os.path.exists(self.path):
            return self._stalled()
        st = os.stat(self.path)
        if self.inode is None:
            self.inode = st.st_ino
        elif st.st_ino != self.inode:
            self.finished = True           # Minutes started a new recording: this track is over
            return False
        size = st.st_size
        if size < self.offset:
            return self._stalled()         # resumed past this track's end (Minutes pads the stems): wait
        usable = (size - self.offset) // 2 * 2
        if usable <= 0:
            return self._stalled()
        with open(self.path, "rb") as f:
            f.seek(self.offset)
            raw = f.read(usable)
        self.offset += len(raw)
        self.last_growth = time.time()
        self.anchor_samples.append((self.offset - HEADER_BYTES) // 2)
        self.anchor_times.append(self.last_growth)
        pcm = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
        self.pending = np.concatenate([self.pending, pcm])
        while len(self.pending) >= VAD_CHUNK:
            chunk, self.pending = self.pending[:VAD_CHUNK], self.pending[VAD_CHUNK:]
            chunk_start = self.samples_read
            self.samples_read += VAD_CHUNK
            self.chunk_rms.append(asr.rms(chunk))
            event = self.vad(chunk)
            self.vad_samples += VAD_CHUNK
            if event and "start" in event:
                if self.held:
                    end, chunks, part = self.held                  # the speaker went on: one line with the short
                    self.joined, self.held = (end, chunks, len(self.speech), chunk_start, part), None   # one, if
                else:                                                                                  # _settle
                    self.speech_start = chunk_start / asr.SAMPLE_RATE                                  # agrees
                    self.speech, self.after_cut = [], False
                self.part_from, self.part_start = len(self.speech), chunk_start
            if self.speech_start is not None:
                self.speech.append(chunk)
                if self.joined:
                    self._settle(final=False)
                secs = self.samples_read / asr.SAMPLE_RATE - self.speech_start
                if self.held:
                    if (self.samples_read - self.held[0]) / asr.SAMPLE_RATE >= self.join_gap_secs:
                        self._emit_held()                  # no more speech: the short line on its own
                elif secs >= asr.MAX_SEGMENT_SECS or (secs >= asr.SOFT_SEGMENT_SECS and self._pausing()):
                    self._settle(final=True)
                    self._emit(self.samples_read)          # cut long speech, at a pause when there is one
                    self.speech_start, self.part_start = self.samples_read / asr.SAMPLE_RATE, self.samples_read
                    self.after_cut = True
            if event and "end" in event and self.speech_start is not None:
                self._settle(final=True)
                stopped = self.samples_read - (self.vad_samples - event["end"])   # where the speech stopped
                now, said = self.samples_read / asr.SAMPLE_RATE, stopped / asr.SAMPLE_RATE - self.speech_start
                if VAD_PAD_SECS <= said < self.join_secs and not self.after_cut and (   # not the end of a long cut
                        self.join_check is None or self.join_check(self.speech_start, now, None, now)):
                    upto = max(self.part_from + 1, len(self.speech) - (self.samples_read - stopped) // VAD_CHUNK)
                    self.held = (self.samples_read, len(self.speech),       # short: transcribed alone, it is often
                                 (self.part_from, upto, self.part_start, stopped))   # misheard; wait for more
                else:
                    self._emit(self.samples_read)
        return True

    def set_end_silence(self, ms):
        """From now on a pause this long (ms) ends a line (the microphone: shorter in a room, several voices)."""
        self.vad.min_silence_samples = asr.SAMPLE_RATE * ms / 1000

    def _stalled(self):
        """No new audio. A short line held for more speech goes out once join_gap_secs pass without the stem growing
        (Minutes stopped writing it, or the call went quiet): never joined across the stall."""
        if self.held and time.time() - self.last_growth >= self.join_gap_secs:
            self._emit_held()
        return False

    def _settle(self, final):
        """A short line joined with the speech after it: keep them one line, in parts, if join_check agrees; if it
        says no, the short line goes out on its own and the speech after it carries on as a line of its own."""
        if not self.joined:
            return
        first_end, chunks, second_at, second_start, part = self.joined
        if self.join_check is not None:
            ok = self.join_check(self.speech_start, first_end / asr.SAMPLE_RATE, second_start / asr.SAMPLE_RATE,
                                 self.samples_read / asr.SAMPLE_RATE, final)
            if ok is None and not final:
                return                                     # asked again with the next chunk
            if not ok:
                second, part_from = self.speech[second_at:], self.part_from - second_at
                self.joined = None
                self.part_from, self.part_start = part[0], part[2]   # the short line as it was held
                self._emit(first_end, chunks)
                self.speech_start, self.speech = second_start / asr.SAMPLE_RATE, second
                self.part_from, self.part_start = part_from, second_start
                return
        self.joined = None
        self.parts.append(part)

    def _emit_held(self):
        """The short line waiting for more speech, without the silence read after it."""
        end, chunks, _ = self.held
        self.held = None
        self._emit(end, chunks)

    def flush(self):
        self._settle(final=True)
        if self.held:
            self._emit_held()
        else:
            self._emit(self.samples_read)


def track_followers(base, mic_silence_ms, out_q, vad_model=None):
    """The microphone's and the call's TrackFollower. The call holds several voices: its lines end after
    asr.SEVERAL_VOICES_SILENCE_MS and short ones are not joined (a line has one speaker), see asr.END_SILENCE_MS."""
    vad_model = vad_model or (lambda: load_silero_vad(onnx=True))
    cutting = {"voice": {"end_silence_ms": mic_silence_ms},
               "system": {"end_silence_ms": asr.SEVERAL_VOICES_SILENCE_MS, "join_secs": 0}}
    return [TrackFollower(f"{base}.{stem}.wav", speaker, vad_model(), out_q, **cutting[stem])
            for stem, speaker in TRACKS]


def read_tracks(mic, call, watch, mic_silence_ms):
    """One look at both stems: whether either grew. The call first, as the microphone's joins ask how far it has been
    read (MicJoin). The microphone's lines end as the mode is now, set before reading (a restart's backlog too): in a
    room, several voices, asr.SEVERAL_VOICES_SILENCE_MS."""
    mic.set_end_silence(mic_silence_ms if watch.now == "call" else asr.SEVERAL_VOICES_SILENCE_MS)
    return any([call.poll(), mic.poll()])


def recording_active(minutes_cli):
    import subprocess
    try:
        out = subprocess.run([minutes_cli, "status"], capture_output=True, text=True, timeout=10).stdout
        return json.loads(out).get("recording", False)
    except Exception:
        return True   # unknown: keep going


def main():
    wav, out_path = Path(sys.argv[1]), Path(sys.argv[2])
    base = wav.with_suffix("")

    import config
    missing = config.asr_model_missing(config.load())
    if missing:
        # Exit at once: the autopilot then uses Minutes' own live transcript for this meeting and says
        # the model is missing (the setup guide installs it).
        log(f"speech model not installed: {missing}; not downloading it during a meeting")
        sys.exit(5)
    t0 = time.time()
    tr = asr.Transcriber()
    log(f"models loaded in {time.time() - t0:.1f}s; following {base}.{{voice,system}}.wav")

    pidfile = out_path.with_suffix(".pid")
    try:
        other = int(pidfile.read_text())
        os.kill(other, 0)
        log(f"another transcriber (pid {other}) is already working on {out_path.name}; exiting")
        sys.exit(4)                       # the autopilot keeps that one as the live transcriber
    except (OSError, ValueError):
        pass
    pidfile.write_text(str(os.getpid()))

    work = queue.Queue()
    mic_silence_ms = asr.END_SILENCE_MS
    followers = track_followers(base, mic_silence_ms, work)
    # Restarted mid-meeting (the transcript already has rows): continue each track after its last
    # transcribed second instead of transcribing the whole meeting again into the notes. The tracks
    # differ in length (Minutes pads them independently), so each gets its own resume point.
    resume_at, mic = {}, MicHistory()
    for line in (out_path.read_text().splitlines() if out_path.exists() else []):
        try:
            row = json.loads(line)
            mic.add(row)                    # room mode goes on from the microphone lines written before
            if "relabel" in row:
                continue
            # Which stem a row came from: its track, or for rows written before tracks were recorded its speaker.
            track = {"voice": i18n.SELF, "system": i18n.OTHERS}[speakers.track_of(row)]
            resume_at[track] = max(resume_at.get(track, 0.0), float(row["end"]))
            tr.follow(row.get("text", ""), speakers.track_of(row))   # [asr] language auto: each track's own
        except (ValueError, KeyError, TypeError):
            pass

    for f in followers:
        at = resume_at.get(f.speaker, 0.0)
        if at:
            f.samples_read = int(at * asr.SAMPLE_RATE) // VAD_CHUNK * VAD_CHUNK
            f.offset = HEADER_BYTES + f.samples_read * 2
            f.base_chunk = f.samples_read // VAD_CHUNK
            log(f"{f.speaker}: resuming after {at:.1f}s of already transcribed audio")
    call = followers[1]                     # system track: reference for echo checks
    if call.samples_read:
        call.scan()                         # its levels so far: echo checks, room_waits_for_call
    self_gate = asr.SelfLevelGate(fixed=tr.cfg["asr"].get("self_min_rms") or None)
    voice, voice_threshold = voiceprint.from_config(tr.cfg)
    if voice:
        log(f"voiceprint verification on (threshold {voice_threshold})")
    # Who among the other participants said each line: A, B, C... grouped by voice as we go.
    snapshot_path = speakers.speakers_path(out_path)
    vectors_path = speakers.vectors_path(out_path)
    merged_path = speakers.merged_path(out_path)
    written_merges = speakers.merged_labels(out_path)
    people = None                           # saved voices; None when [privacy] store_voiceprints is off
    try:
        voice_cfg = tr.cfg.get("voice", {})
        people = (speakers.People(voice_cfg.get("people_file") or "~/.config/meeting-copilot/people.json")
                  if tr.cfg.get("privacy", {}).get("store_voiceprints", True) else None)
        others = speakers.OnlineSpeakers(voice or voiceprint.Voiceprint(),
                                         float(voice_cfg.get("group_threshold", speakers.GROUP_THRESHOLD)),
                                         same_person=speakers.same_saved_person(out_path, people) if people else None)
        if snapshot_path.exists():
            # Resuming this transcript, or a recording restarted mid-call (the autopilot copied the speakers
            # over): keep A/B/C the same voices as before.
            others.restore(json.loads(snapshot_path.read_text()), speakers.merged_labels(out_path))
            log(f"speakers restored: {', '.join(others.snapshot()) or 'none'}")
    except Exception as e:  # noqa: BLE001 - e.g. the speaker model is missing
        log(f"speaker grouping off: {e!r}")
        others = None
    done = threading.Event()
    mode = {"warned_no_voiceprint": False}
    watch = ModeWatch(out_path, followers[0])
    log(f"mode: {watch.now}")
    followers[0].join_check = MicJoin(watch, call)       # short lines joined only in a call, never with its echo

    def name_other(audio, row, out, vector=None):
        """Group one other participant's line by voice (A, B, C...) and write what goes with it."""
        k = others.assign(audio, start=row["start"], end=row["end"], vector=vector)
        split = others.check_turn() if k is not None else None
        if split:
            old, new, starts = split
            earlier = mic.split(old, new, starts, row["start"])     # with the short lines kept with the turn
            if earlier:
                out.write(json.dumps(speakers.relabel_row(old, new, earlier)) + "\n")
            log(f"{old} {starts[0]:.1f}-{row['end']:.1f}s: a turn unlike {old}'s voice, now {new}")
            k = others.current()
        who = others.label(k)
        merged = others.merged()
        if merged != written_merges:
            speakers.atomic_write(merged_path, json.dumps(merged))
            log(f"voices found to be one person: {merged}")
            written_merges.clear()
            written_merges.update(merged)
        if who:
            row["who"] = who
            speakers.atomic_write(snapshot_path, json.dumps(others.snapshot()))
            if others.last_vector is not None and people is not None:   # only for saving voices
                with open(vectors_path, "a") as vf:
                    vf.write(json.dumps({"start": row["start"], "v": [
                        round(float(x), 4) for x in others.last_vector]}) + "\n")

    def wait_for_call(end):
        """Until the call track has caught up to `end` (for the echo check), at most 2 s."""
        deadline = time.time() + 2
        while call.samples_read / asr.SAMPLE_RATE < end and time.time() < deadline:
            time.sleep(0.1)

    def transcribe_worker():
        with open(out_path, "a") as out:
            while not (done.is_set() and work.empty()):
                try:
                    speaker, start, end, audio, *parts = work.get(timeout=0.5)
                    parts = parts[0] if parts else None        # a line joined from parts (TrackFollower)
                except queue.Empty:
                    continue
                try:
                    track = "voice" if speaker == i18n.SELF else "system"
                    vector, same_as = None, None
                    if speaker == i18n.SELF and watch.at(start) == "room":
                        # The room: every voice is kept. The user's voiceprint picks out the user; anyone else
                        # is another participant, grouped by voice below like the call's voices. A room can also
                        # have others on a call (the user chose room mode): their voices leaking from the
                        # speakers into the mic are call echo, as in call mode, unless the voiceprint matched.
                        if voice is None and not mode["warned_no_voiceprint"]:
                            log("room mode without the user's voiceprint: every voice counts as someone else")
                            mode["warned_no_voiceprint"] = True
                        speaker, vector, same_as, by_voice = room_speaker(audio, voice, voice_threshold,
                                                                          mic.previous(start))
                        if not (speaker == i18n.SELF and by_voice):
                            if room_waits_for_call(call, time.time()):
                                wait_for_call(end)
                            if asr.is_echo(asr.rms(audio), call.rms_between(start, end)):
                                log(f"我 {start:.1f}-{end:.1f}s dropped (call echo, room)")
                                continue
                    elif speaker == i18n.SELF:
                        # A line joined from parts: each part checked on its own (a held part can be call echo, and
                        # the pause between parts must not lower the level), the parts that pass transcribed together.
                        kept = users_parts(parts or [(start, end, audio)], call, voice, voice_threshold, self_gate,
                                           wait_for_call)
                        if not kept:
                            continue
                        if parts:
                            start, end, audio = kept[0][0], kept[-1][1], np.concatenate([p[2] for p in kept])
                    t = time.time()
                    seg = tr.transcribe_segment(audio, start, end, track=track)
                    if seg.engine == "dropped" or not seg.text:
                        log(f"{speaker} {start:.1f}-{end:.1f}s dropped ({seg.note})")
                        continue
                    follower = followers[0] if track == "voice" else call
                    ts = follower.wall_time(start).isoformat(timespec="seconds")
                    row = {"ts": ts, "start": round(start, 2), "end": round(end, 2), "speaker": speaker,
                           "text": seg.text, "engine": seg.engine, "track": track}
                    if same_as:
                        row["who"], row["kept"] = same_as, True          # a short line, kept with its speaker
                    elif speaker != i18n.SELF and others is not None:
                        name_other(audio, row, out, vector)
                    if track == "voice":
                        mic.add(row)                                     # as a restart rebuilds it
                    out.write(json.dumps(row, ensure_ascii=False) + "\n")
                    out.flush()
                    log(f"{speaker} {end - start:4.1f}s audio -> {time.time() - t:.2f}s ({seg.engine})")
                except Exception as e:  # noqa: BLE001 - one bad segment must not end the meeting's transcript
                    log(f"{speaker} {start:.1f}-{end:.1f}s error: {e!r}")

    worker = threading.Thread(target=transcribe_worker, daemon=True)
    worker.start()

    import config
    minutes_cli = config.tool("minutes", APP / "bin" / "minutes")
    last_status_check, active = 0.0, True
    last_memory_log = time.time()
    exit_code = 0
    while True:
        grew = read_tracks(followers[0], call, watch, mic_silence_ms)
        watch.check()                       # every switch, however busy the worker is
        now = time.time()
        if now - last_memory_log > MEMORY_LOG_SECS:
            log(asr.memory_report())          # a Mac can run short of memory during a long call
            last_memory_log = now
        if now - last_status_check > 5:
            active, last_status_check = recording_active(minutes_cli), now
        idle = min(now - f.last_growth for f in followers)
        if not active and not grew and idle > IDLE_EXIT_SECS:
            break
        if all(f.finished for f in followers):
            log("stems replaced by a new recording; finishing")
            break
        if idle > MAX_IDLE_SECS:
            # Nothing written for two minutes: the recording is over whatever `status` says, or the
            # stems stopped while Minutes still records (device change). Exit non-zero in the latter
            # case so the autopilot falls back to Minutes' own transcript instead of waiting.
            log("idle too long; finishing")
            exit_code = 3 if active else 0
            break
        if not worker.is_alive():
            log("transcribe worker died; exiting so the autopilot falls back")
            sys.exit(2)
        time.sleep(POLL_SECS)

    for f in followers:
        f.flush()
    done.set()
    worker.join()
    pidfile.unlink(missing_ok=True)
    log(f"recording finished; live transcription complete ({asr.memory_report()})")
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
