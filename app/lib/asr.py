"""Speech segmentation and transcription shared by the live pipeline and offline tools.

- Silero VAD cuts audio into speech segments (<= MAX_SEGMENT_SECS).
- The primary model for the configured language transcribes each segment (Traditional Chinese: TEA-ASR-1.1,
  Taiwan Traditional; Simplified Chinese: Qwen3-ASR-1.7B, its output put in Simplified script (t2s, the script
  only) with numerals normalized; English: Qwen3-ASR; see config.AUTO_PRIMARY).
- Guards: output-length cap, private-use-character stripping, repetition and truncation
  detection, hallucination filter (lib/text.py). A segment that fails the guards is retried with
  the fallback model (Traditional Chinese: Qwen3-ASR converted to Taiwan Traditional with numerals normalized;
  Simplified Chinese: Qwen3-ASR-0.6B, as the primary; English: Parakeet).
"""
import re
from dataclasses import dataclass
from pathlib import Path

import mlx.core as mx
import numpy as np
import opencc
from mlx_audio.stt.utils import load_model
from silero_vad import get_speech_timestamps, load_silero_vad

SAMPLE_RATE = 16000
# Long speech is cut into lines the notes can show while the person still talks. Live, a line is cut at the first
# pause (PAUSE_SECS of no speech) once it is SOFT_SEGMENT_SECS long, and at MAX_SEGMENT_SECS whatever. Replayed on
# a recorded half-hour call: a word waited 4.5 s on average to show (6.4 s with a 30 s cut, no pause rule) and
# 18 s at worst (33 s); no line was cut mid-word (a hard 15 s cut cut 24).
MAX_SEGMENT_SECS = 20
SOFT_SEGMENT_SECS = 10
PAUSE_SECS = 0.1
# The microphone in a call (one voice, the user's): a line ends after END_SILENCE_MS of no speech (the VAD's
# min_silence_duration_ms), and a line with under JOIN_SECS of speech waits up to JOIN_GAP_SECS
# more: if the user goes on, it is transcribed with what follows (alone, a short line is often misheard), the pause
# between them left out. Measured with app/eval/segment_eval.py on AliMeeting's near-field headsets (one voice each;
# 25 tracks, 10 min each, TEA-ASR): 400 ms, no joining (before): 8.7 % CER, 28 % of segments 1 s or less, 17 % of
# cuts inside a sentence; 500 ms with joining: 8.1 %, 19 %, 13 %, the line out 0.4 s later (median). Waiting longer
# for every line cuts fewer sentences (800 ms: 6 %) but costs words (9.3 %): longer segments take in other voices.
# Tracks with several voices (the call; the microphone in a room) stay at SEVERAL_VOICES_SILENCE_MS, not joined: on
# AliMeeting's far-field array (everyone on one track), joining put two people into 57 % of lines (40 % before) and
# 500 ms into 46 %; a line has one speaker's label and voiceprint. Joining only parts that sound alike (CAM++) still
# mixed 50 % and held short lines up to the end of the next one.
END_SILENCE_MS = 500
JOIN_SECS = 2.0
JOIN_GAP_SECS = 1.5
SEVERAL_VOICES_SILENCE_MS = 400
SEGMENT_PAD_SECS = 0.2
TOKENS_PER_SEC = 12          # Mandarin speech is ~4-6 characters/s; leave headroom for English
MIN_TOKENS = 24


def memory_report():
    """MLX memory so far: peak, in use and kept for reuse (MB)."""
    if not hasattr(mx, "get_peak_memory"):
        return "mlx memory: unknown"
    mb = lambda n: round(n / 2**20)  # noqa: E731
    return (f"mlx memory: peak {mb(mx.get_peak_memory())} MB, active {mb(mx.get_active_memory())} MB, "
            f"cache {mb(mx.get_cache_memory())} MB")


PUA = re.compile(r"[-]")
CN_DIGITS = {"零": "0", "〇": "0", "一": "1", "二": "2", "三": "3", "四": "4",
             "五": "5", "六": "6", "七": "7", "八": "8", "九": "9"}
