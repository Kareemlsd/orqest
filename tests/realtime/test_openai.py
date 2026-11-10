"""OpenAIRealtime against a mocked network. No request leaves the process."""

import json
import logging
from datetime import UTC, datetime

import httpx
import pytest

from orqest.realtime import (
    AssistantTranscript,
    OpenAIRealtime,
    PlaybackCleared,
    PlaybackStopped,
    ProviderError,
    RealtimeError,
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

EXPIRES = 1_794_220_000


def _config(**overrides) -> SessionConfig:
    fields = {
        "instructions": "You are a helpful voice.",
        "tools": [
            ToolDef(
                name="get_time",
                description="Current time.",
                parameters={"type": "object", "properties": {}},
            )
        ],
        "voice": "marin",
        "model": "gpt-realtime-2.1",
        "transcription_model": "gpt-4o-mini-transcribe",
        "turn_detection": TurnDetection(),
    }
    fields.update(overrides)
    return SessionConfig(**fields)


class Recorder:
    """A MockTransport handler that records requests and answers from a script."""

    def __init__(self, status: int = 200, body: dict | None = None):
        self.status = status
        self.body = body if body is not None else {"value": "ek_test", "expires_at": EXPIRES}
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(self.status, json=self.body)


def _provider(recorder: Recorder, **kwargs) -> OpenAIRealtime:
    http = httpx.AsyncClient(transport=httpx.MockTransport(recorder))
    return OpenAIRealtime("sk-secret-key", http=http, **kwargs)


def test_it_implements_the_protocol():
    assert isinstance(OpenAIRealtime("sk-x"), RealtimeProvider)


@pytest.mark.asyncio
async def test_client_session_posts_config_and_returns_short_lived_secret():
    recorder = Recorder()
    session = await _provider(recorder).create_client_session(_config())

    (request,) = recorder.requests
    assert request.method == "POST"
    assert str(request.url) == "https://api.openai.com/v1/realtime/client_secrets"
    assert request.headers["authorization"] == "Bearer sk-secret-key"
    body = json.loads(request.content)
    assert body["expires_after"] == {"anchor": "created_at", "seconds": 60}
    s = body["session"]
    assert s["type"] == "realtime"
    assert s["model"] == "gpt-realtime-2.1"
    assert s["instructions"] == "You are a helpful voice."
    assert "tracing" in s and s["tracing"] is None
    assert s["audio"]["output"] == {"voice": "marin"}
    assert s["audio"]["input"]["transcription"] == {"model": "gpt-4o-mini-transcribe"}
    assert s["tools"] == [
        {
            "type": "function",
            "name": "get_time",
            "description": "Current time.",
            "parameters": {"type": "object", "properties": {}},
        }
    ]
    td = s["audio"]["input"]["turn_detection"]
    assert td["type"] == "server_vad"
    assert td["prefix_padding_ms"] == 300
    assert td["silence_duration_ms"] == 300

    assert session.client_secret == "ek_test"
    assert session.provider == "openai"
    assert session.model == "gpt-realtime-2.1"
    assert session.expires_at == datetime.fromtimestamp(EXPIRES, tz=UTC)
    assert session.connect_url.endswith("/v1/realtime/calls")


@pytest.mark.asyncio
async def test_ttl_is_configurable_and_bounded():
    recorder = Recorder()
    await _provider(recorder, ttl_s=120).create_client_session(_config())
    assert json.loads(recorder.requests[0].content)["expires_after"]["seconds"] == 120
    with pytest.raises(ValueError):
        OpenAIRealtime("sk-x", ttl_s=5)
    with pytest.raises(ValueError):
        OpenAIRealtime("sk-x", ttl_s=7201)


@pytest.mark.asyncio
async def test_language_pins_transcription_only_when_given():
    recorder = Recorder()
    await _provider(recorder).create_client_session(_config(language="nl"))
    transcription = json.loads(recorder.requests[0].content)["session"]["audio"]["input"][
        "transcription"
    ]
    assert transcription == {"model": "gpt-4o-mini-transcribe", "language": "nl"}


def _turn_detection_payload(td: TurnDetection) -> dict:
    return OpenAIRealtime("sk-x").session_payload(_config(turn_detection=td))["audio"]["input"][
        "turn_detection"
    ]


def test_server_turn_detection_maps_to_server_vad():
    payload = _turn_detection_payload(
        TurnDetection(
            mode="server",
            threshold=0.5,
            prefix_ms=200,
            silence_ms=450,
            interrupt_on_speech_only=False,
        )
    )
    assert payload == {
        "type": "server_vad",
        "threshold": 0.5,
        "prefix_padding_ms": 200,
        "silence_duration_ms": 450,
        "create_response": True,
        "interrupt_response": True,
    }


def test_interrupt_on_speech_only_raises_the_threshold_by_a_tenth():
    payload = _turn_detection_payload(TurnDetection(threshold=0.6, interrupt_on_speech_only=True))
    assert payload["threshold"] == 0.7
    assert payload["interrupt_response"] is True
    capped = _turn_detection_payload(TurnDetection(threshold=0.95, interrupt_on_speech_only=True))
    assert capped["threshold"] == 1.0


def test_optional_session_fields_are_sent_only_when_set():
    p = OpenAIRealtime("sk-x")
    bare = p.session_payload(_config())
    assert "reasoning" not in bare
    assert "max_output_tokens" not in bare
    assert "noise_reduction" not in bare["audio"]["input"]
    tuned = p.session_payload(
        _config(reasoning_effort="minimal", max_output_tokens=600, noise_reduction="near_field")
    )
    assert tuned["reasoning"] == {"effort": "minimal"}
    assert tuned["max_output_tokens"] == 600
    assert tuned["audio"]["input"]["noise_reduction"] == {"type": "near_field"}


def test_semantic_turn_detection_maps_to_semantic_vad():
    payload = _turn_detection_payload(TurnDetection(mode="semantic", eagerness="low"))
    assert payload == {
        "type": "semantic_vad",
        "eagerness": "low",
        "create_response": True,
        "interrupt_response": True,
    }


@pytest.mark.asyncio
async def test_a_refused_session_raises_without_echoing_the_key():
    recorder = Recorder(
        status=401,
        body={"error": {"message": "Incorrect API key provided: sk-secr***-key"}},
    )
    with pytest.raises(RealtimeError) as raised:
        await _provider(recorder).create_client_session(_config())
    message = str(raised.value)
    assert "401" in message
    assert "sk-secret-key" not in message
    assert "sk-secr" not in message


@pytest.mark.asyncio
async def test_a_network_failure_raises_realtime_error():
    def broken(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    http = httpx.AsyncClient(transport=httpx.MockTransport(broken))
    with pytest.raises(RealtimeError):
        await OpenAIRealtime("sk-x", http=http).create_client_session(_config())


@pytest.mark.asyncio
async def test_hangup_posts_to_the_call():
    recorder = Recorder(body={})
    await _provider(recorder).hangup("rtc_abc-123")
    (request,) = recorder.requests
    assert request.method == "POST"
    assert str(request.url) == "https://api.openai.com/v1/realtime/calls/rtc_abc-123/hangup"
    assert request.headers["authorization"] == "Bearer sk-secret-key"


@pytest.mark.asyncio
async def test_hangup_of_an_already_closed_call_is_fine():
    await _provider(Recorder(status=404, body={})).hangup("rtc_gone")


@pytest.mark.asyncio
async def test_hangup_refused_raises():
    with pytest.raises(RealtimeError):
        await _provider(Recorder(status=500, body={})).hangup("rtc_x")


@pytest.mark.asyncio
async def test_hangup_refuses_a_call_id_that_could_leave_the_path():
    recorder = Recorder(body={})
    for bad in ["../client_secrets", "a/b", "", "x" * 101, "a?b"]:
        with pytest.raises(ValueError):
            await _provider(recorder).hangup(bad)
    assert recorder.requests == []


def test_parse_event_maps_the_provider_events():
    p = OpenAIRealtime("sk-x")
    assert p.parse_event(
        {
            "type": "conversation.item.input_audio_transcription.delta",
            "item_id": "i1",
            "delta": "hel",
        }
    ) == UserTranscript(text="hel", final=False, item_id="i1")
    assert p.parse_event(
        {
            "type": "conversation.item.input_audio_transcription.completed",
            "item_id": "i1",
            "content_index": 0,
            "transcript": "hello there",
        }
    ) == UserTranscript(text="hello there", final=True, item_id="i1")
    assert p.parse_event(
        {
            "type": "response.output_audio_transcript.delta",
            "response_id": "r1",
            "item_id": "x",
            "delta": "Hi",
        }
    ) == AssistantTranscript(text="Hi", final=False, response_id="r1")
    assert p.parse_event(
        {
            "type": "response.output_audio_transcript.done",
            "response_id": "r1",
            "item_id": "x",
            "transcript": "Hi you",
        }
    ) == AssistantTranscript(text="Hi you", final=True, response_id="r1")
    assert p.parse_event(
        {
            "type": "response.function_call_arguments.done",
            "response_id": "r1",
            "item_id": "x",
            "call_id": "call_1",
            "name": "get_time",
            "arguments": '{"zone": "Europe/Amsterdam"}',
        }
    ) == ToolCall(call_id="call_1", name="get_time", arguments={"zone": "Europe/Amsterdam"})
    assert p.parse_event(
        {"type": "input_audio_buffer.speech_started", "item_id": "i2"}
    ) == SpeechStarted(item_id="i2")
    assert p.parse_event(
        {"type": "input_audio_buffer.speech_stopped", "item_id": "i2"}
    ) == SpeechStopped(item_id="i2")
    assert p.parse_event(
        {"type": "output_audio_buffer.stopped", "event_id": "e1", "response_id": "r7"}
    ) == PlaybackStopped(response_id="r7")
    assert p.parse_event(
        {"type": "output_audio_buffer.cleared", "event_id": "e2", "response_id": "r7"}
    ) == PlaybackCleared(response_id="r7")
    assert p.parse_event({"type": "output_audio_buffer.stopped"}) is None  # no response id
    assert p.parse_event({"type": "output_audio_buffer.started", "response_id": "r7"}) is None
    assert p.parse_event({"type": "session.created", "session": {}}) is None
    assert p.parse_event({"type": "something.new.next.year"}) is None


def test_parse_event_reads_usage_and_cancellation_from_response_done():
    p = OpenAIRealtime("sk-x")
    event = p.parse_event(
        {
            "type": "response.done",
            "response": {
                "id": "r9",
                "status": "cancelled",
                "metadata": {"line_id": "readback-1"},
                "usage": {
                    "input_tokens": 700,
                    "output_tokens": 1250,
                    "input_token_details": {
                        "audio_tokens": 600,
                        "text_tokens": 100,
                        "cached_tokens": 150,
                        "cached_tokens_details": {"audio_tokens": 100, "text_tokens": 50},
                    },
                    "output_token_details": {"audio_tokens": 1200, "text_tokens": 50},
                },
            },
        }
    )
    assert event == ResponseDone(
        response_id="r9",
        usage=RealtimeUsage(audio_in=500, audio_out=1200, text_in=50, text_out=50, cached_in=150),
        cancelled=True,
        status="cancelled",
        line_id="readback-1",
    )


def test_response_done_without_usage_counts_nothing():
    event = OpenAIRealtime("sk-x").parse_event(
        {"type": "response.done", "response": {"id": "r1", "status": "completed"}}
    )
    assert event == ResponseDone(response_id="r1", usage=RealtimeUsage(), cancelled=False)
    assert event.status == "completed"


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("completed", "completed"),
        ("cancelled", "cancelled"),
        ("failed", "failed"),
        ("incomplete", "incomplete"),
        ("in_progress", "incomplete"),
        ("something_new", "incomplete"),
        (None, "incomplete"),
    ],
)
def test_response_done_status_is_never_read_as_completed_unless_it_says_so(status, expected):
    response = {"id": "r1"}
    if status is not None:
        response["status"] = status
    event = OpenAIRealtime("sk-x").parse_event({"type": "response.done", "response": response})
    assert isinstance(event, ResponseDone)
    assert event.status == expected
    assert event.cancelled is (expected == "cancelled")


