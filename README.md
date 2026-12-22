# local-whisper-stt

Local push-to-talk dictation for Windows. Hold **Right Ctrl + Right Alt**, speak,
release, and the text is typed into whatever has focus. Nothing leaves the machine.

See [PLAN.md](PLAN.md) for the design and the reasoning behind every decision.

## Installing it

`INSTALL.md` is written for a coding agent. Clone this repo, open it with one,
and say *"install this by following INSTALL.md"* — it will detect your hardware,
pick models to match, and verify the result against the test suite. The install
genuinely varies by machine (GPU vs CPU, VRAM, model choice), which is why it is
a guide for an agent rather than a script.

**Windows works out of the box. macOS needs a port, and an agent can do most of
it.** Everything that touches the operating system lives in one place —
`lwstt/win/`, about 2,200 lines, half of it the tray popup — and the tests enforce that the rest stays free
of it. The design, the chunker, the typing state machine and the worker protocol
are all platform-neutral. See **Porting it to macOS** below and the porting
section of `INSTALL.md`.

## Using it

Hold both keys and talk. An empty `~~` appears as soon as the hold threshold
passes -- that is the confirmation it is listening, and also confirmation the
caret is somewhere that accepts text. Provisional text fills in between the
tildes and is replaced by the final transcription as each phrase completes. A
red dot shows beside the notification area while recording.

- **Release** either key to finish.
- **Escape** while holding aborts and removes the provisional text.
- A press shorter than 500 ms is discarded, so a stray tap does nothing.

Dictations of any length work the same way. Because each phrase is finalised as
you speak it, releasing after 45 minutes costs the same ~0.5 s as releasing
after 5 seconds.

## Long recordings: the tray recorder

For talking at length while doing something else with your hands -- reviewing
a UI, clicking around -- there is a recorder in the notification area. It saves
a transcript to a file instead of typing, so the path can be handed to a coding
agent.

1. Click the microphone in the tray, then **Record**. Close the popup (or just
   click away); it keeps recording. A crimson **square** beside the tray, and a
   red tray icon, show it is running.
2. Click the icon again and **Stop**.
3. Click the path to copy it. Paste it to your agent.

The path exists from the moment you press Record, and it never changes. Until
the transcript is finished the file holds a placeholder that says, in words an
agent will not mistake, that this is not the transcript yet and to read the file
again shortly. The finished text replaces it in one atomic rename. It is just
the words -- no timestamps -- with paragraph breaks at long pauses.

It transcribes **as you talk**, each chunk exactly once. Chunks close at your
pauses (a 1 s silence, as for the hotkey) or, if you never pause, at 28 s --
nearly a whole Whisper window, where the hotkey cuts at 12 s to keep typed text
close behind your voice. Pressing Stop leaves only the chunk you were in the
middle of. While anything is still being transcribed the popup shows a
spinner and how much audio is left, and a new recording cannot start until it
finishes. The clock button lists recent recordings; click one to copy its path.
Nothing is ever put on the clipboard unless you click.

**It shares the dictation's worker and its loaded model** -- there is never a
second copy on the GPU -- and the hotkey always goes first. While you are
holding the keys with speech buffered, no recording chunk starts; the recording
catches up in the pauses and after you release. Measured on real dictations,
release latency is unchanged with minutes of recording backlog waiting.

Files sit beside the dictation logs: `logs/YYYY-MM-DD/rec-HHMMSS-xxxxxx.txt`,
plus `.opus` audio and a `.json` with per-segment timestamps. They are saved
even when `logging.enabled` is false -- the transcript is the point.

The audio is written to disk as it is captured and the worker reads it from
there, so a recording survives the worker crashing or being restarted: it picks
up from the last finished chunk. If the whole app stops part-way, the next
start finishes the transcript into the same file. If the microphone stops
delivering -- the laptop slept, a headset came out -- it is reopened within a
few seconds and the recording carries on.

