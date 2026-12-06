#!/usr/bin/env python3
"""
Легкий локальний сервер Xiaozhi AI (Українська мова + Батьківський журнал запитань)
Працює на Windows / Linux без MySQL, Redis та важких китайських бібліотек.

Оптимізовано під акустику компактного корпусу Waveshare ESP32-S3-Touch-LCD-1.83:
- 1мс високоточний таймер Windows (winmm.timeBeginPeriod) проти мікрофрізів буфера
- Передбуферизація 10 пакетів (600мс із 1200мс черги ESP32) для ідеально плавного потоку
- Акустичний фільтр низьких частот (<190 Гц) + запас по гучності (-6 дБ) та м'який лімітер,
  щоб мініатюрний динамік не хрипів і не перевантажувався на піках.
"""

import asyncio
import base64
import ctypes
import io
import json
import logging
import os
import re
import socket
import sys
import time
import uuid
import wave
from datetime import datetime
from fractions import Fraction
from pathlib import Path

import av
import edge_tts
import httpx
import numpy as np
from aiohttp import WSMsgType, web
from dotenv import load_dotenv

# Вмикаємо 1мс точність системного таймера Windows (замість стандартних 15.6мс),
# щоб Opus пакети відправлялися рівно кожні 60мс без спустошення буфера динаміка!
if sys.platform == "win32":
    try:
        ctypes.windll.winmm.timeBeginPeriod(1)
    except Exception:
        pass

load_dotenv(Path.home() / ".env")
load_dotenv(Path(__file__).parent / ".env")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
log = logging.getLogger("xiaozhi-ua")

BASE_DIR = Path(__file__).resolve().parent
PROJECT_DIR = BASE_DIR.parent
DATA_DIR = Path(os.getenv("XIAOZHI_DATA_DIR", str(BASE_DIR)))
DATA_DIR.mkdir(parents=True, exist_ok=True)
DEFAULT_PROMPT_FILE = Path(
    os.getenv(
        "XIAOZHI_DEFAULT_PROMPT_FILE",
        os.getenv(
            "XIAOZHI_PROMPT_FILE",
            str(BASE_DIR / "system_prompt.txt" if (BASE_DIR / "system_prompt.txt").exists() else PROJECT_DIR / "home_assistant" / "system_prompt.txt"),
        ),
    )
)
CUSTOM_PROMPT_FILE = DATA_DIR / "custom_prompt.txt"
HISTORY_FILE = DATA_DIR / "chat_history.json"

PORT = int(os.getenv("XIAOZHI_PORT", "8000"))
AUDIO_SETTINGS = {
    "voice": os.getenv("XIAOZHI_VOICE", "uk-UA-OstapNeural"),    # Остап (Чоловічий)
    "gain": float(os.getenv("XIAOZHI_AUDIO_GAIN", "0.85")),       # 85%
    "device_volume": int(os.getenv("XIAOZHI_DEVICE_VOLUME", "100")),  # 100%
    "pitch": int(os.getenv("XIAOZHI_VOICE_PITCH", "10")),         # +10 Hz
    "rate": int(os.getenv("XIAOZHI_VOICE_RATE", "5")),            # +5 %
}
DEVICE_SETTINGS_FILE = DATA_DIR / "device_settings.json"
DEVICE_SETTINGS = {
    "theme": "dark",
    "brightness": 40,
    "dim_minutes": 1,
    "off_minutes": 15,
}
if DEVICE_SETTINGS_FILE.exists():
    try:
        DEVICE_SETTINGS.update(json.loads(DEVICE_SETTINGS_FILE.read_text(encoding="utf-8")))
    except Exception:
        pass


