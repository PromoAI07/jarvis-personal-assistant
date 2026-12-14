"""Voice recognition: is the Architect talking, or somebody else?

Every stretch of speech the mic hears is turned into a 256-number voiceprint
by a small offline model (WeSpeaker ResNet34, models/speaker/*.onnx, run on
CPU with onnxruntime) and compared with the Architect's stored voiceprint.
Voices that are not his get a gender from their pitch when it is clear, or a
name if JARVIS was told who they are ("remember her voice as Sarah"). When
the pitch is not clear JARVIS stays neutral: no sir, no madam, and no guessing
at anybody's age.

JARVIS only hears about it when the speaker CHANGES: a short [VOICE ID] note
is slipped into the live Gemini session. It may ONLY go out while somebody is
talking or within a moment of them stopping. Tested on the real Live model
(2026-11-06): during speech the note joins that turn and the reply is right;
sent while nobody is talking, the model answers the note ("Understood, Ariel")
or reads it aloud.

Voiceprints live in memory/voiceprints.json, kept as two running sums: "sum"
from recordings and "mic_sum" from the live mic, because the same person
scores far lower across two different microphones.
CLI:  python -m actions.voice_id enroll <file.wav>    (adds to his file print)
      python -m actions.voice_id enroll-mic [secs]    (records him on the live mic)
      python -m actions.voice_id score  <file.wav>    (who does this sound like)
"""
from __future__ import annotations

import json
import os
import queue
import sys
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path

import numpy as np


def _base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent.parent


BASE_DIR    = _base_dir()
MODEL_PATH  = BASE_DIR / "models" / "speaker" / "voxceleb_resnet34_LM.onnx"
PRINTS_PATH = BASE_DIR / "memory" / "voiceprints.json"

SR = 16000

# Cosine similarity between voiceprints. Two sets of limits:
#   MIC: he has trained on the live mic, so he and the print share a channel
#        (held-out speech 0.54-0.70, other people about 0).
#   ANY: only a recording from another mic exists. Real session 2026-11-06:
#        he scored 0.35-0.52 over 2.5 s and 0.23-0.46 over 1 s, other people
#        -0.09 to 0.19 and -0.14 to 0.13. The old limits left him "unsure",
#        which changes nothing, so once a stranger spoke he stayed a stranger.
ARCH_MATCH_MIC, OTHER_BELOW_MIC = 0.45, 0.28   # 2.5 s of speech
EARLY_ARCH_MIC, EARLY_OTHER_MIC = 0.48, 0.22   # short phrase
ARCH_MATCH_ANY, OTHER_BELOW_ANY = 0.33, 0.21
EARLY_ARCH_ANY, EARLY_OTHER_ANY = 0.36, 0.14
MIC_PRINT_MIN = 5      # samples before the live-mic print counts as trained
GUEST_MATCH   = 0.45   # a remembered guest
ADAPT_MIN     = 0.60   # utterances this sure of being him refine his print
SAME_GUEST    = 0.70   # a "new" guest this close is someone already saved

SECOND_S      = 2.5    # main look, while they are still talking
RECHECK_S     = 4.0    # long speech: look again, it may be someone else now
CHECK_WINDOW  = 4.0    # seconds of the latest speech used for a decision
PRE_END_S     = 0.2    # short phrase: decide this soon after it stops...
PRE_END_MIN   = 1.0    # ...if it had at least this much speech
END_SILENCE_S = 0.7    # utterance is over
ECHO_GUARD_S  = 0.6    # ignore the mic right after JARVIS stops talking
ENROLL_TARGET = 15.0   # seconds of his speech to capture
ENROLL_MAX_S  = 45.0
_NOTE_TAIL = (" (Private note, not words anyone said. Never read it out and never "
              "reply to it on its own.)")

# Pitch. Men talk at about 85-155 Hz, women about 165-255 Hz, but a man raising
# his voice climbs well past 170, so "woman" asks for more than the textbook
# line. Between the two lines JARVIS stays neutral on purpose.
F0_MIN, F0_MAX  = 70.0, 330.0
MALE_MAX_F0     = 150.0
FEMALE_MIN_F0   = 180.0
GENDER_F0_LIMIT = 300.0    # above this it is a measuring error or a shout
MIN_VOICED      = 12       # 20 ms frames of clear pitch needed for any reading


# ── C++ runtime ───────────────────────────────────────────────────────

def _file_version(path: str) -> tuple:
    try:
        import win32api
        info = win32api.GetFileVersionInfo(path, "\\")
        ms, ls = info["FileVersionMS"], info["FileVersionLS"]
        return (ms >> 16, ms & 0xFFFF, ls >> 16, ls & 0xFFFF)
    except Exception:
        return (0,)


