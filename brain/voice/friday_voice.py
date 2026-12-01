#!/usr/bin/env python3
"""Friday's ears and voice. Runs as a child of the Friday shell and talks JSON lines over stdio.

Pipeline
  mic (pw-record, 16 kHz mono) ─▶ wake: Vosk (Indian English) with a tiny grammar ("hey friday") ─▶ verify: Whisper
      ─▶ listen: Vosk partials for live text + RMS endpointing ─▶ final: Whisper (small.en) with your jargon
  reply text ─▶ Piper (local neural TTS) ─▶ pw-play

Everything runs locally. Audio never leaves the machine.

stdout events  {"ev": ready|unavailable|muted|wake|level|partial|transcribing|final|cancel|speaking|error, ...}
stdin commands listen [followup] | cancel | stop | mute | unmute | say <json> | say+ <json> | say-end | quit
"""
import collections
import json
import math
import os
import queue
import re
import shutil
import struct
import subprocess
import sys
import threading
import time
import wave

RATE = 16000
CHUNK = 1600                       # 100 ms of 16-bit mono
HOME = os.path.expanduser("~")
DATA = os.environ.get("FRIDAY_HOME", os.path.join(HOME, ".local/share/friday"))
VOICE_DIR = os.path.join(DATA, ".voice")
CACHE = os.path.join(os.environ.get("XDG_CACHE_HOME", os.path.join(HOME, ".cache")), "friday")

# ---------------------------------------------------------------- settings (config.env exports these)
STT_MODEL = os.environ.get("FRIDAY_STT_MODEL", "small.en")
# The wake-word check only has to tell "Hey Friday" from everything else, so it runs on a tiny model of its own:
# ~0.5 s per check on a 4-core laptop instead of ~3 s with small.en (which still hears what you actually ask).
WAKE_MODEL = os.environ.get("FRIDAY_WAKE_MODEL", "tiny.en")
STT_DEVICE = os.environ.get("FRIDAY_STT_DEVICE", "auto")          # auto | cpu | cuda
WAKE_ON = os.environ.get("FRIDAY_WAKE", "on") != "off"
SPEAK_ON = os.environ.get("FRIDAY_SPEAK", "on") != "off"
PIPER_VOICE = os.environ.get("FRIDAY_PIPER_VOICE", "en_GB-jenny_dioco-medium")
SILENCE_END = float(os.environ.get("FRIDAY_SILENCE_END", "1.1"))  # seconds of quiet that end a request
PAUSE_SENTENCE = float(os.environ.get("FRIDAY_PAUSE_SENTENCE", "0.34"))  # breath after a full stop
COMMA_HOLD = int(os.environ.get("FRIDAY_COMMA_HOLD", "1"))             # Piper only: how much longer it pauses at commas
# Friday's voice. "auto": a natural neural voice (Microsoft's, the same family Edge's Read Aloud uses) whenever
# you're online, and the local Piper voice offline or if that ever fails. "piper": always local, nothing leaves
# the laptop. The neural voice sends the text being spoken (never your audio) to Microsoft.
TTS = os.environ.get("FRIDAY_TTS", "auto")                                 # auto | neural | piper
NEURAL_VOICE = os.environ.get("FRIDAY_NEURAL_VOICE", "en-US-AvaNeural")    # edge-tts --list-voices for more
NEURAL_RATE = os.environ.get("FRIDAY_NEURAL_RATE", "+4%")
NEURAL_PITCH = os.environ.get("FRIDAY_NEURAL_PITCH", "+0Hz")
NEURAL_HZ = 24000
PAUSE_NEURAL = float(os.environ.get("FRIDAY_PAUSE_NEURAL", "0.12"))      # the neural voice breathes on its own
NO_SPEECH_TIMEOUT = 6.0
MAX_UTTERANCE = 25.0
# Clean mic: hear you through WebRTC noise suppression + automatic gain (what Chrome does for ChatGPT/Claude voice),
# so normal or soft speech stands out from fan and room noise. Falls back to the plain mic if unavailable.
MIC_CLEAN = os.environ.get("FRIDAY_MIC_CLEAN", "on") != "off"
CLEAN_SOURCE = "friday_clean_mic"
# Software gain ceiling for quiet mics. The clean mic's noise floor is ~15x lower, so soft speech can be lifted
# much further before the hiss gets loud (Mic.clean_source raises it to 30 once that mic is in use).
MAX_GAIN = float(os.environ.get("FRIDAY_MAX_GAIN", "10"))
DEBUG = os.environ.get("FRIDAY_VOICE_DEBUG", "") == "1"
# Efficiency: speech models leave memory after this many minutes unused (the wake word keeps Whisper loaded,
# since it needs it), and transcription uses at most this many CPU threads (leave the rest for you).
UNLOAD_AFTER = float(os.environ.get("FRIDAY_VOICE_UNLOAD", "5")) * 60
# How eager the wake word is. low: only a clear "Hey Friday" · normal · high: also quieter / partly-heard ones.
SENSITIVITY = os.environ.get("FRIDAY_WAKE_SENSITIVITY", "normal")
# Say "Hey Friday" while Friday is talking to cut in (strict check, so its own voice doesn't trigger it).
BARGE_IN = os.environ.get("FRIDAY_BARGE_IN", "on") != "off"
VERIFY_AFTER = 0.4        # keep listening this long after the wake word before checking it (so "…Friday" isn't cut off)
VERIFY_TIMEOUT = 10.0