The microphone is open for as long as it records; the hotkey can still be used
at the same time, and what you say into it is captured by both.

Windows 11 hides new tray icons in the overflow (`^`). Drag it out onto the
taskbar once, or turn it on under *Settings > Personalization > Taskbar > Other
system tray icons*, and it stays.

## Running it

```
.venv\Scripts\pythonw app.py        start (no console window)
python app.py --status              worker state, power state
python app.py --reload              re-read config.json
python app.py --quit                stop
python app.py --list-devices        enumerate microphones
python app.py --record              start a tray recording (prints its path)
python app.py --stop-recording      stop it
python app.py --recording           its state and how much audio is left
python app.py --show                open the tray popup
```

A second launch does not start a rival instance; it sends a command to the
running one over a named pipe. Errors go to `logs/app.log`, and a fatal startup
error also raises a message box, since there is no other UI to notice.

To start it at logon, put a shortcut to `pythonw app.py` in the Startup folder
(`shell:startup`).

## Configuring it

Three files, edited directly. No settings window.

| File | Purpose |
|---|---|
| `config.json` | everything |
| `vocabulary.md` | terms to bias towards, **in priority order** (a template; copy to `vocabulary.local.md`) |
| `filler.md` | words to strip from the final text |

`vocabulary.md` ships as a **short generic template**, and a `vocabulary.local.md`
beside it wins and is gitignored -- that is where your own project and client
names belong. Keep the list short on purpose: hotwords are decoder context, and
Whisper will sometimes emit them straight into its output when the audio is
ambiguous, so a term listed here can appear in your text even when you did not
say it. Only add words that are genuinely misrecognised often enough to be worth
that. The preview pass ignores the list entirely; only the final pass is biased.

The word lists are markdown bullet lists: lines starting with `-` are entries,
everything else is commentary. They are re-read at the start of **every**
dictation, so editing them takes effect on the next thing you say.
`config.json` needs `--reload`, and a hotkey change needs a restart.

A broken `config.json` never prevents startup: bad values fall back to defaults
and are logged.

A `config.local.json` beside it is laid over it one setting at a time and is
gitignored, so a preference that only suits one machine does not have to be a
change to the tracked file. It needs only the settings it changes:

```json
{ "preview": { "window_s": 10 } }
```

The settings most worth touching:

| Setting | Default | Notes |
|---|---|---|
| `chunking.silence_gap_ms` | 1000 | The most consequential number here. Too low splits sentences mid-thought and leaves a stray capital and period at the seam; too high delays commits. |
| `hotkey.hold_threshold_ms` | 500 | Below this a press is discarded. |
| `runtime.idle_exit_minutes_*` | 15 | Idle time before the worker is killed, per power state. Not a limit on dictation length. |
| `runtime.max_dictation_minutes` | 60 | Only so a stuck key cannot record forever. |
| `output.marker_open` / `_close` | `~` | Avoid characters editors auto-pair -- that breaks the typing invariant. |
| `chunking.max_chunk_s` | 12 | Forced cut when you never pause. Lower commits more often; higher costs more per pass. |
| `preview.refresh_ms` | 700 | Must stay above the ~0.3 s a preview pass costs, or previews starve the finals. |
| `preview.window_s` | 0 | 0 previews for the whole dictation. Set it to, say, 10 and only the first ten seconds are previewed -- enough to see it is working -- after which each finished chunk is typed once and only the markers after it change: `~~` while it is recording with nothing waiting, `~\|~` while it holds speech whose text has not been typed yet. For targets that redraw slowly enough to fall behind the retyping, terminals above all. Text then arrives a chunk at a time, up to `chunking.max_chunk_s` behind your voice. |
| `output.marker_pending` | `\|` | The character between the markers in that state. The same caution about auto-pairing applies. |
| `models.final_ac` | turbo | `faster-whisper-large-v3` is more accurate for ~0.5 s more per chunk. |
| `recording.enabled` | true | The tray recorder. Off removes the icon entirely. |
| `recording.max_minutes` | 240 | A recording left running stops itself here. Not a limit you should meet. |
| `recording.max_chunk_s` | 28 | The recorder's forced cut when you never pause; pauses close chunks as for the hotkey. Higher than `chunking.max_chunk_s` because nobody is waiting on each chunk: fewer cuts mid-sentence. Keep it under 30, one Whisper window. |