def preload_msvc_runtime() -> None:
    """onnxruntime (and torch) need msvcp140.dll >= 14.38. This PC's
    System32 copy is 14.27 (an old installer overwrote it), which makes both
    fail with 'DLL initialization routine failed'. Load the newer copy that
    ships with PyQt6 first: later by-name loads then reuse it. Must run
    before anything else binds the old one, so main.py calls it first."""
    if sys.platform != "win32":
        return
    sys32 = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "System32", "msvcp140.dll")
    if _file_version(sys32) >= (14, 38):
        return
    try:
        import importlib.util
        spec = importlib.util.find_spec("PyQt6")
        if not spec or not spec.submodule_search_locations:
            return
        qt_bin = Path(list(spec.submodule_search_locations)[0]) / "Qt6" / "bin"
        if _file_version(str(qt_bin / "msvcp140.dll")) < (14, 38):
            return
        import ctypes
        for name in ("msvcp140.dll", "msvcp140_1.dll", "msvcp140_2.dll"):
            p = qt_bin / name
            if p.exists():
                ctypes.WinDLL(str(p))
    except Exception:
        pass


# ── Features: Kaldi-style 80-band log-mel fbank (what the model expects) ──

_N_FFT, _WIN, _HOP = 512, 400, 160


def _mel(f):
    return 1127.0 * np.log(1.0 + f / 700.0)


