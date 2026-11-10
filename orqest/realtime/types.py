"""Provider-neutral shapes for a realtime voice session.

The browser talks to the provider directly (audio over WebRTC, events over a
data channel). The server only mints a short-lived credential, reads the
events the browser relays, and writes the client events the browser sends on.
Everything here describes that traffic without naming any provider; an
adapter translates to and from one provider's wire format.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, model_validator


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class TurnDetection(_Frozen):
    """How the provider decides that the user started and stopped talking.

    ``server`` is a voice-activity detector tuned by ``threshold`` (0–1, higher
    needs louder audio), ``prefix_ms`` (audio kept from before speech began)
    and ``silence_ms`` (quiet that ends a turn). ``semantic`` lets the model
    judge the end of a turn, tuned by ``eagerness``.
    ``interrupt_on_speech_only`` asks the adapter to keep a short non-speech
    sound, such as a cough, from cancelling a response in progress, using
    whatever the provider offers for that.
    """

    mode: Literal["server", "semantic"] = "server"
    silence_ms: int = Field(default=300, ge=0)
    threshold: float = Field(default=0.6, ge=0.0, le=1.0)
    prefix_ms: int = Field(default=300, ge=0)
    eagerness: Literal["low", "medium", "high", "auto"] = "auto"
    interrupt_on_speech_only: bool = True


class ToolDef(_Frozen):
    """A function the model may call. ``parameters`` is a JSON Schema object."""

    name: str
    description: str
    parameters: dict[str, Any]


class SessionConfig(_Frozen):
    """Everything a session starts with. ``language=None`` leaves
    transcription free to recognise any language.

    The last three fields are optional tuning, sent only when set (otherwise
    the provider's defaults apply): how much the model reasons before
    answering (less is faster), a cap on output tokens per response, and
    microphone noise reduction for a close (``near_field``, a phone or
    headset) or distant (``far_field``, a laptop or room) microphone.
    """

    instructions: str
    tools: list[ToolDef]
    voice: str
    model: str
    transcription_model: str
    turn_detection: TurnDetection
    language: str | None = None
    reasoning_effort: Literal["minimal", "low", "medium", "high"] | None = None
    max_output_tokens: int | None = Field(default=None, ge=1)
    noise_reduction: Literal["near_field", "far_field"] | None = None


class ClientSession(_Frozen):
    """A short-lived credential for the browser.

    The browser posts its SDP offer to ``connect_url`` with
    ``Authorization: Bearer <client_secret>`` before ``expires_at``. The
    long-lived key never leaves the server.
    """

    provider: str
    client_secret: str
    expires_at: datetime
    connect_url: str
    model: str


class RealtimeUsage(_Frozen):
    """Tokens used by one response.

    ``audio_in`` and ``text_in`` exclude cached input tokens; ``cached_in``
    counts those, since they are priced separately.
    """

    audio_in: int = 0
    audio_out: int = 0
    text_in: int = 0
    text_out: int = 0
    cached_in: int = 0

    def __add__(self, other: RealtimeUsage) -> RealtimeUsage:
        return RealtimeUsage(
            audio_in=self.audio_in + other.audio_in,
            audio_out=self.audio_out + other.audio_out,
            text_in=self.text_in + other.text_in,
            text_out=self.text_out + other.text_out,
            cached_in=self.cached_in + other.cached_in,
        )


class UserTranscript(_Frozen):
    """What the user said, as transcribed. Deltas have ``final=False``."""

    type: Literal["user_transcript"] = "user_transcript"
    text: str
    final: bool
    item_id: str


class AssistantTranscript(_Frozen):
    """What the model said, from its own output transcript."""

    type: Literal["assistant_transcript"] = "assistant_transcript"
    text: str
    final: bool
    response_id: str


class ToolCall(_Frozen):
    """The model asked for a function call; ``arguments`` is already parsed."""

    type: Literal["tool_call"] = "tool_call"
    call_id: str
    name: str
    arguments: dict[str, Any]


class SpeechStarted(_Frozen):
    """The provider heard the user start speaking.

    ``item_id`` is the user item this speech becomes, the same id its
    ``UserTranscript`` carries, so a transcript can be tied to when its speech
    began (transcripts arrive late, often after later speech started).
    ``None`` when the provider didn't say.
    """

    type: Literal["speech_started"] = "speech_started"
    item_id: str | None = None


class SpeechStopped(_Frozen):
    """The provider heard the user stop speaking; ``item_id`` as for
    :class:`SpeechStarted`."""

    type: Literal["speech_stopped"] = "speech_stopped"
    item_id: str | None = None


class PlaybackStopped(_Frozen):
    """The response's audio has all been played out: the user has heard all of it.

    Comes after the response's ``ResponseDone``, which marks the end of
    generation, not of playback. Not every transport reports playback.
    """

    type: Literal["playback_stopped"] = "playback_stopped"
    response_id: str


class PlaybackCleared(_Frozen):
    """The response's audio still to be played was dropped (the user talked over
    it, or the client cut it off): the user didn't hear all of it."""

    type: Literal["playback_cleared"] = "playback_cleared"
    response_id: str


