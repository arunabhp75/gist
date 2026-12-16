NOTES_BLOCK = """
NOTES FROM {me} (the organiser). They are authoritative and come first:
- Every point in the notes must appear in the MOM.
- A note that assigns work becomes its own row in Action items, with exactly the owner and due date the note gives. Never move a note's owner or due date onto a different action.
- Follow any instructions in the notes about the MOM's content or wording.
- Where a note conflicts with the transcript, the note wins.
<<<NOTES
{notes}
NOTES>>>
"""


#!/usr/bin/env python3
"""meeting-mom backend: recorder, live transcription, MOM drafting, and the local API the app window uses.

Internal entry points (the app and the service call these; there is no user-facing CLI):
  mom.py daemon                   recorder + API on 127.0.0.1 (run by the systemd user service)
  mom.py generate DIR [ENGINE]    finish the transcript and draft the MOM
  mom.py redo DIR [ENGINE]        redraft the MOM from the existing transcript
"""
import array
import datetime as dt
import difflib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
STATE_DIR = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "meeting-mom"
CONFIG_PATH = APP_DIR / "config.json"

DEFAULT_CONFIG = {
    "my_name": "Me",
    "notes_dir": "~/Documents/meeting-notes",
    "port": 8765,
    # Optional automatic recording: a call is in progress when one of these apps holds the microphone.
    "auto_record": False,
    "auto_generate": False,     # generate the MOM as soon as an auto-detected recording stops
    "call_apps": ["chrome", "google chrome", "teams", "teams-for-linux", "msedge", "microsoft edge"],
    "start_after_seconds": 8,
    "stop_after_seconds": 45,   # stop this long after the mic is released AND the app plays no audio
    "max_muted_seconds": 600,   # Teams releases the mic while you are muted: stop after this long regardless
    "min_meeting_seconds": 90,  # auto-detected recordings shorter than this are discarded
    "whisper_model": "small",   # tiny | base | small | medium | large-v3 | turbo
    "language": None,           # None = auto-detect, or e.g. "en"
    "vocabulary": [],           # names/terms to help recognition and correction
    "keep_audio": False,        # delete WAVs once the transcript exists
    "live_transcript": True,    # transcribe while recording, so the transcript is visible during the call
    "live_threads": 6,          # CPU threads for live transcription (kept low so the call stays smooth)
    "engine": "",               # default MOM writer (an id from Settings); empty = first available
    "ollama_url": "http://127.0.0.1:11434",
    "ollama_model": "qwen2.5:7b",
    "ollama_threads": 12,       # measured fastest on this laptop (P-cores; the E-cores slow it down)
    "claude_model": "sonnet",
    "notify": True,
}


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_PATH.exists():
        cfg.update(json.loads(CONFIG_PATH.read_text()))
    cfg["notes_dir"] = Path(os.path.expanduser(cfg["notes_dir"]))
    if os.environ.get("MOM_QUIET"):
        cfg["notify"] = False
    return cfg


SECRETS_PATH = Path.home() / ".config" / "meeting-mom" / "secrets.json"


def load_secrets():
    return read_json(SECRETS_PATH, {})


def save_secrets(sec):
    SECRETS_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = SECRETS_PATH.with_suffix(".tmp")
    tmp.touch(mode=0o600)
    tmp.write_text(json.dumps(sec, indent=2))
    os.chmod(tmp, 0o600)
    tmp.replace(SECRETS_PATH)


def save_config_keys(**updates):
    """Persist selected keys to config.json, keeping everything else the user set."""
    cur = read_json(CONFIG_PATH, {})
    cur.update(updates)
    write_json(CONFIG_PATH, cur)


def log(msg):
    print(f"[{dt.datetime.now():%H:%M:%S}] {msg}", flush=True)


def notify(cfg, title, body=""):
    if cfg["notify"] and shutil.which("notify-send"):
        subprocess.run(["notify-send", "-a", "Gist", title, body], check=False)


def read_json(path, default=None):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return default


def write_json(path, data):
    tmp = Path(str(path) + ".tmp")
    tmp.write_text(json.dumps(data, indent=2))
    tmp.replace(path)


def pid_alive(pid):
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, ValueError, TypeError):
        return False


# ---------------------------------------------------------------- call detection

def app_streams(cfg, kind="source-outputs"):
    """Call apps capturing the mic (source-outputs) or playing audio (sink-inputs)."""
    try:
        out = subprocess.run(["pactl", "-f", "json", "list", kind],
                             capture_output=True, text=True, timeout=5).stdout
        streams = json.loads(out or "[]")
    except Exception:
        return []
    users = []
    for s in streams:
        p = s.get("properties", {})
        name = (p.get("application.name", "") + " " + p.get("application.process.binary", "")).lower()
        if "parecord" in name or "pw-record" in name or "meeting-mom" in name:
            continue  # our own capture is not a call
        if kind == "sink-inputs" and s.get("corked"):
            continue  # paused stream
        if any(app in name for app in cfg["call_apps"]):
            users.append(p.get("application.name", "?"))
    return users


# ---------------------------------------------------------------- meetings on disk

def slugify(text):
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:50]


def meeting_dir(cfg, mid):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", mid or ""):
        return None
    d = (cfg["notes_dir"] / mid).resolve()
    return d if d.parent == cfg["notes_dir"].resolve() and (d / "meta.json").exists() else None