def _mel_banks(n_mels: int = 80, low: float = 20.0) -> np.ndarray:
    high = SR / 2
    bin_w = SR / _N_FFT
    m_lo, m_hi = _mel(low), _mel(high)
    delta = (m_hi - m_lo) / (n_mels + 1)
    left = m_lo + np.arange(n_mels)[:, None] * delta
    center, right = left + delta, left + 2 * delta
    mel_f = _mel(bin_w * np.arange(_N_FFT // 2))[None, :]
    banks = np.maximum(0.0, np.minimum((mel_f - left) / (center - left),
                                       (right - mel_f) / (right - center)))
    return np.pad(banks, ((0, 0), (0, 1)))   # (80, 257)


_BANKS  = _mel_banks()
_WINDOW = np.hamming(_WIN)


def fbank(audio: np.ndarray) -> np.ndarray:
    """audio: float in [-1, 1] at 16 kHz -> (frames, 80), mean-normalised."""
    x = audio.astype(np.float64) * 32768.0
    if len(x) < _WIN:
        x = np.pad(x, (0, _WIN - len(x)))
    n = 1 + (len(x) - _WIN) // _HOP
    frames = np.lib.stride_tricks.sliding_window_view(x, _WIN)[::_HOP][:n].copy()
    frames -= frames.mean(axis=1, keepdims=True)
    pre = frames.copy()
    pre[:, 1:] -= 0.97 * frames[:, :-1]
    pre[:, 0] -= 0.97 * frames[:, 0]
    power = np.abs(np.fft.rfft(pre * _WINDOW, _N_FFT)) ** 2
    feats = np.log(np.maximum(power @ _BANKS.T, np.finfo(np.float32).eps))
    return (feats - feats.mean(axis=0)).astype(np.float32)


_PITCH_BAND = None


def median_f0(audio: np.ndarray) -> float | None:
    """Median pitch (Hz) of the clearly voiced frames, or None. YIN (de Cheveigne
    & Kawahara 2002): take the FIRST deep dip of the difference function, not
    the biggest peak. The old autocorrelation version read room rumble as
    400 Hz (the edge of its search range) and doubled men into the female
    range, which is how the Architect got called madam. The band filter drops
    the fundamental of low voices on purpose: the harmonics carry the same
    period, and it takes mains hum and rumble out with it."""
    global _PITCH_BAND
    frame, hop = 800, 320          # 50 ms window, 20 ms hop
    tau_min, tau_max = int(SR / F0_MAX), int(SR / F0_MIN)
    width = tau_max + 1
    if len(audio) < frame + width + hop:
        return None
    from scipy.signal import butter, sosfilt
    if _PITCH_BAND is None:
        _PITCH_BAND = butter(4, [130, 1000], btype="band", fs=SR, output="sos")
    x = sosfilt(_PITCH_BAND, audio.astype(np.float64))
    frames = np.lib.stride_tricks.sliding_window_view(x, frame + width)[::hop]
    rms = np.sqrt((frames[:, :frame] ** 2).mean(axis=1))
    frames = frames[rms > max(1e-5, 0.35 * np.percentile(rms, 90))]
    if len(frames) < MIN_VOICED:
        return None
    head = frames[:, :frame]
    nfft = int(2 ** np.ceil(np.log2(2 * frames.shape[1])))
    cross = np.fft.irfft(np.conj(np.fft.rfft(head, nfft, axis=1))
                         * np.fft.rfft(frames, nfft, axis=1), nfft, axis=1)[:, :width]
    energy = np.cumsum(np.pad(frames ** 2, ((0, 0), (1, 0))), axis=1)
    diff = ((head ** 2).sum(axis=1, keepdims=True)
            + energy[:, frame:frame + width] - energy[:, :width] - 2 * cross)
    diff[:, 0] = 0.0
    cmnd = np.ones_like(diff)
    cmnd[:, 1:] = diff[:, 1:] * np.arange(1, width)[None, :] / np.maximum(
        np.cumsum(diff[:, 1:], axis=1), 1e-12)
    f0s = []
    for row in cmnd:
        dips = np.nonzero(row[tau_min:width - 1] < 0.15)[0]
        if not dips.size:
            continue
        t = tau_min + int(dips[0])
        while t + 1 < width - 1 and row[t + 1] < row[t]:
            t += 1
        den = row[t - 1] - 2 * row[t] + row[t + 1]
        off = 0.5 * (row[t - 1] - row[t + 1]) / den if abs(den) > 1e-12 else 0.0
        f0s.append(SR / (t + off))
    if len(f0s) < MIN_VOICED:
        return None
    med = float(np.median(f0s))
    if np.std(f0s) < 0.003 * med:   # dead steady: mains hum or a fan, not a voice
        return None
    return med


def gender_from_f0(f0: float | None) -> str | None:
    """'male', 'female', or None when pitch can't honestly say. Never a child:
    pitch can't tell a child from an excited adult, and being called little
    one is worse than being addressed neutrally."""
    if f0 is None or f0 > GENDER_F0_LIMIT:
        return None
    if f0 >= FEMALE_MIN_F0:
        return "female"
    if f0 <= MALE_MAX_F0:
        return "male"
    return None


def _norm(v: np.ndarray) -> np.ndarray:
    return v / max(float(np.linalg.norm(v)), 1e-9)


def _cos(a, b) -> float:
    return float(np.dot(_norm(np.asarray(a)), _norm(np.asarray(b))))


# ── Engine ────────────────────────────────────────────────────────────

class VoiceIdEngine:
    def __init__(self):
        self._q: queue.Queue = queue.Queue(maxsize=600)   # ~38 s of 64 ms chunks
        self._sess = None
        self._model_error: str | None = None
        self._started = False
        self._lock = threading.RLock()
        self.profiles = self._load()

        self.current = "architect"   # who JARVIS was last told is speaking
        self.note_sink = None        # fn(text): context note into the live session
        self.speak_sink = None       # fn(text): make JARVIS say something
        self.face_hint = None        # fn() -> True if the Architect is alone on camera
        self._forced_gender = None   # told by the people in the room, beats pitch

        self._speaking = False
        self._speak_end = 0.0
        self._floor: float | None = None
        self._other_emb = None   # voice of the non-Architect currently talking
        self._reset_utt()
        self._recent: deque = deque(maxlen=12)   # finished utterances
        self._enroll: dict | None = None

    # ── lifecycle ──
    def start(self) -> None:
        if self._started:
            return
        self._started = True
        threading.Thread(target=self._run, daemon=True, name="VoiceID").start()

    def _load_model(self) -> None:
        if not MODEL_PATH.exists():
            raise FileNotFoundError(f"voice model missing: {MODEL_PATH}")
        preload_msvc_runtime()
        import onnxruntime as ort
        so = ort.SessionOptions()
        so.intra_op_num_threads = 2
        so.inter_op_num_threads = 1
        so.log_severity_level = 3
        self._sess = ort.InferenceSession(str(MODEL_PATH), so,
                                          providers=["CPUExecutionProvider"])

    @property
    def ready(self) -> bool:
        return self._sess is not None

    @property
    def capturing(self) -> bool:
        """True while recording the Architect for enrollment: main.py then
        keeps that audio away from Gemini so JARVIS doesn't answer it."""
        e = self._enroll
        return bool(e and e["state"] == "capturing")

    # ── called from main.py ──
    def feed(self, chunk, gain: float = 1.0) -> None:
        """Mic audio (int16 numpy block), BEFORE any clipping: gain is applied
        here in floats so loud speech keeps its shape. Runs in the audio
        callback: cheap."""
        if self._sess is None:
            return
        try:
            x = np.asarray(chunk).reshape(-1).astype(np.float32) * (gain / 32768.0)
            self._q.put_nowait((time.time(), x))
        except queue.Full:
            pass

    def on_speaking(self, speaking: bool) -> None:
        now = time.time()
        if speaking and not self._speaking:
            self._reset_utt()   # the mic is gated now; drop the half-heard phrase
            if self._enroll and self._enroll["state"] == "armed":
                self._enroll["heard_jarvis"] = True
        if not speaking and self._speaking:
            self._speak_end = now
            e = self._enroll
            if e and e["state"] == "armed" and e["heard_jarvis"]:
                self._begin_capture(now + ECHO_GUARD_S + 0.2)
        self._speaking = speaking

    def reset_session(self) -> None:
        """A fresh Gemini session assumes the Architect is speaking."""
        self.current = "architect"
        self._forced_gender = None

    def heard_typed_command(self) -> bool:
        """Dashboard typing = the Architect at the keyboard. Returns True if
        JARVIS had been told somebody else was speaking."""
        was_other = self.current != "architect"
        self.current = "architect"
        return was_other

    # ── worker ──
    def _run(self) -> None:
        try:
            self._load_model()
            print(f"[VoiceID] model ready ({'voiceprint on file' if self._arch_vec() is not None else 'NO voiceprint yet'})")
        except Exception as e:
            self._model_error = str(e)
            print(f"[VoiceID] disabled: {e}")
            return
        while True:
            try:
                t, x = self._q.get(timeout=0.5)
            except queue.Empty:
                self._tick(time.time())
                continue
            try:
                self._process(t, x)
            except Exception as e:
                print(f"[VoiceID] error: {e}")

    def _reset_utt(self) -> None:
        self._uid = getattr(self, "_uid", 0) + 1   # tags _recent entries per utterance
        self._utt: list[np.ndarray] = []
        self._utt_s = 0.0
        self._utt_total = 0.0
        self._gap = 0.0
        self._early_done = False
        self._next_check = SECOND_S

    def _vad(self, rms: float) -> bool:
        if self._floor is None:
            self._floor = rms
        if rms < self._floor:
            self._floor = 0.8 * self._floor + 0.2 * rms
        else:
            self._floor = min(self._floor * 1.003, 0.05)
        return rms > max(self._floor * 3.0, 0.01)

    def _tick(self, now: float) -> None:
        e = self._enroll
        if not e:
            return
        if e["state"] == "armed" and not e["heard_jarvis"] and now - e["armed_at"] > 8:
            self._begin_capture(now)
        elif e["state"] == "capturing" and now - e["started"] > ENROLL_MAX_S:
            self._finish_enrollment()

    def _process(self, t: float, x: np.ndarray) -> None:
        if self._speaking or t - self._speak_end < ECHO_GUARD_S:
            return
        dur = len(x) / SR
        voiced = self._vad(float(np.sqrt(np.mean(x * x))))
        if self._enroll:
            self._enroll_step(t, x, dur, voiced)
            return
        if voiced:
            self._utt.append(x)
            self._utt_s += dur
            self._utt_total += dur
            self._gap = 0.0
            while self._utt_s > 10.0 and len(self._utt) > 1:   # keep the latest 10 s
                self._utt_s -= len(self._utt.pop(0)) / SR
            if self._utt_total >= self._next_check:
                self._next_check = self._utt_total + RECHECK_S
                self._early_done = True
                self._decide(early=False)
        elif self._utt:
            self._gap += dur
            if (not self._early_done and self._utt_total >= PRE_END_MIN
                    and self._gap >= PRE_END_S):
                # Short phrase, just stopped: still early enough to join the
                # turn (Gemini replies about a second after speech ends).
                self._early_done = True
                self._decide(early=True)
            if self._gap >= END_SILENCE_S:
                self._finish_utt(t)

    # ── classification ──
    def embed(self, audio: np.ndarray) -> np.ndarray | None:
        if self._sess is None or len(audio) < SR // 2:
            return None
        feats = fbank(audio)[None]
        emb = self._sess.run(None, {"feats": feats})[0][0]
        return _norm(emb.astype(np.float64))

    def _arch_vec(self):
        a = self.profiles.get("architect")
        return np.asarray(a["sum"]) if a and a.get("count") else None

    def _arch_vecs(self) -> list:
        """His live-mic print (if any) and his recording print."""
        a = self.profiles.get("architect") or {}
        vecs = []
        if a.get("mic_count"):
            vecs.append(np.asarray(a["mic_sum"]))
        if a.get("count"):
            vecs.append(np.asarray(a["sum"]))
        return vecs

    @property
    def mic_trained(self) -> bool:
        return (self.profiles.get("architect") or {}).get("mic_count", 0) >= MIC_PRINT_MIN

    def _limits(self, early: bool) -> tuple[float, float]:
        if self.mic_trained:
            return (EARLY_ARCH_MIC, EARLY_OTHER_MIC) if early else (ARCH_MATCH_MIC, OTHER_BELOW_MIC)
        return (EARLY_ARCH_ANY, EARLY_OTHER_ANY) if early else (ARCH_MATCH_ANY, OTHER_BELOW_ANY)

    def classify(self, audio: np.ndarray, early: bool = False) -> tuple[str | None, dict]:
        emb = self.embed(audio)
        f0 = median_f0(audio)
        info = {"emb": emb, "f0": f0, "gender": gender_from_f0(f0), "score": None,
                "guest": None, "guest_score": None}
        arch = self._arch_vecs()
        if emb is None or not arch:
            return None, info   # no voiceprint yet: can't tell, keep assuming him
        s = max(_cos(emb, v) for v in arch)
        info["score"] = s
        hi, lo = self._limits(early)
        best, best_s = None, -1.0
        for key, g in self.profiles.get("guests", {}).items():
            gs = _cos(emb, g["sum"])
            if gs > best_s:
                best, best_s = key, gs
        info["guest"], info["guest_score"] = best, (best_s if best else None)
        if best and best_s >= GUEST_MATCH and best_s > s + 0.05:
            return f"guest:{best}", info
        if s >= hi:
            return "architect", info
        if s <= lo:
            return "unknown", info
        # In between. His face alone on camera settles it; otherwise change nothing.
        hint = self.face_hint
        if hint is not None:
            try:
                if hint():
                    info["face"] = True
                    return "architect", info
            except Exception:
                pass
        return None, info

    def _decide(self, early: bool) -> None:
        audio = np.concatenate(self._utt)[-int(CHECK_WINDOW * SR):]
        label, info = self.classify(audio, early=early)
        sc = info["score"]
        print(f"[VoiceID] {'short' if early else 'check'} {self._utt_total:.1f}s: "
              f"score={sc if sc is None else round(sc, 2)} f0={info['f0'] and round(info['f0'])} "
              f"gender={info['gender'] or '?'} -> {label or 'unsure'}"
              f"{' (face)' if info.get('face') else ''}")
        if not label:
            return
        if label != "architect":
            # Keep it now: "remember her as Sarah" can arrive before the phrase ends.
            self._remember_recent(time.time(), label, info)
        new_person = False
        if label == "unknown" and self.current == "unknown" and info["emb"] is not None:
            if self._other_emb is not None and _cos(info["emb"], self._other_emb) < 0.30:
                new_person = True   # a stranger, but not the same stranger as before
            elif self._other_emb is not None:
                self._other_emb = _norm(self._other_emb + info["emb"])
        if label != self.current or new_person:
            self._announce(label, info)

    def _remember_recent(self, t: float, label: str, info: dict) -> None:
        if info["emb"] is not None:
            self._recent.append({"t": t, "uid": self._uid, "emb": info["emb"], "label": label,
                                 "score": info["score"], "f0": info["f0"], "dur": self._utt_s})

    def _recent_others(self, max_age: float) -> list:
        """Latest entry per utterance that wasn't the Architect."""
        now = time.time()
        by_uid = {}
        for r in self._recent:
            if r["label"] != "architect" and now - r["t"] < max_age:
                by_uid[r["uid"]] = r
        return list(by_uid.values())

    def _finish_utt(self, t: float) -> None:
        if self._utt_s >= 0.8:
            audio = np.concatenate(self._utt)
            label, info = self.classify(audio)
            if info["emb"] is not None:
                self._remember_recent(t, label or self.current, info)
                if (label == "architect" and info["score"] is not None
                        and info["score"] >= ADAPT_MIN and self._utt_s >= 2.0):
                    self._add_to_architect([info["emb"]], source=None)
        self._reset_utt()

    def _announce(self, label: str, info: dict) -> None:
        self.current = label
        self._forced_gender = None
        self._other_emb = info.get("emb") if label != "architect" else None
        note = self._note_for(label, info)
        print(f"[VoiceID] speaker -> {label}")
        sink = self.note_sink
        if sink:
            try:
                sink(note)
            except Exception as e:
                print(f"[VoiceID] note failed: {e}")

    def _note_for(self, label: str, info: dict) -> str:
        if label == "architect":
            return "[VOICE ID] The Architect is speaking." + _NOTE_TAIL
        if label.startswith("guest:"):
            g = self.profiles.get("guests", {}).get(label[6:], {})
            name = g.get("name") or label[6:].title()
            return f"[VOICE ID] {name} is speaking, not the Architect. Call them {name}." + _NOTE_TAIL
        gen = self._forced_gender or info.get("gender")
        if gen == "female":
            who = "An unfamiliar woman is speaking, not the Architect. Call her madam."
        elif gen == "male":
            who = "An unfamiliar man is speaking, not the Architect. Call him sir."
        else:
            who = ("Someone unfamiliar is speaking, not the Architect. "
                   "Do not use sir or madam for them yet.")
        return "[VOICE ID] " + who + _NOTE_TAIL

    # ── enrollment ──
    def start_enrollment(self) -> str:
        if self._sess is None:
            return f"Voice recognition isn't running: {self._model_error or 'model still loading'}."
        if self.mic_trained and self.current != "architect":
            return ("Refused: this voice is not the Architect's, and only he can retrain "
                    "his own voiceprint. Tell them so politely.")
        self._enroll = {"state": "armed", "armed_at": time.time(), "heard_jarvis": False,
                        "started": 0.0, "buf": [], "voiced": 0.0}
        return ("Enrollment armed. Tell the Architect, in ONE short sentence, to talk "
                "naturally about anything for about twenty seconds after you finish "
                "speaking, and that you'll confirm when you have it. Then stay silent.")

    def _begin_capture(self, start_at: float) -> None:
        e = self._enroll
        if e:
            e["state"] = "capturing"
            e["started"] = start_at
            print("[VoiceID] enrollment: listening to the Architect")

    def _enroll_step(self, t: float, x: np.ndarray, dur: float, voiced: bool) -> None:
        e = self._enroll
        if e["state"] != "capturing" or t < e["started"]:
            return
        if voiced:
            e["buf"].append(x)
            e["voiced"] += dur
        if e["voiced"] >= ENROLL_TARGET or t - e["started"] > ENROLL_MAX_S:
            self._finish_enrollment()

    def _finish_enrollment(self) -> None:
        e, self._enroll = self._enroll, None
        if not e:
            return
        secs = e["voiced"]
        if secs < 6.0:
            msg = (f"[VOICE ID] Voice enrollment did not work: I only heard {secs:.0f} "
                   "seconds of speech. Tell the Architect briefly and offer to try again.")
        else:
            embs = self._window_embeddings(np.concatenate(e["buf"]))
            self._add_to_architect(embs, source=f"mic enrollment {datetime.now():%Y-%m-%d}", mic=True)
            self.current = "architect"
            msg = (f"[VOICE ID] Voice enrollment finished: {secs:.0f} seconds of the "
                   "Architect's voice learned. Confirm to him in one short sentence that "
                   "you now know his voice.")
        print(f"[VoiceID] enrollment done ({secs:.1f}s)")
        sink = self.speak_sink
        if sink:
            try:
                sink(msg)
            except Exception:
                pass

    def _window_embeddings(self, audio: np.ndarray, win_s: float = 3.0, hop_s: float = 1.5) -> list:
        win, hop = int(win_s * SR), int(hop_s * SR)
        if len(audio) <= win:
            e = self.embed(audio)
            return [e] if e is not None else []
        out = []
        for i in range(0, len(audio) - win + 1, hop):
            e = self.embed(audio[i:i + win])
            if e is not None:
                out.append(e)
        return out

    def enroll_from_file(self, path: str) -> str:
        if self._sess is None:
            self._load_model()
        audio = load_wav_16k(path)
        embs = self._window_embeddings(audio)
        if not embs:
            return "No usable speech in that file."
        self._add_to_architect(embs, source=f"file {Path(path).name}", mic=False)
        return f"Added {len(embs)} voice samples from {Path(path).name} to the Architect's voiceprint."

    # ── corrections & guests ──
    def that_was_me(self) -> str:
        """The Architect says he was mistaken for someone else. Only the LAST
        misheard phrase and phrases like it, never a recognised guest, and
        never a voice that sounds nothing like him: this used to be able to
        pour a friend's voice into his print just by the friend saying it."""
        others = sorted((r for r in self._recent_others(45) if r["label"] == "unknown"),
                        key=lambda r: r["t"])
        _, floor = self._limits(early=False)
        if others and others[-1]["score"] is not None and others[-1]["score"] <= floor:
            if self.mic_trained:
                return ("Refused: that voice does not match the Architect's voiceprint. "
                        "Carry on treating them as someone else, politely.")
            self.current = "architect"
            self._other_emb = None
            return ("Noted, but I did not add that phrase to his voiceprint because it "
                    "sounds too unlike him. Suggest he says 'learn my voice' once.")
        wrong = []
        if others:
            ref = others[-1]["emb"]
            wrong = [r for r in others if _cos(r["emb"], ref) >= 0.45 and r["dur"] >= 1.5]
        self.current = "architect"
        self._other_emb = None
        if not wrong:
            return "Noted: it's the Architect speaking. (No recent misheard sample to learn from.)"
        self._add_to_architect([r["emb"] for r in wrong], source=None, mic=True)
        wrong_ids = {id(r) for r in wrong}
        for r in self._recent:   # they were him: don't let them become a guest later
            if id(r) in wrong_ids:
                r["label"] = "architect"
        return (f"Corrected: those {len(wrong)} recent phrase(s) were the Architect. "
                "His voiceprint is updated, so this should happen less.")

    def remember_guest(self, name: str, gender: str | None = None) -> str:
        name = (name or "").strip()
        if not name:
            return "I need the person's name."
        gender = self._clean_gender(gender)
        cands = [r for r in self._recent_others(180) if r["dur"] >= 1.0]
        if not cands:
            return ("I haven't heard enough of a voice other than the Architect's in the "
                    "last few minutes. Ask them to say a full sentence, then try again.")
        ref = cands[-1]["emb"]
        hi, _ = self._limits(early=False)
        arch = self._arch_vecs()
        if arch and max(_cos(ref, v) for v in arch) >= hi:
            return (f"That voice sounds like the Architect, so I did not save it as {name}. "
                    "Ask them to say a sentence themselves, then try again.")
        key = name.lower()
        for other, g in self.profiles.get("guests", {}).items():
            if other != key and _cos(ref, g["sum"]) >= SAME_GUEST:
                return (f"That voice is already saved as {g.get('name', other)}. Keep calling "
                        f"them that, or use forget_guest first if that name is wrong.")
        group = [r for r in cands if _cos(r["emb"], ref) >= 0.45]
        f0s = [r["f0"] for r in group if r.get("f0")]
        heard = gender_from_f0(float(np.median(f0s))) if f0s else None
        with self._lock:
            g = self.profiles.setdefault("guests", {}).get(key)
            vec = np.sum([r["emb"] for r in group], axis=0)
            if g:
                vec = vec + np.asarray(g["sum"])
            self.profiles["guests"][key] = {
                "name": name.title(), "sum": [round(float(v), 6) for v in vec],
                "count": (g or {}).get("count", 0) + len(group),
                "gender": gender or (g or {}).get("gender") or heard,
                "gender_told": bool(gender or (g or {}).get("gender_told")),
                "updated": f"{datetime.now():%Y-%m-%d %H:%M}",
            }
            self._save()
        self.current = f"guest:{key}"
        return f"Remembered {name.title()}'s voice ({len(group)} sample(s))."

    @staticmethod
    def _clean_gender(gender) -> str | None:
        g = str(gender or "").strip().lower()
        if g in ("male", "man", "m", "boy", "he", "him", "sir"):
            return "male"
        if g in ("female", "woman", "f", "girl", "she", "her", "madam"):
            return "female"
        return None

    def set_gender(self, gender: str, name: str = "") -> str:
        """Somebody in the room said how a person should be addressed. Beats pitch."""
        g = self._clean_gender(gender)
        if not g:
            return "Tell me male or female."
        key = (name or "").strip().lower()
        if not key and self.current.startswith("guest:"):
            key = self.current[6:]
        if key:
            with self._lock:
                entry = self.profiles.get("guests", {}).get(key)
                if entry is None:
                    return f"I have no voice saved for {name}."
                entry["gender"], entry["gender_told"] = g, True
                self._save()
            return f"Noted, {entry.get('name', key)} is {g}."
        self._forced_gender = g
        return f"Noted, this person is {g}. Address them that way from now on."

    def forget_guest(self, name: str) -> str:
        key = (name or "").strip().lower()
        with self._lock:
            if self.profiles.get("guests", {}).pop(key, None) is None:
                return f"I have no voice saved for {name}."
            self._save()
        if self.current == f"guest:{key}":
            self.current = "unknown"
        return f"Forgot {name.title()}'s voice."

    def status(self) -> str:
        if self._sess is None:
            return f"Voice recognition is off: {self._model_error or 'model still loading'}."
        a = self.profiles.get("architect")
        parts = []
        if a and (a.get("count") or a.get("mic_count")):
            parts.append(f"Architect's voiceprint: {a.get('mic_count', 0)} live-mic samples, "
                         f"{a.get('count', 0)} from recordings.")
            if not self.mic_trained:
                parts.append("He has not trained on this microphone yet, so recognition "
                             "is weaker until he says 'learn my voice'.")
        else:
            parts.append("No voiceprint for the Architect yet: say 'learn my voice'.")
        guests = [g.get("name", k) for k, g in self.profiles.get("guests", {}).items()]
        parts.append("Known guests: " + (", ".join(guests) if guests else "none") + ".")
        cur = self.current
        parts.append("Speaking now (as far as I know): " + (
            "the Architect" if cur == "architect" else
            cur[6:].title() if cur.startswith("guest:") else "an unfamiliar voice") + ".")
        return " ".join(parts)

    # ── storage ──
    def _add_to_architect(self, embs: list, source: str | None, mic: bool = True) -> None:
        """mic=True: the live-mic print. mic=False: the recordings print. Kept
        apart because one microphone's print scores poorly against another's."""
        if not embs:
            return
        sum_key, count_key = ("mic_sum", "mic_count") if mic else ("sum", "count")
        with self._lock:
            a = self.profiles.setdefault("architect", {"sum": None, "count": 0, "sources": []})
            vec = np.sum(embs, axis=0)
            if a.get(sum_key) is not None:
                vec = vec + np.asarray(a[sum_key])
            count = a.get(count_key, 0) + len(embs)
            if count > 200:   # slowly forget the oldest material
                vec, count = vec * 0.5, count // 2
            a[sum_key] = [round(float(v), 6) for v in vec]
            a[count_key] = count
            if source:
                a["sources"] = (a.get("sources", []) + [source])[-6:]
            a["updated"] = f"{datetime.now():%Y-%m-%d %H:%M}"
            self._save()

    def _load(self) -> dict:
        try:
            data = json.loads(PRINTS_PATH.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save(self) -> None:
        PRINTS_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = PRINTS_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.profiles), encoding="utf-8")
        os.replace(tmp, PRINTS_PATH)


def load_wav_16k(path: str) -> np.ndarray:
    import wave
    with wave.open(str(path), "rb") as w:
        sr, ch, width = w.getframerate(), w.getnchannels(), w.getsampwidth()
        raw = w.readframes(w.getnframes())
    if width != 2:
        raise ValueError("only 16-bit PCM WAV is supported")
    x = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    if ch > 1:
        x = x.reshape(-1, ch).mean(axis=1)
    if sr != SR:
        from math import gcd
        from scipy.signal import resample_poly
        g = gcd(sr, SR)
        x = resample_poly(x, SR // g, sr // g).astype(np.float32)
    return x


VOICE = VoiceIdEngine()


def record_mic_print(seconds: float = 30.0) -> str:
    """Train on the live mic from a terminal, with JARVIS off. Same device and
    gain as JARVIS. Keeps the last quarter back to report a fair score."""
    import sounddevice as sd
    cfg = json.loads((BASE_DIR / "config" / "api_keys.json").read_text(encoding="utf-8"))
    gain = float(cfg.get("mic_gain", 1.0)) or 1.0
    want = str(cfg.get("mic_device_name", "")).lower()
    device = None
    for i, d in enumerate(sd.query_devices()):
        if d["max_input_channels"] > 0 and want and want in d["name"].lower():
            device = i
            break
    print(f"Recording {seconds:.0f}s, gain {gain}, device {device}. Talk now.", flush=True)
    raw = sd.rec(int(seconds * SR), samplerate=SR, channels=1, dtype="int16", device=device)
    sd.wait()
    x = raw.reshape(-1).astype(np.float32) * (gain / 32768.0)
    blocks = [x[i:i + 1024] for i in range(0, len(x) - 1024, 1024)]
    e = VOICE
    if e._sess is None:
        e._load_model()
    voiced = np.concatenate([b for b in blocks if e._vad(float(np.sqrt(np.mean(b * b))))] or [np.zeros(1)])
    secs = len(voiced) / SR
    if secs < 6.0:
        return f"Only {secs:.1f}s of speech heard. Nothing saved."
    cut = int(len(voiced) * 0.75)
    train, test = e._window_embeddings(voiced[:cut]), e._window_embeddings(voiced[cut:])
    before = [max(_cos(t, v) for v in e._arch_vecs()) for t in test] if e._arch_vecs() else []
    f0 = median_f0(voiced)
    e._add_to_architect(train, source=f"mic enrollment {datetime.now():%Y-%m-%d}", mic=True)
    after = [_cos(t, e.profiles["architect"]["mic_sum"]) for t in test]
    fmt = lambda v: f"{min(v):.2f} to {max(v):.2f}" if v else "n/a"
    return (f"Saved {len(train)} samples from {secs:.1f}s of speech. Held-out score: old print "
            f"{fmt(before)}, new mic print {fmt(after)}. Pitch {f0 and round(f0)} Hz "
            f"({gender_from_f0(f0) or 'neutral'}).")


def voice_id(parameters: dict = None, player=None, **_ignored) -> str:
    params = parameters or {}
    action = str(params.get("action", "status")).lower().strip()
    if action in ("enroll", "learn", "learn_my_voice"):
        result = VOICE.start_enrollment()
    elif action in ("that_was_me", "it_was_me", "correct"):
        result = VOICE.that_was_me()
    elif action in ("remember_guest", "remember", "add_guest"):
        result = VOICE.remember_guest(params.get("name", ""), params.get("gender"))
    elif action in ("set_gender", "gender"):
        result = VOICE.set_gender(params.get("gender", ""), params.get("name", ""))
    elif action in ("forget_guest", "forget"):
        result = VOICE.forget_guest(params.get("name", ""))
    else:
        result = VOICE.status()
    if player:
        try:
            player.write_log(f"[voice] {result[:70]}")
        except Exception:
            pass
    return result


if __name__ == "__main__":
    cmd, path = (sys.argv[1:3] + ["", ""])[:2]
    if cmd == "enroll" and path:
        print(VOICE.enroll_from_file(path))
    elif cmd == "enroll-mic":
        print(record_mic_print(float(path or 30)))
    elif cmd == "score" and path:
        VOICE._load_model()
        label, info = VOICE.classify(load_wav_16k(path))
        print(f"{label or 'unsure'}  score={info['score']}  f0={info['f0']}  gender={info['gender']}  "
              f"guest={info['guest']} ({info['guest_score']})")
    else:
        print(__doc__)
