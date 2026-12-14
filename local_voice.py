"""
Backup voice for JARVIS: keeps him talking when every Gemini Live voice model
is out of free quota (or Google's voice service is down).

    microphone -> faster-whisper (local, free) -> the AI brains chain
    (Groq, Gemini text models, Gemma, ... then the local Ollama model, with
    JARVIS's tools) -> Windows voice (local, free)

Nothing here needs a paid key. It runs inside JarvisLive.run() in place of a
Gemini Live session and hands back after `minutes`, when nobody is mid-
conversation, so the normal voice is retried.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import queue
import re
import threading
import time
from datetime import datetime

import numpy as np
import sounddevice as sd

import llm_router

RATE = 16000
BLOCK = 1024                      # 64 ms
_stt_model = {"m": None}
_stt_lock = threading.Lock()

# Whisper invents these on silence / noise; never treat them as a command.
_JUNK = {"", "you", "thank you", "thanks for watching", "thank you for watching", "bye",
         "so", "okay", "uh", "um", "hmm", "music", "[music]", "(music)", "."}


def _stt():
    with _stt_lock:
        if _stt_model["m"] is None:
            import os
            from faster_whisper import WhisperModel
            name = os.environ.get("JARVIS_LOCAL_STT", "base")
            # The model is already on disk: don't let the hub check online
            # (that check alone can stall when the network is the problem).
            os.environ.setdefault("HF_HUB_OFFLINE", "1")
            t0 = time.time()
            try:
                _stt_model["m"] = WhisperModel(name, device="cpu", compute_type="int8",
                                               cpu_threads=min(8, os.cpu_count() or 4))
            except Exception:
                os.environ["HF_HUB_OFFLINE"] = "0"      # not cached yet: allow the fetch
                _stt_model["m"] = WhisperModel(name, device="cpu", compute_type="int8",
                                               cpu_threads=min(8, os.cpu_count() or 4))
            print(f"[LocalVoice] speech model '{name}' ready in {time.time() - t0:.1f}s")
        return _stt_model["m"]


def transcribe(audio_i16: np.ndarray) -> str:
    a = audio_i16.astype(np.float32) / 32768.0
    peak = float(np.abs(a).max()) or 1.0
    a = a * min(8.0, 0.9 / peak)                  # quiet mics still get heard
    segs, _info = _stt().transcribe(a, beam_size=1, vad_filter=False,
                                    condition_on_previous_text=False)
    return " ".join(s.text.strip() for s in segs).strip()


class _Speaker:
    """Windows SAPI voice on its own COM thread (offline, free)."""

    def __init__(self):
        self._pool = concurrent.futures.ThreadPoolExecutor(1, thread_name_prefix="jarvis-tts")
        self._voice = None

    def _init(self):
        import pythoncom
        import win32com.client
        pythoncom.CoInitialize()
        v = win32com.client.Dispatch("SAPI.SpVoice")
        voices = v.GetVoices()
        for want in ("George", "Ryan", "David", "Mark"):        # male, English
            for i in range(voices.Count):
                if want in voices.Item(i).GetDescription():
                    v.Voice = voices.Item(i)
                    break
            else:
                continue
            break
        v.Rate = 0
        self._voice = v

    def _say(self, text: str):
        if self._voice is None:
            self._init()
        self._voice.Speak(text)                 # blocks until finished

    async def say(self, text: str):
        await asyncio.get_running_loop().run_in_executor(self._pool, self._say, text)


def _clean_for_speech(text: str) -> str:
    t = re.sub(r"```.*?```", " ", text, flags=re.S)
    t = re.sub(r"[*_#`>|]+", "", t)
    t = re.sub(r"https?://\S+", "a link", t)
    t = re.sub(r"\s+", " ", t).strip()
    return t[:900]


class LocalVoice:
    def __init__(self, jarvis, decls, resolve_mic, shutdown_event, mic_gain: float = 1.0,
                 history_text: str = "", memory_text: str = ""):
        self.j = jarvis
        self.decls = llm_router.slim_tools(decls)
        self.resolve_mic = resolve_mic
        self.shutdown = shutdown_event
        self.gain = mic_gain
        self.history: list[dict] = []
        self.inbox: asyncio.Queue | None = None
        self.loop: asyncio.AbstractEventLoop | None = None
        self.speaker = _Speaker()
        self._memory_text = (memory_text or "")[:2500]
        self._history_text = (history_text or "")[-1500:]
        self.last_activity = time.time()

    # ── called from other threads (dashboard typing, tools' speak()) ──
    def submit_text(self, text: str, typed: bool = True):
        if self.loop and self.inbox is not None:
            self.loop.call_soon_threadsafe(self.inbox.put_nowait, ("typed" if typed else "note", text))

    def _system(self) -> str:
        now = datetime.now().strftime("%A, %B %d, %Y, %I:%M %p")
        parts = [
            "You are J.A.R.V.I.S, the Architect's personal AI assistant on his Windows laptop. "
            "Refined, calm, British, dry wit. Address him as 'sir' now and then.",
            "You are speaking out loud: answer in 1 to 3 short sentences of plain speech. "
            "No markdown, no lists, no emojis, no links read aloud.",
            "Use a tool whenever he asks you to DO something on the computer (open apps, maps, "
            "search, weather, settings, reminders, YouTube, camera, your dashboard window). "
            "Call each tool once, then report the result briefly. Never invent results.",
            "If he speaks Hebrew, answer in English unless he asks otherwise.",
            f"Current date and time: {now}.",
        ]
        if self._memory_text:
            parts.append("What you know about him:\n" + self._memory_text)
        if self._history_text:
            parts.append("Recent conversation summary:\n" + self._history_text)
        return "\n\n".join(parts)

    def _trimmed(self) -> list[dict]:
        h = self.history[-18:]
        while h and h[0]["role"] != "user":          # never start on a tool result
            h = h[1:]
        return h

    # ── microphone -> utterances ──
    def _mic_worker(self, blocks: "queue.Queue[np.ndarray]"):
        noise = 300.0
        speech: list[np.ndarray] = []
        silent = 0.0
        talking = False
        while not self._stop.is_set():
            try:
                b = blocks.get(timeout=0.3)
            except queue.Empty:
                continue
            with self.j._speaking_lock:
                if self.j._is_speaking:
                    speech, silent, talking = [], 0.0, False   # don't hear ourselves
                    continue
            rms = float(np.sqrt(np.mean((b.astype(np.float32) * self.gain) ** 2)))
            if not talking:
                noise = 0.95 * noise + 0.05 * min(rms, 3000.0)
                if rms > max(noise * 3.0, 450.0):
                    talking, speech, silent = True, [b], 0.0
                continue
            speech.append(b)
            if rms < max(noise * 2.0, 350.0):
                silent += len(b) / RATE
            else:
                silent = 0.0
            dur = len(speech) * BLOCK / RATE
            if silent >= 0.9 or dur >= 25.0:
                talking = False
                if dur - silent >= 0.35 and self.loop and self.inbox is not None:
                    audio = np.concatenate(speech)
                    self.loop.call_soon_threadsafe(self.inbox.put_nowait, ("audio", audio))
                speech, silent = [], 0.0

    # ── one conversational turn ──
    async def _turn(self, user_text: str):
        self.history.append({"role": "user", "text": user_text})
        self.j.ui.set_state("THINKING")
        system = self._system()
        for _round in range(5):
            try:
                res = await asyncio.to_thread(llm_router.agent_step, self._trimmed(), system, self.decls)
            except Exception as e:
                print(f"[LocalVoice] every brain failed: {e}")
                await self._say("I'm afraid every one of my thinking engines is unavailable right now, sir.")
                self.history.pop()
                return
            print(f"[LocalVoice] answered by {res.get('label')} ({res.get('model')})")
            if not res["calls"]:
                self.history.append({"role": "assistant", "text": res["text"]})
                await self._say(res["text"])
                return
            self.history.append({"role": "assistant", "text": res["text"],
                                 "calls": res["calls"], "_g": res.get("_g")})
            from google.genai import types
            for c in res["calls"]:
                print(f"[JARVIS] 📞 {c['name']}")
                try:
                    fr = await self.j._execute_tool(types.FunctionCall(id=c["id"], name=c["name"], args=c["args"]))
                    out = (fr.response or {}).get("result", "Done.")
                except Exception as e:
                    out = f"The tool failed: {e}"
                self.history.append({"role": "tool", "id": c["id"], "name": c["name"], "result": str(out)})
                if c["name"] == "shutdown_jarvis":
                    await self._say("Goodbye, sir.")
                    return
        await self._say("That's done, sir.")

    async def _say(self, text: str):
        text = _clean_for_speech(text)
        if not text:
            return
        self.j.ui.write_log(f"Jarvis: {text}")
        self.j.set_speaking(True)
        try:
            await self.speaker.say(text)
        except Exception as e:
            print(f"[LocalVoice] voice error: {e}")
        finally:
            self.j.set_speaking(False)
        self.last_activity = time.time()

    async def run(self, minutes: float = 10.0, announce: str = ""):
        """Hold the conversation for `minutes`, then return once idle so the
        caller can try the Gemini Live voice again."""
        self.loop = asyncio.get_running_loop()
        self.inbox = asyncio.Queue()
        self._stop = threading.Event()
        blocks: "queue.Queue[np.ndarray]" = queue.Queue(maxsize=400)

        def cb(indata, frames, t, status):
            if not self.j.ui.muted:
                try:
                    blocks.put_nowait(indata[:, 0].copy() if indata.ndim > 1 else indata.copy())
                except queue.Full:
                    pass

        await asyncio.to_thread(_stt)                  # load the speech model up front
        worker = threading.Thread(target=self._mic_worker, args=(blocks,), daemon=True)
        worker.start()
        stream = sd.InputStream(device=self.resolve_mic(), samplerate=RATE, channels=1,
                                dtype="int16", blocksize=BLOCK, callback=cb)
        stream.start()
        self.j._local_voice = self
        self.j.ui.set_state("LISTENING")
        self.j.ui.write_log("SYS: Backup voice on (free, local). Gemini Live voice is unavailable.")
        print("[LocalVoice] 🎙️ backup voice listening")
        if announce:
            await self._say(announce)
        end_at = time.time() + minutes * 60
        try:
            while not self.shutdown.is_set():
                if time.time() > end_at and time.time() - self.last_activity > 30:
                    print("[LocalVoice] trying the Gemini Live voice again")
                    return
                try:
                    kind, payload = await asyncio.wait_for(self.inbox.get(), 1.0)
                except asyncio.TimeoutError:
                    continue
                self.last_activity = time.time()
                if kind == "audio":
                    self.j.ui.set_state("THINKING")
                    text = await asyncio.to_thread(transcribe, payload)
                    if text.lower().strip(" .!?,") in _JUNK or len(text) < 2:
                        self.j.ui.set_state("LISTENING")
                        continue
                    self.j.ui.write_log(f"You: {text}")
                elif kind == "note":
                    text = f"[System note, act on it or say it to him briefly]: {payload}"
                else:
                    text = payload
                    self.j.ui.write_log(f"You: {text}")
                await self._turn(text)
                if not self.j.ui.muted:
                    self.j.ui.set_state("LISTENING")
        finally:
            self._stop.set()
            try:
                stream.stop()
                stream.close()
            except Exception:
                pass
            self.j._local_voice = None