def test_odd_usage_counts_are_zero_and_keep_the_rest_of_the_spend():
    event = OpenAIRealtime("sk-x").parse_event(
        {
            "type": "response.done",
            "response": {
                "id": "r1",
                "status": "completed",
                "metadata": ["not", "a", "dict"],
                "usage": {
                    "input_token_details": {
                        "audio_tokens": None,
                        "text_tokens": "many",
                        "cached_tokens": 7.0,
                        "cached_tokens_details": "odd",
                    },
                    "output_token_details": {"audio_tokens": 1200, "text_tokens": None},
                },
            },
        }
    )
    assert event == ResponseDone(
        response_id="r1",
        usage=RealtimeUsage(audio_in=0, text_in=0, cached_in=7, audio_out=1200, text_out=0),
        cancelled=False,
    )


def test_cached_tokens_above_the_total_never_go_negative():
    event = OpenAIRealtime("sk-x").parse_event(
        {
            "type": "response.done",
            "response": {
                "id": "r1",
                "status": "completed",
                "usage": {
                    "input_token_details": {
                        "audio_tokens": 10,
                        "cached_tokens_details": {"audio_tokens": 50},
                    }
                },
            },
        }
    )
    assert event.usage.audio_in == 0


def test_provider_errors_are_events_without_the_key():
    p = OpenAIRealtime("sk-secret-key")
    event = p.parse_event(
        {
            "type": "error",
            "error": {"type": "invalid_request_error", "message": "Bad key sk-secret-key"},
        }
    )
    assert isinstance(event, ProviderError)
    assert "sk-secret-key" not in event.message
    assert p.parse_event({"type": "error"}) == ProviderError(message="unknown provider error")