## How it is put together

Two processes, because a single one cannot have both a fast second dictation and
a small idle footprint.

- **Supervisor** (`lwstt/supervisor.py`) is always resident at ~25 MB and
  contains **no third-party code at all** -- stdlib and `ctypes` only. It owns
  the keyboard hook, audio capture (`winmm`), the typing state machine, the
  recording dot and the worker's lifecycle. The tray recorder lives here too
  (`lwstt/recording.py`, `lwstt/win/tray.py`): its popup is drawn with GDI on
  a thread of its own, never the one running the keyboard hook.
- **Worker** (`lwstt/worker/`) is spawned on first use and killed after 15
  minutes idle -- never while a recording needs it -- returning all of its RAM
  and VRAM. It holds faster-whisper, the VAD, the models and logging, and runs
  the live dictation and a recording side by side on one loaded model.

`lwstt/core/` is pure logic -- no Windows, no ML -- and is where nearly all the
tests point.

## Tests

```
pytest              578 fast tests
pytest -m slow      34 more, needing the models and a GPU
```

The slow tests transcribe real speech synthesised by Windows SAPI
(`tests/fixtures/`), so transcription is checked against a known ground truth
without anyone speaking into a microphone.

Three classes of test are worth knowing about:

- **Property-based** coverage of the typing diff: every edit must produce its
  target string, and the shared prefix -- committed text -- must never be
  retyped. This is the code that drives real backspaces into real documents.
- **Architecture tests** spawn a subprocess and assert that importing the
  supervisor never pulls in numpy, faster-whisper or onnxruntime. That
  constraint is the entire reason for the two-process split, and an import added
  in the wrong place would silently cost 300 MB of resident RAM.
- **Worker protocol tests** drive the real subprocess over the real pipe.

## Requirements

- Windows (macOS needs a port — see below), NVIDIA GPU with ~2 GB free VRAM on
  the default turbo-only setup (~5 GB if `final_ac` is switched to `large-v3`)
- Models in `%USERPROFILE%\ai-models\` (`faster-whisper-large-v3` and
  `faster-whisper-large-v3-turbo`)
- `ffmpeg` on `PATH` for Opus log compression; without it logs stay as WAV

## Logging

Every dictation is kept in `logs/YYYY-MM-DD/` as Opus audio plus a JSON
transcript with per-segment timestamps, for a possible future fine-tune.

This means **anything you dictate is stored, in audio and in text**, including
into a password field. `logging.enabled: false` turns it off.

Recordings from the tray recorder are kept in the same folders (`rec-*`) even
when logging is off -- the transcript is what they are for. Delete them by hand,
or set `recording.enabled: false` to remove the recorder.

## Staying offline

Nothing here needs the network: the models live in `%USERPROFILE%\ai-models\`
and every pass runs locally. `tools\firewall.ps1`, run from an elevated
PowerShell, makes that structural rather than a promise -- it blocks this venv's
`python.exe` and `pythonw.exe` in both directions, so no dependency can send
audio or transcripts anywhere, and faster-whisper cannot quietly re-download a
model.

```powershell
.\tools\firewall.ps1                     # block
.\tools\firewall.ps1 -Remove             # unblock
Disable-NetFirewallRule -Group "Local Whisper STT"   # temporarily, e.g. for pip
```

While the rules are on, `pip` cannot install into this venv -- it runs through
the same interpreter.

One trap worth knowing, because it fails silently. A firewall rule matches the
**image path of the running process**, and a uv-built venv's `python.exe` is a
trampoline that re-execs the base interpreter: the process Windows actually sees
is `C:\Program Files\Python313\pythonw.exe`, so rules naming the venv path look
correct in the firewall UI and block nothing. The script refuses to run against a
trampoline; `-ReplaceTrampolines` swaps in real interpreter copies, which is what
stdlib `venv --copies` produces. Verify with:

```powershell
Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match 'app\.py' } |
  Select-Object ProcessId, ExecutablePath