CN_DIGIT_RUN = re.compile(r"[零〇一二三四五六七八九]{3,}")   # e.g. 二零一六 -> 2016; shorter runs are often words
from text import HALLUCINATION_EXACT, HALLUCINATION_MARKERS, is_hallucination  # noqa: F401 (shared filter)
ASR_LANGUAGE = {"zh": "Chinese", "zh-hans": "Chinese", "en": "English"}
# [asr] language, the meeting's spoken language: what the model is told to expect. Measured with TEA-ASR (the zh-TW
# default) on ASCEND's test split (1299 utterances of natural Mandarin-English conversation; app/eval/
# asr_codeswitch_eval.py), mixed error rate on the zh / en / mixed utterances, all:
#   told Chinese (before [asr] language)  8.8 / 21.2 / 9.6 %, 10.5 %
#   told English                           9.3 / 18.3 / 9.4 %, 10.3 %
#   "auto" (follows the recent lines)      8.8 / 19.6 / 9.5 %, 10.3 %   <- the default
#   "mixed" (told Chinese, with CONTEXT)   8.9 / 24.6 / 9.1 %, 10.7 %   (best on code-switched lines only)
#   left to tell the language itself: much worse (TEA was tuned with the language given: it writes "language中文").
#   "zh" / "en": fixed. "auto": starts in the user's language and follows what the meeting's recent lines are written
#   in (AUTO_LINES). "mixed": Chinese with English words in it: told Chinese, with CONTEXT.
MEETING_LANGUAGES = ("auto", "zh", "en", "mixed")   # as config.MEETING_LANGUAGES (config read later: see Transcriber)
MODEL_LANGUAGE = {"zh": "Chinese", "en": "English", "mixed": "Chinese", "auto": None}   # "auto": by the lines
CONTEXT = {"mixed": "這是中英夾雜的對話，英文單字照英文原樣寫出。"}
AUTO_LINES = 8              # "auto": the last lines with words that decide the language
AUTO_MIN_LINES = 3          # ... once there are this many
AUTO_SWITCH_SHARE = 0.6     # ... and this share of them is in the other language


@dataclass
class Segment:
    start: float        # seconds from the start of the track
    end: float
    text: str
    engine: str         # "primary", "fallback" or "dropped"
    note: str = ""


def is_repetitive(text, min_repeats=5):
    """True if a 1-10 character unit repeats back-to-back min_repeats times (Qwen3 'endless repetition')."""
    compact = re.sub(r"\s+", "", text)
    return bool(re.search(r"(.{1,10}?)\1{%d,}" % (min_repeats - 1), compact))


TOKEN = re.compile(r"[\u3400-\u9fff]|[A-Za-z0-9]+")
TRUNCATED_MIN_SECS = 5.0
TRUNCATED_RATE = 1.5     # characters or words per second; speech is ~4-6, so far below means words were lost


def looks_truncated(text, seconds):
    """A long segment that came back with very few words: the model dropped part of it
    (seen in testing: a 10 s segment came back as 8 characters)."""
    return seconds >= TRUNCATED_MIN_SECS and len(TOKEN.findall(text)) < seconds * TRUNCATED_RATE


# Echo of call audio leaking into the user's microphone (measured on a recorded call):
# user's own speech mic/system RMS >= 6.5 (call silent); echo 0.12-0.30.
# 0.45 leaves room for the user talking over others (mic = own voice + echo).
ECHO_RATIO = 0.45
CALL_ACTIVE_RMS = 0.005


def rms(audio):
    return float(np.sqrt(np.mean(np.square(audio)))) if len(audio) else 0.0


def is_echo(mic_rms, call_rms):
    """A mic segment is call echo if the call was active and the mic was much quieter than the call."""
    return call_rms > CALL_ACTIVE_RMS and mic_rms < ECHO_RATIO * call_rms


class SelfLevelGate:
    """Keep only microphone speech loud enough to be the user, learned per meeting.

    Nearby people reach the mic much quieter than the user (in one test meeting:
    user 0.04-0.07 RMS, people nearby 0.02-0.03). Levels depend on the microphone, so
    the threshold is learned from the meeting's own mic segments: split log-RMS into a
    loud and a quiet group; if they are clearly apart the threshold sits between them,
    otherwise everything above a lenient floor passes.
    """

    MIN_SAMPLES = 8
    MIN_SEPARATION = 1.6          # loud group mean / quiet group mean
    DEFAULT = 0.035
    FLOOR, CEILING = 0.008, 0.08

    def __init__(self, fixed=None):
        self.fixed = fixed            # a number from config disables learning
        self.levels = []

    def threshold(self):
        if self.fixed:
            return float(self.fixed)
        if len(self.levels) < self.MIN_SAMPLES:
            return self.DEFAULT
        x = np.log(np.clip(np.array(self.levels[-200:]), 1e-5, None))
        lo, hi = np.percentile(x, 20), np.percentile(x, 80)
        for _ in range(20):           # 1-D two-means on log RMS
            mid = (lo + hi) / 2
            a, b = x[x <= mid], x[x > mid]
            if not len(a) or not len(b):
                break
            lo, hi = a.mean(), b.mean()
        if np.exp(hi - lo) >= self.MIN_SEPARATION:
            t = float(np.exp((lo + hi) / 2))
        elif np.exp((lo + hi) / 2) >= self.DEFAULT:
            t = float(np.exp(lo)) * 0.6   # one loud group: only the user talks, be lenient
        else:
            t = self.DEFAULT              # one quiet group: likely only people nearby so far
        return min(max(t, self.FLOOR), self.CEILING)

    def accept(self, level):
        """Record a mic segment's RMS and say whether it is loud enough to be the user."""
        self.levels.append(level)
        return level >= self.threshold()


