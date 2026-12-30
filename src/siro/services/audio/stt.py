"""Speech recognition ports and the Groq Whisper adapter."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

import httpx

from siro.services.audio.hallucination import (
    LANGUAGE_PROMPTS,
    is_hallucinated,
    segment_kept,
)


@dataclass(frozen=True, slots=True)
class Transcript:
    text: str
    language: str | None
    final: bool


class SpeechToText(Protocol):
    async def transcribe(self, wav: bytes, *, language: str | None = None) -> Transcript: ...


class GroqWhisper:
    # The gateway refuses cloud recognizers while the cloud switch is off.
    is_cloud = True

    def __init__(
        self,
        api_key: str,
        *,
        model: str = "whisper-large-v3-turbo",
        base_url: str = "https://api.groq.com/openai/v1",
        timeout_seconds: float = 30.0,
    ) -> None:
        self._api_key = api_key
        self._model = model
        self._url = f"{base_url.rstrip('/')}/audio/transcriptions"
        self._timeout = timeout_seconds

    async def transcribe(self, wav: bytes, *, language: str | None = None) -> Transcript:
        data = {"model": self._model, "response_format": "verbose_json"}
        if language:
            data["language"] = language
            if prompt := LANGUAGE_PROMPTS.get(language):
                data["prompt"] = prompt
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            response = await client.post(
                self._url,
                headers={"Authorization": f"Bearer {self._api_key}"},
                data=data,
                files={"file": ("utterance.wav", wav, "audio/wav")},
            )
        response.raise_for_status()
        payload = response.json()
        transcript = Transcript(
            text=_trusted_text(payload),
            language=str(payload["language"]) if payload.get("language") else language,
            final=True,
        )
        from siro.eventlog import emit

        emit(
            "stt.transcript.v1",
            "audio.stt.groq",
            {"text": transcript.text, "language": transcript.language, "wav_bytes": len(wav)},
        )
        return transcript


def _trusted_text(payload: dict[str, object]) -> str:
    """Drop silence/noise segments and invented subtitle credits, as the local worker does."""
    segments = payload.get("segments")
    if not isinstance(segments, list):
        text = str(payload.get("text", "")).strip()
        return "" if is_hallucinated(text) else text
    kept = []
    for segment in segments:
        if not isinstance(segment, dict):
            continue
        text = str(segment.get("text", ""))
        no_speech = segment.get("no_speech_prob", 0.0)
        logprob = segment.get("avg_logprob", 0.0)
        if not isinstance(no_speech, int | float) or not isinstance(logprob, int | float):
            continue
        if segment_kept(text, float(no_speech), float(logprob)):
            kept.append(text)
    return "".join(kept).strip()


class MockSpeechToText:
    def __init__(self, text: str = "hello", language: str = "en") -> None:
        self.text = text
        self.language = language
        self.calls = 0

    async def transcribe(self, wav: bytes, *, language: str | None = None) -> Transcript:
        del wav
        self.calls += 1
        transcript = Transcript(self.text, language or self.language, True)
        from siro.eventlog import emit

        emit(
            "stt.transcript.v1",
            "audio.stt.mock",
            {"text": transcript.text, "language": transcript.language},
        )
        return transcript
