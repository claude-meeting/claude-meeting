# Settings in detail

[繁體中文](configuration.zh-TW.md) · [简体中文](configuration.zh-CN.md) · [Back to the README](../README.md)

Most people only need the app's Settings window (menu bar icon → Settings…). This page is for everything else.

## The settings file

`~/.config/meeting-copilot/config.toml` overrides the defaults in
[`app/config.example.toml`](../app/config.example.toml), which documents every key. Common settings:

| Section | What |
|---|---|
| `[user]` | your name, the ways people address you (so questions to you are detected), and the language: `zh-TW` (Traditional Chinese), `zh-CN` (Simplified Chinese) or `en` (notes, answers, notifications and speech recognition follow it; empty = macOS language) |
| `[autopilot]` | auto-record on/off, start/stop delays, apps to ignore, `manual_mode`: what *Start recording* picks (`auto`, `room` for in-person meetings and phones on speaker, `call`); when the call's audio is not recorded: `call_audio_lost_secs`, `call_audio_restarts` (restarts per call), `fill_call_gaps` (after a meeting, add what the call said that the live transcript missed) |
| `[copilot]` / `[explain]` | models, how often notes are analysed, answer length, web check |
| `[llm]` | who writes the notes and answers: your Claude subscription (default) or any OpenAI-compatible service |
| `[bilingual]` | two languages, each part on its own (all on): `answers` (a question asked in another language than yours gets an answer in that language to read out, then the same in yours), `subtitles` (what the others say in another language, translated into yours under their line), `notes` (summaries, items and explanations once more in the second language); `second_language`: `auto` (default: the other one of Chinese and English, in a meeting held in another language than yours; while everyone speaks your language nothing more is written) or `en`, `zh-TW`, `zh-CN`, then used in every meeting. Bilingual features work between Chinese and English |
| `[notify]` | which notifications to show, sounds, minimum gap; do not disturb (`dnd_*`, see below) |
| `[audio]` | pin a microphone so a Bluetooth headset connecting mid-call doesn't take over |
| `[screen]` | screen capture on/off, all displays, the main display or one app, images to the model |
| `[voice]` | voiceprint verification and its threshold |
| `[retention]` | days to keep audio, screenshots, notes, transcripts (0 = forever) |
| `[asr]` | speech-recognition models (`auto` picks them by language), the mic level gate, and `language`, the language spoken in meetings: `auto` (default: starts in yours and follows what the recent lines are said in, Chinese or English), `zh`, `en`, or `mixed` (Chinese with English words in it: the model is told to keep English words in English) |
| `[paths]` | meetings folder, Minutes app, Claude Code |
| `[privacy]` | consent reminder, whether other participants' voiceprints are kept |

Restart the assistant after editing (the Settings window does this for you). After changing
`[user] language`, `[audio]`, `[privacy]` or `[paths]`, run the setup guide again (menu → Setup…): the language
picks the speech model, and the rest is mirrored into Minutes' settings.

## Do not disturb

While do not disturb is on, no notification pops up and no sound plays, the assistant's own notices included
(recording started or stopped, call audio lost, notes paused, meeting notes ready...). Everything still goes into the
live notes, and a problem shows quietly at the top of the menu and of the live-notes window instead (for 15
minutes). A "meeting notes ready" is kept (also across a restart of the assistant) and shown once do not disturb
ends, however long that takes; several become one notice. Minutes' own "processing complete" banner is turned off in
Minutes' settings (by the setup guide): the assistant announces every meeting file written after this version was
installed itself, once, whoever started the recording, and that announcement keeps to do not disturb. It says "ready"
only once the summary is written; a summary that fails is tried again a few times (after the model can be reached
again), and if it still fails the notice says the meeting was recorded but its summary could not be written.

