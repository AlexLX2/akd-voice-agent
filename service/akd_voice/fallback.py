"""When the agent breaks off a call with an error (e.g. "All LLMs have failed", 07.12.2026):
the caller hears an apology in the language of the conversation, and Odoo gets a call-back task.

The phrase is synthesized at start with the agent's own voice and kept in memory: when the
agent fails, ElevenLabs may be failing too, so it is not made at that moment unless it is missing.
"""
import asyncio
import logging
import re

import aiohttp

_logger = logging.getLogger(__name__)

TEXTS = {
    "ro": "Ne cerem scuze, a apărut o problemă tehnică. Vă sunăm înapoi în curând. La revedere!",
    "ru": "Извините, техническая неполадка. Мы вам перезвоним в ближайшее время. До свидания!",
}
TTS_MODEL = "eleven_flash_v2_5"
# what the service plays and Asterisk takes: signed 16-bit PCM, 8 kHz mono
OUTPUT_FORMAT = "pcm_8000"

_CYRILLIC = re.compile(r"[Ѐ-ӿ]")
_LATIN = re.compile(r"[A-Za-zĂÂÎȘŞȚŢăâîșşțţ]")


def language_of(texts, default=""):
    """"ru" or "ro" from the last text with enough letters (Cyrillic or Latin), like Odoo does."""
    for text in reversed(texts):
        cyrillic, latin = len(_CYRILLIC.findall(text)), len(_LATIN.findall(text))
        if cyrillic + latin >= 6:
            return "ru" if cyrillic > latin else "ro"
    return default


class FallbackVoice:
    def __init__(self, http, settings):
        self.http = http
        self.settings = settings
        self.texts = dict(TEXTS, **{lang: text for lang, text in (settings.fallback_texts or {}).items() if text})
        self.audio = {}    # language -> PCM 8 kHz
        self.voices = {}   # language -> voice_id of the agent
        self.language = "ro"  # main language of the agent

    def text(self, lang):
        return self.texts.get(lang) or self.texts.get(self.language) or next(iter(self.texts.values()))

    async def prepare(self):
        """Voices of the agent from ElevenLabs, then the phrase in each language. Never raises."""
        try:
            await self._load_voices()
        except Exception as err:  # the service runs without the phrase rather than not at all
            _logger.warning("fallback phrase: agent voices not loaded: %s", err)
            return
        for lang in self.texts:
            try:
                self.audio[lang] = await self._synthesize(lang)
            except Exception as err:
                _logger.warning("fallback phrase in %s not synthesized: %s", lang, err)
        _logger.info("fallback phrase ready in %s", ", ".join(sorted(self.audio)) or "no language")

    async def audio_for(self, lang, timeout=4.0):
        """PCM of the phrase in ``lang``; made now if it is missing; b"" if it cannot be."""
        lang = lang if lang in self.texts else self.language
        if lang not in self.audio:
            try:
                if not self.voices:
                    await asyncio.wait_for(self._load_voices(), timeout)
                self.audio[lang] = await asyncio.wait_for(self._synthesize(lang), timeout)
            except Exception as err:
                _logger.warning("fallback phrase in %s not available: %s", lang, err)
        return self.audio.get(lang) or b""

    async def _load_voices(self):
        s = self.settings
        params = {"branch_id": s.elevenlabs_branch_id} if s.elevenlabs_branch_id else {}
        async with self.http.get(f"{s.elevenlabs_base_url}/v1/convai/agents/{s.elevenlabs_agent_id}",
                                 params=params, headers={"xi-api-key": s.elevenlabs_api_key},
                                 timeout=aiohttp.ClientTimeout(total=10)) as response:
            if response.status != 200:
                raise RuntimeError(f"agent: HTTP {response.status} {(await response.text())[:200]}")
            data = await response.json()
        config = data.get("conversation_config") or {}
        voice = (config.get("tts") or {}).get("voice_id") or ""
        self.language = (config.get("agent") or {}).get("language") or self.language
        voices = {lang: voice for lang in self.texts}
        for lang, preset in (config.get("language_presets") or {}).items():
            override = (((preset or {}).get("overrides") or {}).get("tts") or {}).get("voice_id")
            if lang in voices and override:
                voices[lang] = override
        if not voice and not any(voices.values()):
            raise RuntimeError("the agent has no voice")
        self.voices = voices

    async def _synthesize(self, lang):
        s = self.settings
        url = f"{s.elevenlabs_base_url}/v1/text-to-speech/{self.voices[lang]}"
        body = {"text": self.text(lang), "model_id": TTS_MODEL, "language_code": lang}
        async with self.http.post(url, params={"output_format": OUTPUT_FORMAT}, json=body,
                                  headers={"xi-api-key": s.elevenlabs_api_key},
                                  timeout=aiohttp.ClientTimeout(total=15)) as response:
            if response.status != 200:
                raise RuntimeError(f"text to speech: HTTP {response.status} {(await response.text())[:200]}")
            audio = await response.read()
        return audio[: len(audio) // 2 * 2]
