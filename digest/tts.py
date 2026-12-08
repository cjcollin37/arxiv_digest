"""Turn the podcast script into an MP3.

Two engines:
  kokoro  (default) Kokoro-82M via kokoro-onnx, runs locally on CPU. Free, no account,
          no rate limits. Renders one line at a time with a fixed voice per host.
  gemini  Gemini multi-speaker TTS (needs GEMINI_API_KEY). More expressive, follows
          the script's style directions, but the free tier allows only a few requests/day.
"""
from __future__ import annotations

import base64
import io
import logging
import os
import re
import subprocess
import tempfile
import time
import wave
from pathlib import Path

import requests

try:  # only needed for the kokoro engine
    import numpy as np
except ImportError:  # pragma: no cover
    np = None

log = logging.getLogger(__name__)

URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
CHUNK_CHARS = 2500      # per request; Google recommends a few minutes of audio per request
SEGMENT_GAP_S = 0.7     # silence between segments

# Kokoro model files (Apache-2.0), fetched once and cached.
KOKORO_DIR = Path(os.environ.get("KOKORO_DIR", Path.home() / ".cache" / "kokoro"))
KOKORO_FILES = {
    "kokoro-v1.0.onnx": "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/kokoro-v1.0.onnx",
    "voices-v1.0.bin": "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/voices-v1.0.bin",
}
KOKORO_RATE = 24000
TURN_GAP_S = 0.3        # kokoro: silence between lines
PAUSE_S = 0.5           # kokoro: what a <short pause> tag becomes
PAUSE_TAG = re.compile(r"<\s*short pause\s*>", re.I)


def _voice(name: str) -> dict:
    return {"prebuiltVoiceConfig": {"voiceName": name}}


def _part(turn: dict, with_speaker: bool) -> dict:
    meta = {}
    if with_speaker:
        meta["speaker"] = turn["speaker"]
    if turn.get("style"):
        meta["style"] = turn["style"]
    part = {"text": turn["text"]}
    if meta:
        part["speechMetadata"] = meta
    return part


def _to_wav(audio: bytes, mime: str) -> bytes:
    """Gemini 3.8 TTS returns WAV; older models return raw 16-bit PCM. Accept both."""
    if audio[:4] == b"RIFF":
        return audio
    m = re.search(r"rate=(\d+)", mime or "")
    rate = int(m.group(1)) if m else 24000
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(audio)
    return buf.getvalue()


def _synthesize(parts: list[dict], speech_config: dict, model: str, api_key: str) -> bytes:
    body = {
        "contents": [{"role": "user", "parts": parts}],
        "generationConfig": {"responseModalities": ["AUDIO"], "speechConfig": speech_config},
    }
    last = ""
    for attempt in range(6):
        try:
            r = requests.post(URL.format(model=model), json=body, timeout=300,
                              headers={"x-goog-api-key": api_key})
        except requests.RequestException as e:
            last = str(e)
        else:
            if r.status_code == 200:
                try:
                    inline = r.json()["candidates"][0]["content"]["parts"][0]["inlineData"]
                    return _to_wav(base64.b64decode(inline["data"]), inline.get("mimeType", ""))
                except (KeyError, IndexError, ValueError) as e:
                    last = f"unexpected response shape: {e}"
            elif r.status_code in (429, 500, 502, 503, 504):
                last = f"HTTP {r.status_code}: {r.text[:300]}"
            else:
                raise RuntimeError(f"Gemini TTS HTTP {r.status_code}: {r.text[:1000]}")
        wait = 15 * (attempt + 1)
        log.warning("TTS attempt %d failed (%s); retrying in %ss", attempt + 1, last, wait)
        time.sleep(wait)
    raise RuntimeError(f"Gemini TTS failed repeatedly: {last}")


def _chunks(turns: list[dict], limit: int = CHUNK_CHARS) -> list[list[dict]]:
    out, cur, size = [], [], 0
    for t in turns:
        n = len(t["text"])
        if cur and size + n > limit:
            out.append(cur)
            cur, size = [], 0
        cur.append(t)
        size += n
    if cur:
        out.append(cur)
    return out


def _render_segment(turns: list[dict], hosts: list[dict], mode: str, model: str, key: str) -> list[bytes]:
    voices = {h["name"]: h["voice"] for h in hosts}
    wavs = []
    if mode == "per_turn":
        for t in turns:
            cfg = {"voiceConfig": _voice(voices[t["speaker"]])}
            wavs.append(_synthesize([_part(t, with_speaker=False)], cfg, model, key))
        return wavs

    cfg = {"multiSpeakerVoiceConfig": {"speakerVoiceConfigs": [
        {"speaker": h["name"], "voiceConfig": _voice(h["voice"])} for h in hosts]}}
    for chunk in _chunks(turns):
        speakers = {t["speaker"] for t in chunk}
        if len(speakers) == 1:  # multi-speaker mode needs both speakers; fall back to single
            only = next(iter(speakers))
            wavs.append(_synthesize([_part(t, False) for t in chunk],
                                    {"voiceConfig": _voice(voices[only])}, model, key))
        else:
            wavs.append(_synthesize([_part(t, True) for t in chunk], cfg, model, key))
    return wavs