def meeting_info(d, recording_dir=None):
    meta = read_json(d / "meta.json", {})
    st = read_json(d / "status.json", {})
    mom = d / "mom.md"
    title = meta.get("title")
    if not title and mom.exists():
        title = mom.read_text().split("\n", 1)[0].lstrip("# ").strip()
    has_audio = any(d.glob("*.wav"))
    if recording_dir and d == recording_dir:
        status = "recording"
    elif st.get("stage") in ("queued", "transcribing", "drafting"):
        status = "generating" if pid_alive(st.get("pid")) else "failed"
        if status == "failed":
            st["error"] = st.get("error") or "generation stopped unexpectedly"
    elif st.get("stage") == "failed":
        status = "failed"
    elif mom.exists():
        status = "ready"
    elif has_audio or (d / "transcript.md").exists():
        status = "recorded"
    else:
        status = "failed"
        st["error"] = st.get("error") or "no audio or transcript in this folder"
    return {
        "id": d.name, "title": title or "Untitled call", "started": meta.get("started"),
        "duration": meta.get("duration_seconds"), "status": status, "stage": st.get("stage"),
        "progress": st.get("progress"), "error": st.get("error"), "engine": st.get("engine"),
        "has_transcript": (d / "transcript.md").exists(), "has_audio": has_audio,
    }


def list_meetings(cfg, recording_dir=None):
    if not cfg["notes_dir"].exists():
        return []
    dirs = [d for d in cfg["notes_dir"].iterdir() if (d / "meta.json").exists()]
    dirs.sort(key=lambda d: read_json(d / "meta.json", {}).get("started", ""), reverse=True)
    return [meeting_info(d, recording_dir) for d in dirs[:100]]


def wav_level(path):
    """Loudness (0..1) of the last ~0.15 s written to a WAV that is still recording."""
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            if size < 5000:
                return 0.0
            f.seek(max(44, size - 4800) & ~1)
            data = array.array("h", f.read(4800))
    except OSError:
        return 0.0
    if not data:
        return 0.0
    rms = (sum(x * x for x in data) / len(data)) ** 0.5
    return round(min(1.0, (rms / 4000) ** 0.5), 3)


# ---------------------------------------------------------------- transcription engine

_models = {}


def whisper(cfg, threads):
    from faster_whisper import WhisperModel
    key = (cfg["whisper_model"], threads)
    if key not in _models:
        log(f"loading whisper model '{cfg['whisper_model']}' ({threads} threads)")
        _models[key] = WhisperModel(cfg["whisper_model"], device="cpu", compute_type="int8", cpu_threads=threads)
    return _models[key]


TRACKS = (("others.wav", "Others"), ("me.wav", None))  # None = cfg["my_name"]
WAV_HEADER = 44
BYTES_PER_SEC = 32000  # 16 kHz mono s16le


def transcribe_from(cfg, model, path, speaker, offset, final, beam, on_progress=None):
    """Transcribe a WAV from byte `offset` to its current end.

    Returns (segments, new_offset). Unless `final`, the last segment is left for the next round
    when it ends close to the end of the audio, since a word may still be cut off there.
    """
    import numpy as np
    with open(path, "rb") as f:
        f.seek(0, 2)
        end = f.tell() & ~1
        f.seek(offset)
        raw = f.read(end - offset)
    secs = len(raw) / BYTES_PER_SEC
    if secs < (0.5 if final else 5):
        return [], offset if not final else end
    audio = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    base = (offset - WAV_HEADER) / BYTES_PER_SEC
    segs, _ = model.transcribe(audio, language=cfg["language"], vad_filter=True,
                               vad_parameters={"min_silence_duration_ms": 700},
                               beam_size=beam, condition_on_previous_text=False,
                               hotwords=", ".join(cfg["vocabulary"]) or None)
    out, committed_end = [], None
    for s in segs:
        if on_progress:
            on_progress(s.end, secs)
        if not final and s.end > secs - 1.5:
            break  # may be cut mid-word: redo it next round
        if s.text.strip():
            out.append({"start": base + s.start, "end": base + s.end, "speaker": speaker, "text": s.text.strip()})
        committed_end = s.end
    if final:
        return out, end
    if committed_end is None:
        # Nothing safe to commit: skip silence but keep the last few seconds for next time.
        return out, max(offset, end - 3 * BYTES_PER_SEC) & ~1 if secs > 20 else offset
    return out, (offset + int(committed_end * 16000) * 2) & ~1


def load_live(rec_dir):
    return read_json(rec_dir / "live.json", {"offsets": {}, "segments": []})


def save_live(cfg, rec_dir, live, meta=None):
    write_json(rec_dir / "live.json", live)
    write_transcript(rec_dir, drop_echo(live["segments"], cfg["my_name"]),
                     meta or read_json(rec_dir / "meta.json", {}))


class LiveTranscriber(threading.Thread):
    """Transcribes the growing recording every few seconds so the transcript shows during the call."""

    def __init__(self, cfg, rec_dir):
        super().__init__(daemon=True)
        self.cfg, self.dir, self.halt = cfg, rec_dir, threading.Event()

    def run(self):
        try:
            model = whisper(self.cfg, self.cfg["live_threads"])
            live = load_live(self.dir)
            while not self.halt.wait(12):
                changed = False
                for track, speaker in TRACKS:
                    path = self.dir / track
                    if self.halt.is_set() or not path.exists():
                        continue
                    off = live["offsets"].get(track, WAV_HEADER)
                    segs, new_off = transcribe_from(self.cfg, model, path, speaker or self.cfg["my_name"],
                                                    off, final=False, beam=1)
                    if new_off != off:
                        live["offsets"][track] = new_off
                        live["segments"].extend(segs)
                        changed = True
                if changed and not self.halt.is_set():
                    save_live(self.cfg, self.dir, live)
        except Exception as e:  # live view is a convenience: Generate MOM still transcribes everything
            log(f"live transcription stopped: {e}")


