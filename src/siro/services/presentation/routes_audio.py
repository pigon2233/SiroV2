"""Audio HTTP routes: transcription, speech planning, synthesis, and streaming."""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections.abc import AsyncIterator, Callable
from typing import cast

import httpx
from fastapi import FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse

from siro.services.audio.stt import SpeechToText, Transcript
from siro.services.audio.tts import QwenReferenceTTS, plan_speech
from siro.services.presentation.gateway_hub import GatewayState, SpeechSynthesizer
from siro.services.presentation.gateway_schemas import SpeechInput, SpeechPlanInput


def register_audio_routes(
    app: FastAPI,
    *,
    gateway_state: GatewayState,
    require_origin: Callable[[str | None], None],
    require_token: Callable[[str | None], None],
    speech_to_text: SpeechToText | None,
    fallback_speech_to_text: SpeechToText | None,
    text_to_speech: SpeechSynthesizer | None,
) -> Callable[[], bool]:
    """Attach /v1/audio/* HTTP endpoints and return ``speech_stream_enabled``."""

    @app.post("/v1/audio/transcriptions")
    async def transcribe_audio(
        request: Request,
        language: str | None = Query(default="zh"),
        authorization: str | None = Header(default=None),
    ) -> dict[str, object]:
        require_origin(request.headers.get("origin"))
        require_token(authorization)
        if not gateway_state.kill_switches.get("microphone", False):
            raise HTTPException(status_code=403, detail="microphone is disabled")
        if speech_to_text is None:
            raise HTTPException(status_code=503, detail="speech recognition is unavailable")
        recognizer: SpeechToText = speech_to_text
        cloud_active = [bool(getattr(recognizer, "is_cloud", False))]

        def recognition_allowed() -> bool:
            return gateway_state.kill_switches.get("microphone", False) and (
                not cloud_active[0] or gateway_state.kill_switches.get("cloud", False)
            )

        if cloud_active[0] and not gateway_state.kill_switches.get("cloud", False):
            if fallback_speech_to_text is None:
                raise HTTPException(status_code=403, detail="cloud speech recognition is disabled")
            recognizer = fallback_speech_to_text
            cloud_active[0] = False
        audio = await request.body()
        if not audio or len(audio) > 10 * 1024 * 1024:
            raise HTTPException(status_code=413, detail="audio must be between 1 byte and 10 MiB")
        recognition_finished = asyncio.Event()

        async def input_closed() -> int:
            while not recognition_finished.is_set() and recognition_allowed():
                if await request.is_disconnected():
                    return 499
                await asyncio.sleep(0.05)
            return 403

        fell_back = [False]

        async def recognize() -> Transcript:
            if not cloud_active[0]:
                return await recognizer.transcribe(audio, language=language)
            try:
                return await recognizer.transcribe(audio, language=language)
            except Exception as error:
                logging.getLogger(__name__).warning(
                    "cloud speech recognition failed: %s", type(error).__name__
                )
                if fallback_speech_to_text is None:
                    if isinstance(error, httpx.TransportError):
                        return await recognizer.transcribe(audio, language=language)
                    raise
                cloud_active[0] = False
                fell_back[0] = True
                return await fallback_speech_to_text.transcribe(audio, language=language)

        transcription = asyncio.create_task(recognize())
        disconnected = asyncio.create_task(input_closed())
        try:
            done, _ = await asyncio.wait(
                (transcription, disconnected), return_when=asyncio.FIRST_COMPLETED
            )
            if disconnected in done:
                raise HTTPException(status_code=disconnected.result(), detail="capture cancelled")
            transcript = transcription.result()
            if not recognition_allowed():
                raise HTTPException(status_code=403, detail="microphone is disabled")
        except HTTPException:
            raise
        except Exception as error:
            logging.getLogger(__name__).warning(
                "speech recognition failed: %s", type(error).__name__
            )
            raise HTTPException(status_code=502, detail="speech recognition failed") from error
        finally:
            recognition_finished.set()
            for task in (transcription, disconnected):
                if not task.done():
                    task.cancel()
            await asyncio.gather(transcription, disconnected, return_exceptions=True)
        result: dict[str, object] = {
            "text": transcript.text,
            "language": transcript.language,
            "final": transcript.final,
        }
        if fell_back[0]:
            result["fallback"] = "local"
        return result

    @app.post("/v1/audio/speech/plan")
    async def prepare_speech_plan(
        body: SpeechPlanInput,
        request: Request,
        authorization: str | None = Header(default=None),
    ) -> dict[str, object]:
        require_origin(request.headers.get("origin"))
        require_token(authorization)
        try:
            plan = plan_speech(body.text)
            logging.getLogger(__name__).info(
                "speech planned chars=%d spoken=%d segments=%d",
                len(body.text),
                len(str(plan["spoken_text"])),
                len(cast(list[str], plan["segments"])),
            )
            return plan
        except OverflowError as error:
            raise HTTPException(status_code=413, detail=str(error)) from error
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from error

    async def render_owned_speech(body: SpeechInput, request: Request) -> bytes:
        assert text_to_speech is not None
        render = asyncio.create_task(
            text_to_speech.render(body.text, rate=body.rate, pitch=body.pitch, energy=body.energy)
        )

        async def disconnected() -> None:
            while not await request.is_disconnected():
                await asyncio.sleep(0.05)

        disconnect = asyncio.create_task(disconnected())
        try:
            done, _ = await asyncio.wait({render, disconnect}, return_when=asyncio.FIRST_COMPLETED)
            if disconnect in done:
                raise asyncio.CancelledError("speech client disconnected")
            return await render
        finally:
            render.cancel()
            disconnect.cancel()
            await asyncio.gather(render, disconnect, return_exceptions=True)

    @app.post("/v1/audio/speech")
    async def synthesize_speech(
        body: SpeechInput,
        request: Request,
        authorization: str | None = Header(default=None),
    ) -> Response:
        require_origin(request.headers.get("origin"))
        require_token(authorization)
        if gateway_state.routes.get("tts", "").startswith(
            "edge:"
        ) and not gateway_state.kill_switches.get("cloud", False):
            raise HTTPException(status_code=403, detail="cloud speech is disabled")
        if text_to_speech is None:
            raise HTTPException(status_code=503, detail="speech synthesis is unavailable")
        started = time.monotonic()
        try:
            if gateway_state.routes.get("tts", "").startswith("local:gsv-") or (
                isinstance(text_to_speech, QwenReferenceTTS) and text_to_speech.lifecycle_enabled
            ):
                audio = await render_owned_speech(body, request)
            else:
                audio = await text_to_speech.render(
                    body.text, rate=body.rate, pitch=body.pitch, energy=body.energy
                )
            logging.getLogger(__name__).info(
                "speech synthesized route=%s chars=%d bytes=%d seconds=%.2f",
                gateway_state.routes.get("tts"),
                len(body.text),
                len(audio),
                time.monotonic() - started,
            )
        except Exception as error:
            logging.getLogger(__name__).warning("speech synthesis failed: %s", type(error).__name__)
            raise HTTPException(status_code=502, detail="speech synthesis failed") from error
        media_type = "audio/wav" if audio.startswith(b"RIFF") else "audio/mpeg"
        return Response(audio, media_type=media_type)

    def speech_stream_enabled() -> bool:
        return (
            isinstance(text_to_speech, QwenReferenceTTS)
            and text_to_speech.lifecycle_enabled
            and os.environ.get("SIRO_TTS_STREAM", "1") != "0"
        )

    @app.post("/v1/audio/speech/stream")
    async def synthesize_speech_stream(
        body: SpeechInput,
        request: Request,
        authorization: str | None = Header(default=None),
    ) -> Response:
        """Mono PCM16 as it decodes. The first chunk is awaited here so a failure that
        happens before any audio still returns a normal error; a later failure aborts the
        connection and the client must discard the partial audio."""
        require_origin(request.headers.get("origin"))
        require_token(authorization)
        render_stream = getattr(text_to_speech, "render_stream", None)
        if not speech_stream_enabled() or render_stream is None:
            raise HTTPException(status_code=501, detail="streaming speech is unavailable")
        started = time.monotonic()
        chunks = render_stream(body.text)

        async def disconnected() -> None:
            while not await request.is_disconnected():
                await asyncio.sleep(0.05)

        first = asyncio.create_task(anext(chunks))
        disconnect = asyncio.create_task(disconnected())
        try:
            done, _ = await asyncio.wait({first, disconnect}, return_when=asyncio.FIRST_COMPLETED)
            if disconnect in done:
                raise asyncio.CancelledError("speech client disconnected")
            pcm, rate = await first
        except Exception as error:
            logging.getLogger(__name__).warning("speech stream failed: %s", type(error).__name__)
            raise HTTPException(status_code=502, detail="speech synthesis failed") from error
        finally:
            disconnect.cancel()
            if not first.done():
                first.cancel()
            await asyncio.gather(first, disconnect, return_exceptions=True)
            if first.cancelled() or first.exception() is not None:
                await chunks.aclose()
        logging.getLogger(__name__).info(
            "speech stream first chunk chars=%d seconds=%.2f",
            len(body.text),
            time.monotonic() - started,
        )

        async def pieces() -> AsyncIterator[bytes]:
            try:
                yield pcm
                async for data, chunk_rate in chunks:
                    if chunk_rate != rate:
                        raise RuntimeError("speech stream changed sample rate")
                    yield data
            finally:
                await chunks.aclose()

        return StreamingResponse(pieces(), media_type=f"audio/L16;rate={rate};channels=1")

    return speech_stream_enabled
