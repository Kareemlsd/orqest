"""The provider-neutral half of the realtime seam."""

from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import TypeAdapter, ValidationError

import orqest.realtime as realtime
from orqest.realtime import (
    AssistantTranscript,
    ClientSession,
    PlaybackCleared,
    PlaybackStopped,
    ProviderError,
    RealtimeEvent,
    RealtimeProvider,
    RealtimeUsage,
    ResponseDone,
    SessionConfig,
    SpeechStarted,
    SpeechStopped,
    ToolCall,
    ToolDef,
    TurnDetection,
    UserTranscript,
)


def test_turn_detection_defaults_are_the_agreed_values():
    td = TurnDetection()
    assert td.mode == "server"
    assert td.silence_ms == 300
    assert td.threshold == 0.6
    assert td.prefix_ms == 300
    assert td.eagerness == "auto"
    assert td.interrupt_on_speech_only is True


def test_turn_detection_is_frozen_and_validated():
    td = TurnDetection()
    with pytest.raises(ValidationError):
        td.threshold = 0.9  # type: ignore[misc]
    with pytest.raises(ValidationError):
        TurnDetection(mode="push_to_talk")  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        TurnDetection(threshold=1.5)


def test_session_config_carries_tools_and_optional_language():
    config = SessionConfig(
        instructions="Be brief.",
        tools=[
            ToolDef(name="lookup", description="Look up a thing.", parameters={"type": "object"})
        ],
        voice="v",
        model="m",
        transcription_model="t",
        turn_detection=TurnDetection(),
    )
    assert config.language is None
    assert config.tools[0].name == "lookup"


def test_session_config_optional_tuning_is_validated():
    base = {
        "instructions": "x",
        "tools": [],
        "voice": "v",
        "model": "m",
        "transcription_model": "t",
        "turn_detection": TurnDetection(),
    }
    config = SessionConfig(**base)
    assert config.reasoning_effort is None
    assert config.max_output_tokens is None
    assert config.noise_reduction is None
    with pytest.raises(ValidationError):
        SessionConfig(**base, reasoning_effort="extreme")
    with pytest.raises(ValidationError):
        SessionConfig(**base, max_output_tokens=0)
    with pytest.raises(ValidationError):
        SessionConfig(**base, noise_reduction="studio")


def test_response_done_status_and_cancelled_agree():
    usage = RealtimeUsage()
    assert ResponseDone(response_id="r", usage=usage, cancelled=True).status == "cancelled"
    assert ResponseDone(response_id="r", usage=usage, cancelled=False).status == "completed"
    assert ResponseDone(response_id="r", usage=usage, status="failed").cancelled is False
    assert ResponseDone(response_id="r", usage=usage, status="cancelled").cancelled is True
    with pytest.raises(ValidationError):
        ResponseDone(response_id="r", usage=usage, cancelled=True, status="completed")
    with pytest.raises(ValidationError):
        ResponseDone(response_id="r", usage=usage, cancelled=False, status="cancelled")
    with pytest.raises(ValidationError):
        ResponseDone(response_id="r", usage=usage)


def test_events_round_trip_through_the_discriminated_union():
    adapter = TypeAdapter(RealtimeEvent)
    events = [
        UserTranscript(text="hi", final=True, item_id="i1"),
        AssistantTranscript(text="hello", final=False, response_id="r1"),
        ToolCall(call_id="c1", name="lookup", arguments={"q": 1}),
        SpeechStarted(item_id="i1"),
        SpeechStopped(),
        PlaybackStopped(response_id="r1"),
        PlaybackCleared(response_id="r1"),
        ResponseDone(response_id="r1", usage=RealtimeUsage(audio_in=3), cancelled=False),
        ResponseDone(response_id="r2", usage=RealtimeUsage(), status="failed"),
        ProviderError(message="boom"),
    ]
    for event in events:
        assert adapter.validate_python(event.model_dump()) == event
    assert len({event.type for event in events}) == 9


def test_usage_adds_up_and_defaults_to_zero():
    a = RealtimeUsage(audio_in=1, audio_out=2, text_in=3, text_out=4, cached_in=5)
    b = RealtimeUsage(audio_in=10)
    total = a + b
    assert total == RealtimeUsage(audio_in=11, audio_out=2, text_in=3, text_out=4, cached_in=5)
    assert RealtimeUsage() == RealtimeUsage(
        audio_in=0, audio_out=0, text_in=0, text_out=0, cached_in=0
    )


def test_client_session_holds_the_short_lived_secret():
    session = ClientSession(
        provider="x",
        client_secret="ek_1",
        expires_at=datetime(2026, 11, 9, tzinfo=UTC),
        connect_url="https://example.test/calls",
        model="m",
    )
    assert session.client_secret == "ek_1"


def test_the_protocol_is_runtime_checkable():
    class Fake:
        async def create_client_session(self, config): ...
        async def hangup(self, call_id): ...
        def parse_event(self, raw): ...
        def scripted_line(self, text, *, line_id): ...
        def tool_result(self, call_id, output, *, respond=True): ...
        def context_update(self, instructions): ...
        def cost_usd(self, usage, model): ...

    assert isinstance(Fake(), RealtimeProvider)
    assert not isinstance(object(), RealtimeProvider)


def test_the_seam_has_no_provider_names_in_types():
    source = Path(realtime.__file__).with_name("types.py").read_text().lower()
    assert "openai" not in source


def test_the_package_exports_the_adapter_and_the_verbatim_check():
    assert "OpenAIRealtime" in realtime.__all__
    assert "verbatim_match" in realtime.__all__