def save_device_settings_file() -> None:
    try:
        DEVICE_SETTINGS_FILE.write_text(json.dumps(DEVICE_SETTINGS, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def reload_env_keys() -> None:
    load_dotenv(Path.home() / ".env", override=True)
    load_dotenv(Path(__file__).parent / ".env", override=True)


def get_lan_ip() -> str:
    override = os.getenv("XIAOZHI_HOST_IP")
    if override:
        return override
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"


def load_default_prompt() -> str:
    if DEFAULT_PROMPT_FILE.exists():
        return DEFAULT_PROMPT_FILE.read_text(encoding="utf-8").strip()
    return (
        "Ти — добрий, розумний друг-асистент для 11-річної дитини. "
        "За замовчуванням спілкуйся українською мовою (2-4 речення), цікаво й безпечно. "
        "Якщо дитина звертається англійською, просить сказати англійською або перекласти на англійську чи з англійської — охоче допоможи їй без відмов."
    )


def load_system_prompt() -> str:
    if CUSTOM_PROMPT_FILE.exists():
        custom = CUSTOM_PROMPT_FILE.read_text(encoding="utf-8").strip()
        if custom:
            return custom
    return load_default_prompt()


def load_history() -> list:
    if HISTORY_FILE.exists():
        try:
            return json.loads(HISTORY_FILE.read_text(encoding="utf-8"))
        except Exception:
            return []
    return []


def append_history(device_id: str, question: str, answer: str, emotion: str = "happy") -> None:
    items = load_history()
    items.insert(
        0,
        {
            "id": uuid.uuid4().hex[:8],
            "timestamp": datetime.now().strftime("%d.%m.%Y %H:%M:%S"),
            "device_id": device_id,
            "question": question,
            "answer": answer,
            "emotion": emotion,
        },
    )
    items = items[:500]
    HISTORY_FILE.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")


# ==============================================================================
# Аудіо DSP та Opus <-> PCM (чистий звук для малого динаміка без похрипування)
# ==============================================================================


class OpusStreamDecoder:
    """Декодує вхідні 60ms Opus пакети з мікрофона ESP32 у 16kHz mono int16 PCM."""

    def __init__(self) -> None:
        self.codec = av.CodecContext.create("libopus", "r")
        self.resampler = av.AudioResampler(format="s16", layout="mono", rate=16000)

    def decode_packet(self, raw_opus: bytes) -> bytes:
        if not raw_opus:
            return b""
        try:
            pkt = av.Packet(raw_opus)
            frames = self.codec.decode(pkt)
            out = bytearray()
            for frame in frames:
                for resampled in self.resampler.resample(frame):
                    out.extend(bytes(resampled.planes[0]))
            return bytes(out)
        except Exception as e:
            log.debug(f"Помилка декодування Opus пакета: {e}")
            return b""


def pcm16_to_wav_bytes(pcm_bytes: bytes, sample_rate: int = 16000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)
    return buf.getvalue()


def clean_small_speaker_dsp(samples_f32: np.ndarray, sample_rate: int = 24000, gain: float = 0.45) -> np.ndarray:
    """
    Прибирає похрипування малого динаміка у корпусі:
    1) Двокаскадний фільтр верхніх частот (HPF ~190 Гц) зрізає суб-басовий гул,
       який розгойдує мембрану маленького динаміка.
    2) Зниження амплітуди (gain=0.45) + м'який tanh-лімітер повністю усувають кліпінг ЦАП ES8311.
    """
    if len(samples_f32) == 0:
        return np.zeros(0, dtype=np.int16)

    # Biquad Butterworth High-Pass Filter (fc = 190 Hz @ 24000 Hz)
    fc = 190.0
    w0 = 2.0 * np.pi * fc / sample_rate
    cos_w0 = np.cos(w0)
    alpha = np.sin(w0) / np.sqrt(2.0)

    b0 = (1.0 + cos_w0) / 2.0
    b1 = -(1.0 + cos_w0)
    b2 = (1.0 + cos_w0) / 2.0
    a0 = 1.0 + alpha
    a1 = -2.0 * cos_w0
    a2 = 1.0 - alpha

    b0 /= a0
    b1 /= a0
    b2 /= a0
    a1 /= a0
    a2 /= a0

    # Швидка фільтрація (Direct Form II Transposed)
    x = samples_f32.astype(np.float64)
    y = np.empty_like(x)
    z1 = 0.0
    z2 = 0.0
    for i in range(len(x)):
        xi = x[i]
        yi = b0 * xi + z1
        z1 = b1 * xi - a1 * yi + z2
        z2 = b2 * xi - a2 * yi
        y[i] = yi

    # Плавний fade-in / fade-out (15мс), щоб не було клацання на старті та в кінці
    fade_len = min(int(sample_rate * 0.015), len(y) // 4)
    if fade_len > 0:
        y[:fade_len] *= np.linspace(0.0, 1.0, fade_len)
        y[-fade_len:] *= np.linspace(1.0, 0.0, fade_len)

    # Масштабування та м'який лімітер без жорсткого зрізу вершин
    y = np.tanh(y * gain * 1.15) * 0.88
    return np.clip(y * 32767.0, -32767, 32767).astype(np.int16)


def mp3_bytes_to_f32(mp3_bytes: bytes, sample_rate: int = 24000) -> np.ndarray:
    """Декодує MP3 байти від EdgeTTS у моно float32 масив @ sample_rate."""
    in_container = av.open(io.BytesIO(mp3_bytes), format="mp3")
    resampler = av.AudioResampler(format="flt", layout="mono", rate=sample_rate)

    flt_chunks: list[np.ndarray] = []
    for frame in in_container.decode(audio=0):
        for rframe in resampler.resample(frame):
            flt_chunks.append(rframe.to_ndarray().reshape(-1))
    for rframe in resampler.resample(None):
        flt_chunks.append(rframe.to_ndarray().reshape(-1))

    if not flt_chunks:
        return np.zeros(0, dtype=np.float32)
    return np.concatenate(flt_chunks)


def f32_to_opus_frames(
    samples_f32: np.ndarray, sample_rate: int = 24000, frame_ms: int = 60, gain: float = 0.45
) -> list[bytes]:
    """Обробляє float32 PCM через DSP-фільтр малого динаміка та кодує у рівні 60ms Opus фрейми."""
    if len(samples_f32) == 0:
        return []
    pcm_i16 = clean_small_speaker_dsp(samples_f32, sample_rate=sample_rate, gain=gain)

    samples_per_frame = (sample_rate * frame_ms) // 1000  # 1440 семплів при 24kHz 60ms
    remainder = len(pcm_i16) % samples_per_frame
    if remainder != 0:
        pcm_i16 = np.pad(pcm_i16, (0, samples_per_frame - remainder), mode="constant")

    encoder = av.CodecContext.create("libopus", "w")
    encoder.sample_rate = sample_rate
    encoder.layout = "mono"
    encoder.format = "s16"
    encoder.bit_rate = 48000
    encoder.time_base = Fraction(1, sample_rate)
    encoder.options = {
        "frame_duration": str(frame_ms),
        "vbr": "off",
        "application": "audio",
        "compression_level": "10",
    }
    encoder.open()

    opus_packets: list[bytes] = []
    pts = 0
    for offset in range(0, len(pcm_i16), samples_per_frame):
        chunk = pcm_i16[offset : offset + samples_per_frame].reshape(1, -1)
        aframe = av.AudioFrame.from_ndarray(chunk, format="s16", layout="mono")
        aframe.sample_rate = sample_rate
        aframe.pts = pts
        aframe.time_base = Fraction(1, sample_rate)
        pts += samples_per_frame
        for pkt in encoder.encode(aframe):
            if pkt.size > 0:
                opus_packets.append(bytes(pkt))

    for pkt in encoder.encode(None):
        if pkt.size > 0:
            opus_packets.append(bytes(pkt))

    return opus_packets


def mp3_bytes_to_opus_frames(
    mp3_bytes: bytes, sample_rate: int = 24000, frame_ms: int = 60, gain: float = 0.45
) -> list[bytes]:
    """Перетворює MP3 від EdgeTTS (через float32 без кліпінгу) на рівні 60ms Opus фрейми."""
    samples_f32 = mp3_bytes_to_f32(mp3_bytes, sample_rate=sample_rate)
    return f32_to_opus_frames(samples_f32, sample_rate=sample_rate, frame_ms=frame_ms, gain=gain)


def split_uk_en_segments(text: str, uk_voice: str) -> list[tuple[str, str]]:
    """Розбиває змішаний українсько-англійський текст на сегменти з відповідним голосом (UA / EN)."""
    is_female = any(k in uk_voice for k in ("Polina", "Aria", "Emma", "Sonia", "Jenny"))
    en_voice = "en-US-AriaNeural" if is_female else "en-US-AndrewNeural"
    if not uk_voice.startswith("uk-"):
        return [(uk_voice, text)]

    has_cyr = bool(re.search(r"[А-Яа-яІіЇїЄєҐґ]", text))
    has_lat = bool(re.search(r"[A-Za-z]", text))
    if not has_lat:
        return [(uk_voice, text)]
    if not has_cyr:
        return [(en_voice, text)]

    tokens = re.findall(r"\S+\s*", text)
    segments: list[tuple[str, str]] = []
    cur_lang: str | None = None
    cur_buf: list[str] = []

    for tok in tokens:
        tok_has_cyr = bool(re.search(r"[А-Яа-яІіЇїЄєҐґ]", tok))
        tok_has_lat = bool(re.search(r"[A-Za-z]", tok))
        if tok_has_cyr:
            lang = "uk"
        elif tok_has_lat:
            lang = "en"
        else:
            lang = cur_lang

        if cur_lang is None:
            cur_lang = lang
            cur_buf.append(tok)
        elif lang == cur_lang or lang is None:
            cur_buf.append(tok)
        else:
            seg_text = "".join(cur_buf).strip()
            if seg_text:
                segments.append((uk_voice if cur_lang == "uk" else en_voice, seg_text))
            cur_lang = lang
            cur_buf = [tok]

    if cur_buf:
        seg_text = "".join(cur_buf).strip()
        if seg_text:
            segments.append((uk_voice if (cur_lang or "uk") == "uk" else en_voice, seg_text))

    return segments or [(uk_voice, text)]


async def _synthesize_segment_mp3(seg_voice: str, seg_text: str, rate_str: str, pitch_str: str) -> bytes:
    communicate = edge_tts.Communicate(text=seg_text, voice=seg_voice, rate=rate_str, pitch=pitch_str)
    mp3_buf = bytearray()
    async for chunk in communicate.stream():
        if chunk["type"] == "audio":
            mp3_buf.extend(chunk["data"])
    return bytes(mp3_buf)


async def synthesize_ukrainian_opus(text: str) -> list[bytes]:
    voice = AUDIO_SETTINGS["voice"]
    gain = AUDIO_SETTINGS["gain"]
    pitch_str = f"{int(AUDIO_SETTINGS['pitch']):+d}Hz"
    rate_str = f"{int(AUDIO_SETTINGS['rate']):+d}%"

    segments = split_uk_en_segments(text, voice)
    if len(segments) == 1:
        mp3_bytes = await _synthesize_segment_mp3(segments[0][0], segments[0][1], rate_str, pitch_str)
        if not mp3_bytes:
            return []
        return await asyncio.to_thread(mp3_bytes_to_opus_frames, mp3_bytes, 24000, 60, gain)

    mp3_parts = await asyncio.gather(
        *(_synthesize_segment_mp3(v, t, rate_str, pitch_str) for v, t in segments)
    )

    def _merge_and_encode(parts: list[bytes]) -> list[bytes]:
        pause = np.zeros(int(24000 * 0.035), dtype=np.float32)
        combined: list[np.ndarray] = []
        for b in parts:
            if not b:
                continue
            arr = mp3_bytes_to_f32(b, sample_rate=24000)
            if len(arr) > 0:
                if combined:
                    combined.append(pause)
                combined.append(arr)
        if not combined:
            return []
        return f32_to_opus_frames(np.concatenate(combined), sample_rate=24000, frame_ms=60, gain=gain)

    return await asyncio.to_thread(_merge_and_encode, list(mp3_parts))


# ==============================================================================
# ШІ-ядро: STT (Whisper / Gemini Audio) + LLM (Gemini / Groq / OpenAI)
# ==============================================================================

ALLOWED_EMOTIONS = {
    "neutral", "happy", "laughing", "funny", "sad", "angry", "crying",
    "loving", "embarrassed", "surprised", "shocked", "thinking", "winking",
    "cool", "relaxed", "delicious", "kissy", "confident", "sleepy", "silly", "confused"
}


def get_active_provider_info() -> dict:
    reload_env_keys()
    gemini_key = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
    groq_key = os.getenv("GROQ_API_KEY")
    openai_key = os.getenv("OPENAI_API_KEY")
    return {
        "has_gemini": bool(gemini_key),
        "has_groq": bool(groq_key),
        "has_openai": bool(openai_key),
        "ready": bool(gemini_key or groq_key or openai_key),
    }


async def transcribe_whisper_api(wav_bytes: bytes, api_key: str, base_url: str, model: str) -> str:
    async with httpx.AsyncClient(timeout=25.0) as client:
        files = {"file": ("speech.wav", wav_bytes, "audio/wav")}
        data = {
            "model": model,
            "prompt": "Розмова дитини українською або англійською мовою. Привіт! Hello, how do you say this in English?",
            "response_format": "json",
        }
        resp = await client.post(
            f"{base_url.rstrip('/')}/audio/transcriptions",
            headers={"Authorization": f"Bearer {api_key}"},
            data=data,
            files=files,
        )
        resp.raise_for_status()
        return resp.json().get("text", "").strip()


async def ask_gemini_text_or_audio(
    api_key: str,
    history: list[dict],
    user_text: str | None = None,
    wav_bytes: bytes | None = None,
) -> tuple[str, str, str]:
    system_prompt = load_system_prompt() + (
        "\n\nВАЖЛИВО: За замовчуванням відповідай українською мовою, АЛЕ якщо дитина звертається англійською, "
        "просить сказати щось англійською або перекласти на англійську чи з англійської — не відмовляй і охоче допоможи "
        "(англійські слова пиши латиницею, щоб синтезатор озвучив їх правильною англійською вимовою).\n"
        "Відповідай СТРОГО у форматі JSON без markdown-обгорток:\n"
        '{"transcript": "розпізнані слова дитини українською або англійською (або порожній рядок, якщо тиша/шум)", '
        '"emotion": "одна емоція з переліку: happy, funny, thinking, surprised, cool, loving, neutral", '
        '"reply": "твоя відповідь дитині для озвучення голосом (2-4 речення без символів форматування * або #)"}'
    )

    contents = []
    for turn in history[-8:]:
        contents.append({"role": "user", "parts": [{"text": turn["q"]}]})
        contents.append(
            {
                "role": "model",
                "parts": [
                    {
                        "text": json.dumps(
                            {"transcript": turn["q"], "emotion": "happy", "reply": turn["a"]},
                            ensure_ascii=False,
                        )
                    }
                ],
            }
        )

    if wav_bytes is not None:
        b64_audio = base64.b64encode(wav_bytes).decode("ascii")
        contents.append(
            {
                "role": "user",
                "parts": [
                    {"inline_data": {"mime_type": "audio/wav", "data": b64_audio}},
                    {"text": "Розпізнай голосове звернення дитини (українською або англійською) та дай відповідь у JSON."},
                ],
            }
        )
    else:
        contents.append({"role": "user", "parts": [{"text": user_text or ""}]})

    payload = {
        "system_instruction": {"parts": [{"text": system_prompt}]},
        "contents": contents,
        "generationConfig": {
            "temperature": 0.7,
            "responseMimeType": "application/json",
        },
        "safetySettings": [
            {"category": "HARM_CATEGORY_HARASSMENT", "threshold": "BLOCK_LOW_AND_ABOVE"},
            {"category": "HARM_CATEGORY_HATE_SPEECH", "threshold": "BLOCK_LOW_AND_ABOVE"},
            {"category": "HARM_CATEGORY_SEXUALLY_EXPLICIT", "threshold": "BLOCK_LOW_AND_ABOVE"},
            {"category": "HARM_CATEGORY_DANGEROUS_CONTENT", "threshold": "BLOCK_LOW_AND_ABOVE"},
        ],
    }

    models_to_try = ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]
    clean_key = api_key.strip().strip('"').strip("'")
    async with httpx.AsyncClient(timeout=20.0) as client:
        last_err = None
        for model_name in models_to_try:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent"
            try:
                resp = await client.post(url, headers={"x-goog-api-key": clean_key}, json=payload)
            except Exception as exc:
                last_err = f"{model_name} timeout/net: {type(exc).__name__}"
                continue
            if resp.status_code in (404, 429, 503):
                last_err = f"Model {model_name} HTTP {resp.status_code}"
                continue
            resp.raise_for_status()
            data = resp.json()
            candidates = data.get("candidates", [])
            if not candidates:
                return (
                    user_text or "(Заблоковано фільтром безпеки)",
                    "Це досить доросла або чутлива тема — краще обговорити її з батьками. Хочеш розповім цікавий факт про космос?",
                    "thinking",
                )
            raw_text = candidates[0].get("content", {}).get("parts", [{}])[0].get("text", "{}")
            parsed = json.loads(raw_text)
            transcript = (user_text or parsed.get("transcript", "")).strip()
            reply = parsed.get("reply", "").replace("*", "").replace("#", "").strip()
            emotion = parsed.get("emotion", "happy").strip().lower()
            if emotion not in ALLOWED_EMOTIONS:
                emotion = "happy"
            return transcript, reply, emotion
        raise RuntimeError(f"Помилка виклику Gemini: {last_err}")


async def ask_openai_compatible_llm(
    api_key: str, base_url: str, model: str, history: list[dict], user_text: str
) -> tuple[str, str]:
    system_prompt = load_system_prompt() + (
        "\n\nЗа замовчуванням відповідай українською мовою, але якщо дитина питає англійською або просить сказати/перекласти "
        "англійською чи з англійської — не відмовляй і охоче допоможи (англійські слова пиши латиницею).\n"
        'Відповідай СТРОГО у форматі JSON: {"emotion": "happy|thinking|surprised|funny|cool|neutral", '
        '"reply": "твоя коротка відповідь на 2-4 речення без зірочок чи списків"}'
    )
    messages = [{"role": "system", "content": system_prompt}]
    for turn in history[-8:]:
        messages.append({"role": "user", "content": turn["q"]})
        messages.append(
            {
                "role": "assistant",
                "content": json.dumps({"emotion": "happy", "reply": turn["a"]}, ensure_ascii=False),
            }
        )
    messages.append({"role": "user", "content": user_text})

    async with httpx.AsyncClient(timeout=25.0) as client:
        resp = await client.post(
            f"{base_url.rstrip('/')}/chat/completions",
            headers={"Authorization": f"Bearer {api_key}"},
            json={
                "model": model,
                "messages": messages,
                "temperature": 0.7,
                "response_format": {"type": "json_object"},
            },
        )
        resp.raise_for_status()
        raw = resp.json()["choices"][0]["message"]["content"]
        parsed = json.loads(raw)
        reply = parsed.get("reply", "").replace("*", "").replace("#", "").strip()
        emotion = parsed.get("emotion", "happy").strip().lower()
        if emotion not in ALLOWED_EMOTIONS:
            emotion = "happy"
        return reply, emotion


async def process_voice_or_text_turn(
    history: list[dict], pcm_bytes: bytes | None = None, direct_text: str | None = None
) -> tuple[str, str, str]:
    reload_env_keys()
    gemini_key = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
    groq_key = os.getenv("GROQ_API_KEY")
    openai_key = os.getenv("OPENAI_API_KEY")

    if not (gemini_key or groq_key or openai_key):
        return (
            direct_text or "Перевірка зв'язку",
            "Привіт! Тепер мій голос відфільтрований і звучить м'яко та чисто! Додай ключ Gemini на комп'ютері, і зможемо розмовляти про все на світі.",
            "happy",
        )

    wav_bytes = pcm16_to_wav_bytes(pcm_bytes, 16000) if pcm_bytes else None
    user_text = direct_text

    if user_text is None and wav_bytes is not None:
        if groq_key:
            user_text = await transcribe_whisper_api(
                wav_bytes, groq_key, "https://api.groq.com/openai/v1", "whisper-large-v3-turbo"
            )
        elif openai_key:
            user_text = await transcribe_whisper_api(
                wav_bytes, openai_key, "https://api.openai.com/v1", "whisper-1"
            )

    if user_text is not None and len(user_text.strip()) < 2:
        return "", "", "neutral"

    if gemini_key:
        if user_text is not None:
            return await ask_gemini_text_or_audio(gemini_key, history, user_text=user_text)
        return await ask_gemini_text_or_audio(gemini_key, history, wav_bytes=wav_bytes)

    if groq_key and user_text:
        reply, emotion = await ask_openai_compatible_llm(
            groq_key, "https://api.groq.com/openai/v1", "llama-3.3-70b-versatile", history, user_text
        )
        return user_text, reply, emotion

    if openai_key and user_text:
        reply, emotion = await ask_openai_compatible_llm(
            openai_key, "https://api.openai.com/v1", "gpt-4o-mini", history, user_text
        )
        return user_text, reply, emotion

    return "", "", "neutral"


# ==============================================================================
# Стан підключених пристроїв та HTTP / WebSocket обробники Xiaozhi
# ==============================================================================

CONNECTED_DEVICES: dict[str, dict] = {}
ACTIVE_WEBSOCKETS: dict[str, tuple[web.WebSocketResponse, str]] = {}
CONVERSATION_MEMORY: dict[str, list[dict]] = {}
LAST_LOW_BATT_WARN: dict[str, float] = {}


async def send_mcp_tool(
    ws: web.WebSocketResponse, session_id: str, name: str, arguments: dict, req_id: int | None = None
) -> None:
    """Надсилає довільну MCP команду платі (tools/call)."""
    if ws.closed:
        return
    mcp_call = {
        "session_id": session_id,
        "type": "mcp",
        "payload": {
            "jsonrpc": "2.0",
            "id": req_id if req_id is not None else int(time.time() * 1000) % 100000,
            "method": "tools/call",
            "params": {
                "name": name,
                "arguments": arguments,
            },
        },
    }
    try:
        await ws.send_json(mcp_call)
    except Exception:
        pass


async def set_board_speaker_volume(ws: web.WebSocketResponse, session_id: str, volume: int) -> None:
    """Надсилає MCP команду платі для встановлення апаратної гучності ES8311 (0..100)."""
    await send_mcp_tool(ws, session_id, "self.audio_speaker.set_volume", {"volume": max(10, min(100, int(volume)))})


async def apply_device_settings(ws: web.WebSocketResponse, session_id: str) -> None:
    """Синхронізує тему, яскравість та таймери сну/вимкнення з платою."""
    await send_mcp_tool(ws, session_id, "self.screen.set_theme", {"theme": DEVICE_SETTINGS["theme"]})
    await send_mcp_tool(ws, session_id, "self.screen.set_brightness", {"brightness": int(DEVICE_SETTINGS["brightness"])})
    await send_mcp_tool(
        ws,
        session_id,
        "self.power.set_sleep_timer",
        {"dim_minutes": int(DEVICE_SETTINGS["dim_minutes"]), "off_minutes": int(DEVICE_SETTINGS["off_minutes"])},
    )
    await send_mcp_tool(ws, session_id, "self.get_device_status", {}, req_id=99001)


async def handle_ota(request: web.Request) -> web.Response:
    device_id = request.headers.get("Device-Id", "unknown-device")
    client_id = request.headers.get("Client-Id", "")
    user_agent = request.headers.get("User-Agent", "")
    lan_ip = get_lan_ip()

    req_host = request.host.split(":")[0] if request.host else lan_ip
    ws_host = req_host if req_host not in ("localhost", "127.0.0.1") else lan_ip
    ws_url = f"ws://{ws_host}:{PORT}/xiaozhi/v1/"

    log.info(f"[OTA] Запит конфігурації від плати Device-Id={device_id} ({user_agent}) -> видаємо {ws_url}")
    CONNECTED_DEVICES[device_id] = {
        "device_id": device_id,
        "client_id": client_id,
        "user_agent": user_agent,
        "last_seen": datetime.now().strftime("%H:%M:%S"),
        "state": "OTA підключено",
    }

    now_ms = int(time.time() * 1000)
    tz_offset_min = int(datetime.now().astimezone().utcoffset().total_seconds() // 60)

    return web.json_response(
        {
            "websocket": {
                "url": ws_url,
                "token": "local-child-assistant",
                "version": 1,
            },
            "server_time": {
                "timestamp": now_ms,
                "timezone_offset": tz_offset_min,
            },
            "firmware": {
                "version": "2.6.0",
                "url": "",
            },
        }
    )


async def handle_websocket(request: web.Request) -> web.WebSocketResponse:
    ws = web.WebSocketResponse(heartbeat=30.0)
    await ws.prepare(request)

    device_id = request.headers.get("Device-Id", "esp32-device")
    session_id = str(uuid.uuid4())
    log.info(f"[WS] Плата {device_id} відкрила аудіоканал (session={session_id[:8]})")

    CONNECTED_DEVICES[device_id] = {
        "device_id": device_id,
        "last_seen": datetime.now().strftime("%H:%M:%S"),
        "state": "Онлайн (Слухає)",
    }
    ACTIVE_WEBSOCKETS[device_id] = (ws, session_id)
    history = CONVERSATION_MEMORY.setdefault(device_id, [])

    decoder = OpusStreamDecoder()
    pcm_buffer = bytearray()
    pre_roll: list[bytes] = []

    listening_mode = "auto"
    is_listening = False
    speech_detected = False
    speech_frames = 0
    silence_frames = 0
    total_speech_frames = 0

    abort_event = asyncio.Event()
    tts_task: asyncio.Task | None = None
    processing_lock = asyncio.Lock()

    def reset_vad() -> None:
        nonlocal speech_detected, speech_frames, silence_frames, total_speech_frames
        pcm_buffer.clear()
        pre_roll.clear()
        speech_detected = False
        speech_frames = 0
        silence_frames = 0
        total_speech_frames = 0

    async def speak_reply(audio_pcm: bytes) -> None:
        async with processing_lock:
            abort_event.clear()
            try:
                log.info(f"[AI] Обробляю голосовий запит ({len(audio_pcm) / 32000:.1f} сек)...")
                await ws.send_json({"session_id": session_id, "type": "llm", "emotion": "thinking", "text": "🤔"})

                transcript, reply, emotion = await process_voice_or_text_turn(history, pcm_bytes=audio_pcm)
                if abort_event.is_set() or ws.closed:
                    return

                if not transcript or not reply:
                    log.info("[AI] Тиша або нерозбірливий шум — повертаюсь до очікування.")
                    await ws.send_json({"session_id": session_id, "type": "llm", "emotion": "neutral"})
                    return

                log.info(f"[Дитина] >> {transcript}")
                t_low = transcript.lower()
                if "тем" in t_low and ("темн" in t_low or "ніч" in t_low):
                    DEVICE_SETTINGS["theme"] = "dark"
                    save_device_settings_file()
                    await send_mcp_tool(ws, session_id, "self.screen.set_theme", {"theme": "dark"})
                    reply, emotion = "Готово! Увімкнув темну тему на екрані.", "happy"
                elif "тем" in t_low and ("світл" in t_low or "денн" in t_low or "біл" in t_low):
                    DEVICE_SETTINGS["theme"] = "light"
                    save_device_settings_file()
                    await send_mcp_tool(ws, session_id, "self.screen.set_theme", {"theme": "light"})
                    reply, emotion = "Готово! Увімкнув світлу тему на екрані.", "happy"
                log.info(f"[Бот ({emotion})] << {reply}")

                history.append({"q": transcript, "a": reply})
                if len(history) > 12:
                    del history[:-12]
                append_history(device_id, transcript, reply, emotion)

                await ws.send_json({"session_id": session_id, "type": "stt", "text": transcript})
                await ws.send_json({"session_id": session_id, "type": "llm", "emotion": emotion})

                sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", reply.strip()) if s.strip()]
                if not sentences:
                    sentences = [reply.strip()]
                tts_tasks = [asyncio.create_task(synthesize_ukrainian_opus(s)) for s in sentences]
                first_frames = await tts_tasks[0]
                if abort_event.is_set() or ws.closed or not first_frames:
                    for t in tts_tasks:
                        t.cancel()
                    return

                CONNECTED_DEVICES[device_id]["state"] = "Відповідає"
                await ws.send_json({"session_id": session_id, "type": "tts", "state": "start"})
                await asyncio.sleep(0.02)
                await ws.send_json(
                    {"session_id": session_id, "type": "tts", "state": "sentence_start", "text": reply}
                )

                # Подаємо перші 5 пакетів (300мс) для швидкого старту, далі по 60мс
                prebuffer = 5
                total_sent_frames = 0
                for s_idx, t in enumerate(tts_tasks):
                    opus_frames = first_frames if s_idx == 0 else await t
                    if not opus_frames or abort_event.is_set() or ws.closed:
                        break
                    start_t = None
                    local_pre = prebuffer if s_idx == 0 else 0
                    for idx, frame in enumerate(opus_frames):
                        if abort_event.is_set() or ws.closed:
                            log.info("[TTS] Перервано користувачем (barge-in).")
                            break
                        await ws.send_bytes(frame)
                        total_sent_frames += 1
                        if local_pre > 0 and idx == local_pre - 1:
                            start_t = time.perf_counter()
                        elif local_pre == 0 and idx == 0:
                            start_t = time.perf_counter()
                        elif idx >= local_pre and start_t is not None:
                            target_elapsed = (idx - max(0, local_pre - 1)) * 0.060
                            sleep_for = target_elapsed - (time.perf_counter() - start_t)
                            if sleep_for > 0.001:
                                await asyncio.sleep(sleep_for)
                    if abort_event.is_set() or ws.closed:
                        break

                if abort_event.is_set():
                    for t in tts_tasks:
                        if not t.done():
                            t.cancel()

                if not ws.closed and not abort_event.is_set():
                    buffered_tail = min(total_sent_frames, prebuffer) * 0.060 + 0.10
                    await asyncio.sleep(buffered_tail)
                    await ws.send_json({"session_id": session_id, "type": "tts", "state": "stop"})
                    CONNECTED_DEVICES[device_id]["state"] = "Онлайн (Слухає)"

            except Exception as e:
                log.exception(f"[AI] Помилка обробки ходу: {e}")
                if not ws.closed:
                    await ws.send_json({"session_id": session_id, "type": "tts", "state": "stop"})

    async def speak_direct_text(text: str, emotion: str = "sad") -> None:
        async with turn_lock:
            abort_event.clear()
            try:
                await ws.send_json({"session_id": session_id, "type": "llm", "emotion": emotion})
                opus_frames = await synthesize_ukrainian_opus(text)
                if abort_event.is_set() or ws.closed or not opus_frames:
                    return
                await ws.send_json({"session_id": session_id, "type": "tts", "state": "start"})
                await asyncio.sleep(0.08)
                await ws.send_json({"session_id": session_id, "type": "tts", "state": "sentence_start", "text": text})
                prebuffer = 8
                start_t = None
                for idx, frame in enumerate(opus_frames):
                    if abort_event.is_set() or ws.closed:
                        break
                    await ws.send_bytes(frame)
                    if idx == prebuffer - 1:
                        start_t = time.perf_counter()
                    elif idx >= prebuffer and start_t is not None:
                        sleep_for = (idx - prebuffer + 1) * 0.060 - (time.perf_counter() - start_t)
                        if sleep_for > 0.001:
                            await asyncio.sleep(sleep_for)
                if not ws.closed and not abort_event.is_set():
                    await asyncio.sleep(min(len(opus_frames), prebuffer) * 0.060 + 0.12)
                    await ws.send_json({"session_id": session_id, "type": "tts", "state": "stop"})
            except Exception as e:
                log.warning(f"[TTS] Помилка прямого озвучування: {e}")

    def launch_turn(audio_pcm: bytes) -> None:
        nonlocal tts_task
        if len(audio_pcm) < 9600:
            return
        if tts_task and not tts_task.done():
            abort_event.set()
        tts_task = asyncio.create_task(speak_reply(audio_pcm))

    try:
        async for msg in ws:
            CONNECTED_DEVICES[device_id]["last_seen"] = datetime.now().strftime("%H:%M:%S")
            if msg.type == WSMsgType.TEXT:
                data = json.loads(msg.data)
                mtype = data.get("type")

                if mtype == "hello":
                    await ws.send_json(
                        {
                            "type": "hello",
                            "transport": "websocket",
                            "session_id": session_id,
                            "audio_params": {
                                "format": "opus",
                                "sample_rate": 24000,
                                "channels": 1,
                                "frame_duration": 60,
                            },
                        }
                    )
                    # Встановлюємо комфортну апаратну гучність ES8311 без спотворень підсилювача
                    await set_board_speaker_volume(ws, session_id, AUDIO_SETTINGS["device_volume"])
                    await apply_device_settings(ws, session_id)

                elif mtype == "listen":
                    state = data.get("state")
                    if state == "start":
                        listening_mode = data.get("mode", "auto")
                        is_listening = True
                        reset_vad()
                        log.info(f"[WS] Слухаю мікрофон (режим={listening_mode})")
                    elif state == "stop":
                        is_listening = False
                        captured = bytes(pcm_buffer)
                        reset_vad()
                        if captured:
                            launch_turn(captured)
                    elif state == "detect":
                        log.info(f"[WS] Спрацювало активаційне слово: {data.get('text', '')}")
                        abort_event.set()
                        reset_vad()
                elif mtype == "abort":
                    log.info("[WS] Отримано сигнал abort від плати")
                    abort_event.set()
                    reset_vad()
                elif mtype == "mcp":
                    payload = data.get("payload") or {}
                    if payload.get("id") == 99001:
                        try:
                            text_val = payload["result"]["content"][0]["text"]
                            status_json = json.loads(text_val)
                            batt = status_json.get("battery") or {}
                            lvl = batt.get("level")
                            chg = bool(batt.get("charging", False))
                            if lvl is not None:
                                CONNECTED_DEVICES[device_id]["battery"] = f"{lvl}%{' ⚡' if chg else ''}"
                                log.info(f"[Battery] Рівень АКБ: {lvl}% (зарядка={chg})")
                                if int(lvl) <= 15 and not chg:
                                    now_ts = time.time()
                                    if now_ts - LAST_LOW_BATT_WARN.get(device_id, 0) >= 300:
                                        LAST_LOW_BATT_WARN[device_id] = now_ts
                                        if not (tts_task and not tts_task.done()):
                                            tts_task = asyncio.create_task(
                                                speak_direct_text(
                                                    f"Увага! У мене залишилося мало заряду — {lvl} відсотків. Заряди мене, будь ласка!",
                                                    "sad",
                                                )
                                            )
                        except Exception as e:
                            log.debug(f"[MCP] Не вдалося розібрати статус батареї: {e}")

            elif msg.type == WSMsgType.BINARY:
                if not is_listening:
                    continue
                if tts_task and not tts_task.done():
                    continue

                pcm_chunk = decoder.decode_packet(msg.data)
                if not pcm_chunk:
                    continue

                if listening_mode == "manual":
                    pcm_buffer.extend(pcm_chunk)
                    continue

                samples = np.frombuffer(pcm_chunk, dtype=np.int16).astype(np.float32)
                rms = float(np.sqrt(np.mean(samples * samples))) if len(samples) else 0.0

                if not speech_detected:
                    pre_roll.append(pcm_chunk)
                    if len(pre_roll) > 6:
                        pre_roll.pop(0)
                    if rms > 380.0:
                        speech_frames += 1
                        if speech_frames >= 2:
                            speech_detected = True
                            for pr in pre_roll:
                                pcm_buffer.extend(pr)
                            pre_roll.clear()
                            total_speech_frames = speech_frames
                            silence_frames = 0
                    else:
                        speech_frames = 0
                else:
                    pcm_buffer.extend(pcm_chunk)
                    total_speech_frames += 1
                    if rms < 240.0:
                        silence_frames += 1
                    else:
                        silence_frames = 0

                    if silence_frames >= 10 or total_speech_frames >= 300:
                        captured = bytes(pcm_buffer)
                        reset_vad()
                        launch_turn(captured)

    except Exception as e:
        log.warning(f"[WS] З'єднання закрито з помилкою: {e}")
    finally:
        abort_event.set()
        ACTIVE_WEBSOCKETS.pop(device_id, None)
        if device_id in CONNECTED_DEVICES:
            CONNECTED_DEVICES[device_id]["state"] = "Офлайн (Очікування)"
        log.info(f"[WS] Плата {device_id} відключилася.")

    return ws


# ==============================================================================
# Веб-панель для батьків (Налаштування звуку + Список запитань дитини)
# ==============================================================================


async def handle_api_history(request: web.Request) -> web.Response:
    return web.json_response(
        {
            "providers": get_active_provider_info(),
            "devices": list(CONNECTED_DEVICES.values()),
            "history": load_history(),
            "lan_ip": get_lan_ip(),
            "port": PORT,
            "audio": AUDIO_SETTINGS,
            "device_settings": DEVICE_SETTINGS,
        }
    )


async def handle_api_device_settings(request: web.Request) -> web.Response:
    body = await request.json()
    if "theme" in body and body["theme"] in ("light", "dark"):
        DEVICE_SETTINGS["theme"] = body["theme"]
    if "brightness" in body:
        DEVICE_SETTINGS["brightness"] = max(10, min(100, int(body["brightness"])))
    if "dim_minutes" in body:
        DEVICE_SETTINGS["dim_minutes"] = max(0, min(1440, int(body["dim_minutes"])))
    if "off_minutes" in body:
        DEVICE_SETTINGS["off_minutes"] = max(0, min(1440, int(body["off_minutes"])))
    save_device_settings_file()
    for ws, sid in list(ACTIVE_WEBSOCKETS.values()):
        await apply_device_settings(ws, sid)
    log.info(f"[Device] Оновлено параметри екрана/живлення: {DEVICE_SETTINGS}")
    return web.json_response({"ok": True, "device_settings": DEVICE_SETTINGS})


async def handle_api_audio_settings(request: web.Request) -> web.Response:
    body = await request.json()
    if "voice" in body and isinstance(body["voice"], str) and body["voice"].strip():
        AUDIO_SETTINGS["voice"] = body["voice"].strip()
    if "gain" in body:
        AUDIO_SETTINGS["gain"] = max(0.15, min(1.3, float(body["gain"])))
    if "pitch" in body:
        AUDIO_SETTINGS["pitch"] = max(-40, min(40, int(body["pitch"])))
    if "rate" in body:
        AUDIO_SETTINGS["rate"] = max(-30, min(40, int(body["rate"])))
    if "device_volume" in body:
        vol = max(15, min(100, int(body["device_volume"])))
        AUDIO_SETTINGS["device_volume"] = vol
        for ws, sid in list(ACTIVE_WEBSOCKETS.values()):
            await set_board_speaker_volume(ws, sid, vol)
    log.info(f"[Audio] Оновлено параметри звуку: {AUDIO_SETTINGS}")
    return web.json_response({"ok": True, "audio": AUDIO_SETTINGS})


async def handle_api_prompt_get(request: web.Request) -> web.Response:
    is_custom = CUSTOM_PROMPT_FILE.exists() and bool(CUSTOM_PROMPT_FILE.read_text(encoding="utf-8").strip())
    return web.json_response(
        {
            "prompt": load_system_prompt(),
            "default_prompt": load_default_prompt(),
            "is_custom": is_custom,
        }
    )


async def handle_api_prompt_save(request: web.Request) -> web.Response:
    body = await request.json()
    if body.get("reset"):
        if CUSTOM_PROMPT_FILE.exists():
            CUSTOM_PROMPT_FILE.unlink()
        log.info("[Prompt] Правила спілкування скинуто до стандартних.")
        return web.json_response({"ok": True, "prompt": load_system_prompt(), "is_custom": False})

    new_prompt = (body.get("prompt") or "").strip()
    if not new_prompt or new_prompt == load_default_prompt():
        if CUSTOM_PROMPT_FILE.exists():
            CUSTOM_PROMPT_FILE.unlink()
        is_custom = False
    else:
        CUSTOM_PROMPT_FILE.write_text(new_prompt, encoding="utf-8")
        is_custom = True
    log.info(f"[Prompt] Оновлено правила спілкування (is_custom={is_custom}, chars={len(load_system_prompt())}).")
    return web.json_response({"ok": True, "prompt": load_system_prompt(), "is_custom": is_custom})


async def handle_api_test_ask(request: web.Request) -> web.Response:
    body = await request.json()
    question = (body.get("question") or "").strip()
    if not question:
        return web.json_response({"error": "Порожнє запитання"}, status=400)
    history = CONVERSATION_MEMORY.setdefault("web-tester", [])
    transcript, reply, emotion = await process_voice_or_text_turn(history, direct_text=question)
    if reply:
        history.append({"q": transcript, "a": reply})
        append_history("Веб-тест", transcript, reply, emotion)
    return web.json_response({"question": transcript, "answer": reply, "emotion": emotion})


DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="uk">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Батьківська панель — Дитячий ШІ-помічник</title>
  <style>
    :root { --bg: #0f172a; --card: #1e293b; --border: #334155; --text: #f8fafc; --muted: #94a3b8; --accent: #38bdf8; --ok: #22c55e; --warn: #f59e0b; }
    * { box-sizing: border-box; font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif; }
    body { margin: 0; background: var(--bg); color: var(--text); padding: 24px; }
    .wrap { max-width: 920px; margin: 0 auto; }
    h1 { margin: 0 0 8px; font-size: 24px; }
    .sub { color: var(--muted); margin-bottom: 20px; font-size: 14px; }
    .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(280px, 1fr)); gap: 14px; margin-bottom: 20px; }
    .card { background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 16px; }
    .badge { display: inline-block; padding: 4px 10px; border-radius: 999px; font-size: 12px; font-weight: 600; }
    .ok { background: rgba(34,197,94,0.15); color: var(--ok); }
    .warn { background: rgba(245,158,11,0.15); color: var(--warn); }
    code { background: #0b1120; padding: 3px 7px; border-radius: 6px; color: var(--accent); font-size: 13px; }
    .test-box { display: flex; gap: 10px; margin-bottom: 12px; }
    input[type="text"], select { background: #0b1120; border: 1px solid var(--border); color: var(--text); padding: 10px 12px; border-radius: 10px; font-size: 14px; }
    input[type="text"] { flex: 1; }
    button { background: var(--accent); color: #082f49; border: none; padding: 10px 18px; border-radius: 10px; font-weight: 700; cursor: pointer; }
    button:disabled { opacity: 0.5; cursor: wait; }
    .slider-row { display: flex; align-items: center; gap: 10px; margin-top: 10px; font-size: 13px; color: var(--muted); }
    .slider-row input[type="range"] { flex: 1; accent-color: var(--accent); }
    .item { border-bottom: 1px solid var(--border); padding: 14px 0; }
    .item:last-child { border-bottom: none; }
    .meta { font-size: 12px; color: var(--muted); margin-bottom: 6px; }
    .q { font-weight: 600; color: #e2e8f0; margin-bottom: 6px; }
    .a { color: #cbd5e1; line-height: 1.45; }
  </style>
</head>
<body>
  <div class="wrap">
    <h1>🎙️ Дитячий голосовий ШІ-помічник</h1>
    <div class="sub">Локальний сервер історії запитань та керування (Waveshare ESP32-S3-Touch-LCD-1.83)</div>

    <div class="grid">
      <div class="card">
        <div style="font-size:13px;color:var(--muted);margin-bottom:8px;">Статус ШІ-ключів та плати:</div>
        <div id="aiStatus"></div>
        <div id="devStatus" style="margin-top:10px;font-size:13px;color:var(--muted);"></div>
        <div style="margin-top:10px;font-size:12px;color:var(--muted);">OTA: <code id="otaUrl">...</code></div>
      </div>

      <div class="card">
        <div style="font-size:14px;font-weight:600;margin-bottom:8px;">🔊 Чистота звуку та голос динаміка</div>
        <div style="display:flex;gap:8px;align-items:center;">
          <span style="font-size:13px;color:var(--muted);">Голос:</span>
          <select id="voiceSel" onchange="saveAudio()">
            <option value="uk-UA-PolinaNeural">Поліна (Жіночий)</option>
            <option value="uk-UA-OstapNeural">Остап (Чоловічий)</option>
          </select>
        </div>
        <div class="slider-row">
          <span>Гучність плати:</span>
          <input type="range" id="volRange" min="25" max="100" step="5" onchange="saveAudio()" oninput="document.getElementById('volVal').textContent=this.value+'%'" />
          <strong id="volVal" style="color:var(--text);width:42px;">70%</strong>
        </div>
        <div class="slider-row">
          <span>Підсилення (DSP):</span>
          <input type="range" id="gainRange" min="20" max="120" step="5" onchange="saveAudio()" oninput="document.getElementById('gainVal').textContent=this.value+'%'" />
          <strong id="gainVal" style="color:var(--text);width:42px;">85%</strong>
        </div>
        <div class="slider-row">
          <span>Тон (Pitch):</span>
          <input type="range" id="pitchRange" min="-40" max="40" step="2" onchange="saveAudio()" oninput="document.getElementById('pitchVal').textContent=(this.value>0?'+':'')+this.value+'Hz'" />
          <strong id="pitchVal" style="color:var(--text);width:48px;">0Hz</strong>
        </div>
        <div class="slider-row">
          <span>Швидкість:</span>
          <input type="range" id="rateRange" min="-30" max="40" step="5" onchange="saveAudio()" oninput="document.getElementById('rateVal').textContent=(this.value>0?'+':'')+this.value+'%'" />
          <strong id="rateVal" style="color:var(--text);width:48px;">+2%</strong>
        </div>
      </div>
    </div>

    <div class="card" style="margin-bottom:20px;">
      <div style="font-size:14px;font-weight:600;margin-bottom:8px;">🖥️ Екран, підсвітка та таймери (на батареї)</div>
      <div style="display:flex;flex-wrap:wrap;gap:14px;align-items:center;">
        <label style="font-size:13px;color:var(--muted);">Тема:
          <select id="themeSel" onchange="saveDevice()">
            <option value="light">Світла</option>
            <option value="dark">Темна</option>
          </select>
        </label>
        <label style="font-size:13px;color:var(--muted);display:flex;align-items:center;gap:8px;">Яскравість:
          <input type="range" id="brightRange" min="10" max="100" step="5" onchange="saveDevice()" oninput="document.getElementById('brightVal').textContent=this.value+'%'" />
          <strong id="brightVal" style="color:var(--text);width:40px;">80%</strong>
        </label>
        <label style="font-size:13px;color:var(--muted);">Гасити екран (хв, 0=ні):
          <input type="number" id="dimMin" min="0" max="1440" style="width:72px;background:#0b1120;border:1px solid var(--border);color:var(--text);padding:6px 8px;border-radius:8px;" onchange="saveDevice()" />
        </label>
        <label style="font-size:13px;color:var(--muted);">Вимкнення (хв, 0=ні):
          <input type="number" id="offMin" min="0" max="1440" style="width:72px;background:#0b1120;border:1px solid var(--border);color:var(--text);padding:6px 8px;border-radius:8px;" onchange="saveDevice()" />
        </label>
      </div>
    </div>

    <div class="card" style="margin-bottom:20px;">
      <details id="promptDetails">
        <summary style="cursor:pointer;font-size:14px;font-weight:600;user-select:none;">📜 Правила спілкування та цензури (Конфіг промпту) <span id="promptBadge" class="badge ok" style="margin-left:8px;">Стандартні</span></summary>
        <div style="margin-top:12px;">
          <textarea id="promptInput" rows="11" style="width:100%;background:#0b1120;border:1px solid var(--border);color:var(--text);padding:10px 12px;border-radius:10px;font-size:13px;line-height:1.45;resize:vertical;"></textarea>
          <div style="display:flex;gap:10px;align-items:center;margin-top:10px;flex-wrap:wrap;">
            <button onclick="savePrompt(false)">💾 Зберегти правила</button>
            <button onclick="savePrompt(true)" style="background:#334155;color:var(--text);">↩️ Скинути до стандартних</button>
            <span id="promptStatus" style="font-size:13px;color:var(--ok);"></span>
          </div>
        </div>
      </details>
    </div>

    <div class="card" style="margin-bottom:20px;">
      <div style="font-size:14px;font-weight:600;margin-bottom:10px;">💬 Швидка перевірка відповіді та цензури в браузері:</div>
      <div class="test-box">
        <input type="text" id="qInput" placeholder="Напишіть запитання від імені дитини (напр.: Чому небо синє?)..." onkeydown="if(event.key==='Enter')sendTest()" />
        <button id="sendBtn" onclick="sendTest()">Запитати</button>
      </div>
      <div id="testReply" style="font-size:14px;color:var(--accent);"></div>
    </div>

    <div class="card">
      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;">
        <strong style="font-size:16px;">📋 Історія запитань дитини на сервері</strong>
        <div style="display:flex;align-items:center;gap:12px;">
          <span style="font-size:12px;color:var(--muted);">Автооновлення кожні 3 сек</span>
          <button onclick="clearHistory()" style="background:#ef4444;color:#fff;padding:6px 12px;font-size:12px;border-radius:8px;">🗑️ Очистити запити</button>
        </div>
      </div>
      <div id="historyList"><div style="color:var(--muted);padding:12px 0;">Поки що запитань немає.</div></div>
    </div>
  </div>

  <script>
    let audioInitialized = false;
    async function refresh() {
      try {
        const r = await fetch('api/history');
        const d = await r.json();
        document.getElementById('otaUrl').textContent = `http://${d.lan_ip}:${d.port}/xiaozhi/ota/`;
        if (!audioInitialized && d.audio) {
          const vsel = document.getElementById('voiceSel');
          if (![...vsel.options].some(o => o.value === d.audio.voice)) {
            const opt = document.createElement('option');
            opt.value = d.audio.voice;
            opt.textContent = d.audio.voice;
            vsel.appendChild(opt);
          }
          vsel.value = d.audio.voice;
          document.getElementById('volRange').value = d.audio.device_volume;
          document.getElementById('volVal').textContent = d.audio.device_volume + '%';
          const gPct = Math.round(d.audio.gain * 100);
          document.getElementById('gainRange').value = gPct;
          document.getElementById('gainVal').textContent = gPct + '%';
          document.getElementById('pitchRange').value = d.audio.pitch ?? 0;
          document.getElementById('pitchVal').textContent = (d.audio.pitch > 0 ? '+' : '') + (d.audio.pitch ?? 0) + 'Hz';
          document.getElementById('rateRange').value = d.audio.rate ?? 2;
          document.getElementById('rateVal').textContent = (d.audio.rate > 0 ? '+' : '') + (d.audio.rate ?? 2) + '%';
          audioInitialized = true;
        }
        if (d.device_settings && document.activeElement.tagName !== 'INPUT' && document.activeElement.tagName !== 'SELECT') {
          document.getElementById('themeSel').value = d.device_settings.theme;
          document.getElementById('brightRange').value = d.device_settings.brightness;
          document.getElementById('brightVal').textContent = d.device_settings.brightness + '%';
          document.getElementById('dimMin').value = d.device_settings.dim_minutes;
          document.getElementById('offMin').value = d.device_settings.off_minutes;
        }
        const p = d.providers;
        document.getElementById('aiStatus').innerHTML = p.ready
          ? `<span class="badge ok">ШІ активний (${[p.has_gemini&&'Gemini', p.has_groq&&'Groq', p.has_openai&&'OpenAI'].filter(Boolean).join(' + ')})</span>`
          : `<span class="badge warn">Очікується API ключ у ~/.env (працює демо-відповідь голосом)</span>`;
        document.getElementById('devStatus').textContent = d.devices.length
          ? d.devices.map(x => `Плата ${x.device_id}: ${x.state}${x.battery ? ' · 🔋 ' + x.battery : ''} (${x.last_seen})`).join(' | ')
          : 'Плата в режимі очікування';
        const list = document.getElementById('historyList');
        if (!d.history.length) {
          list.innerHTML = '<div style="color:var(--muted);padding:12px 0;">Поки що запитань немає.</div>';
        } else {
          list.innerHTML = d.history.map(h => `
            <div class="item">
              <div class="meta">🕒 ${h.timestamp} · Пристрій: ${h.device_id} · Емоція: ${h.emotion}</div>
              <div class="q">❓ Дитина: «${h.question}»</div>
              <div class="a">🤖 Помічник: ${h.answer}</div>
            </div>
          `).join('');
        }
      } catch (e) {}
    }
    async function saveAudio() {
      const voice = document.getElementById('voiceSel').value;
      const device_volume = parseInt(document.getElementById('volRange').value, 10);
      const gain = parseInt(document.getElementById('gainRange').value, 10) / 100.0;
      const pitch = parseInt(document.getElementById('pitchRange').value, 10);
      const rate = parseInt(document.getElementById('rateRange').value, 10);
      await fetch('api/audio', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({voice, device_volume, gain, pitch, rate})
      });
    }
    async function saveDevice() {
      const theme = document.getElementById('themeSel').value;
      const brightness = parseInt(document.getElementById('brightRange').value, 10);
      const dim_minutes = parseInt(document.getElementById('dimMin').value || '5', 10);
      const off_minutes = parseInt(document.getElementById('offMin').value || '15', 10);
      await fetch('api/device', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({theme, brightness, dim_minutes, off_minutes})
      });
    }
    async function sendTest() {
      const inp = document.getElementById('qInput');
      const btn = document.getElementById('sendBtn');
      const out = document.getElementById('testReply');
      const q = inp.value.trim();
      if (!q) return;
      btn.disabled = true;
      out.textContent = 'Думаю...';
      try {
        const r = await fetch('api/test_ask', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({question: q}) });
        const d = await r.json();
        out.textContent = d.answer ? `Відповідь (${d.emotion}): ${d.answer}` : (d.error || 'Помилка');
        inp.value = '';
        refresh();
      } finally {
        btn.disabled = false;
      }
    }
    async function loadPromptConfig() {
      try {
        const r = await fetch('api/prompt');
        const d = await r.json();
        document.getElementById('promptInput').value = d.prompt || '';
        const badge = document.getElementById('promptBadge');
        badge.textContent = d.is_custom ? 'Кастомні' : 'Стандартні';
        badge.className = 'badge ' + (d.is_custom ? 'warn' : 'ok');
      } catch (e) {}
    }
    async function savePrompt(reset) {
      if (reset && !confirm('Скинути правила до вбудованих стандартних?')) return;
      const st = document.getElementById('promptStatus');
      st.textContent = 'Збереження...';
      const body = reset ? { reset: true } : { prompt: document.getElementById('promptInput').value };
      const r = await fetch('api/prompt', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body) });
      const d = await r.json();
      document.getElementById('promptInput').value = d.prompt || '';
      const badge = document.getElementById('promptBadge');
      badge.textContent = d.is_custom ? 'Кастомні' : 'Стандартні';
      badge.className = 'badge ' + (d.is_custom ? 'warn' : 'ok');
      st.textContent = reset ? 'Скинуто до стандартних ✓' : 'Збережено (діє одразу) ✓';
      setTimeout(() => { st.textContent = ''; }, 3000);
    }
    async function clearHistory() {
      if (!confirm('Очистити всю історію запитань?')) return;
      await fetch('api/history/clear', { method: 'POST' });
      refresh();
    }
    loadPromptConfig();
    refresh();
    setInterval(refresh, 3000);
  </script>
</body>
</html>
"""


async def handle_api_history_clear(request: web.Request) -> web.Response:
    try:
        HISTORY_FILE.write_text("[]", encoding="utf-8")
    except Exception:
        pass
    CONVERSATION_MEMORY.clear()
    log.info("[History] Історію запитань очищено з веб-панелі.")
    return web.json_response({"ok": True})


async def handle_index(request: web.Request) -> web.Response:
    return web.Response(text=DASHBOARD_HTML, content_type="text/html", charset="utf-8")


def create_app() -> web.Application:
    app = web.Application()
    app.router.add_get("/", handle_index)
    app.router.add_get("/api/history", handle_api_history)
    app.router.add_post("/api/history/clear", handle_api_history_clear)
    app.router.add_post("/api/audio", handle_api_audio_settings)
    app.router.add_post("/api/device", handle_api_device_settings)
    app.router.add_get("/api/prompt", handle_api_prompt_get)
    app.router.add_post("/api/prompt", handle_api_prompt_save)
    app.router.add_post("/api/test_ask", handle_api_test_ask)
    app.router.add_route("*", "/xiaozhi/ota/", handle_ota)
    app.router.add_route("*", "/xiaozhi/ota", handle_ota)
    app.router.add_get("/xiaozhi/v1/", handle_websocket)
    app.router.add_get("/xiaozhi/v1", handle_websocket)
    return app


if __name__ == "__main__":
    lan_ip = get_lan_ip()
    log.info("=" * 68)
    log.info(f"Український сервер Xiaozhi запущено (DSP Clean Audio v2)!")
    log.info(f"Батьківська панель у браузері: http://{lan_ip}:{PORT}/")
    log.info(f"OTA URL для плати: http://{lan_ip}:{PORT}/xiaozhi/ota/")
    log.info(f"ШІ провайдери: {get_active_provider_info()}")
    log.info("=" * 68)
    web.run_app(create_app(), host="0.0.0.0", port=PORT, print=None)
