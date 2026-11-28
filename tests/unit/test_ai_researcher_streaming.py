"""Unit tests for AI Researcher SSE streaming and keepalive framing."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

import apps.api.services.ai_researcher as researcher
from apps.api.services.ai_researcher import (
    format_sse_event,
    iter_sse_with_keepalive,
    stream_ai_research,
)


class _FakeMcpClient:
    """Minimal async MCP client stub for isolated streaming unit tests."""

    def __init__(self, tool_results: dict[str, Any] | None = None) -> None:
        self._tool_results = tool_results or {
            "search_entities": {
                "entities": [{"id": 101, "name": "prod-db-01", "type": "database"}]
            }
        }
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def __aenter__(self) -> _FakeMcpClient:
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        return None

    async def initialize(self) -> None:
        return None

    async def list_tools(self) -> list[dict[str, Any]]:
        return [
            {
                "name": "search_entities",
                "description": "Search infrastructure entities",
                "inputSchema": {
                    "type": "object",
                    "properties": {"q": {"type": "string"}},
                },
                "annotations": {"readOnlyHint": True},
            }
        ]

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        self.calls.append((name, arguments))
        return self._tool_results[name]


def _make_fake_app() -> SimpleNamespace:
    return SimpleNamespace(
        config={
            "OLLAMA_URL": "http://ollama.test:11434",
            "AI_RESEARCHER_MODEL": "gemma4:e4b",
            "AI_RESEARCHER_MAX_STEPS": 4,
            "AI_RESEARCHER_TIMEOUT_SECONDS": 30.0,
        },
        extensions={},
        enabled_modules=["infrastructure"],
        db=None,
    )


def _ndjson(*chunks: dict[str, Any]) -> bytes:
    return ("\n".join(json.dumps(c) for c in chunks) + "\n").encode("utf-8")


class TestFormatSseEvent:
    """Verify SSE frame serialization."""

    def test_formats_event_and_json_data(self) -> None:
        frame = format_sse_event("token", {"delta": "Hello"})
        assert frame == 'event: token\ndata: {"delta": "Hello"}\n\n'

    def test_uses_default_str_for_non_json_values(self) -> None:
        class _Custom:
            def __str__(self) -> str:
                return "custom-val"

        frame = format_sse_event("status", {"message": _Custom(), "step": 1})
        assert frame.startswith("event: status\ndata: ")
        assert frame.endswith("\n\n")
        payload = json.loads(frame.split("data: ", 1)[1].strip())
        assert payload == {"message": "custom-val", "step": 1}


class TestIterSseWithKeepalive:
    """Verify keepalive pings, event forwarding, and producer cancellation."""

    @pytest.mark.asyncio
    async def test_emits_pings_when_producer_is_slow_and_forwards_all_events(
        self,
    ) -> None:
        async def _slow_producer() -> AsyncIterator[tuple[str, dict[str, Any]]]:
            yield ("status", {"message": "starting", "step": 0})
            await asyncio.sleep(0.13)
            yield ("token", {"delta": "hi"})
            yield ("done", {"answer": "hi"})

        frames: list[str] = []
        async for frame in iter_sse_with_keepalive(
            _slow_producer(), ping_interval=0.04
        ):
            frames.append(frame)

        event_names = [
            line.removeprefix("event: ")
            for f in frames
            for line in f.splitlines()
            if line.startswith("event: ")
        ]
        assert "ping" in event_names
        assert event_names[0] == "status"
        assert "token" in event_names
        assert event_names[-1] == "done"

    @pytest.mark.asyncio
    async def test_cancels_producer_on_early_close(self) -> None:
        cancelled = False

        async def _infinite_producer() -> AsyncIterator[tuple[str, dict[str, Any]]]:
            nonlocal cancelled
            try:
                yield ("status", {"message": "working", "step": 0})
                await asyncio.sleep(60.0)
            except asyncio.CancelledError:
                cancelled = True
                raise

        stream = iter_sse_with_keepalive(_infinite_producer(), ping_interval=5.0)
        first = await anext(stream)
        assert first.startswith("event: status\n")
        await stream.aclose()
        assert cancelled is True


class TestStreamAiResearch:
    """Verify end-to-end streaming tool loop, token streaming, citations, and errors."""

    @pytest.mark.asyncio
    async def test_tool_call_then_streamed_synthesis_tokens_and_citations(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake_mcp = _FakeMcpClient()
        seen_payloads: list[dict[str, Any]] = []

        monkeypatch.setattr(
            researcher,
            "verify_token",
            lambda _tok: {
                "sub": "42",
                "tenant": "1",
                "scope": "ai:read infrastructure:read",
            },
        )
        monkeypatch.setattr(
            researcher,
            "resolve_effective_modules",
            lambda _app, _tid: ["infrastructure"],
        )
        monkeypatch.setattr(
            researcher,
            "open_hub_mcp_client",
            lambda *_a, **_k: fake_mcp,
        )

        def _ollama_handler(request: httpx.Request) -> httpx.Response:
            assert request.url.path == "/api/chat"
            body = json.loads(request.content.decode("utf-8"))
            seen_payloads.append(body)
            assert body["stream"] is True

            has_tool_result = any(m.get("role") == "tool" for m in body["messages"])
            if not has_tool_result:
                # Step 1: Ollama returns a tool call chunk
                return httpx.Response(
                    200,
                    content=_ndjson(
                        {
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "function": {
                                            "name": "search_entities",
                                            "arguments": {"q": "prod-db"},
                                        }
                                    }
                                ],
                            },
                            "done": True,
                        }
                    ),
                    headers={"content-type": "application/x-ndjson"},
                )

            # Step 2 / synthesis: Ollama streams assistant answer tokens
            return httpx.Response(
                200,
                content=_ndjson(
                    {
                        "message": {"role": "assistant", "content": "Found "},
                        "done": False,
                    },
                    {
                        "message": {"role": "assistant", "content": "prod-db-01."},
                        "done": True,
                    },
                ),
                headers={"content-type": "application/x-ndjson"},
            )

        events: list[tuple[str, dict[str, Any]]] = []
        async for ev in stream_ai_research(
            _make_fake_app(),
            1,
            query="Find prod-db servers",
            caller_sub="42",
            caller_scopes=["ai:read", "infrastructure:read"],
            caller_token="valid-token",
            ollama_transport=httpx.MockTransport(_ollama_handler),
        ):
            events.append(ev)

        names = [e[0] for e in events]
        assert names[0] == "status"
        assert "step" in names
        assert "token" in names
        assert names[-1] == "done"

        step_events = [data for name, data in events if name == "step"]
        assert len(step_events) == 1
        assert step_events[0]["tool"] == "search_entities"
        assert step_events[0]["status"] == "ok"

        token_deltas = [data["delta"] for name, data in events if name == "token"]
        assert token_deltas == ["Found ", "prod-db-01."]

        done_payload = events[-1][1]
        assert done_payload["answer"] == "Found prod-db-01."
        assert done_payload["model"] == "gemma4:e4b"
        assert len(done_payload["steps"]) == 1
        assert done_payload["tool_count"] == 1
        assert done_payload["enabled_modules"] == ["infrastructure"]
        assert any(c["name"] == "prod-db-01" for c in done_payload["citations"])
        assert len(seen_payloads) == 2

    @pytest.mark.asyncio
    async def test_emits_error_event_on_ollama_timeout(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            researcher,
            "verify_token",
            lambda _tok: {
                "sub": "42",
                "tenant": "1",
                "scope": "ai:read infrastructure:read",
            },
        )
        monkeypatch.setattr(
            researcher,
            "resolve_effective_modules",
            lambda _app, _tid: ["infrastructure"],
        )
        monkeypatch.setattr(
            researcher,
            "open_hub_mcp_client",
            lambda *_a, **_k: _FakeMcpClient(),
        )

        def _timeout_handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("timed out", request=request)

        events: list[tuple[str, dict[str, Any]]] = []
        async for ev in stream_ai_research(
            _make_fake_app(),
            1,
            query="List databases",
            caller_sub="42",
            caller_scopes=["ai:read", "infrastructure:read"],
            caller_token="valid-token",
            ollama_transport=httpx.MockTransport(_timeout_handler),
        ):
            events.append(ev)

        assert events[-1][0] == "error"
        assert events[-1][1]["error"] == "OLLAMA_UNAVAILABLE"
        assert "timed out" in events[-1][1]["message"]

    @pytest.mark.asyncio
    async def test_emits_error_event_on_ollama_http_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            researcher,
            "verify_token",
            lambda _tok: {
                "sub": "42",
                "tenant": "1",
                "scope": "ai:read infrastructure:read",
            },
        )
        monkeypatch.setattr(
            researcher,
            "resolve_effective_modules",
            lambda _app, _tid: ["infrastructure"],
        )
        monkeypatch.setattr(
            researcher,
            "open_hub_mcp_client",
            lambda *_a, **_k: _FakeMcpClient(),
        )

        def _http_500_handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(500, text="model runner crashed")

        events: list[tuple[str, dict[str, Any]]] = []
        async for ev in stream_ai_research(
            _make_fake_app(),
            1,
            query="List databases",
            caller_sub="42",
            caller_scopes=["ai:read", "infrastructure:read"],
            caller_token="valid-token",
            ollama_transport=httpx.MockTransport(_http_500_handler),
        ):
            events.append(ev)

        assert events[-1][0] == "error"
        assert events[-1][1]["error"] == "OLLAMA_UNAVAILABLE"
        assert "HTTP 500" in events[-1][1]["message"]