def _join_wavs(segments: list[list[bytes]], path: Path) -> float:
    params = None
    frames = []
    for seg_i, seg in enumerate(segments):
        for wav_bytes in seg:
            with wave.open(io.BytesIO(wav_bytes)) as w:
                p = (w.getnchannels(), w.getsampwidth(), w.getframerate())
                if params is None:
                    params = p
                elif p != params:
                    raise RuntimeError(f"Mismatched audio formats {p} vs {params}")
                frames.append(w.readframes(w.getnframes()))
        if seg_i < len(segments) - 1 and params:
            ch, sw, rate = params
            frames.append(b"\x00" * int(rate * SEGMENT_GAP_S) * sw * ch)
    if params is None:
        raise RuntimeError("No audio produced")
    ch, sw, rate = params
    with wave.open(str(path), "wb") as w:
        w.setnchannels(ch)
        w.setsampwidth(sw)
        w.setframerate(rate)
        for f in frames:
            w.writeframes(f)
    total = sum(len(f) for f in frames)
    return total / (rate * sw * ch)


# --------------------------------------------------------------------------
# Kokoro (local)
# --------------------------------------------------------------------------

def _kokoro_files() -> tuple[Path, Path]:
    KOKORO_DIR.mkdir(parents=True, exist_ok=True)
    for name, url in KOKORO_FILES.items():
        path = KOKORO_DIR / name
        if path.exists() and path.stat().st_size > 1_000_000:
            continue
        log.info("Downloading %s", url)
        tmp = path.with_suffix(path.suffix + ".part")
        with requests.get(url, stream=True, timeout=120) as r:
            r.raise_for_status()
            with open(tmp, "wb") as f:
                for block in r.iter_content(1 << 20):
                    f.write(block)
        tmp.replace(path)
    return KOKORO_DIR / "kokoro-v1.0.onnx", KOKORO_DIR / "voices-v1.0.bin"


def _kokoro_model():
    from kokoro_onnx import Kokoro
    model, voices = _kokoro_files()
    return Kokoro(str(model), str(voices))


def _pcm16_wav(samples, rate: int = KOKORO_RATE) -> bytes:
    pcm = (np.clip(np.asarray(samples, dtype=np.float32), -1.0, 1.0) * 32767).astype("<i2")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm.tobytes())
    return buf.getvalue()


def _render_segment_kokoro(turns: list[dict], hosts: list[dict], kokoro, speed: float) -> list[bytes]:
    voices = {h["name"]: h.get("kokoro_voice", "af_heart") for h in hosts}
    gap = np.zeros(int(KOKORO_RATE * TURN_GAP_S), dtype=np.float32)
    pause = np.zeros(int(KOKORO_RATE * PAUSE_S), dtype=np.float32)
    wavs = []
    for t in turns:
        pieces = []
        for k, text in enumerate(PAUSE_TAG.split(t["text"])):
            if k:
                pieces.append(pause)
            text = text.strip()
            if text:
                samples, rate = kokoro.create(text, voice=voices[t["speaker"]], speed=speed, lang="en-us")
                if rate != KOKORO_RATE:
                    raise RuntimeError(f"Unexpected Kokoro sample rate {rate}")
                pieces.append(np.asarray(samples, dtype=np.float32))
        if pieces:
            pieces.append(gap)
            wavs.append(_pcm16_wav(np.concatenate(pieces)))
    return wavs


# --------------------------------------------------------------------------
# Shared
# --------------------------------------------------------------------------

def render_podcast(segments: list[dict], hosts: list[dict], out_mp3: Path, *,
                   model: str, mode: str, title: str, artist: str,
                   engine: str = "kokoro", speed: float = 1.0) -> float:
    """Synthesize every segment, join them, encode MP3. Returns duration in seconds."""
    rendered = []
    if engine == "kokoro":
        kokoro = _kokoro_model()
        for i, seg in enumerate(segments, 1):
            log.info("TTS segment %d/%d: %s", i, len(segments), seg.get("title", ""))
            rendered.append(_render_segment_kokoro(seg["turns"], hosts, kokoro, speed))
    elif engine == "gemini":
        key = os.environ.get("GEMINI_API_KEY")
        if not key:
            raise RuntimeError("GEMINI_API_KEY is not set")
        gemini_hosts = [{**h, "voice": h.get("gemini_voice", h.get("voice", "Kore"))} for h in hosts]
        for i, seg in enumerate(segments, 1):
            log.info("TTS segment %d/%d: %s", i, len(segments), seg.get("title", ""))
            rendered.append(_render_segment(seg["turns"], gemini_hosts, mode, model, key))
    else:
        raise ValueError(f"Unknown tts engine {engine!r} (use 'kokoro' or 'gemini')")

    with tempfile.TemporaryDirectory() as tmp:
        wav_path = Path(tmp) / "episode.wav"
        duration = _join_wavs(rendered, wav_path)
        subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-i", str(wav_path),
             "-ac", "1", "-codec:a", "libmp3lame", "-b:a", "64k",
             "-metadata", f"title={title}", "-metadata", f"artist={artist}",
             str(out_mp3)],
            check=True,
        )
    log.info("Podcast: %.1f min, %.1f MB", duration / 60, out_mp3.stat().st_size / 1e6)
    return duration
