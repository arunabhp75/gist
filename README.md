# Gist (meeting-mom)

A desktop app that records a call, shows a live transcript, and writes the minutes of meeting.
Open **Gist** from the app menu.

1. Type a meeting title and click **Start recording**.
2. During the call you see a live transcript (it trails the call by about 15–30 s). Type anything the MOM must include in **Your notes for the MOM**.
3. Click **Stop recording**, then pick the model that writes the MOM (any local Ollama model, Claude through your plan, or any connector added in Settings), and click **Generate MOM**.
4. Read the MOM, **Copy** it, **Edit** it, view the **Transcript**, or **Regenerate…** with new notes or another model.

Everything is saved in `~/Documents/meeting-notes/<date_time_title>/` (`mom.md`, `transcript.md`, `meta.json`).

## How it works
- `app.py`: the window (GTK + WebKit, system Python). Closing it never stops a recording.
- `mom.py daemon`: the `meeting-mom` user service. It records your mic and the call audio with `parecord`,
  transcribes live with faster-whisper, and serves the app on 127.0.0.1:8765, reachable only from this machine.
- Generate MOM finishes the transcript at full quality, then drafts the MOM with the chosen model: Ollama (`/api/chat`), Claude via your plan (`claude -p`), an OpenAI-compatible endpoint, or the Anthropic API.
- Audio is deleted once the transcript is complete, unless `keep_audio` is true.

## Install / repair
Needs Ubuntu (or similar) with PulseAudio/PipeWire, Python 3, GTK 3 + WebKit2GTK 4.0, and optionally Ollama or Claude Code.

    cp config.example.json config.json   # then edit your name and vocabulary
    ./install.sh
    journalctl --user -u meeting-mom -f     # service log

## config.json
Not committed (it holds your name and vocabulary); start from `config.example.json`.

- `my_name`: label for your track. Remote people are labelled "Others".
- `vocabulary`: names and terms that help Whisper. Also sent to Claude, but not to local models, which tend to copy the names into the MOM.
- `engine`: the default model id; `providers`: connectors (types `claude_plan`, `openai`, `ollama`, `anthropic`). Both are set from **Settings → Models & connectors**. Most other keys are set from **Settings → General / Recording**.
- `whisper_model`, `language`, `live_transcript`, `live_threads`, `keep_audio`, `notify`.
- `auto_record`: off by default. If on, a call is detected when Chrome or Teams holds the microphone.

## Limitations
- Everyone on the other side of the call is "Others"; individual remote speakers are not separated.
- Your mic is recorded even while you're muted in Teams.
- Tell participants you are recording. Customer calls may need consent under GDPR or similar rules.

## License
MIT (see LICENSE). The bundled Inter font is under the SIL Open Font License (static/fonts/Inter-LICENSE.txt).