# ---------------------------------------------------------------- recording

class Recorder:
    def __init__(self, cfg):
        self.cfg = cfg
        self.lock = threading.RLock()
        self.procs = []
        self.workers = []
        self.dir = None
        self.started = None
        self.manual = False
        self.live = None

    @property
    def active(self):
        return self.dir is not None

    def start(self, title="", reason="manual"):
        with self.lock:
            if self.active:
                return self.dir
            self.manual = reason == "manual"
            self.started = dt.datetime.now()
            name = self.started.strftime("%Y-%m-%d_%H%M")
            if title.strip():
                name += "_" + slugify(title)
            d = self.cfg["notes_dir"] / name
            if d.exists():
                d = self.cfg["notes_dir"] / (name + self.started.strftime("-%S"))
            d.mkdir(parents=True)
            self.dir = d
            common = ["parecord", "--file-format=wav", "--rate=16000", "--channels=1", "--format=s16le",
                      "--client-name=meeting-mom"]
            # Two tracks: your microphone, and everything you hear (the other side of the call).
            self.procs = [
                subprocess.Popen(common + ["--device=@DEFAULT_SOURCE@", str(d / "me.wav")]),
                subprocess.Popen(common + ["--device=@DEFAULT_MONITOR@", str(d / "others.wav")]),
            ]
            write_json(d / "meta.json", {"title": title.strip(), "started": self.started.isoformat(),
                                         "reason": reason})
            (STATE_DIR / "current").write_text(str(d))
            if self.cfg["live_transcript"]:
                self.live = LiveTranscriber(self.cfg, d)
                self.live.start()
            log(f"recording -> {d} ({reason})")
            if not self.manual:
                notify(self.cfg, "Recording call for MOM", "Open Gist to stop or discard")
            return d

    def stop(self, discard=False, requested=False):
        with self.lock:
            if not self.active:
                return None
            for p in self.procs:
                p.send_signal(signal.SIGINT)  # SIGINT lets parecord finalise the WAV header
            for p in self.procs:
                try:
                    p.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    p.kill()
            duration = (dt.datetime.now() - self.started).total_seconds()
            if self.live:
                self.live.halt.set()
                self.live.join(timeout=60)  # let a round in progress finish writing live.json
                self.live = None
            rec_dir, self.dir, self.procs = self.dir, None, []
            (STATE_DIR / "current").unlink(missing_ok=True)

            meta = read_json(rec_dir / "meta.json", {})
            meta["ended"] = dt.datetime.now().isoformat()
            meta["duration_seconds"] = round(duration)
            write_json(rec_dir / "meta.json", meta)

            # The minimum length only filters auto-detected blips; recordings you stop yourself are kept.
            if discard or (not (self.manual or requested) and duration < self.cfg["min_meeting_seconds"]):
                shutil.rmtree(rec_dir, ignore_errors=True)
                log(f"discarded {rec_dir} ({'requested' if discard else f'only {duration:.0f}s'})")
                return None
            log(f"stopped after {duration / 60:.1f} min")
            if not self.manual and not requested and self.cfg["auto_generate"]:
                self.generate(rec_dir)
            return rec_dir

    def generate(self, rec_dir, mom_only=False, engine=None):
        """Run transcription + MOM in a separate process so the UI stays responsive."""
        self.workers = [p for p in self.workers if p.poll() is None]  # reap finished ones
        cmd = [sys.executable, str(Path(__file__).resolve()), "redo" if mom_only else "generate", str(rec_dir),
               engine or default_engine(self.cfg)]
        p = subprocess.Popen(cmd, stdout=open(rec_dir / "process.log", "a"), stderr=subprocess.STDOUT,
                             start_new_session=True)
        write_json(rec_dir / "status.json", {"stage": "queued", "progress": 0, "pid": p.pid})
        self.workers.append(p)
        log(f"generating MOM for {rec_dir.name}{' (MOM only)' if mom_only else ''}")

    def levels(self):
        d = self.dir
        if not d:
            return {"mic": 0, "call": 0}
        return {"mic": wav_level(d / "me.wav"), "call": wav_level(d / "others.wav")}


# ---------------------------------------------------------------- local UI server