| Key in `[notify]` | Default | What |
|---|---|---|
| `dnd_mode` | `"auto"` | `"auto"`: off while one of `dnd_auto_when` holds, on again when it ends. `"manual"`: a switch in the menu and in the live-notes window's top bar (it starts off again after a switch to auto and back) |
| `dnd_auto_when` | `["sharing", "room", "presenting"]` | `sharing`: you share your screen in a call app or a browser; `room`: a room-mode meeting is recorded, until 30 seconds after it and its last notes and answers (not a call that fell back to room mode because its audio was lost); `presenting`: Keynote or PowerPoint plays a full-screen slide show |
| `dnd_auto_allow` | `[]` | categories still notified while auto turned notifications off; they then show on the screen others see |
| `dnd_manual_allow` | `[]` | categories still notified while the manual switch is on |
| `sharing_titles` | `[]` | more window titles (part of the title, any case) that mean your screen is shared, for an app the built-in list misses (one title without brackets works too) |

Categories for the exceptions: the kinds of `types` (`heard_name`, `question_to_me`, `mention`, `my_todo`, `explain`,
`decision`, `deadline`, `risk`, `other_todo`), plus `recording` (started, stopped, consent reminder, mode switched,
call audio back, recording device changed), `problem` (recording or stop failed, call audio lost, notes paused, live
transcription stopped, no screen permission, a Minutes job failed, a meeting file missing) and `done` (meeting notes
ready, or recorded without a summary).

Sharing and slide shows are recognised from the windows on screen, by the screen capture helper during a recording,
and after one only while a share seen as it ended goes on (below): there is no detection otherwise between
recordings, with `[screen] enabled = false`, or with `[asr] live = false` (the capture runs with the live
transcript). It looks every 3 seconds; a share
seen in the last 30 seconds still counts if a look is missed. While the capture runs, or is still starting, for a
recording that just began, its first notices (recording started, the consent reminder) wait up to 20 seconds for the
first look, then are shown or dropped; when no capture is coming nothing waits. When a recording ends while the
screen is still shared, the screen alone goes on being watched until the share ends (2 hours at most), so what comes
after the meeting does not show on it. The window titles it looks
for come from the apps' published strings and users' reports and were not checked against every app and version; a
sharing bar you hid is not seen, nor a slide show played in a window or in a browser. A browser counts only by its
sharing bar (a small window whose title has the sharing text): a tab whose title mentions sharing does not. Without the Screen Recording permission no window title can be read, and nothing is detected. Add titles with
`sharing_titles`, or use the manual mode.

## Another model

The notes and answers come from your Claude subscription by default. To use another service, open Settings, and
under "The model that writes notes and answers" choose "Another service": fill in its address, model name and
key, press Test, then Save. Or edit the settings file:

```toml
[llm]
provider = "openai"                       # any service that speaks the OpenAI chat format
base_url = "https://api.deepseek.com/v1"  # the service's address, up to /v1; a local model: "http://localhost:11434/v1"
model = "deepseek-chat"                   # the model's name there
fast_model = ""                           # optional: a faster, cheaper model that checks new lines for questions
vision = false                            # true when the model reads images: screen frames are then sent
```

Put the key in `~/.config/meeting-copilot/api_key` (one line; a model on your Mac needs none), or set
`MEETING_COPILOT_API_KEY`. Restart the assistant afterwards.

- Which model, and how well it does, is yours to choose; the prompts were tuned with Claude.
- The transcript and screen text of your meetings then go to that service.
- There is no online check of answers this way, and with `vision = false` speakers are not read from the screen
  (voices still name them).

## From the command line

The engine of the Mac app lives in `~/Library/Application Support/Meeting Copilot/engine` (a script install:
`~/meeting-copilot`). Call it `$ENGINE` below. Watching the live notes as plain text, subtitles appear where they
arrive, a few lines after the line they translate, with the line's id at the end (`<!--#…-->`, hidden in the app).

```bash
tail -F ~/meetings/live/current.md                                   # watch the live notes
tail -f "$ENGINE/app/state/autopilot.log"                            # what the assistant is doing
launchctl kickstart -k gui/$(id -u)/com.meeting-copilot.autopilot    # restart it
"$ENGINE/app/bin/copilot-known" Kubernetes TypeScript                # never explain these terms
"$ENGINE/app/bin/copilot-name" B Sam                                 # name speaker B (remembered next time)
```