```

The path shown must be the one the rules name.

## Porting it to macOS

Nothing in the design is Windows-specific; the implementation is. The split is
already enforced by `tests/test_architecture.py`, which fails if `lwstt/core/`
so much as imports `ctypes`:

| | lines | portable? |
|---|---|---|
| `lwstt/core/`, `supervisor.py`, `worker_client.py`, `control.py`, `recording.py` | ~3,350 | yes, unchanged |
| `lwstt/win/` — hook, typing, audio, indicator, keys, system | ~1,120 | no, needs a `lwstt/mac/` twin |
| `lwstt/win/tray.py` — the tray recorder's icon and popup | ~1,100 | no; a status-bar item on a Mac |

Only `supervisor.py` imports the platform layer, at six import lines (the tray's
lazily). That is the whole seam: the tray recorder's logic, `recording.py`, is
handed its microphone and indicator rather than importing them.

Two things genuinely differ and cannot be guessed for you:

**The hardware.** A Mac almost certainly has no NVIDIA GPU, and CTranslate2 —
what `faster-whisper` runs on — has no Metal backend, so the stack as shipped
would run **CPU-only** on Apple Silicon. That works, but it leaves an M-series
GPU and Neural Engine idle. On Apple Silicon the better move is usually to keep
the architecture and swap the ASR backend for one that uses the hardware:
`whisper.cpp` with Metal, MLX, or WhisperKit via CoreML. That is a change to
`lwstt/worker/asr.py`, not to the design.

**The hotkey.** Most Apple keyboards have no Right Ctrl, so the default chord
does not exist. Right Option + Right Command is the natural equivalent; Fn is
what several commercial tools use. This is a preference, so an agent should ask
rather than pick.

Also expect macOS to require **Accessibility** permission before a global hotkey
or synthetic typing works at all — granted by hand in System Settings, not
scriptable — and note that macOS **Secure Input** blocks event taps while a
password field is focused, which is the Mac counterpart of the elevated-window
limitation described below.

## It does not work in apps running as administrator

If the window you are typing into was started with "Run as administrator" and
this app was not, **nothing happens at all** — no markers, no text, no beep, and
nothing in `logs/app.log`. It looks like the app has crashed. It has not.

That is Windows **UIPI** (User Interface Privilege Isolation). Every process has
an integrity level, and a process at a lower level may not send input to one at
a higher level. It is the rule that stops malware running as you from driving an
elevated window or clicking its own UAC prompt. Because the block applies to the
keyboard hook and not just to typing, the hotkey never fires in the first place,
which is why the failure is silent rather than partial.

Affected: elevated PowerShell or Terminal, Task Manager, Registry Editor, most
installers, and any editor someone launched as administrator. Everything running
normally is fine.

**This is deliberate and will not be fixed.** Running the dictation app elevated
would make it work, and it would also mean a permanent system-wide keyboard hook
running as administrator, plus a UAC prompt at every logon. That is a far worse
thing to have on a machine than one documented limitation. The legitimate
bypass — `uiAccess="true"` in the manifest, which is how screen readers do it —
needs the binary signed by a trusted CA *and* installed under `Program Files`,
which does not fit a cloned repo.

If you genuinely need it and accept the trade, the change is small and any
coding agent can make it for you. Please read the paragraph above first.

## Licence

Apache License 2.0 — see `LICENSE`. Use it commercially, fork it, ship it in a
product; the only conditions are the usual ones of keeping the notice and
stating what you changed. The licence also grants patent rights explicitly,
which is the practical difference from MIT.