def settings_action(path, body):
    """Settings screen: add/edit/remove model providers, test them, choose the default."""
    cfg = load_config()
    providers = list(cfg.get("providers", []))
    if path == "/api/default-engine":
        save_config_keys(engine=str(body.get("engine", ""))[:200])
        return 200, {"ok": True}
    pid = str(body.get("id") or "")
    if path == "/api/providers/delete":
        save_config_keys(providers=[p for p in providers if p["id"] != pid])
        sec = load_secrets()
        if sec.pop(pid, None) is not None:
            save_secrets(sec)
        return 200, {"ok": True}
    ptype = str(body.get("type", ""))
    if ptype not in PROVIDER_TYPES:
        return 400, {"error": "choose a provider type"}
    prov = {"id": pid if re.fullmatch(r"[a-z0-9]{1,20}", pid) else os.urandom(4).hex(),
            "type": ptype, "name": str(body.get("name") or PROVIDER_TYPES[ptype].split(" (")[0])[:60].strip(),
            "base_url": str(body.get("base_url", "")).strip()[:300], "model": str(body.get("model", "")).strip()[:120]}
    if ptype == "claude_plan":
        prov["base_url"] = ""
        if prov["model"] and not re.fullmatch(r"[\w.-]+", prov["model"]):
            return 400, {"error": "model must be sonnet, opus, haiku or a model id"}
    elif ptype != "anthropic" and not re.match(r"https?://", prov["base_url"]):
        return 400, {"error": "base URL must start with http:// or https://"}
    if ptype in ("openai", "anthropic") and not prov["model"]:
        return 400, {"error": "enter a model name"}
    key = body.get("api_key")
    secrets = load_secrets()
    key = secrets.get(prov["id"], "") if key in (None, "") else str(key).strip()
    if path == "/api/providers/test":
        try:
            if ptype == "ollama":
                models = ollama_models(cfg, prov["base_url"])
                if not models:
                    raise RuntimeError(f"no models found at {prov['base_url']}")
                return 200, {"ok": True, "message": f"Connected. Models: {', '.join(models[:8])}"}
            test_engine = f"p:{prov['id']}" + (":haiku" if ptype == "claude_plan" and not prov["model"] else "")
            reply, usage, _ = run_engine({**cfg, "providers": [p for p in providers if p["id"] != prov["id"]] + [prov]},
                                         test_engine, "Reply with exactly: OK")
            return 200, {"ok": True, "message": f"Connected. Model replied: {reply.strip()[:60]}"}
        except Exception as e:
            return 200, {"ok": False, "message": str(e)[:400]}
    if body.get("api_key") and ptype != "claude_plan":
        secrets[prov["id"]] = key
        save_secrets(secrets)
    save_config_keys(providers=[p for p in providers if p["id"] != prov["id"]] + [prov])
    return 200, {"ok": True, "id": prov["id"]}


GENERAL_KEYS = {  # settings the app may change, with how to read each value
    "my_name": lambda v: str(v).strip()[:60] or "Me",
    "whisper_model": lambda v: v if v in ("tiny", "base", "small", "medium", "large-v3", "turbo") else "small",
    "language": lambda v: v if isinstance(v, str) and re.fullmatch(r"[a-z]{2}", v) else None,
    "vocabulary": lambda v: [w.strip()[:60] for w in (v if isinstance(v, list) else str(v).replace("\n", ",").split(","))
                             if w.strip()][:200],
    "auto_record": bool, "auto_generate": bool, "keep_audio": bool, "live_transcript": bool, "notify": bool,
}


def general_settings(cfg):
    return {k: cfg.get(k) for k in GENERAL_KEYS} | {"notes_dir": str(cfg["notes_dir"])}


def make_handler(cfg, rec):
    port = cfg["port"]
    index_html = APP_DIR / "static" / "index.html"

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _host_ok(self):
            # Blocks DNS-rebinding: only accept requests addressed to this machine by name.
            return self.headers.get("Host", "") in (f"127.0.0.1:{port}", f"localhost:{port}")

        def _send(self, code, body, ctype="application/json"):
            data = body if isinstance(body, bytes) else json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if not self._host_ok():
                return self._send(403, {"error": "forbidden"})
            path = self.path.split("?")[0]
            if path in ("/", "/index.html"):
                return self._send(200, index_html.read_bytes(), "text/html; charset=utf-8")
            fm = re.fullmatch(r"/fonts/([a-z0-9-]+\.woff2)", path)
            if fm and (index_html.parent / "fonts" / fm.group(1)).is_file():
                return self._send(200, (index_html.parent / "fonts" / fm.group(1)).read_bytes(), "font/woff2")
            if path == "/api/state":
                cur = None
                if rec.active:
                    meta = read_json(rec.dir / "meta.json", {})
                    cur = {"id": rec.dir.name, "title": meta.get("title") or "Untitled call",
                           "elapsed": round((dt.datetime.now() - rec.started).total_seconds()),
                           "manual": rec.manual, **rec.levels()}
                return self._send(200, {"recording": cur, "auto_record": cfg["auto_record"]})
            if path == "/api/engines":
                live_cfg = load_config()  # Settings may have changed it
                engines = engine_list(live_cfg)
                return self._send(200, {"default": default_engine(live_cfg, engines), "engines": engines})
            if path == "/api/settings":
                return self._send(200, general_settings(cfg))
            if path == "/api/providers":
                live_cfg, secrets = load_config(), load_secrets()
                return self._send(200, {"types": PROVIDER_TYPES, "providers": [
                    {**pv, "has_key": bool(secrets.get(pv["id"]))} for pv in live_cfg.get("providers", [])]})
            if path == "/api/meetings":
                return self._send(200, list_meetings(cfg, rec.dir))
            m = re.fullmatch(r"/api/meetings/([A-Za-z0-9_-]+)", path)
            if m:
                d = meeting_dir(cfg, m.group(1))
                if not d:
                    return self._send(404, {"error": "not found"})
                info = meeting_info(d, rec.dir)
                for name in ("mom", "transcript"):
                    f = d / f"{name}.md"
                    info[name] = f.read_text() if f.exists() else None
                meta = read_json(d / "meta.json", {})
                info["notes"] = meta.get("notes", "")
                info["mom_by"] = meta.get("mom_by")
                return self._send(200, info)
            self._send(404, {"error": "not found"})

        def do_POST(self):
            # The custom header forces a CORS preflight, so other websites cannot post here.
            if not self._host_ok() or self.headers.get("X-MOM") != "1":
                return self._send(403, {"error": "forbidden"})
            try:
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            except ValueError:
                return self._send(400, {"error": "bad json"})
            path = self.path.split("?")[0]
            if path == "/api/start":
                d = rec.start(str(body.get("title", ""))[:120], "manual")
                return self._send(200, {"id": d.name})
            if path == "/api/stop":
                d = rec.stop(requested=True)
                return self._send(200, {"id": d.name if d else None})
            if path == "/api/settings":
                upd = {k: conv(body[k]) for k, conv in GENERAL_KEYS.items() if k in body}
                save_config_keys(**upd)
                cfg.update(upd)  # the recorder and auto-record loop share this dict
                log(f"settings changed: {', '.join(upd)}")
                return self._send(200, general_settings(cfg))
            if path in ("/api/providers/save", "/api/providers/delete", "/api/providers/test", "/api/default-engine"):
                return self._send(*settings_action(path, body))
            if path in ("/api/notes", "/api/mom"):
                d = meeting_dir(cfg, body.get("id"))
                if not d:
                    return self._send(404, {"error": "not found"})
                text = str(body.get("text", ""))[:20000]
                if path == "/api/notes":
                    meta = read_json(d / "meta.json", {})
                    meta["notes"] = text
                    write_json(d / "meta.json", meta)
                else:
                    (d / "mom.md").write_text(text.rstrip() + "\n")
                return self._send(200, {"ok": True})
            if path in ("/api/discard", "/api/generate"):
                mid = body.get("id")
                if path == "/api/discard" and rec.active and (not mid or mid == rec.dir.name):
                    rec.stop(discard=True)
                    return self._send(200, {"ok": True})
                d = meeting_dir(cfg, mid)
                if not d:
                    return self._send(404, {"error": "not found"})
                status = meeting_info(d, rec.dir)["status"]
                if status in ("recording", "generating"):
                    return self._send(409, {"error": f"meeting is {status}"})
                if path == "/api/discard":
                    shutil.rmtree(d, ignore_errors=True)
                    log(f"deleted {d}")
                    return self._send(200, {"ok": True})
                has_audio = any(d.glob("*.wav"))
                if not has_audio and not (d / "transcript.md").exists():
                    return self._send(409, {"error": "no audio or transcript to work from"})
                engine = str(body.get("engine") or default_engine(load_config()))
                if not re.fullmatch(r"claude|ollama:[\w.:/-]+|p:[a-z0-9]+(:[\w.:/-]+)?", engine):
                    return self._send(400, {"error": "unknown engine"})
                rec.generate(d, mom_only=not has_audio, engine=engine)
                return self._send(200, {"ok": True})
            self._send(404, {"error": "not found"})

    return Handler