def normalize_numbers(text):
    return CN_DIGIT_RUN.sub(lambda m: "".join(CN_DIGITS[c] for c in m.group(0)), text)


def speech_spans(audio, vad=None):
    """Speech spans in seconds, each at most MAX_SEGMENT_SECS long (no ASR model needed)."""
    stamps = get_speech_timestamps(audio, vad or load_silero_vad(onnx=True), sampling_rate=SAMPLE_RATE,
                                   max_speech_duration_s=MAX_SEGMENT_SECS, min_silence_duration_ms=400,
                                   speech_pad_ms=int(SEGMENT_PAD_SECS * 1000), return_seconds=True)
    return [(s["start"], s["end"]) for s in stamps]


def load_corrections(path):
    """(heard, meant) pairs from "heard => meant" lines (# comments): words the models keep mishearing, e.g.
    "pie torch => PyTorch"."""
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return ()
    pairs = []
    for line in lines:
        heard, sep, meant = line.split("#", 1)[0].partition("=>")
        if sep and heard.strip():
            pairs.append((heard.strip(), meant.strip()))
    return tuple(pairs)


def correct(text, pairs):
    """text with each heard phrase replaced; ASCII phrases ignore case and must stand on their own ("py3", not
    "py3k")."""
    for heard, meant in pairs:
        if heard.isascii():
            text = re.sub(rf"(?<![A-Za-z0-9]){re.escape(heard)}(?![A-Za-z0-9])", lambda _m, m=meant: m, text,
                          flags=re.I)
        else:
            text = text.replace(heard, meant)
    return text


