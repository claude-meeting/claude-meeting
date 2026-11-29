# Changelog

The project's public history starts here, with its first public release.

## v0.1.23 (2026-11-29)

- Same as v0.1.22, which was tagged but never released because a test needed a developer file that is not shipped;
  this version only fixes that test.

## v0.1.22 (2026-11-29)

(tagged, not released; see v0.1.23)

- **Fewer of your lines cut mid-sentence or left as a word or two**: the live transcript ended a line after 0.4 s of
  silence, so every breath cut a sentence in two, and the short pieces were often misheard. On your microphone in a
  call, a line now ends after 0.5 s, and a short one (under 2 s of speech) waits up to 1.5 s for you to go on and is
  then transcribed together with the rest, the pause between them left out, unless the call was talking meanwhile
  (its echo); each part is still checked on its own (echo, your voiceprint, your level), a short one with your
  voiceprint too.
  On a public meeting test set, the character error rate went from 8.7 % to 8.1 %, segments of a second or less fell
  from 28 % to 19 % and cuts inside a sentence from 17 % to 13 %; your line shows about 0.4 s later (median). The
  call's voices and room mode, with several people on one track, are cut as before, so one person's words do not
  run into the next person's line.
- **Two languages, Chinese and English** (`[bilingual]`, Settings → Two languages; each part on by default and on
  its own):
  - **Answers to read out**: a question asked in another language than yours gets an answer in that language, in
    short spoken sentences, and below it the same in your language. The answer card shows the one to read out larger,
    the gloss smaller. A question in your own language gets one answer, as before.
  - **Subtitles**: what the others say in another language is translated into yours a few seconds later and shown
    under their line, smaller. Your own lines and lines already in your language are not sent; the fast model
    translates a few lines at a time (one call every 4 seconds or 8 lines, only while others talk in another
    language).
  - **Notes in two languages**: the summary, every item and every explanation once more in the second language,
    in the same call to the model.
  - `second_language = "auto"`: the other one of Chinese and English, in a meeting held in another language than
    yours; a meeting in your own language stays as it is and costs nothing more. Or pick English, Traditional or
    Simplified Chinese, then written in every meeting.
  - *Translations* at the top of the live-notes window folds all of it away for now, without changing the settings.
- **The language spoken in meetings** (`[asr] language`, Settings → Recording): `auto` (default) starts in your
  language and tells speech recognition English once most of the recent lines are English, Chinese again once most
  are Chinese; or fix it to Chinese, English, or Chinese and English mixed (English words kept in English). On a
  public set of Mandarin-English conversations (ASCEND), errors on English speech went from 21.2 % to 19.6 % with
  `auto`, Chinese unchanged (8.8 %); `mixed` is best on lines that switch languages (9.1 % against 9.6 %).