def daemon():
    cfg = load_config()
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    cfg["notes_dir"].mkdir(parents=True, exist_ok=True)
    (STATE_DIR / "current").unlink(missing_ok=True)
    (STATE_DIR / "daemon.pid").write_text(str(os.getpid()))
    rec = Recorder(cfg)

    server = ThreadingHTTPServer(("127.0.0.1", cfg["port"]), make_handler(cfg, rec))
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    log(f"UI on http://127.0.0.1:{cfg['port']}  (auto-record {'on' if cfg['auto_record'] else 'off'})")

    def shutdown(*_):
        rec.stop(requested=True)
        (STATE_DIR / "daemon.pid").unlink(missing_ok=True)
        sys.exit(0)
    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)

    in_call_since = out_of_call_since = quiet_since = None
    while True:
        now = time.monotonic()
        rec.workers = [p for p in rec.workers if p.poll() is None]

        if cfg["auto_record"]:
            in_call = bool(app_streams(cfg))
            if in_call:
                out_of_call_since = quiet_since = None
                in_call_since = in_call_since or now
                if not rec.active and now - in_call_since >= cfg["start_after_seconds"]:
                    rec.start("", "call detected: " + ", ".join(app_streams(cfg)))
            else:
                in_call_since = None
                out_of_call_since = out_of_call_since or now
                if app_streams(cfg, "sink-inputs"):
                    quiet_since = None  # muted in Teams: mic released but call audio still plays
                else:
                    quiet_since = quiet_since or now
                if rec.active and not rec.manual and (
                        (quiet_since and now - quiet_since >= cfg["stop_after_seconds"])
                        or now - out_of_call_since >= cfg["max_muted_seconds"]):
                    rec.stop()
                    quiet_since = None
        time.sleep(1)


# ---------------------------------------------------------------- transcription

def set_status(rec_dir, **kw):
    st = read_json(rec_dir / "status.json", {})
    st.update(kw, pid=os.getpid())
    write_json(rec_dir / "status.json", st)


def wav_seconds(path):
    return max(0, path.stat().st_size - 44) / 32000 if path.exists() else 0


def transcribe(cfg, rec_dir):
    """Finish the transcript: whatever live transcription has not covered yet, at full quality."""
    model = whisper(cfg, max(1, (os.cpu_count() or 4) - 2))
    live = load_live(rec_dir)
    todo = [(rec_dir / t, spk or cfg["my_name"], live["offsets"].get(t, WAV_HEADER)) for t, spk in TRACKS
            if (rec_dir / t).exists() and (rec_dir / t).stat().st_size > 10_000]
    total = sum(max(0, p.stat().st_size - off) / BYTES_PER_SEC for p, _, off in todo) or 1
    done, last = 0.0, [0.0]

    def progress(pos, _secs):
        if time.time() - last[0] > 2:
            set_status(rec_dir, stage="transcribing", progress=round(min(0.99, (done + pos) / total), 3))
            last[0] = time.time()

    for path, speaker, off in todo:
        log(f"transcribing {path.name} from {(off - WAV_HEADER) / BYTES_PER_SEC:.0f}s")
        segs, new_off = transcribe_from(cfg, model, path, speaker, off, final=True, beam=5, on_progress=progress)
        live["segments"].extend(segs)
        live["offsets"][path.name] = new_off
        done += max(0, new_off - off) / BYTES_PER_SEC
    save_live(cfg, rec_dir, live)
    return live["segments"]


