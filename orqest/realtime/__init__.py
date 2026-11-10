"""Realtime voice: a provider-neutral seam plus an OpenAI adapter.

The browser holds the audio connection to the provider; the server mints
short-lived credentials, reads relayed events and writes client events
through a :class:`RealtimeProvider`. See ``docs/concepts/realtime.md``.
"""

from orqest.realtime.openai import OPENAI_REALTIME_PRICES, OpenAIRealtime
from orqest.realtime.types import (
    AssistantTranscript,
    ClientSession,
    PlaybackCleared,
    PlaybackStopped,
    ProviderError,
    RealtimeError,
    RealtimeEvent,
    RealtimeProvider,
    RealtimeUsage,
    ResponseDone,
    ResponseStatus,
    SessionConfig,
    SpeechStarted,
    SpeechStopped,
    ToolCall,
    ToolDef,
    TurnDetection,
    UserTranscript,
)
from orqest.realtime.verbatim import verbatim_match

__all__ = [
    "OPENAI_REALTIME_PRICES",
    "AssistantTranscript",
    "ClientSession",
    "OpenAIRealtime",
    "PlaybackCleared",
    "PlaybackStopped",
    "ProviderError",
    "RealtimeError",
    "RealtimeEvent",
    "RealtimeProvider",
    "RealtimeUsage",
    "ResponseDone",
    "ResponseStatus",
    "SessionConfig",
    "SpeechStarted",
    "SpeechStopped",
    "ToolCall",
    "ToolDef",
    "TurnDetection",
    "UserTranscript",
    "verbatim_match",
]