- **Do not disturb**: no notification pops up and no sound plays, the assistant's own notices included (recording
  started or stopped, call audio lost, notes paused, meeting notes ready...), except the categories you tick. By
  default it turns on by itself while you share your screen in a call app or a browser, while Keynote or PowerPoint
  plays a full-screen slide show, and during a room-mode meeting, and turns off when that ends; or choose a
  one-click switch in the menu and the live-notes window. Everything still goes into the live notes, problems
  show quietly at the top of the menu and of the live-notes window, and "meeting notes ready" waits until do not
  disturb ends. A recording's first notices wait a few seconds for the screen to be checked, so "recording started"
  does not pop up on a screen you are already sharing. Screen sharing and slide shows are recognised
  from on-screen window titles while recording with screen capture and live transcription on, and after a meeting
  only while a share seen as it ended goes on (a browser only by its own sharing bar, and nothing without the Screen
  Recording permission); the titles are best guesses, and `[notify] sharing_titles` adds more.
  A room meeting's do not disturb lasts through a moment when Minutes' status is off, and no more than a few minutes
  past the recording's end, whatever is still being written. Settings → Do not disturb, or `[notify] dnd_*` in
  [the settings guide](docs/configuration.md#do-not-disturb).
- **One "meeting notes ready" for every meeting, from the assistant**: Minutes' own "processing complete" banner is
  turned off in Minutes' settings (by the installer and the setup guide), because the assistant now announces
  every new meeting file itself, whoever started or stopped the recording, and that announcement respects do not
  disturb. It says "ready" only once the summary is written: a summary that fails is tried again, and if it keeps
  failing the notice says so (a separate notice from "ready" when several waited, naming every meeting). A live
  transcript that is no longer being written holds it a few minutes at most (half an hour if it is still written).
- **A call recording is stopped with its call even when Minutes' status hiccups**: when Minutes said "not
  recording" for a moment (or did not answer) during a recording started for a call or from the menu, the same
  recording, back, was taken for one started in Minutes itself and went on after the call. A "not recording" now
  counts only once it lasts a few looks, for a recording started in Minutes too (whose screen capture was stopped,
  and over which a call's auto start could start another), and a recording is told apart from the next by its
  start as Minutes counts it (not by its track files, which Minutes makes again on a device change, or late); a
  start counted anew mid-recording (a device change, the Mac asleep) is still the same recording. The same
  recording back within two minutes is taken back as it was (one whose status lagged after the engine started it
  too), with its mode (a room you chose stays one, also when you chose it during the gap), and a Stop
  pressed in that gap is carried out when it shows again (if it does not, or another recording comes first, you are
  told nothing was stopped). During the gap the screen is not captured, nothing is started over it (a Start from
  the menu, or the next call's automatic start, waits until Minutes has said "not recording" a few times in a row,
  and you are told when a Start is not carried out; a call counts as the next one only once the microphone was free
  as long as before an automatic stop, with no browser still holding a web call: unmuting is no new call), and no
  daily clean-up or call-gap fill runs beside it. One stopped and started again in Minutes is a new
  recording of Minutes' own, with Minutes' start, which the engine does not stop; the one that ended there is
  followed for its own meeting file like one the engine stopped (found by its first start, the closest file, never
  the next recording's), and its meeting is ended as usual, also when the two minutes run out just as another
  recording begins; a next recording whose track files the transcript took up a moment early keeps its transcript,
  and one started in Minutes while the last one's transcript is still being written gets its own. When Minutes
  makes a recording's track files anew, the screen captured until then still gets its review video. A recording
  stopped in Minutes during a call is no longer started again at once by the engine.
- **The model's sign-in no longer lapses unseen**: Settings takes a long-lived Claude token (`claude setup-token`, a
  year), kept in the login keychain and handed to Claude Code; Claude Code's own sign-in stays the default. A call
  refused for its sign-in or token now shows as a problem although `claude auth status` still says signed in, and a
  saved token is tried with a short call; the problem clears once a call works again (a short call tries after 1,
  5, then 30 minutes, from the start at each meeting), and a keychain that stays locked is said too. A token wrapped onto two lines when copied is taken as one. Problems (the
  model's sign-in, lost call audio, a stopped transcript) stay at the top of the live-notes window as long as they
  last.
- **Room mode gets a live transcript in an in-person meeting** (#7): while nothing played on the Mac, Minutes wrote no
  live audio at all (it waits for a first frame of system audio), so room mode had no live notes. The engine now
  plays a second of digital silence (inaudible) when the live files are still empty, or not there at all, a few
  seconds into a room recording; in a call, whose app plays the call, only after half a minute of empty files (the
  play can pull Bluetooth headphones over to the Mac). If they stay empty, the warning says that no audio is
  reaching the live transcript; when audio comes later, live transcription starts again and the warning goes.
- **Siri, dictation and spoken text no longer count as a call** (#8): macOS reports its speech service as
  `com.apple.CoreSpeech`, which a case-sensitive check took for a call app, turning a room into a call and then
  stopping it. Apps are now compared in any case; VoiceOver and speech synthesis are ignored too.

## v0.1.21 (2026-11-25)

- **A call whose audio is not recorded is caught and handled**: a call's audio that never reached the recording (not
  only one that stopped) is noticed while a call goes on, and the recording is restarted up to 3 times, each after a
  longer wait (`[autopilot] call_audio_restarts`); your own talking no longer hides it. With no restart left, the
  recording turns to room mode for now, so the others the microphone hears are kept, and back to call mode when the
  call's audio returns. After a meeting, what the call said that the live transcript missed is taken from the saved
  call track and added to the meeting record (`[autopilot] fill_call_gaps`; `tools/fill_call_gaps.py` for an older
  meeting). When the next call has already begun, the record is written at once and filled after that call.
- **Muting in a web call no longer ends its recording**, and a recording started from the menu while muted in a web
  call is a call, not a room: Chrome's sign that a web call is on now counts as a call.
- **The live-notes window shows the recording**: recording or not and for how long, the mode, a switch to the other
  mode, and start or stop. The menu shows the mode at normal size.
- **An app left running after an update says so**: when a newer app was installed over the running one, the menu and
  the notes window offer to reopen it.
- **A recording with almost nothing in it is not waited on**: Minutes ends such a job as "needs review" (a few seconds
  started and stopped by mistake); the engine now takes that as done.
- **Lighter on the Mac during meetings**: only the newest changed frame of the screen is read for text (it was every
  changed frame, the most CPU of anything in a video call), and none while the recording reports audio input
  overload.

## v0.1.20 (2026-11-20)

- **Room mode: in-person meetings and phones on speaker** (#6). The microphone is the room: every voice on it is kept
  and told apart (Others A, B, C), and your voiceprint marks your lines, where call mode takes the microphone as you.
  By default a recording you start (from the menu, or in Minutes) with no other app on the microphone uses room mode
  once your voiceprint is recorded (and `[voice] verify` is on); otherwise it is a call, as before. Auto-started
  recordings are calls. The menu shows the mode and switches it; a switch applies to what is said after it. A room the
  engine chose turns into a call when another app (a call app, a browser tab) takes the microphone; a room you chose
  (in the menu, or as the Settings default *Recording started from the menu*, `[autopilot] manual_mode`) stays one and
  keeps recording when a call ends: stop it yourself. In a room, speakers are not named from the video tiles, and a
  room chosen without a voiceprint counts every voice, yours too, as someone else.
  Telling people apart from one microphone is harder than on a call: one person is often shown as two speakers (give
  both the same name), and some lines can be given to the wrong side, others' as yours or yours as others' (on a
  public meeting-room test set, about 1 in 7 lines marked as yours and 1 in 12 of yours).

## v0.1.19 (2026-11-18)

- **Simplified Chinese documentation**: `README.zh-CN.md` and `docs/configuration.zh-CN.md`, with screenshots and a
  demo taken in Simplified Chinese macOS.
- **The app's Simplified Chinese reads as mainland Chinese**: 实时笔记 (not 即时笔记), 会应用到, 按声音; the engine's
  Simplified prompts lose Taiwan-style wording too.
- **macOS 15's name for Login Items** in the setup guide, the READMEs and the uninstaller: Login Items & Extensions
  (登入項目與延伸功能, 登录项与扩展).

## v0.1.18 (2026-11-18)

Fixes from the first reports (claude-meeting/claude-meeting #1–#5):

- **The transcript after each meeting no longer fails when Minutes uses another model** (#1). Recordings ask Minutes
  for its `small` Whisper model, which setup only fetched when it was Minutes' own choice; every post-meeting job
  then failed and the meeting got no file in `~/meetings`. Setup and the engine now fetch it (never during a
  meeting), a recording falls back to the model you have until then, and a failed post-meeting job shows up in the
  menu and as a notification.
- **"No permission to capture the screen" goes away once it is granted** (#2): it is judged per recording.
- **The screen helper's name** (#3): System Settings may list it as *MeetingCopilotScreen*; the guide, README and
  messages now say so, and that it is added switched off.
- **The installer no longer fails while the service is running** (#4): it waits for the old job to unload and
  counts a running job as started when launchd reports an error.
- **A meeting that ends without a record is reported**: half an hour after a meeting of a minute or more, if
  `~/meetings` still has no file for it, a notification and the menu say so, whatever the cause.
- **Updating from Meeting Copilot** (#5): the app moves the old app to the Trash (and says so), and the menu warns while
  the engine it carries is not installed yet. The README has an *Updating* section.

## v0.1.17 (2026-11-16)

The first public release. What you get:

- **Recording that starts by itself.** When an app starts using the microphone for a call (Zoom, Meet in a
  browser, Teams, LINE, Slack and others), [Minutes](https://github.com/silverstein/minutes) records it, and the
  recording stops when the call ends. You can also start, stop or pause it from the menu bar.
- **A live transcript per speaker.** Each line shows a second or two after it is said, marked as yours or someone
  else's. Thirty seconds of your voice, recorded once, keep people near you from being taken for you. Other voices
  are told apart, then named from the tile the meeting app lights for whoever is talking, or from people you named
  before.
- **Live notes.** Every 15 seconds the model picks out to-dos, decisions, deadlines, risks and questions put to
  you, and notifies you of the ones that concern you. Lines that are only filler words stay out of the notes; the
  transcript keeps them.
- **Instant answers.** A question put to you, or a term you may not know, gets a short answer within a few
  seconds. With Claude, a web search checks it in the background.
- **Screen reading.** Shared slides and documents become text the model can use (this part needs macOS 26).
- **After the call.** The full transcript with speaker names, a summary, decisions and action items, all in
  `~/meetings`. Earlier meetings open from the menu or from the side panel of the notes window.
- **Speech recognition on your Mac.** It runs on Apple Silicon with MLX; no audio leaves the Mac for it.
  Traditional Chinese uses TEA-ASR, tuned for Taiwanese Mandarin mixed with English terms. Simplified Chinese and
  English use Qwen3-ASR. When a line comes out garbled, a smaller second model tries it again. A list of your own
  fixes (`heard => meant`) corrects words it keeps getting wrong.
- **The model of your choice for notes and answers.** By default, your own Claude account through Claude Code. Or
  any service that speaks the OpenAI chat format, such as DeepSeek, Qwen, OpenAI or a model running on your Mac.
  Settings has a Test button to check it.
- **Three languages.** Traditional Chinese, Simplified Chinese (mainland usage) and English, for the app, the
  notes, the answers, the notifications and speech recognition. It follows your Mac's language, or the one you
  pick in Settings.
- **A Mac app.** It sits in the menu bar and the Dock, with a live notes window, Settings and the list of people it
  remembers. Its setup guide installs Minutes, Claude Code and the speech models (about 7 GB), opens the right
  permission pages and records your voiceprint.
- **Install from a disk image.** Drag claude-meeting to Applications. The app is self-signed, not notarized by
  Apple, so macOS blocks it the first time: click Open Anyway in System Settings → Privacy & Security. The README
  shows each step. You need an Apple Silicon Mac with macOS 15 or later; 16 GB of memory is recommended.
- **Privacy.** Audio, screenshots, transcripts and notes stay on your Mac. Only the model you chose gets transcript
  lines, screen text and, if you allow it, screen images, under your own account or key. claude-meeting has no
  server and sends nothing to its maker: no analytics, no crash reports. Voiceprints of people you name are kept
  until you remove them, and `[privacy] store_voiceprints = false` keeps only yours. Old files go to the Trash
  after the number of days set in Settings; nothing is deleted outright. A reminder to tell people they are being
  recorded can be switched on.
- **Uninstall** with one command. It moves the models and settings to the Trash and leaves your meetings alone.