class Transcriber:
    def __init__(self, primary=None, fallback=None, language=None):
        """Models default to the [asr] section of the meeting-copilot config, and language (a MEETING_LANGUAGES
        value) to [asr] language."""
        import config
        self.cfg = cfg = config.load()
        self.family = config.language_family(cfg)       # "zh" / "zh-hans": Chinese clean-up below; "en": none
        self.set_language(language or config.meeting_language(cfg))
        self.primary = load_model(primary or config.asr_model(cfg, "primary_model"))
        self._fallback_id = fallback or config.asr_model(cfg, "fallback_model")
        self._fallback = None
        self.fallback_error = None          # why the fallback could not be loaded (it is then not retried)
        self._s2twp = opencc.OpenCC("s2twp")
        self._t2s = opencc.OpenCC("t2s")     # Simplified: the script only, never the words that were said
        self.vad = load_silero_vad(onnx=True)
        self.corrections = load_corrections(config.asr_corrections_file(cfg))

    @property
    def fallback(self):
        """The fallback model, loaded on first use; None when it cannot be loaded (not installed, and the live
        transcriber does not download during a meeting)."""
        if self._fallback is None and self.fallback_error is None:
            try:
                self._fallback = load_model(self._fallback_id)
            except Exception as e:  # noqa: BLE001
                self.fallback_error = f"{type(e).__name__}: {e}"[:200]
        return self._fallback

    def speech_spans(self, audio):
        return speech_spans(audio, self.vad)

    def set_language(self, meeting_language):
        """Tell the models the meeting's language from now on (a MEETING_LANGUAGES value; others count as auto)."""
        self.meeting_language = meeting_language if meeting_language in MEETING_LANGUAGES else "auto"
        self.start_language = MODEL_LANGUAGE[self.meeting_language] or \
            ASR_LANGUAGE.get(getattr(self, "family", "zh"), "Chinese")       # "auto": the user's, until lines say
        self.model_language = self.start_language
        self.context = CONTEXT.get(self.meeting_language, "")
        self.tracks = {}              # "auto": each track's own (the mic is the user, the call the others)

    def _track(self, track):
        """A track's language state: the language its model is told, and what its last lines were written in."""
        tracks = self.__dict__.setdefault("tracks", {})
        return tracks.setdefault(track, {"language": self.start_language, "recent": []})

    def follow(self, text, track=""):
        """"auto": note the language a line of this track came out in, and tell the model that track's language
        from its next line on: English once most of its recent lines are English, Chinese once most are Chinese.
        Each track follows its own lines: the others talking English on the call does not make the user's Chinese
        on the microphone English. The Chinese models write an English line in English even when told Chinese, so
        the lines show what is spoken."""
        if self.meeting_language != "auto":
            return
        import i18n
        spoken = i18n.text_language(text)
        if spoken not in ("zh", "en") or i18n.text_size(text) < 2:
            return                       # "ok", "嗯": too little to tell by
        state = self._track(track)
        state["recent"] = (state["recent"] + [spoken])[-AUTO_LINES:]
        if len(state["recent"]) < AUTO_MIN_LINES:
            return
        english = state["recent"].count("en") / len(state["recent"])
        if state["language"] != "English" and english >= AUTO_SWITCH_SHARE:
            state["language"] = "English"
        elif state["language"] != "Chinese" and 1 - english >= AUTO_SWITCH_SHARE:
            state["language"] = "Chinese"

    def _run(self, model, audio, seconds):
        max_tokens = max(MIN_TOKENS, int(seconds * TOKENS_PER_SEC))
        extra = {"system_prompt": self.context} if self.context else {}     # Parakeet takes and ignores it
        result = model.generate(mx.array(audio), language=self.model_language, max_tokens=max_tokens, **extra)
        return getattr(result, "text", str(result)).strip(), max_tokens

    corrections = ()                  # (heard, meant) pairs: load_corrections()
    meeting_language, model_language, start_language = "zh", "Chinese", "Chinese"   # set_language()
    context = ""                      # text the model is given before the audio (Qwen3-ASR's context)

    def transcribe_segment(self, audio, start, end, track=""):
        """One speech segment of a track ("voice": the mic, "system": the call; "" for a single track)."""
        self.model_language = self._track(track)["language"]
        seg = self._transcribe_segment(audio, start, end)
        seg.text = correct(seg.text, self.corrections)
        self.follow(seg.text, track)
        return seg

    def _transcribe_segment(self, audio, start, end):
        seconds = len(audio) / SAMPLE_RATE
        text, _ = self._run(self.primary, audio, seconds)
        text = PUA.sub("", text).strip()
        if self.family == "zh-hans":  # Qwen3 spells digits out; a Traditional model (TEA) set by hand writes 繁體
            text = normalize_numbers(self._t2s.convert(text))
        truncated = looks_truncated(text, seconds)
        if not is_repetitive(text) and not is_hallucination(text) and not truncated:
            return Segment(start, end, text, "primary")
        reason = "repetition" if is_repetitive(text) else "hallucination" if is_hallucination(text) else "too short"
        if self.fallback is None:            # no second opinion: keep a merely short result, drop junk
            if not is_repetitive(text) and not is_hallucination(text) and text:
                return Segment(start, end, text, "primary", f"primary {reason}; fallback unavailable")
            return Segment(start, end, "", "dropped", f"primary {reason}; fallback unavailable")
        retry, _ = self._run(self.fallback, audio, seconds)
        if self.family == "zh":       # Qwen3 writes Simplified Chinese and spelled-out digits
            retry = normalize_numbers(self._s2twp.convert(retry))
        elif self.family == "zh-hans":
            retry = normalize_numbers(self._t2s.convert(retry))
        retry = retry.strip()
        if truncated and not is_repetitive(text) and not is_hallucination(text) \
                and len(TOKEN.findall(retry)) <= len(TOKEN.findall(text)):
            return Segment(start, end, text, "primary")            # the fallback found no more: keep it
        if retry and not is_repetitive(retry) and not is_hallucination(retry):
            return Segment(start, end, retry, "fallback", f"primary {reason}")
        return Segment(start, end, "", "dropped", f"primary {reason}; fallback rejected")

    def transcribe(self, audio, offset=0.0):
        """Segment a mono 16 kHz float32 array with VAD and transcribe each speech span."""
        out = []
        for s, e in self.speech_spans(audio):
            chunk = audio[int(s * SAMPLE_RATE): int(e * SAMPLE_RATE)]
            if len(chunk) < SAMPLE_RATE * 0.3:
                continue
            out.append(self.transcribe_segment(chunk, offset + s, offset + e))
        return out


def load_track(path):
    import soundfile as sf
    audio, sr = sf.read(path, dtype="float32", always_2d=False)
    if audio.ndim > 1:
        audio = audio.mean(axis=1)
    if sr != SAMPLE_RATE:
        raise ValueError(f"{path}: expected {SAMPLE_RATE} Hz, got {sr}")
    return np.ascontiguousarray(audio)
