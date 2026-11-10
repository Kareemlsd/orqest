"""OpenAI Realtime behind the provider-neutral seam.

Endpoints, fields and prices were checked against developers.openai.com on
2026-11-09; see ``docs/concepts/realtime.md``.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import httpx
from loguru import logger

from orqest.realtime.types import (
    AssistantTranscript,
    ClientSession,
    PlaybackCleared,
    PlaybackStopped,
    ProviderError,
    RealtimeError,
    RealtimeEvent,
    RealtimeUsage,
    ResponseDone,
    SessionConfig,
    SpeechStarted,
    SpeechStopped,
    ToolCall,
    TurnDetection,
    UserTranscript,
)

__all__ = ["OPENAI_REALTIME_PRICES", "OpenAIRealtime"]

API = "https://api.openai.com/v1"

# USD per 1M tokens, from https://developers.openai.com/api/docs/pricing on 2026-11-09.
# ``cached_in`` is one figure for cached audio and text, so it uses the higher
# of the two (cached audio): a cost cap should overestimate, not under.
OPENAI_REALTIME_PRICES: dict[str, dict[str, float]] = {
    "gpt-realtime-2.1": {
        "audio_in": 32.0,
        "audio_out": 64.0,
        "text_in": 4.0,
        "text_out": 24.0,
        "cached_in": 0.4,
    },
    "gpt-realtime-2.1-mini": {
        "audio_in": 10.0,
        "audio_out": 20.0,
        "text_in": 0.6,
        "text_out": 2.4,
        "cached_in": 0.3,
    },
}

# The provider has no setting that tells a cough from speech, so asking for
# speech-only interruption raises the VAD threshold by this much (capped at 1).
SPEECH_ONLY_THRESHOLD_BOOST = 0.1

SCRIPTED_INSTRUCTIONS = "Say exactly the following, word for word, and nothing else: "

_STATUSES = frozenset({"completed", "cancelled", "failed", "incomplete"})
_CALL_ID = re.compile(r"[A-Za-z0-9_-]{1,100}")
_KEY_LIKE = re.compile(r"\b(?:sk|ek)[-_][\w*-]+")


class OpenAIRealtime:
    """:class:`~orqest.realtime.RealtimeProvider` for OpenAI Realtime over WebRTC.

    ``http`` is used as given and never closed here; without one, each call
    opens and closes its own client. ``ttl_s`` is the client secret's lifetime
    (the provider allows 10–7200 s); it only has to outlive connecting.
    """

    provider = "openai"

    def __init__(
        self,
        api_key: str,
        *,
        http: httpx.AsyncClient | None = None,
        ttl_s: int = 60,
    ) -> None:
        if not 10 <= ttl_s <= 7200:
            raise ValueError(f"ttl_s must be between 10 and 7200 seconds, got {ttl_s}")
        self._api_key = api_key
        self._http = http
        self._ttl_s = ttl_s

    # -- server-side calls ---------------------------------------------------

    async def create_client_session(self, config: SessionConfig) -> ClientSession:
        response = await self._post(
            "/realtime/client_secrets",
            {
                "expires_after": {"anchor": "created_at", "seconds": self._ttl_s},
                "session": self.session_payload(config),
            },
        )
        if response.status_code != 200:
            raise RealtimeError(self._refusal("Creating a client secret", response))
        try:
            body = response.json()
            secret = body["value"]
            expires_at = datetime.fromtimestamp(body["expires_at"], tz=UTC)
            if not isinstance(secret, str) or not secret:
                raise TypeError("value is not a string")
        except (ValueError, KeyError, TypeError, OverflowError, OSError) as e:
            raise RealtimeError(
                f"Creating a client secret: unreadable response ({type(e).__name__})"
            ) from None
        return ClientSession(
            provider=self.provider,
            client_secret=secret,
            expires_at=expires_at,
            connect_url=f"{API}/realtime/calls",
            model=config.model,
        )

    async def hangup(self, call_id: str) -> None:
        # The id comes from the browser (the Location header of its connect
        # call); refusing anything but an id keeps the key off other paths.
        if not isinstance(call_id, str) or not _CALL_ID.fullmatch(call_id):
            raise ValueError("call_id must be 1-100 letters, digits, '_' or '-'")
        response = await self._post(f"/realtime/calls/{call_id}/hangup", None)
        if response.status_code not in (200, 204, 404):  # 404: already closed
            raise RealtimeError(self._refusal("Hanging up", response))

    # -- the session config --------------------------------------------------

    def session_payload(self, config: SessionConfig) -> dict[str, Any]:
        """The ``session`` object sent when minting a client secret."""
        transcription: dict[str, Any] = {"model": config.transcription_model}
        if config.language is not None:
            transcription["language"] = config.language
        audio_input: dict[str, Any] = {
            "transcription": transcription,
            "turn_detection": _turn_detection(config.turn_detection),
        }
        if config.noise_reduction is not None:
            audio_input["noise_reduction"] = {"type": config.noise_reduction}
        payload: dict[str, Any] = {
            "type": "realtime",
            "model": config.model,
            "instructions": config.instructions,
            "tools": [
                {
                    "type": "function",
                    "name": tool.name,
                    "description": tool.description,
                    "parameters": tool.parameters,
                }
                for tool in config.tools
            ],
            "tracing": None,
            "audio": {"input": audio_input, "output": {"voice": config.voice}},
        }
        if config.reasoning_effort is not None:
            payload["reasoning"] = {"effort": config.reasoning_effort}
        if config.max_output_tokens is not None:
            payload["max_output_tokens"] = config.max_output_tokens
        return payload

    # -- events from the provider --------------------------------------------

    def parse_event(self, raw: dict[str, Any]) -> RealtimeEvent | None:
        try:
            parse = _PARSERS.get(raw.get("type"))  # type: ignore[union-attr, arg-type]
            if parse is None:
                return None
            event = parse(raw)
            if isinstance(event, ProviderError):
                return ProviderError(message=self._scrub(event.message))
            return event
        except Exception as e:  # noqa: BLE001 — a relayed event must never break the session
            kind = raw.get("type") if isinstance(raw, dict) else type(raw).__name__
            logger.debug("Ignoring malformed realtime event {}: {}", kind, type(e).__name__)
            return None

    # -- events for the browser to send --------------------------------------

    def scripted_line(self, text: str, *, line_id: str) -> dict[str, Any]:
        # Out of band (``conversation: none``, empty ``input``): the model sees
        # only the instruction, so nothing in the conversation can colour the
        # words, and the line is not added to the conversation. No tools, and
        # minimal reasoning: there is nothing to decide, only words to say.
        return {
            "type": "response.create",
            "response": {
                "conversation": "none",
                "input": [],
                "output_modalities": ["audio"],
                "tool_choice": "none",
                "reasoning": {"effort": "minimal"},
                "metadata": {"line_id": line_id},
                "instructions": SCRIPTED_INSTRUCTIONS + text,
            },
        }

    def tool_result(
        self, call_id: str, output: str, *, respond: bool = True
    ) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = [
            {
                "type": "conversation.item.create",
                "item": {"type": "function_call_output", "call_id": call_id, "output": output},
            }
        ]
        if respond:
            events.append({"type": "response.create"})
        return events

    def context_update(self, instructions: str) -> dict[str, Any]:
        return {
            "type": "session.update",
            "session": {"type": "realtime", "instructions": instructions},
        }

    # -- money ----------------------------------------------------------------

    def cost_usd(self, usage: RealtimeUsage, model: str) -> float:
        prices = OPENAI_REALTIME_PRICES.get(model)
        if prices is None:
            raise ValueError(f"No realtime prices for model {model!r}")
        return (
            usage.audio_in * prices["audio_in"]
            + usage.audio_out * prices["audio_out"]
            + usage.text_in * prices["text_in"]
            + usage.text_out * prices["text_out"]
            + usage.cached_in * prices["cached_in"]
        ) / 1_000_000

    # -- helpers --------------------------------------------------------------

    async def _post(self, path: str, body: dict[str, Any] | None) -> httpx.Response:
        headers = {"Authorization": f"Bearer {self._api_key}"}
        try:
            if self._http is not None:
                return await self._http.post(f"{API}{path}", headers=headers, json=body)
            async with httpx.AsyncClient(timeout=30) as http:
                return await http.post(f"{API}{path}", headers=headers, json=body)
        except httpx.HTTPError as e:
            raise RealtimeError(f"Could not reach the provider ({type(e).__name__})") from None

    def _refusal(self, what: str, response: httpx.Response) -> str:
        try:
            message = str(response.json()["error"]["message"])
        except (ValueError, KeyError, TypeError):
            message = "no detail"
        return f"{what}: provider said {response.status_code}: {self._scrub(message)}"

    def _scrub(self, message: str) -> str:
        """Provider messages can echo a (masked) key; never pass one on."""
        if self._api_key:
            message = message.replace(self._api_key, "[key]")
        return _KEY_LIKE.sub("[key]", message)


def _turn_detection(td: TurnDetection) -> dict[str, Any]:
    if td.mode == "semantic":
        # Semantic VAD has no threshold, and nothing else stands in for one;
        # ``interrupt_on_speech_only`` leaves it unchanged.
        return {
            "type": "semantic_vad",
            "eagerness": td.eagerness,
            "create_response": True,
            "interrupt_response": True,
        }
    threshold = td.threshold
    if td.interrupt_on_speech_only:
        threshold = min(1.0, round(threshold + SPEECH_ONLY_THRESHOLD_BOOST, 3))
    return {
        "type": "server_vad",
        "threshold": threshold,
        "prefix_padding_ms": td.prefix_ms,
        "silence_duration_ms": td.silence_ms,
        "create_response": True,
        "interrupt_response": True,
    }


def _usage(raw: Any) -> RealtimeUsage:
    """Odd or missing counts read as 0 rather than losing the whole response
    and its spend; cached tokens never push a count below 0."""
    raw = _mapping(raw)
    inp = _mapping(raw.get("input_token_details"))
    cached = _mapping(inp.get("cached_tokens_details"))
    out = _mapping(raw.get("output_token_details"))
    return RealtimeUsage(
        audio_in=max(0, _count(inp.get("audio_tokens")) - _count(cached.get("audio_tokens"))),
        text_in=max(0, _count(inp.get("text_tokens")) - _count(cached.get("text_tokens"))),
        cached_in=_count(inp.get("cached_tokens")),
        audio_out=_count(out.get("audio_tokens")),
        text_out=_count(out.get("text_tokens")),
    )


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _count(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError, OverflowError):
        return 0


def _response_done(raw: dict[str, Any]) -> ResponseDone:
    response = raw["response"]
    # Odd metadata must not cost the usage, which a spend cap depends on.
    metadata = response.get("metadata")
    line_id = metadata.get("line_id") if isinstance(metadata, dict) else None
    # Only the provider's own word makes a response completed; a missing or
    # unrecognised status (``in_progress`` should never end a response) is
    # read as incomplete.
    status = response.get("status")
    return ResponseDone(
        response_id=response["id"],
        usage=_usage(response.get("usage")),
        status=status if status in _STATUSES else "incomplete",
        line_id=line_id if isinstance(line_id, str) else None,
    )


def _tool_call(raw: dict[str, Any]) -> ToolCall:
    return ToolCall(
        call_id=raw["call_id"], name=raw["name"], arguments=json.loads(raw["arguments"])
    )


def _item_id(raw: dict[str, Any]) -> str | None:
    """A speech event's ``item_id``; a missing or odd one mustn't lose the event."""
    item_id = raw.get("item_id")
    return item_id if isinstance(item_id, str) and item_id else None


def _error(raw: dict[str, Any]) -> ProviderError:
    error = raw.get("error")
    message = error.get("message") if isinstance(error, dict) else None
    return ProviderError(message=str(message) if message else "unknown provider error")


_PARSERS: dict[str, Callable[[dict[str, Any]], RealtimeEvent]] = {
    "conversation.item.input_audio_transcription.delta": lambda r: UserTranscript(
        text=r["delta"], final=False, item_id=r["item_id"]
    ),
    "conversation.item.input_audio_transcription.completed": lambda r: UserTranscript(
        text=r["transcript"], final=True, item_id=r["item_id"]
    ),
    "response.output_audio_transcript.delta": lambda r: AssistantTranscript(
        text=r["delta"], final=False, response_id=r["response_id"]
    ),
    "response.output_audio_transcript.done": lambda r: AssistantTranscript(
        text=r["transcript"], final=True, response_id=r["response_id"]
    ),
    "response.function_call_arguments.done": _tool_call,
    "input_audio_buffer.speech_started": lambda r: SpeechStarted(item_id=_item_id(r)),
    "input_audio_buffer.speech_stopped": lambda r: SpeechStopped(item_id=_item_id(r)),
    "output_audio_buffer.stopped": lambda r: PlaybackStopped(response_id=r["response_id"]),
    "output_audio_buffer.cleared": lambda r: PlaybackCleared(response_id=r["response_id"]),
    "response.done": _response_done,
    "error": _error,
}