@pytest.mark.parametrize(
    "raw",
    [
        {},
        {"type": None},
        {"type": 3},
        "not a dict",
        None,
        {"type": "response.done"},
        {"type": "response.done", "response": "x"},
        {"type": "conversation.item.input_audio_transcription.completed"},
        {
            "type": "response.function_call_arguments.done",
            "call_id": "c",
            "name": "n",
            "arguments": "{not json",
        },
        {
            "type": "response.function_call_arguments.done",
            "call_id": "c",
            "name": "n",
            "arguments": "[1, 2]",
        },
        {"type": "response.output_audio_transcript.delta", "response_id": 5, "delta": ["x"]},
    ],
)
def test_parse_event_never_raises_on_malformed_events(raw, caplog):
    with caplog.at_level(logging.DEBUG):
        assert OpenAIRealtime("sk-x").parse_event(raw) is None  # type: ignore[arg-type]


def test_scripted_line_asks_for_exact_words_out_of_band():
    event = OpenAIRealtime("sk-x").scripted_line("Booked: Mon 07:00.", line_id="readback-1")
    assert event["type"] == "response.create"
    response = event["response"]
    assert response["conversation"] == "none"
    assert response["input"] == []
    assert response["output_modalities"] == ["audio"]
    assert response["metadata"] == {"line_id": "readback-1"}
    assert response["tool_choice"] == "none"
    assert response["reasoning"] == {"effort": "minimal"}
    assert response["instructions"].endswith("Booked: Mon 07:00.")
    assert "word for word" in response["instructions"]