type ResponseStatus = Literal["completed", "cancelled", "failed", "incomplete"]


class ResponseDone(_Frozen):
    """A response ended.

    ``status`` says how: ``completed``, ``cancelled`` (for example the user
    talked over it), ``failed`` or ``incomplete`` (cut short, or a status the
    adapter didn't recognise). ``cancelled`` is kept as a shorthand for
    ``status == "cancelled"``; give either one, and both must agree.
    ``line_id`` is set when the response was a scripted line, so its
    transcript can be checked against the words asked for.
    """

    type: Literal["response_done"] = "response_done"
    response_id: str
    usage: RealtimeUsage
    status: ResponseStatus
    cancelled: bool
    line_id: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _status_and_cancelled_agree(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        status, cancelled = data.get("status"), data.get("cancelled")
        if status is None and cancelled is not None:
            data = {**data, "status": "cancelled" if cancelled else "completed"}
        elif cancelled is None and status is not None:
            data = {**data, "cancelled": status == "cancelled"}
        elif status is not None and bool(cancelled) != (status == "cancelled"):
            raise ValueError(f"cancelled={cancelled!r} contradicts status={status!r}")
        return data


class ProviderError(_Frozen):
    """The provider reported an error on the event channel."""

    type: Literal["provider_error"] = "provider_error"
    message: str


type RealtimeEvent = Annotated[
    UserTranscript
    | AssistantTranscript
    | ToolCall
    | SpeechStarted
    | SpeechStopped
    | PlaybackStopped
    | PlaybackCleared
    | ResponseDone
    | ProviderError,
    Field(discriminator="type"),
]


class RealtimeError(Exception):
    """A provider call made by the server failed or was refused."""


@runtime_checkable
class RealtimeProvider(Protocol):
    """One realtime voice provider, seen from the server.

    The client-event builders return provider wire events for the browser to
    send on its event channel; the server never holds the audio.
    """

    async def create_client_session(self, config: SessionConfig) -> ClientSession:
        """Mint a short-lived credential carrying ``config``."""
        ...

    async def hangup(self, call_id: str) -> None:
        """End a call the browser opened, whether or not it is still there."""
        ...

    def parse_event(self, raw: dict[str, Any]) -> RealtimeEvent | None:
        """Translate one provider event. Unknown or malformed events give
        ``None``; this never raises."""
        ...

    def scripted_line(self, text: str, *, line_id: str) -> dict[str, Any]:
        """The client event that makes the model say exactly ``text``."""
        ...

    def tool_result(
        self, call_id: str, output: str, *, respond: bool = True
    ) -> list[dict[str, Any]]:
        """The client events that hand a function result back and, with
        ``respond``, let the model continue. ``respond=False`` only records
        the result: the model says nothing more about it until the next turn
        (for a result it has already acknowledged)."""
        ...

    def context_update(self, instructions: str) -> dict[str, Any]:
        """The client event that replaces the session's instructions."""
        ...

    def cost_usd(self, usage: RealtimeUsage, model: str) -> float:
        """Price ``usage`` for ``model``. Raises ``ValueError`` for a model
        without known prices."""
        ...