def drop_echo(segments, me):
    """On speakers (no headset) the mic re-hears the other side; drop those duplicates."""
    others = [s for s in segments if s["speaker"] != me]
    kept = []
    for s in segments:
        if s["speaker"] == me:
            for o in others:
                overlaps = o["start"] - 2 <= s["start"] <= o["end"] + 2
                if overlaps and difflib.SequenceMatcher(None, s["text"].lower(), o["text"].lower()).ratio() > 0.6:
                    break
            else:
                kept.append(s)
        else:
            kept.append(s)
    return sorted(kept, key=lambda s: s["start"])


def fmt_ts(sec):
    sec = int(sec)
    return f"{sec // 3600:d}:{sec % 3600 // 60:02d}:{sec % 60:02d}" if sec >= 3600 else f"{sec // 60:02d}:{sec % 60:02d}"


def write_transcript(rec_dir, segments, meta):
    lines = [f"# Transcript — {meta.get('title') or meta['started'][:16].replace('T', ' ')}"]
    prev = None
    for s in segments:
        if s["speaker"] == prev:
            lines[-1] += " " + s["text"]  # merge consecutive lines from the same side
        else:
            lines.append(f"**[{fmt_ts(s['start'])}] {s['speaker']}:** {s['text']}")
            prev = s["speaker"]
    (rec_dir / "transcript.md").write_text("\n\n".join(lines) + "\n")


# ---------------------------------------------------------------- MOM

MOM_PROMPT = """You are writing Minutes of Meeting (MOM) from an automatic transcript of a Microsoft Teams call.

Context:
- The transcript was produced by speech recognition and may contain misheard words, especially names and product terms. Correct obvious mishearings only when the context makes the intended word certain; otherwise keep the wording.
- "{me}" is the person who recorded the call. "Others" is everyone else on the call mixed into one track, so individual remote speakers are not labelled. Name a remote person only where the transcript itself makes clear who is speaking (for example, someone is addressed by name and answers). Never guess.
- Known names and terms that may appear (use them to fix mishearings): {vocab}
- Meeting date: {date}. Duration: about {minutes} minutes.
- {title_line}

Write the MOM in Markdown with exactly these sections:

# {heading}
**Date:** {date} · **Duration:** ~{minutes} min · **Participants (as heard):** <names mentioned in the call, or "not identifiable">

## Summary
3-6 sentences: purpose of the call and the outcome.

## Discussion points
Bulleted, grouped by topic. Include concrete facts stated in the call: versions, ticket numbers, server names, error messages, dates, figures.

## Decisions
Bulleted. Only decisions actually agreed in the call. Write "None recorded" if there are none.

## Action items
A Markdown table: | # | Action | Owner | Due |. Owner and due date only if stated or clearly implied; otherwise "TBD". Write "None recorded" if there are none.

## Open questions / risks
Bulleted. Things left unresolved. Omit the section if there are none.

Rules: Use only what is in the transcript and the organiser's notes; do not invent content. Be concise and factual. Output only the MOM, with no preamble and no code fences.
{notes_block}
TRANSCRIPT:
{transcript}
"""

NOTES_BLOCK = """
NOTES FROM {me} (the organiser). They are authoritative: include the facts, decisions and action items they state; follow their instructions about the MOM's content or wording; where they conflict with the transcript, the notes win.
<<<NOTES
{notes}
NOTES>>>
"""


def build_prompt(cfg, rec_dir, local=False):
    meta = read_json(rec_dir / "meta.json", {})
    transcript = (rec_dir / "transcript.md").read_text() if (rec_dir / "transcript.md").exists() else ""
    notes = (meta.get("notes") or "").strip()
    if len(transcript.strip().splitlines()) < 3 and not notes:
        raise RuntimeError("the transcript is empty: no speech was recognised in the recording")
    title = (meta.get("title") or "").strip()
    return MOM_PROMPT.format(
        # Small local models copy names from a vocabulary list into the MOM, so they don't get one.
        me=cfg["my_name"], vocab="none given" if local else (", ".join(cfg["vocabulary"]) or "none given"),
        date=meta["started"][:10], minutes=max(1, round(meta.get("duration_seconds", 0) / 60)), transcript=transcript or "(no speech recognised)",
        title_line=f'The user titled this meeting "{title}". Use that exact title as the heading.' if title
        else "No title was given; infer a short one from the content.",
        heading=title or "<Short meeting title inferred from the content>",
        notes_block=NOTES_BLOCK.format(me=cfg["my_name"], notes=notes) if notes else "")


PROVIDER_TYPES = {
    "claude_plan": "Claude · your Claude plan (uses the Claude Code login on this computer)",
    "openai": "OpenAI-compatible (LM Studio, llama.cpp, vLLM, OpenAI, Groq, OpenRouter…)",
    "ollama": "Ollama (another Ollama server)",
    "anthropic": "Claude · Anthropic API key (billed to the API account)",
}
CLAUDE_PLAN_MODELS = ("sonnet", "opus", "haiku")  # Claude Code aliases for the current models


def claude_cli():
    path = shutil.which("claude") or str(Path.home() / ".local/bin/claude")
    return path if Path(path).exists() else None
SYSTEM_PROMPT = "You write accurate, concise minutes of meeting in Markdown."