def test_tool_result_hands_back_the_output_and_asks_for_a_response():
    events = OpenAIRealtime("sk-x").tool_result("call_1", '{"time": "07:00"}')
    assert events == [
        {
            "type": "conversation.item.create",
            "item": {
                "type": "function_call_output",
                "call_id": "call_1",
                "output": '{"time": "07:00"}',
            },
        },
        {"type": "response.create"},
    ]


def test_tool_result_without_a_response_hands_back_the_output_only():
    events = OpenAIRealtime("sk-x").tool_result("call_1", "Passed.", respond=False)
    assert events == [
        {
            "type": "conversation.item.create",
            "item": {"type": "function_call_output", "call_id": "call_1", "output": "Passed."},
        }
    ]


def test_speech_events_without_an_item_id_still_parse():
    p = OpenAIRealtime("sk-x")
    assert p.parse_event({"type": "input_audio_buffer.speech_started"}) == SpeechStarted()
    assert SpeechStarted().item_id is None
    odd = p.parse_event({"type": "input_audio_buffer.speech_stopped", "item_id": 7})
    assert odd == SpeechStopped()


def test_context_update_replaces_the_instructions():
    assert OpenAIRealtime("sk-x").context_update("New rules.") == {
        "type": "session.update",
        "session": {"type": "realtime", "instructions": "New rules."},
    }


def test_cost_matches_the_published_prices():
    p = OpenAIRealtime("sk-x")
    assert p.cost_usd(
        RealtimeUsage(audio_in=600, audio_out=1200), "gpt-realtime-2.1"
    ) == pytest.approx(0.096)
    one_million_each = RealtimeUsage(
        audio_in=1_000_000,
        audio_out=1_000_000,
        text_in=1_000_000,
        text_out=1_000_000,
        cached_in=1_000_000,
    )
    assert p.cost_usd(one_million_each, "gpt-realtime-2.1") == pytest.approx(32 + 64 + 4 + 24 + 0.4)
    assert p.cost_usd(one_million_each, "gpt-realtime-2.1-mini") == pytest.approx(
        10 + 20 + 0.6 + 2.4 + 0.3
    )
    assert p.cost_usd(RealtimeUsage(), "gpt-realtime-2.1") == 0.0


def test_cost_of_an_unknown_model_refuses():
    with pytest.raises(ValueError, match="gpt-realtime-9"):
        OpenAIRealtime("sk-x").cost_usd(RealtimeUsage(audio_in=1), "gpt-realtime-9")