def _stt_threads():
    v = os.environ.get("FRIDAY_STT_THREADS", "auto")
    if v.isdigit() and int(v) > 0:
        return int(v)
    return max(2, min(4, (os.cpu_count() or 4) // 2))


STT_THREADS = _stt_threads()
WAKE_PHRASES = ["hey friday", "okay friday", "hi friday", "friday"]
HALLUCINATIONS = {"thank you", "thanks for watching", "you", "bye", "thank you so much", "thanks"}
WAKE_RE = re.compile(r"\b(hey|hi|okay|ok|hay)\W{0,2}\s*fri\s*-?\s*day\b(?!'?s)", re.I)
# Plain "Friday" counts when you're addressing it: at the start of what you say ("Friday, open Chrome",
# "Friday?"), not in the middle of a sentence ("see you Friday", "Friday's left" on a video).
ADDRESS_RE = re.compile(r"(?:^|[.!?…]\s+)\W*fri\s*-?\s*day\b(?!'?s)", re.I)
TRAILING = {"and", "but", "or", "so", "um", "uh", "umm", "uhh", "hmm", "like", "the", "a", "an", "to", "of", "for",
            "with", "my", "your", "is", "are", "was", "if", "because", "then", "that", "which", "about", "in", "on",
            "at", "from", "into", "can", "could", "would", "should", "will", "i", "we", "you", "it's", "it", "also"}
# Whisper often hears "Hey/Hi Friday" in an Indian accent as "Day Friday", "My Friday", "I'm Friday": one short word
# right before "Friday" at the very start of the clip counts too (never "…last Friday", "…by Friday").
LEAD_WAKE_RE = re.compile(r"^\W*((a|ay|eh|hay|hai|high|day|they|may|my|i'?m|yo|oi|k|kay)\W{0,2}\s+)?fri\s*-?\s*day\b(?!'?s)", re.I)
STRICT_LEADS = {"a", "ay", "eh", "hay", "hai", "high", "i'm", "im", "oi", "k", "kay"}   # sound like "hey/hi", rarely open a video line
NEAR_WAKE_RE = re.compile(r"\b(hey|hi|okay|ok|hay)\W{0,2}\s*(fri\w*|fry\w*|fre\w*|phra\w*)", re.I)
LEADING_WAKE_RE = re.compile(r"^\W*((hey|hi|okay|ok|hay)\W*\s*)?fri\s*-?\s*day\b(?!s)\W*", re.I)
# Words Whisper should expect from you. Biasing the decoder like this fixes most jargon errors.
# Add your own names, projects and jargon with FRIDAY_VOCAB in config.env (your name is added automatically).
VOCAB = os.environ.get("FRIDAY_VOCAB", (
    "Friday, Claude, Claude Code, Hyprland, Quickshell, illogical-impulse, Arch Linux, pacman, GitHub, "
    "commit, push, repo, terminal, Chrome, Firefox, YouTube, Spotify")) + (", " + os.environ["FRIDAY_NAME"] if os.environ.get("FRIDAY_NAME") else "")


def emit(ev, **kw):
    kw["ev"] = ev
    try:
        sys.stdout.write(json.dumps(kw) + "\n")
        sys.stdout.flush()
    except BrokenPipeError:
        os._exit(0)


def log(*a):
    print("[friday-voice %s]" % time.strftime("%H:%M:%S"), *a, file=sys.stderr, flush=True)


def debug(*a):
    if DEBUG:
        log(*a)


def said(t):
    """What was said, for the log: the words only with FRIDAY_VOICE_DEBUG=1 (otherwise just how long it was)."""
    return repr(t) if DEBUG else "[%d words]" % len((t or "").split())


def speechify(t):
    """Turn screen text into something that sounds natural out loud."""
    t = re.sub(r"\[\[(listen|end)\]\]", "", t, flags=re.I)                                         # Friday's hidden tags
    t = re.sub(r"https?://\S+", "the link", t)
    t = re.sub(r"(~|/home/\w+)?(/[\w.\-]+){2,}/?", lambda m: m.group(0).rstrip("/").split("/")[-1], t)   # paths -> last part
    t = re.sub(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]", "", t)                                       # emoji
    for a, b in (("e.g.", "for example"), ("i.e.", "that is"), (" vs ", " versus "), ("&", " and "),
                 ("%", " percent"), ("—", ", "), ("–", " to "), ("...", "…"), (" w/ ", " with "), ("etc.", "and so on")):
        t = t.replace(a, b)
    t = re.sub(r"\s*\(([^)]*)\)", r", \1,", t)          # parentheses read as an aside
    t = re.sub(r"\s+([,.!?])", r"\1", t)
    t = re.sub(r",\s*([.!?])", r"\1", t).replace(",,", ",")
    return re.sub(r"\s+", " ", t).strip(" ,")


def rms(chunk):
    n = len(chunk) // 2
    if n == 0:
        return 0.0
    s = struct.unpack("<%dh" % n, chunk[: n * 2])
    return math.sqrt(sum(x * x for x in s) / n) / 32768.0


# ---------------------------------------------------------------- sounds (generated, so nothing to ship)
def chime(path, freqs, dur=0.09, gap=0.025, vol=0.22):
    if os.path.exists(path):
        return path
    os.makedirs(os.path.dirname(path), exist_ok=True)
    sr, frames = 44100, bytearray()
    for i, f in enumerate(freqs):
        n = int(sr * dur)
        for k in range(n):
            t = k / sr
            env = min(1.0, k / (sr * 0.008)) * math.exp(-5.5 * t / dur)      # soft attack, quick bloom-out
            v = vol * env * (math.sin(2 * math.pi * f * t) + 0.25 * math.sin(4 * math.pi * f * t))
            frames += struct.pack("<h", int(max(-1, min(1, v)) * 32767))
        if i < len(freqs) - 1:
            frames += b"\x00\x00" * int(sr * gap)
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(bytes(frames))
    return path


def play(path):
    player = shutil.which("paplay") or shutil.which("pw-play") or shutil.which("aplay")
    if player and path:
        subprocess.Popen([player, path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def raw_player(rate):
    """A command that plays raw s16le mono PCM from stdin. pw-play alone expects a sound *file*."""
    if shutil.which("pacat"):
        return ["pacat", "--playback", "--format=s16le", "--rate=%d" % rate, "--channels=1",
                "--latency-msec=120", "--client-name=Friday", "--stream-name=Friday voice"]
    if shutil.which("pw-cat"):
        help_text = subprocess.run(["pw-cat", "--help"], capture_output=True, text=True).stdout
        if "--raw" in help_text:
            return ["pw-cat", "--playback", "--raw", "--format", "s16", "--rate", str(rate), "--channels", "1", "-"]
    if shutil.which("aplay"):
        return ["aplay", "-q", "-t", "raw", "-f", "S16_LE", "-r", str(rate), "-c", "1"]
    return None


# ---------------------------------------------------------------- microphone
class Mic:
    def __init__(self):
        self.q = queue.Queue(maxsize=200)
        self.proc = None
        self.thread = None

    @staticmethod
    def _use_clean():
        global MAX_GAIN
        if "FRIDAY_MAX_GAIN" not in os.environ:
            MAX_GAIN = 30.0
        return CLEAN_SOURCE

    @staticmethod
    def clean_source():
        """A noise-suppressed copy of your default mic (PipeWire's WebRTC echo-cancel filter), created once and
        shared across Friday restarts. It follows whichever mic is default, never becomes the default itself,
        and sits idle (mic released) whenever nothing records from it. None if it can't be made."""
        if not MIC_CLEAN or not shutil.which("pactl"):
            return None
        def exists():
            r = subprocess.run(["pactl", "list", "short", "sources"], capture_output=True, text=True, timeout=5)
            return any(l.split("\t")[1:2] == [CLEAN_SOURCE] for l in r.stdout.splitlines())
        try:
            if exists():
                return Mic._use_clean()
            r = subprocess.run(["pactl", "load-module", "module-echo-cancel", "aec_method=webrtc",
                                "source_name=" + CLEAN_SOURCE, "sink_name=friday_clean_out",
                                'aec_args="noise_suppression=true gain_control=true high_pass_filter=true"',
                                "source_properties=node.description='Friday clean mic' priority.session=0 priority.driver=0",
                                "sink_properties=node.description='Friday echo reference' priority.session=0 priority.driver=0"],
                               capture_output=True, text=True, timeout=8)
            if r.returncode == 0 and exists():
                log("mic: WebRTC noise suppression on (%s)" % CLEAN_SOURCE)
                return Mic._use_clean()
            log("mic: noise suppression unavailable, using the plain mic:", (r.stderr or r.stdout).strip()[:160])
        except Exception as e:
            log("mic: noise suppression unavailable, using the plain mic:", e)
        return None

    def cmd(self):
        target = self.clean_source()
        # Raw PCM only. PipeWire 1.6+ writes a Sun .au file (a header plus big-endian samples) to stdout unless
        # told --raw, which reads as pure noise here: the wake word then never fires. Old pw-record without
        # --raw falls through to parecord, which has always been raw.
        if shutil.which("pw-record"):
            help_text = subprocess.run(["pw-record", "--help"], capture_output=True, text=True).stdout
            if "--raw" in help_text:
                return ["pw-record", "--raw", "--rate", str(RATE), "--channels", "1", "--format", "s16"] + \
                       (["--target", target] if target else []) + ["-"]
        if shutil.which("parecord"):
            return ["parecord", "--raw", "--rate=%d" % RATE, "--channels=1", "--format=s16le"] + \
                   (["--device=" + target] if target else [])
        return None

    def start(self):
        if self.proc and self.proc.poll() is None:
            return True
        c = self.cmd()
        if not c:
            return False
        self.proc = subprocess.Popen(c, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
        self.thread = threading.Thread(target=self._pump, daemon=True)
        self.thread.start()
        return True

    def _pump(self):
        p, buf = self.proc, b""
        while p.poll() is None:
            data = p.stdout.read(CHUNK * 2 - len(buf))
            if not data:
                break
            buf += data
            if len(buf) >= CHUNK * 2:
                try:
                    self.q.put_nowait(buf)
                except queue.Full:
                    try:
                        self.q.get_nowait()
                    except queue.Empty:
                        pass
                    self.q.put_nowait(buf)
                buf = b""

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
        self.proc = None
        self.drain()

    def drain(self):
        while not self.q.empty():
            try:
                self.q.get_nowait()
            except queue.Empty:
                break

    def read(self, timeout=0.2):
        try:
            return self.q.get(timeout=timeout)
        except queue.Empty:
            return None


# ---------------------------------------------------------------- speech engines (all optional, all local)
class Engines:
    def __init__(self):
        self.vosk_model = None
        self.whisper = None
        self.wake_whisper = None              # tiny model for the wake check (see WAKE_MODEL)
        self.piper = None
        self.piper_rate = 22050
        self.neural_down_until = 0.0
        self.neural_checked = 0.0
        self.neural_ok = None
        self.np = None
        self._lock = threading.Lock()
        self._wake_lock = threading.Lock()      # wake checks never queue behind a long transcription
        self._load_lock = threading.Lock()
        self._piper_lock = threading.Lock()
        self.used = time.time()                 # last time a model did any work (for unloading when idle)

    def unload_idle(self, keep_whisper):
        """Give the memory back when Friday hasn't needed its ears or voice for a while."""
        if time.time() - self.used < UNLOAD_AFTER:
            return
        freed = []
        if self.whisper is not None and not keep_whisper and not self._lock.locked():
            with self._load_lock:
                self.whisper = None
                self.wake_whisper = None
            freed.append("whisper")
        if self.piper is not None:
            with self._piper_lock:
                self.piper = None
            freed.append("piper")
        if freed:
            import gc
            gc.collect()
            log("idle: unloaded %s" % ", ".join(freed))

    def load_core(self):
        try:
            import numpy  # noqa: F401
            self.np = numpy
        except Exception:
            self.np = None
        try:
            from vosk import Model, SetLogLevel
            SetLogLevel(-1)
            path = os.path.join(VOICE_DIR, "vosk")
            if os.path.isdir(path):
                self.vosk_model = Model(path)
        except Exception as e:
            log("vosk unavailable:", e)
        return self.vosk_model is not None

    def _device(self):
        if STT_DEVICE != "auto":
            return STT_DEVICE, ("float16" if STT_DEVICE == "cuda" else "int8")
        try:
            import ctranslate2
            if ctranslate2.get_cuda_device_count() > 0:
                return "cuda", "float16"
        except Exception:
            pass
        return "cpu", "int8"

    def load_whisper(self):
        with self._load_lock:
            self._load_whisper()

    def _load_whisper(self):
        if self.whisper is not None or self.np is None:
            return
        try:
            from faster_whisper import WhisperModel
            dev, ct = self._device()
            root = os.path.join(VOICE_DIR, "whisper")

            def load(name):
                # Use the copy friday-voice-setup downloaded without touching the network; only fetch if missing.
                kw = dict(device=dev, compute_type=ct, download_root=root, cpu_threads=STT_THREADS)
                try:
                    return WhisperModel(name, local_files_only=True, **kw)
                except Exception:
                    return WhisperModel(name, **kw)

            if WAKE_MODEL and WAKE_MODEL != STT_MODEL:
                try:
                    self.wake_whisper = load(WAKE_MODEL)
                except Exception as e:
                    log("wake model unavailable (%s); checking with %s" % (e, STT_MODEL))
            self.whisper = load(STT_MODEL)
            log("whisper ready:", STT_MODEL, "+ wake check:", WAKE_MODEL if self.wake_whisper else "same", dev, ct)
        except Exception as e:
            log("whisper unavailable:", e)

    def load_piper(self):
        with self._piper_lock:
            self._load_piper()

    def _load_piper(self):
        if self.piper is not None:
            return
        try:
            self.used = time.time()
            from piper import PiperVoice
            onnx = os.path.join(VOICE_DIR, "piper", PIPER_VOICE + ".onnx")
            if os.path.exists(onnx):
                self.piper = PiperVoice.load(onnx)
                with open(onnx + ".json") as f:
                    self.piper_rate = int(json.load(f).get("audio", {}).get("sample_rate", 22050))
        except Exception as e:
            log("piper unavailable:", e)

    def transcribe(self, pcm, quick=False, prompt=True, live=False, preview=False, wake=False):
        # quick (wake checks) and preview (live text while you talk) run on the tiny model with its own lock,
        # so the final transcription never waits behind them.
        fast = (quick or preview) and self.wake_whisper is not None
        model = self.wake_whisper if fast else self.whisper
        if model is None or self.np is None or not pcm:
            return None
        self.used = time.time()
        audio = self.np.frombuffer(pcm, dtype=self.np.int16).astype(self.np.float32) / 32768.0
        peak = float(self.np.max(self.np.abs(audio))) if audio.size else 0.0
        if 0 < peak < 0.5:                                  # quiet mic: bring speech up to a healthy level
            audio *= min(MAX_GAIN, 0.5 / peak)
        with (self._wake_lock if fast else self._lock):
            segs, _ = model.transcribe(
                audio, language="en", beam_size=1 if (quick or live) else 5, vad_filter=False,
                initial_prompt="Hey Friday." if (quick or wake) else (VOCAB if prompt else None),
                condition_on_previous_text=False, without_timestamps=True)
            text = " ".join(s.text.strip() for s in segs).strip()
        if text.lower().strip(" .!?,") in HALLUCINATIONS and len(pcm) < RATE * 2 * 2:
            return ""
        return text

    # ---- the natural voice
    def neural_ready(self):
        if TTS == "piper" or self.np is None or time.time() < self.neural_down_until:
            return False
        if self.neural_ok is None or (not self.neural_ok and time.time() - self.neural_checked > 30):
            self.neural_checked = time.time()
            try:
                import importlib
                importlib.invalidate_caches()          # friday-voice may have just installed it in the background
                import edge_tts  # noqa: F401
                import miniaudio  # noqa: F401
                self.neural_ok = True
            except Exception:
                if self.neural_ok is None:
                    log("natural voice not installed yet (edge-tts, miniaudio); using Piper")
                self.neural_ok = False
        return self.neural_ok

    def heal_neural(self):
        """Microsoft rejects old edge-tts releases (HTTP 403) whenever it rotates its Edge client version, which
        silently drops Friday to the Piper voice for good. Update edge-tts in the background (at most every 6 h)
        and import the fresh copy on the next sentence."""
        stamp = os.path.join(CACHE, "edge-tts-update")
        try:
            if time.time() - os.path.getmtime(stamp) < 6 * 3600:
                return
        except OSError:
            pass
        try:
            open(stamp, "w").close()
        except OSError:
            return

        def go():
            env = dict(os.environ, PATH=os.path.expanduser("~/.local/bin") + ":" + os.environ.get("PATH", ""))
            cmd = (["uv", "pip", "install", "-q", "-U", "--python", sys.executable, "edge-tts"] if shutil.which("uv", path=env["PATH"])
                   else [sys.executable, "-m", "pip", "install", "-q", "-U", "edge-tts"])
            r = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=180)
            if r.returncode == 0:
                for k in [k for k in sys.modules if k == "edge_tts" or k.startswith("edge_tts.")]:
                    del sys.modules[k]
                self.neural_down_until = 0
                log("natural voice: updated edge-tts after a 403; back on the natural voice")
            else:
                log("natural voice: edge-tts update failed:", (r.stderr or r.stdout).strip()[-200:])
        threading.Thread(target=go, daemon=True).start()

    def synth_neural(self, text):
        """Speak text with the neural voice. Returns (s16 mono PCM at 24 kHz, [(seconds, word), …])."""
        import edge_tts
        import miniaudio
        proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy") or None
        comm = edge_tts.Communicate(text, NEURAL_VOICE, rate=NEURAL_RATE, pitch=NEURAL_PITCH, boundary="WordBoundary",
                                    proxy=proxy, connect_timeout=4, receive_timeout=15)
        mp3, bounds = bytearray(), []
        for ch in comm.stream_sync():
            if ch.get("type") == "audio":
                mp3 += ch["data"]
            elif ch.get("type") == "WordBoundary":
                bounds.append((ch["offset"] / 1e7, ch["text"]))
        if not mp3:
            raise RuntimeError("no audio came back")
        dec = miniaudio.decode(bytes(mp3), output_format=miniaudio.SampleFormat.SIGNED16, nchannels=1, sample_rate=NEURAL_HZ)
        return dec.samples.tobytes(), bounds

    @staticmethod
    def align(words, bounds):
        """Match the words we show to the word timings the voice reported ("9:41" may be spoken as "9", "41")."""
        norm = lambda x: re.sub(r"[^a-z0-9]", "", x.lower())
        bs = [(t, norm(w)) for t, w in bounds if norm(w)]
        out, j = [], 0
        for w in words:
            nw, t = norm(w), None
            for k in range(j, min(len(bs), j + 4)):
                nb = bs[k][1]
                if nb == nw or nw.startswith(nb) or nb.startswith(nw) or (nw and nb in nw):
                    t, j = bs[k][0], k + 1
                    while j < len(bs) and bs[j][1] and bs[j][1] in nw and not nw.startswith(bs[j][1]):
                        j += 1                         # the rest of a word spoken in pieces
                    break
            if t is None:
                t = (out[-1] + 0.22) if out else (bs[0][0] if bs else 0.05)
            out.append(max(t, out[-1] if out else 0.0))
        return out

    def resample(self, pcm, src, dst):
        if src == dst or not pcm:
            return pcm
        np = self.np
        a = np.frombuffer(pcm, dtype=np.int16).astype(np.float32)
        n = int(len(a) * dst / src)
        b = np.interp(np.linspace(0, len(a) - 1, n), np.arange(len(a)), a)
        return b.astype(np.int16).tobytes()

    def render(self, sent, rate):
        """One sentence -> (PCM at `rate`, start time of each word, engine). Neural first, Piper if it can't."""
        words = sent.split()
        if self.neural_ready():
            try:
                pcm, bounds = self.synth_neural(sent)
                return self.resample(pcm, NEURAL_HZ, rate), self.align(words, bounds), "neural"
            except Exception as e:
                self.neural_down_until = time.time() + 90
                log("natural voice unavailable (%s); Piper for the next 90 s" % (repr(e)[:160]))
                if "403" in repr(e):
                    self.heal_neural()
        self.load_piper()
        if self.piper is None:
            return b"", [0.0] * len(words), "none"
        fa = self.synth_sentence(sent)
        if fa is not None:
            pcm = (fa * 32767).astype(self.np.int16).tobytes()
            times = self.word_times(fa, words)
        else:
            pcm = b"".join(self.synth(sent))
            dur = len(pcm) / 2 / self.piper_rate
            wts = [len(x) + 2 + (3 if x[-1:] in ",;:" else 0) for x in words]
            tot, acc, times = max(1, sum(wts)), 0, []
            for wt in wts:
                times.append(0.04 + dur * 0.92 * acc / tot)
                acc += wt
        return self.resample(pcm, self.piper_rate, rate), times, "piper"

    def synth_sentence(self, text):
        """One sentence as ONE utterance, so the intonation flows across commas like a person's does
        (synthesizing clause by clause made every comma sound like a full stop). Commas get a slightly
        longer breath by repeating Piper's own pause token. Returns float32 audio in [-1, 1], or None if
        this Piper version can't do it (then the caller uses synth())."""
        v, np = self.piper, self.np
        if v is None or np is None or not hasattr(v, "phoneme_ids_to_audio"):
            return None
        try:
            from piper import SynthesisConfig
            cfg = SynthesisConfig(length_scale=float(os.environ.get("FRIDAY_SPEECH_PACE", "1.0")),
                                  noise_scale=0.6, noise_w_scale=0.85)
            idmap = v.config.phoneme_id_map
            comma = (idmap.get(",") or [None])[0]
            pad = (idmap.get("_") or [0])[0]
            parts = []
            for ph in v.phonemize(text):
                ids = v.phonemes_to_ids(ph)
                if comma is not None and COMMA_HOLD > 0:
                    held = []
                    for x in ids:
                        held.append(x)
                        if x == comma:
                            held += [pad, comma] * COMMA_HOLD
                    ids = held
                r = v.phoneme_ids_to_audio(ids, cfg)
                a = np.asarray(r[0] if isinstance(r, tuple) else r, dtype=np.float32).reshape(-1)
                peak = float(np.max(np.abs(a))) if a.size else 0.0
                if peak > 1e-8:
                    a = a / peak * 0.95                       # same loudness as Piper's own normalising
                parts.append(a)
                parts.append(np.zeros(int(self.piper_rate * 0.12), dtype=np.float32))
            return np.concatenate(parts[:-1]) if parts else None
        except Exception as e:
            log("sentence synthesis unavailable, using the plain path:", repr(e))
            return None

    def word_times(self, audio, words):
        """When each word starts (seconds) in a sentence's audio. Clause boundaries snap to the real pauses
        Piper made at the commas; inside a clause, time is shared out by word length."""
        np, sr = self.np, self.piper_rate
        n = len(words)
        w = int(sr * 0.01)
        if n == 0 or audio is None or len(audio) < w * 3:
            return [0.0] * n
        m = len(audio) // w
        env = np.abs(audio[: m * w]).reshape(m, w).mean(axis=1)
        voiced = env > env.max() * 0.03
        on = np.nonzero(voiced)[0]
        if on.size == 0:
            return [0.0] * n
        vs, ve = int(on[0]), int(on[-1]) + 1
        gaps, st = [], None                                    # silent runs of 60 ms+ inside the sentence
        for i in range(vs, ve):
            if not voiced[i]:
                st = i if st is None else st
            elif st is not None:
                if i - st >= 6:
                    gaps.append((st, i))
                st = None
        breaks = [k for k, wd in enumerate(words[:-1]) if wd[-1:] in ",;:"]
        groups, spans = [words], [(vs, ve)]
        if breaks and len(gaps) >= len(breaks):
            cut = sorted(sorted(gaps, key=lambda g: g[1] - g[0], reverse=True)[: len(breaks)])
            groups, prev = [], 0
            for k in breaks:
                groups.append(words[prev:k + 1])
                prev = k + 1
            groups.append(words[prev:])
            starts = [vs] + [g[1] for g in cut]
            ends = [g[0] for g in cut] + [ve]
            spans = list(zip(starts, ends))
        times = []
        for g, (a, b) in zip(groups, spans):
            wts = [len(x) + 1 for x in g]
            tot, acc = max(1, sum(wts)), 0
            for wt in wts:
                times.append((a + (b - a) * acc / tot) * 0.01)
                acc += wt
        return times

    def synth(self, text):
        """Yield raw s16 mono audio chunks for text (works with piper-tts 1.2 and 1.3+)."""
        v = self.piper
        if v is None:
            return
        if hasattr(v, "synthesize_stream_raw"):           # piper-tts <= 1.2
            for b in v.synthesize_stream_raw(text):
                yield b
        else:                                              # piper-tts >= 1.3
            cfg = None
            try:
                from piper import SynthesisConfig
                cfg = SynthesisConfig(length_scale=float(os.environ.get("FRIDAY_SPEECH_PACE", "1.0")),
                                      noise_scale=0.6, noise_w_scale=0.85)
            except Exception:
                pass
            for ch in (v.synthesize(text, syn_config=cfg) if cfg else v.synthesize(text)):
                yield getattr(ch, "audio_int16_bytes", b"")


# ---------------------------------------------------------------- the assistant's voice loop
class Voice:
    IDLE, LISTEN, SPEAK, MUTED = "idle", "listening", "speaking", "muted"

    def __init__(self, engines, mic):
        self.e = engines
        self.mic = mic
        self.cmds = queue.Queue()
        self.wake_on = WAKE_ON
        self.state = self.MUTED if not WAKE_ON else self.IDLE
        self.ring = collections.deque(maxlen=int(2.6 * RATE / CHUNK))   # last ~2.6 s, for wake verification
        self.noise = 0.002                                                # adaptive noise floor (raw mic level)
        self.wake_rec = None
        self.wake_rec2 = None                   # the same listener, levelled to the room's noise: soft calls it would miss
        self.calm = 0                           # chunks in a row at the noise floor (a pause: start the listeners fresh)
        self.gain = 1.0                         # the gain agc() applied to the last chunk
        self.cmd_rec = None
        self.speaker = None
        self.speak_stop = threading.Event()
        self.say_q = queue.Queue()
        self.speak_beat = 0.0                   # last sign of life from the speaker thread
        self.last_wake = 0.0
        self.last_check = 0.0
        self.rejects = collections.deque(maxlen=8)    # recent false wakes: a video talking? check less often
        self.wake_hold_until = 0.0                    # just sent a request: don't mistake its tail for a new wake
        self.held = []                                # speech that arrived while you were talking: said after
        self.verify_due = None
        self.verify_pre = b""
        self.barge_due = None
        self.barge_result = None
        self.media_until = 0.0
        self.media_on = False
        self.levels = collections.deque(maxlen=60)    # last ~6 s of idle levels, for the noise floor
        self.raw_ring = collections.deque(maxlen=self.ring.maxlen)     # raw level of each chunk in the ring
        self.cand_peak = 0.0
        self.quiet = False                            # verifying a wake word without showing anything yet
        self.peak = 0.02
        self.sound_on = chime(os.path.join(CACHE, "listen-on.wav"), [660, 990])
        self.sound_off = chime(os.path.join(CACHE, "listen-off.wav"), [880, 587])
        self.sound_soft = chime(os.path.join(CACHE, "listen-soft.wav"), [784], dur=0.07, vol=0.11)   # "go on…"

    # ----- automatic gain: quiet mics get lifted so the recognizers can hear you
    def agc(self, chunk, learn=True):
        r = rms(chunk)
        if learn:
            self.peak = max(r, self.peak * 0.996)
        g = min(MAX_GAIN, max(1.0, 0.12 / max(self.peak, 0.004)))
        self.gain = g if g > 1.05 else 1.0
        if g <= 1.05 or self.e.np is None:
            return chunk
        a = self.e.np.frombuffer(chunk, dtype=self.e.np.int16).astype(self.e.np.float32) * g
        self.e.np.clip(a, -32768, 32767, out=a)
        return a.astype(self.e.np.int16).tobytes()

    # ----- recognizers
    def new_wake_rec(self):
        from vosk import KaldiRecognizer
        r = KaldiRecognizer(self.e.vosk_model, RATE, json.dumps(WAKE_PHRASES + ["[unk]"]))
        r.SetWords(True)
        return r

    def new_cmd_rec(self):
        from vosk import KaldiRecognizer
        return KaldiRecognizer(self.e.vosk_model, RATE)

    # ----- commands from the shell
    def stdin_loop(self):
        for line in sys.stdin:
            self.cmds.put(line.rstrip("\n"))
        self.cmds.put("quit")

    def talking(self):
        """You're mid-request (a confirmed listen, not a silent wake check)."""
        return self.state == self.LISTEN and not getattr(self, "pending", False)

    def handle(self, c):
        if c.startswith(("say+ ", "say-end", "say ")) and self.state == self.LISTEN:
            if self.talking():
                self.held.append(c)              # don't talk over you: this waits until you're done
                return
            self.abort_check()                   # an unconfirmed wake check (probably our own echo): drop it
        if c.startswith("listen"):
            if self.talking():
                return                           # already listening: never throw away what you're saying
            if self.state == self.LISTEN:
                self.abort_check()
            self.stop_speaking()
            self.begin_listen(chime_on=True, followup=c.endswith("followup"))
        elif c in ("cancel", "stop"):
            if self.state == self.LISTEN:
                self.state = self.IDLE if self.wake_on else self.MUTED
                emit("cancel")
                self.after_listen()
            self.held = []
            self.stop_speaking()
        elif c == "mute":
            self.stop_speaking()
            self.wake_on = False
            self.state = self.MUTED
            self.mic.stop()
            emit("muted")
        elif c == "unmute":
            self.wake_on = True
            self.state = self.IDLE
            self.mic.start()
            threading.Thread(target=self.e.load_whisper, daemon=True).start()   # the wake check needs it
            emit("ready", wake=True)
        elif c.startswith("say+ "):           # append a sentence to what Friday is saying
            try:
                obj = json.loads(c[5:])
            except Exception:
                obj = c[5:]
            if isinstance(obj, dict):                # {"text": …, "id": n}: the id comes back on the "words" event
                self.say_add(obj.get("text", ""), obj.get("id"))
            else:
                self.say_add(obj)
        elif c == "say-end":                   # that's everything for this answer
            self.say_end()
        elif c.startswith("say "):            # say this, now, instead of anything else
            try:
                text = json.loads(c[4:])
            except Exception:
                text = c[4:]
            self.speak(text)
        elif c == "quit":
            self.stop_speaking()
            self.mic.stop()
            sys.exit(0)

    def abort_check(self):
        """Quietly drop an unconfirmed wake check (nothing was shown for it)."""
        self.listen_id = getattr(self, "listen_id", 0) + 1
        self.state = self.IDLE if self.wake_on else self.MUTED
        self.pending = self.quiet = False
        self.verify_due = None
        self.reset_partials()
        self.after_listen()

    def release_held(self, discard):
        held, self.held = self.held, []
        if not discard:
            for c in held:
                self.cmds.put(c)

    # ----- listening
    def begin_listen(self, chime_on, followup=False, pending=False, quiet=False):
        if not self.mic.start():
            emit("error", msg="No microphone recorder found (install pipewire or pulseaudio-utils).")
            return
        self.state = self.LISTEN
        self.cmd_rec = self.new_cmd_rec()
        self.utt = bytearray()
        self.started = time.time()
        self.no_speech_timeout = 7.0 if followup else NO_SPEECH_TIMEOUT
        self.followup = followup
        self.pending = pending                  # wake not confirmed yet: listen, but quietly
        self.quiet = quiet                      # ...and don't even show the panel until it is
        self.listen_id = getattr(self, "listen_id", 0) + 1
        self.verify = None
        self.verify_due = None
        self.verify_retried = False
        self.voiced = 0.0
        self.heard_at = None
        self.last_voice = None
        self.spec = None                        # a transcription started early, in the pause after you spoke
        self.reset_partials()
        if chime_on and not quiet:
            play(self.sound_soft if followup else self.sound_on)
        if not quiet:
            emit("prewake" if pending else "wake")
        # Whisper loads when you actually talk to Friday (it's already loaded while the wake word is on).
        if not quiet:
            threading.Thread(target=self.e.load_whisper, daemon=True).start()

    def after_listen(self):
        self.cmd_rec = None
        self.reset_wake()
        self.ring.clear()
        self.raw_ring.clear()
        if not self.wake_on or self.state == self.MUTED:
            self.mic.stop()             # wake word off: the mic is fully released between requests

    def on_listen_chunk(self, chunk, raw):
        now = time.time()
        # still confirming the wake word in the background?
        if self.pending:
            if self.verify is None and self.verify_due is not None and now >= self.verify_due:
                self.verify_due = None
                audio = self.verify_pre + bytes(self.utt)
                threading.Thread(target=self._verify, args=(audio, self.listen_id), daemon=True).start()
            if self.verify is not None:
                ok, heard = self.verify
                if ok:
                    self.pending = False
                    self.last_wake = now
                    log("wake confirmed: %s (level %.4f, %.2fs after the word)" % (said(heard), self.cand_peak, now - self.started))
                    if self.quiet:
                        self.quiet = False
                        play(self.sound_on)
                    emit("wake")
                    if self.partial and self.clean(self.partial):
                        emit("partial", text=self.clean(self.partial))
                elif not getattr(self, "verify_retried", False) and re.fullmatch(r"\W*(hey|hi|okay|ok|hay)?\W*", heard or "", re.I):
                    # Caught on "Hey…" before "Friday" was even said: look again with a little more audio.
                    self.verify_retried = True
                    self.verify = None
                    self.verify_due = now + 0.5
                    debug("wake check heard only %s; checking again with more audio" % said(heard))
                else:
                    self.rejects.append(now)
                    log("wake rejected (heard %s, level %.4f%s)" % (said(heard), self.cand_peak, ", quiet" if self.quiet else ""))
                    self.state = self.IDLE if self.wake_on else self.MUTED
                    if not self.quiet:                   # nothing was shown for a quiet check: nothing to undo
                        emit("cancel", reason="false wake")
                    self.quiet = False
                    self.reset_partials()
                    self.after_listen()
                    return
            elif now - self.started > VERIFY_TIMEOUT:   # verification hung: give up quietly
                self.verify = (False, "(timeout)")
        self.utt += chunk
        # Loudness is judged on the raw mic signal: the automatic gain moves around (Friday's own voice
        # pushes it down), so gated levels after it made follow-ups miss you.
        level = raw
        if len(self.levels) < 10:
            self.levels.append(raw)                  # no idle history yet (wake word off): learn the room here
            self.noise = sorted(self.levels)[len(self.levels) // 5]
        if not self.quiet:
            emit("level", v=round(min(1.0, level / max(self.noise * 8, 0.004)), 3))
        speech_floor = max(self.noise * 2.5, 0.002)
        loud = level > speech_floor
        if loud:
            self.last_voice = now
            if now - self.started > 0.4:            # skip the tail of "…Friday" itself
                self.voiced += CHUNK / RATE
        # live words: finished Vosk segments + the one in progress
        if self.cmd_rec.AcceptWaveform(bytes(chunk)):
            seg = json.loads(self.cmd_rec.Result()).get("text", "")
            if seg:
                self.said = (self.said + " " + seg).strip()
            cur = self.said
        else:
            cur = (self.said + " " + json.loads(self.cmd_rec.PartialResult()).get("partial", "")).strip()
        if cur and cur != self.partial:
            self.partial = cur
            if self.clean(cur) and (loud or not self.followup):
                self.last_voice = now               # new words are proof you're still talking
            if not self.pending and not self.roll_text:
                emit("partial", text=self.clean(cur))
        # every ~1.2 s, Whisper re-reads what you've said so far; its text replaces Vosk's rough guess
        if (not self.pending and not self.rolling and self.heard_at is not None and self.e.whisper is not None
                and now - self.last_roll > 1.2 and len(self.utt) > RATE * 2
                and now - (self.last_voice or now) < 0.25):   # in a pause the final transcription gets the CPU instead
            self.rolling, self.last_roll = True, now
            threading.Thread(target=self._roll, args=(bytes(self.utt), self.listen_id), daemon=True).start()
        # "you're talking": real words from Vosk, or at least ~0.6 s of voice at a real speaking level
        if self.heard_at is None and self.last_voice and now - self.last_voice < 0.5 and (self.clean(cur) or self.voiced >= 0.6):
            self.heard_at = now
        if self.pending:
            return                                  # never end or send before the wake word is confirmed
        # end of request?
        if self.heard_at is None and now - self.started > self.no_speech_timeout:
            self.state = self.IDLE if self.wake_on else self.MUTED
            log("listening ended: no speech%s" % (" (follow-up)" if self.followup else ""))
            emit("cancel", reason="no speech", followup=self.followup)
            play(self.sound_off)
            self.reset_partials()
            self.after_listen()
            self.release_held(discard=False)      # you didn't say anything after all: finish the old answer
            return
        quiet_for = now - (self.last_voice or now)
        # a pause after "and…", "um…", "the…" means you're still thinking, not done: give it longer
        last = (cur.split() or [""])[-1].lower()
        need = SILENCE_END + (0.9 if last in TRAILING else 0.0)
        if (self.heard_at is not None and quiet_for >= need) or now - self.started > MAX_UTTERANCE:
            self.finish()
            return
        # Most pauses are the end. Start the final transcription 0.3 s into one instead of after the full wait:
        # if you carry on talking it's simply thrown away, if not the text is (nearly) ready when the wait ends.
        if (self.heard_at is not None and quiet_for >= 0.3 and self.e.whisper is not None
                and (self.spec is None or (self.spec["mark"] != self.last_voice and self.spec["done"].is_set()))):
            spec = {"mark": self.last_voice, "words": self.clean(cur), "lid": self.listen_id, "text": None,
                    "done": threading.Event()}
            self.spec = spec
            threading.Thread(target=self._spec, args=(spec, bytes(self.utt)), daemon=True).start()

    def reset_partials(self):
        self.partial = ""
        self.said = ""
        self.roll_text = ""
        self.rolling = False
        self.last_roll = time.time()

    def _roll(self, pcm, lid):
        try:
            t = self.clean(self.e.transcribe(pcm, live=True, preview=True) or "")
        except Exception:
            t = ""
        if lid == self.listen_id and self.state == self.LISTEN and t:
            self.roll_text = t
            emit("partial", text=t + " …", accurate=True)
        self.rolling = False

    def _spec(self, spec, pcm):
        try:
            spec["text"] = self.e.transcribe(pcm)
        except Exception:
            spec["text"] = None
        spec["done"].set()

    def finish(self):
        play(self.sound_off)
        emit("transcribing")
        t_end = time.time()
        # still good if nothing was said since it started: no new voice at all, or only a noise blip (same words)
        spec = self.spec if (self.spec and self.spec["lid"] == self.listen_id and (
            self.spec["mark"] == self.last_voice or self.spec["words"] == self.clean(self.partial))) else None
        self.spec = None
        self.wake_hold_until = t_end + 1.5
        pcm = bytes(self.utt)
        fallback = self.partial
        self.reset_partials()
        self.state = self.IDLE if self.wake_on else self.MUTED
        self.after_listen()
        text = None
        if self.e.whisper is None:
            self.e.load_whisper()
        if spec is not None and spec["done"].wait(4.0) and spec["text"]:
            text = spec["text"]                     # started in the pause and nothing was said since: use it
        else:
            try:
                text = self.e.transcribe(pcm)
            except Exception as e:
                log("whisper failed:", e)
        debug("final transcribed in %.2fs%s" % (time.time() - t_end, " (started early)" if spec is not None else ""))
        self.wake_hold_until = time.time() + 1.0   # the tail of your request (and our chime) isn't a new "Hey Friday"
        text = self.clean(text if text else fallback)
        self.release_held(discard=bool(text))      # you said something new: the old answer's speech is stale
        if text:
            log("heard: %s" % said(text))
            emit("final", text=text)
        else:
            log("request dropped: nothing intelligible (vosk had %s)" % said(fallback))
            emit("cancel", reason="didn't catch that")

    @staticmethod
    def clean(t):
        t = (t or "").strip()
        t = LEADING_WAKE_RE.sub("", t).strip()
        if t and t[0].islower():
            t = t[0].upper() + t[1:]
        return t

    # ----- wake word
    def reset_wake(self):
        # New recognizers, not Reset(): Reset() keeps Vosk's internal adaptation, which drifts over minutes of
        # room noise and talk until "Friday" stops registering. In tests the same 24 calls scored 11/24 or
        # 23/24 depending only on what had played before them; fresh ones score the same every time (~0.2 ms each).
        self.wake_rec = self.new_wake_rec()
        self.wake_rec2 = self.new_wake_rec()

    def on_idle_chunk(self, chunk, raw):
        self.ring.append(chunk)
        self.raw_ring.append(raw)
        # noise floor = the quiet moments, not the average (a video or your own talking shouldn't raise it)
        self.levels.append(raw)
        if len(self.levels) >= 10:
            self.noise = sorted(self.levels)[len(self.levels) // 5]
        if self.wake_rec is None or self.wake_rec2 is None:
            self.reset_wake()
        # A pause (0.6 s at the noise floor) ends whatever was being said: start the listeners fresh for the next thing.
        self.calm = self.calm + 1 if raw < self.noise * 2.0 else 0
        if self.calm == 6:
            self.reset_wake()
        # Two listeners. The first hears the auto-gained mic, which a loud moment (Friday talking, music, a cough)
        # turns down for a while. The second is levelled to the room's noise floor instead, so a soft "hey Friday"
        # right after something loud still comes through. Together: 23/24 test calls vs 19/24 for the first alone.
        loud = chunk
        if self.e.np is not None:
            want = min(MAX_GAIN, max(1.0, 0.02 / max(self.noise, 1e-4)))
            k = want / self.gain
            if abs(k - 1.0) > 0.05:
                a = self.e.np.frombuffer(chunk, dtype=self.e.np.int16).astype(self.e.np.float32) * k
                self.e.np.clip(a, -32768, 32767, out=a)
                loud = a.astype(self.e.np.int16).tobytes()
        hit, strong = False, False
        for rec, data in ((self.wake_rec, bytes(chunk)), (self.wake_rec2, loud)):
            if rec.AcceptWaveform(data):
                res = json.loads(rec.Result())
                txt = res.get("text", "")
                confs = [w.get("conf", 0) for w in res.get("result", []) if w.get("word") == "friday"]
                if txt and txt != "[unk]":
                    debug("vosk final:", repr(txt), "conf", confs)
                if confs and any(p in txt for p in WAKE_PHRASES):
                    hit = True
                    strong = strong or max(confs) >= 0.85 or txt.strip().count(" ") >= 1
            else:
                p = json.loads(rec.PartialResult()).get("partial", "")
                if any(ph in p for ph in WAKE_PHRASES):
                    hit = True
                    strong = strong or any(ph in p for ph in WAKE_PHRASES[:3])     # "hey/okay/hi friday", not just "friday"
        now = time.time()
        if not hit or now - self.last_wake < 2.0 or now - self.last_check < 1.0:
            return
        # Each check runs Whisper, which is the expensive part. When something keeps sounding like "Friday"
        # (a video, a call, music), only clear "hey Friday"s are checked, and less often.
        if now < self.wake_hold_until:
            self.reset_wake()
            return
        recent = [t for t in self.rejects if now - t < 90]
        if SENSITIVITY == "low" and not strong:
            self.reset_wake()
            return
        # With a video/music playing or after a few false wakes, a plain "Friday" still gets checked (the check is
        # cheap now, ~0.5 s on the tiny model), but strictly: Whisper must hear "hey/okay/hi Friday".
        # (Dropping these made real calls vanish whenever YouTube was on: Vosk often reports "friday" first.)
        self.verify_strict = (len(recent) >= (4 if SENSITIVITY == "high" else 2) or self.media_playing(now)) and not strong
        if len(recent) >= 4 and now - self.last_check < 4.0:
            return
        self.reset_wake()
        self.last_check = now
        if self.e.whisper is None:
            return                                  # still warming up: never wake on a guess
        pre = b"".join(list(self.ring)[-20:])
        # Every candidate is checked by Whisper *before* anything shows: no panel, no chime, until it's
        # confirmed it was really you calling Friday. (Showing first and hiding on a miss made the panel
        # flash on videos and random talk.) Audio keeps buffering meanwhile, so "Friday, open Chrome" in
        # one breath still works.
        self.cand_peak = max(list(self.raw_ring)[-15:] or [raw])
        debug("candidate: strong=%s%s level %.4f noise %.4f -> checking" % (
            strong, " (strict: media/false wakes)" if self.verify_strict else "", self.cand_peak, self.noise))
        self.begin_listen(chime_on=True, pending=True, quiet=True)
        # check a moment later, with the audio after the word too: a "Hey Fri-" cut short was the main reason
        # real wakes were heard as just "Hey."
        self.verify_pre = pre
        self.verify_due = now + VERIFY_AFTER

    def on_speak_chunk(self, chunk):
        """While Friday talks: a strict "Hey Friday" (checked by Whisper) stops it and listens to you."""
        now = time.time()
        self.ring.append(chunk)
        if self.barge_result is not None:
            ok, heard = self.barge_result
            self.barge_result = None
            if ok:
                log("barge-in: %s" % said(heard))
                self.stop_speaking()
                self.held = []
                self.begin_listen(chime_on=True)
                self.last_wake = now
            return
        if self.barge_due is not None:
            if now >= self.barge_due:
                self.barge_due = None
                audio = b"".join(list(self.ring)[-26:])
                threading.Thread(target=self._barge_verify, args=(audio,), daemon=True).start()
            return
        if self.wake_rec is None:
            self.wake_rec = self.new_wake_rec()
        if self.wake_rec.AcceptWaveform(bytes(chunk)):
            txt = json.loads(self.wake_rec.Result()).get("text", "")
        else:
            txt = json.loads(self.wake_rec.PartialResult()).get("partial", "")
        if any(ph in txt for ph in WAKE_PHRASES[:3]) and now - self.last_check > 2.0:   # "hey/okay/hi friday" only
            self.wake_rec = self.new_wake_rec()
            self.last_check = now
            self.barge_due = now + VERIFY_AFTER

    def _barge_verify(self, audio):
        try:
            heard = self.e.transcribe(audio, quick=True) or ""
        except Exception:
            heard = ""
        self.barge_result = (bool(WAKE_RE.search(heard)), heard)

    def media_playing(self, now):
        """Is something playing right now (video, music)? Asked at most every 10 s."""
        if now > self.media_until:
            self.media_until = now + 10
            try:
                r = subprocess.run(["playerctl", "-a", "status"], capture_output=True, text=True, timeout=1)
                self.media_on = "Playing" in r.stdout
            except Exception:
                self.media_on = False
        return self.media_on

    def _verify(self, audio, lid):
        try:
            heard = self.e.transcribe(audio, quick=True) or ""
        except Exception as e:
            heard = "(error %s)" % e
        strict = getattr(self, "verify_strict", False)

        def passes(h):
            h = h.strip()
            if WAKE_RE.search(h):
                return True
            if not strict:
                return bool(ADDRESS_RE.search(h) or LEAD_WAKE_RE.search(h))
            # strict (music/video on): a misheard "hey/hi" ("I'm Friday", "A Friday") still counts when it opens
            # a short utterance — a video line rarely starts that way — but a bare "Friday" doesn't
            m = LEAD_WAKE_RE.search(h)
            return bool(m and m.group(2) and m.group(2).lower() in STRICT_LEADS and len(h.split()) <= 5)
        ok = passes(heard)
        if not ok and self.e.whisper is not None and lid == self.listen_id:
            # second opinion from the bigger model (~1 s): the tiny one mishears ~1 in 7 real calls
            # ("Okay Friday" -> "What is Friday?"), and a missed call is worse than a short wait
            try:
                again = self.e.transcribe(audio, live=True, wake=True) or ""
            except Exception:
                again = ""
            if passes(again):
                debug("wake check: tiny heard %s, base heard %s" % (said(heard), said(again)))
                ok, heard = True, again
        if not ok and not strict and SENSITIVITY == "high" and NEAR_WAKE_RE.search(heard):
            ok = True                              # "Hey, Fri…", "hey Freddy": close enough when you asked for eager
        if lid == self.listen_id:                  # a late answer about an older check must not decide this one
            self.verify = (ok, heard)

    # ----- speaking: a stream of sentences, spoken as they arrive (Friday starts talking while it's still thinking)
    _END = object()

    def say_open(self):
        """Start (or keep) an utterance that sentences can be appended to."""
        if not SPEAK_ON:
            return False
        if not self.e.neural_ready():
            self.e.load_piper()
            if self.e.piper is None:
                log("can't speak: no natural voice and Piper isn't loaded")
                return False
        if self.speaker and self.speaker.is_alive():
            stuck = time.time() - self.speak_beat > 60
            if not self.speak_stop.is_set() and not stuck:
                return True
            # An old utterance that was told to stop (or went silent) and never finished would swallow every
            # later answer. Abandon it: it keeps its own queue and stop flag, so it can't touch the new one.
            log("speaker thread was stuck; starting a fresh one")
            self.speak_stop.set()
            p = getattr(self, "speak_proc", None)
            if p and p.poll() is None:
                p.kill()
            self.speaker = None
        self.speak_stop = threading.Event()
        self.say_q = queue.Queue()
        self.speak_beat = time.time()
        self.speaker = threading.Thread(target=self._speak_stream, args=(self.say_q, self.speak_stop), daemon=True)
        self.speaker.start()
        return True

    def say_add(self, text, tag=None):
        text = (text or "").strip()
        if text and self.say_open():
            self.say_q.put((text, tag))

    def say_end(self):
        if self.speaker and self.speaker.is_alive():
            self.say_q.put(self._END)

    def speak(self, text):                      # one-shot: replace whatever is being said
        self.stop_speaking()
        self.say_add(text)
        self.say_end()

    def _speak_stream(self, q, stop):
        me = threading.current_thread()
        rate = NEURAL_HZ if self.e.neural_ready() else self.e.piper_rate
        cmd = raw_player(rate)
        if not cmd:
            log("can't speak: no raw audio player (install libpulse for pacat, or alsa-utils for aplay)")
            emit("speaking", on=False)
            return
        p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=None)   # errors -> voice.log
        log("speaking via %s" % cmd[0])
        self.speak_proc = p
        if self.state != self.LISTEN:
            self.state = self.SPEAK
        emit("speaking", on=True)
        idx, written, t0, waited = 0, 0, None, 0.0
        restarts = 0
        timers = []
        import concurrent.futures
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=2)   # the next sentence is ready before this one ends
        try:
            while not stop.is_set():
                self.speak_beat = time.time()
                try:
                    item = q.get(timeout=0.1)
                except queue.Empty:
                    waited += 0.1
                    if waited > 45:                 # the brain went quiet: don't hold the mic hostage
                        break
                    continue
                waited = 0.0
                if item is self._END:
                    break
                item, tag = item if isinstance(item, tuple) else (item, None)
                # One whole answer at a time, sentence by sentence (each one a single natural utterance), the next
                # sentences prepared while this one plays, and every word lit up the moment you hear it.
                text = speechify(item)
                sentences = [x.strip() for x in re.split(r"(?<=[.!?…])\s+", text) if x.strip()]
                emit("words", words=[w for x in sentences for w in x.split()], base=idx, id=tag)
                jobs = [pool.submit(self.e.render, x, rate) for x in sentences]
                for si, job in enumerate(jobs):
                    if stop.is_set():
                        break
                    audio, times, engine = job.result(timeout=40)
                    self.speak_beat = time.time()
                    now = time.time()
                    if t0 is not None and now > t0 + written / rate:
                        t0 = now - written / rate   # playback ran dry while we waited: re-align the clock
                    if t0 is None:
                        t0 = now
                    at = max(0.0, t0 + written / rate - now)
                    for tt in times:
                        tm = threading.Timer(at + tt, emit, args=("word",), kwargs={"i": idx})
                        tm.daemon = True
                        tm.start()
                        timers.append(tm)
                        idx += 1
                    if engine == "neural":
                        pause = PAUSE_NEURAL
                    else:
                        pause = PAUSE_SENTENCE if si < len(sentences) - 1 else 0.18
                    audio += b"\x00\x00" * int(rate * pause)
                    step = rate // 5 * 2            # write in 200 ms slices so "stop" is instant
                    for k in range(0, len(audio), step):
                        if stop.is_set():
                            break
                        try:
                            p.stdin.write(audio[k:k + step])
                            p.stdin.flush()
                        except (BrokenPipeError, OSError) as e:
                            if stop.is_set() or restarts >= 2:
                                raise
                            # the audio server dropped us (PipeWire restarting, a device switch): reconnect and carry on
                            restarts += 1
                            log("speech output dropped (%s); reconnecting" % e)
                            p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=None)
                            self.speak_proc = p
                            p.stdin.write(audio[k:k + step])
                            p.stdin.flush()
                        self.speak_beat = time.time()
                    written += len(audio) // 2
            p.stdin.close()
            # wait until the last word has actually been heard (the player may exit before its buffer drains)
            end_at = (t0 or time.time()) + written / rate + 0.15
            while not stop.is_set() and (p.poll() is None or time.time() < end_at):
                time.sleep(0.05)
        except (BrokenPipeError, OSError, ValueError) as e:
            log("speech output stopped:", e)
        except Exception as e:
            log("speech failed:", repr(e))
        finally:
            for tm in timers:
                tm.cancel()
            pool.shutdown(wait=False, cancel_futures=True)
            if p.poll() is None:
                p.terminate()
            if self.speaker is me:      # an abandoned thread must not reset the new one's state
                if self.state == self.SPEAK:
                    self.state = self.IDLE if self.wake_on else self.MUTED
                self.mic.drain()                    # don't hear ourselves
                self.ring.clear()
                self.raw_ring.clear()
                self.barge_due = self.barge_result = None
                self.reset_wake()
                emit("speaking", on=False)

    def stop_speaking(self):
        if self.speaker and self.speaker.is_alive():
            self.speak_stop.set()
            p = getattr(self, "speak_proc", None)
            if p and p.poll() is None:
                p.terminate()
            self.speaker.join(timeout=1.0)
            if self.speaker.is_alive():
                log("speaker thread didn't stop; abandoning it")
                emit("speaking", on=False)
                self.speaker = None

    # ----- main loop
    def run(self):
        threading.Thread(target=self.stdin_loop, daemon=True).start()
        if self.state == self.IDLE:
            if not self.mic.start():
                emit("unavailable", reason="No microphone recorder found (install pipewire or pulseaudio-utils).")
                return
            emit("ready", wake=True)
        else:
            emit("muted")
        # The wake word needs Whisper ready to check you; with it off, nothing loads until you talk to Friday.
        if self.wake_on:
            threading.Thread(target=self.e.load_whisper, daemon=True).start()
        last_tidy = time.time()
        while True:
            try:
                while True:
                    self.handle(self.cmds.get_nowait())
            except queue.Empty:
                pass
            if time.time() - last_tidy > 30:
                last_tidy = time.time()
                if self.state in (self.IDLE, self.MUTED) and not (self.speaker and self.speaker.is_alive()):
                    self.e.unload_idle(keep_whisper=self.wake_on)
            if self.state in (self.MUTED,) and self.cmd_rec is None:
                time.sleep(0.25)
                continue
            chunk = self.mic.read(0.15)
            if chunk is None:
                continue
            if self.state == self.SPEAK:
                if BARGE_IN and self.wake_on and self.e.whisper is not None:
                    self.on_speak_chunk(chunk)      # only a clear "Hey Friday" from you can cut in
                continue                    # otherwise drop audio so Friday doesn't wake itself
            raw = rms(chunk)
            # the start of a listen is mostly our own chime: don't let it teach the gain control
            chunk = self.agc(chunk, learn=not (self.state == self.LISTEN and time.time() - self.started < 0.3))
            if self.state == self.LISTEN:
                self.on_listen_chunk(chunk, raw)
            elif self.state == self.IDLE:
                self.on_idle_chunk(chunk, raw)


# ---------------------------------------------------------------- one-shot test: record, transcribe, say it back
def selftest():
    e = Engines()
    ok = e.load_core()
    print("vosk model:", "ok" if ok else "MISSING")
    e.load_whisper()
    print("whisper:", "ok (%s)" % STT_MODEL if e.whisper else "MISSING")
    e.load_piper()
    print("piper voice:", "ok (%s)" % PIPER_VOICE if e.piper else "MISSING")
    if e.np is not None and e.neural_ready():
        try:
            t = time.time()
            pcm, _ = e.synth_neural("Testing.")
            print("natural voice: ok (%s, %.1fs to first audio)" % (NEURAL_VOICE, time.time() - t))
        except Exception as ex:
            print("natural voice: unreachable (%s); Piper will be used" % repr(ex)[:120])
    else:
        print("natural voice:", "off (FRIDAY_TTS=piper)" if TTS == "piper" else "not installed (re-run friday-voice-setup)")
    m = Mic()
    if not m.start():
        print("microphone: no recorder (pw-record/parecord) found")
        return 1
    print("\nSay something for 5 seconds…")
    pcm, t0 = bytearray(), time.time()
    while time.time() - t0 < 5:
        c = m.read(0.3)
        if c:
            pcm += c
    m.stop()
    peak = max((rms(bytes(pcm[i:i + CHUNK * 2])) for i in range(0, len(pcm), CHUNK * 2)), default=0)
    vol = subprocess.run(["wpctl", "get-volume", "@DEFAULT_AUDIO_SOURCE@"], capture_output=True, text=True).stdout.strip() if shutil.which("wpctl") else "?"
    print("input level peak: %.3f %s   (mic volume: %s)" % (peak, "quiet: Friday boosts it in software" if peak < 0.05 else "", vol))
    t = time.time()
    text = e.transcribe(bytes(pcm))
    print("heard: %r  (%.2fs)" % (text, time.time() - t))
    if text and e.piper:
        v = Voice(e, m)
        v.speak("You said: " + text)
        v.speaker.join()
    return 0


def waketest():
    """Run the real wake loop for 45 s and show what it hears. Say "Hey Friday" a few times."""
    global DEBUG, emit
    DEBUG = True
    e = Engines()
    if not e.load_core():
        print("vosk model missing: run friday-voice-setup")
        return 1
    e.load_whisper()
    mic = Mic()
    if not mic.start():
        print("no recorder (pw-record/parecord)")
        return 1
    v = Voice(e, mic)
    v.state = v.IDLE
    shown = {"t": 0}

    def show(ev, **kw):
        if ev == "level":
            return
        print("\n  →", ev, kw if kw else "", flush=True)
        if ev == "wake":
            print("    (now say a request, e.g. 'what time is it')", flush=True)
    emit = show
    print("Listening for 45 s. Say \"Hey Friday\" a few times, at normal volume.\n")
    t0 = time.time()
    while time.time() - t0 < 45:
        c = mic.read(0.2)
        if c is None:
            continue
        raw = rms(c)
        c = v.agc(c)
        if time.time() - shown["t"] > 0.25:
            bar = "█" * int(min(40, rms(c) * 200))
            sys.stdout.write("\r  mic %.3f  gain x%.1f  %-40s" % (raw, min(MAX_GAIN, max(1.0, 0.12 / max(v.peak, 0.004))), bar))
            sys.stdout.flush()
            shown["t"] = time.time()
        if v.state == v.LISTEN:
            v.on_listen_chunk(c, raw)
        elif v.state == v.IDLE:
            v.on_idle_chunk(c, raw)
    mic.stop()
    print("\ndone")
    return 0


def main():
    emit("hello", v=5, pid=os.getpid())
    if "--test" in sys.argv:
        sys.exit(selftest())
    if "--wake-test" in sys.argv:
        sys.exit(waketest())
    e = Engines()
    if not e.load_core():
        emit("unavailable", reason="Voice isn't set up yet. Run friday-voice-setup.")
        # stay alive quietly so the shell doesn't restart-loop us
        for line in sys.stdin:
            if line.strip() == "quit":
                break
        return
    Voice(e, Mic()).run()


if __name__ == "__main__":
    main()