def http_json(url, body=None, headers=None, timeout=3600):
    import urllib.error
    import urllib.request
    req = urllib.request.Request(url, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")[:300]
        raise RuntimeError(f"HTTP {e.code} from {url}: {detail}")
    except urllib.error.URLError as e:
        raise RuntimeError(f"cannot reach {url}: {e.reason}")


def ask_claude_cli(model, prompt, cwd=None):
    claude = claude_cli()
    if not claude:
        raise RuntimeError("Claude Code is not installed on this computer (the 'claude' command was not found)")
    # No tools and no MCP servers: a pure text-in, text-out call. JSON output carries token usage.
    r = subprocess.run([claude, "-p", "--model", model or "sonnet", "--tools", "", "--output-format", "json",
                        "--strict-mcp-config", "--no-session-persistence", "--disable-slash-commands"],
                       input=prompt, capture_output=True, text=True, timeout=900, cwd=cwd)
    try:
        j = json.loads(r.stdout)
    except ValueError:
        j = {}
    if r.returncode != 0 or j.get("is_error") or not j.get("result"):
        detail = (j.get("result") or r.stderr or r.stdout).strip()
        if "login" in detail.lower() or "auth" in detail.lower():
            detail += "\nSign in to Claude Code on this computer (run: claude), then try again."
        raise RuntimeError(f"Claude failed ({r.returncode}): {detail[:500]}")
    u = j.get("usage", {})
    return j["result"], {"input": u.get("input_tokens", 0) + u.get("cache_creation_input_tokens", 0)
                         + u.get("cache_read_input_tokens", 0), "output": u.get("output_tokens", 0),
                         "cost_usd": j.get("total_cost_usd")}


def ask_ollama(cfg, prompt, model, base_url=None):
    num_ctx = min(32768, max(8192, len(prompt) // 3 + 3072))  # room for the whole transcript plus the answer
    opts = {"num_ctx": num_ctx, "temperature": 0.2}
    if cfg.get("ollama_threads"):
        opts["num_thread"] = cfg["ollama_threads"]
    j = http_json((base_url or cfg["ollama_url"]).rstrip("/") + "/api/chat",
                  {"model": model, "stream": False, "keep_alive": "5m", "options": opts,
                   "messages": [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": prompt}]})
    return j["message"]["content"], {"input": j.get("prompt_eval_count", 0), "output": j.get("eval_count", 0)}


def ask_openai_compatible(prov, key, prompt, max_tokens=8000):
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    j = http_json(prov["base_url"].rstrip("/") + "/chat/completions",
                  {"model": prov["model"], "temperature": 0.2, "max_tokens": max_tokens,
                   "messages": [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": prompt}]},
                  headers=headers)
    u = j.get("usage") or {}
    return j["choices"][0]["message"]["content"], {"input": u.get("prompt_tokens", 0),
                                                    "output": u.get("completion_tokens", 0)}


def ask_anthropic(prov, key, prompt, max_tokens=16000):
    import anthropic
    if not key and not os.environ.get("ANTHROPIC_API_KEY") and not (Path.home() / ".config" / "anthropic").exists():
        raise RuntimeError("no Anthropic API key: add one to this provider in Settings")
    client = anthropic.Anthropic(api_key=key) if key else anthropic.Anthropic()
    if prov.get("base_url"):
        client = client.with_options(base_url=prov["base_url"])
    try:
        resp = client.beta.messages.create(
            model=prov.get("model") or "claude-opus-5-5", max_tokens=max_tokens, system=SYSTEM_PROMPT,
            messages=[{"role": "user", "content": prompt}],
            betas=["server-side-fallback-2026-07-01"], fallbacks="default",  # re-run on a fallback model if declined
        )
    except anthropic.AuthenticationError:
        raise RuntimeError("Anthropic API rejected the key (check it in Settings)")
    except anthropic.PermissionDeniedError:
        raise RuntimeError("the Anthropic API key lacks permission for this model")
    except anthropic.NotFoundError:
        raise RuntimeError(f"unknown Anthropic model '{prov.get('model')}'")
    except anthropic.RateLimitError:
        raise RuntimeError("Anthropic API rate limit reached; try again shortly")
    except anthropic.APIStatusError as e:
        raise RuntimeError(f"Anthropic API error {e.status_code}: {e.message}")
    except anthropic.APIConnectionError:
        raise RuntimeError("cannot reach the Anthropic API (network)")
    if resp.stop_reason == "refusal":
        raise RuntimeError("Claude declined to write this MOM")
    text = "".join(b.text for b in resp.content if b.type == "text")
    return text, {"input": resp.usage.input_tokens + (resp.usage.cache_read_input_tokens or 0)
                  + (resp.usage.cache_creation_input_tokens or 0), "output": resp.usage.output_tokens}


def ollama_models(cfg, base_url=None):
    try:
        j = http_json((base_url or cfg["ollama_url"]).rstrip("/") + "/api/tags", timeout=2)
        return [m["name"] for m in j.get("models", []) if "embed" not in m["name"]]
    except Exception:
        return []


def engine_list(cfg):
    """Every way of writing a MOM: this computer's Ollama models plus the connectors added in Settings."""
    out = [{"id": f"ollama:{m}", "label": f"Local · {m}", "model": m, "group": "On this computer (free)",
            "kind": "ollama"} for m in ollama_models(cfg)]
    for pv in cfg.get("providers", []):
        grp = pv["name"]
        if pv.get("type") == "ollama":
            models = [pv["model"]] if pv.get("model") else ollama_models(cfg, pv["base_url"])
        elif pv.get("type") == "claude_plan":
            models = [pv["model"]] if pv.get("model") else list(CLAUDE_PLAN_MODELS)
            grp = f"{pv['name']} (your Claude plan)"
        else:
            out.append({"id": f"p:{pv['id']}", "label": f"{pv['name']} · {pv.get('model')}", "model": pv.get("model"),
                        "group": grp, "kind": pv["type"]})
            continue
        out += [{"id": f"p:{pv['id']}:{m}", "label": f"{pv['name']} · {m.capitalize() if pv['type'] == 'claude_plan' else m}",
                 "model": m, "group": grp, "kind": pv["type"]} for m in models]
    return out


def default_engine(cfg, engines=None):
    engines = engines if engines is not None else engine_list(cfg)
    ids = [e["id"] for e in engines]
    want = cfg.get("engine", "")
    if want == "ollama":  # older config value
        want = f"ollama:{cfg['ollama_model']}"
    return want if want in ids else (ids[0] if ids else "")


def run_engine(cfg, engine, prompt, cwd=None):
    """Returns (text, usage, label)."""
    if engine == "claude":  # meetings queued before Claude became a connector
        t, u = ask_claude_cli(cfg["claude_model"], prompt, cwd)
        return t, u, f"Claude · {cfg['claude_model']} (your plan)"
    if engine.startswith("ollama:"):
        model = engine.split(":", 1)[1]
        t, u = ask_ollama(cfg, prompt, model)
        return t, u, f"Local · {model}"
    if engine.startswith("p:"):
        _, pid, *rest = engine.split(":", 2)
        prov = next((p for p in cfg.get("providers", []) if p["id"] == pid), None)
        if not prov:
            raise RuntimeError("that model provider was removed in Settings")
        key = load_secrets().get(pid, "")
        if prov["type"] == "claude_plan":
            model = rest[0] if rest else (prov.get("model") or "sonnet")
            t, u = ask_claude_cli(model, prompt, cwd)
            u["plan"] = True  # counts toward the Claude plan's usage limits, not billed per token
            return t, u, f"{prov['name']} · {model.capitalize()} (your plan)"
        if prov["type"] == "ollama":
            t, u = ask_ollama(cfg, prompt, rest[0] if rest else prov.get("model"), prov["base_url"])
            return t, u, f"{prov['name']} · {rest[0] if rest else prov.get('model')}"
        if prov["type"] == "anthropic":
            t, u = ask_anthropic(prov, key, prompt)
        else:
            t, u = ask_openai_compatible(prov, key, prompt)
        return t, u, f"{prov['name']} · {prov.get('model')}"
    raise RuntimeError(f"unknown engine {engine}")


def is_local_engine(cfg, engine):
    if engine.startswith("ollama:"):
        return True
    if engine.startswith("p:"):
        pid = engine.split(":")[1]
        prov = next((p for p in cfg.get("providers", []) if p["id"] == pid), {})
        url = prov.get("base_url", "")
        return prov.get("type") == "ollama" or "127.0.0.1" in url or "localhost" in url
    return False


def clean_mom(text):
    text = re.sub(r"^```[a-z]*\n|\n```\s*$", "", text.strip())
    i = text.find("# ")
    return (text[i:] if i > 0 and text[:i].count("\n") < 5 else text).strip() + "\n"


def draft_mom(cfg, rec_dir, engine):
    # Small local models copy names from the vocabulary list into the MOM, so they don't get one.
    prompt = build_prompt(cfg, rec_dir, local=is_local_engine(cfg, engine))
    log(f"drafting MOM with {engine}")
    t0 = time.time()
    text, usage, label = run_engine(cfg, engine, prompt, rec_dir)
    usage["seconds"] = round(time.time() - t0)
    (rec_dir / "mom.md").write_text(clean_mom(text))
    meta = read_json(rec_dir / "meta.json", {})
    meta["mom_by"] = {"engine": engine, "label": label, "usage": usage, "at": dt.datetime.now().isoformat()}
    write_json(rec_dir / "meta.json", meta)
    log(f"MOM by {label}: {usage}")
    return rec_dir / "mom.md"


def process(rec_dir, mom_only=False, engine=None):
    cfg = load_config()
    rec_dir = Path(rec_dir).resolve()
    meta = read_json(rec_dir / "meta.json", {})
    try:
        if not mom_only:
            if not list(rec_dir.glob("*.wav")):
                raise RuntimeError("no audio in this folder; use 'redo' to redraft from transcript.md")
            set_status(rec_dir, stage="transcribing", progress=0, error=None)
            t0 = time.time()
            segments = transcribe(cfg, rec_dir)
            log(f"transcript complete: {len(segments)} segments in {time.time() - t0:.0f}s")
            if not cfg["keep_audio"]:
                for w in rec_dir.glob("*.wav"):
                    w.unlink()
                (rec_dir / "live.json").unlink(missing_ok=True)
        engine = engine or default_engine(cfg)
        set_status(rec_dir, stage="drafting", progress=1, error=None, engine=engine)
        mom = draft_mom(cfg, rec_dir, engine)
        set_status(rec_dir, stage="done", progress=1, error=None)
        title = mom.read_text().split("\n", 1)[0].lstrip("# ").strip()
        log(f"MOM written: {mom}")
        notify(cfg, "MOM ready: " + title, "Open Gist to view it")
    except Exception as e:
        log(f"FAILED: {e}")
        set_status(rec_dir, stage="failed", error=str(e))
        notify(cfg, "MOM generation failed", f"{rec_dir.name}: {e}")
        raise


# ---------------------------------------------------------------- CLI

def main():
    cmd, args = (sys.argv[1] if len(sys.argv) > 1 else ""), sys.argv[2:]
    if cmd == "daemon":
        daemon()
    elif cmd in ("generate", "redo") and args:
        process(args[0], mom_only=cmd == "redo", engine=args[1] if len(args) > 1 else None)
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
