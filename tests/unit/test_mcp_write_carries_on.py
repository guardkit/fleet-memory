"""A write the door has started is finished even when the caller cancels it.

A plain MCP client calls a tool, the door's storing step is held up inside a
stand-in embedding step, and the client then sends the protocol's cancel notice
for that call, as a client that stops waiting does. The three write tools store
the record all the same; a search is still stopped. LangGraph's in-memory store
stands in for the database; no database or network is touched.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from typing import Any

import mcp.types as types
import pytest
from fastmcp import Client
from langgraph.store.memory import InMemoryStore

from fleet_memory.embed import make_fake_embed
from fleet_memory.errors import EmbedServiceError
from fleet_memory.mcp import carry_on as carry_on_module
from fleet_memory.mcp.server import ServerContext, create_mcp_server, register_all
from fleet_memory.settings import Settings
from fleet_memory.writer.core import DeterministicWriter

SETTINGS = Settings.model_construct(chunk_target_tokens=40, chunk_overlap_ratio=0.15)
SECRET = "the-record-text-must-never-be-logged"


class HeldEmbedding:
    """A stand-in embedding step that waits until the test lets it go."""

    def __init__(self, fail: bool = False) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.cancelled = False
        self.fail = fail
        self.fake = make_fake_embed(dims=8)

    async def __call__(self, texts: list[str]) -> list[list[float]]:
        if not self.release.is_set():
            self.started.set()
            try:
                await self.release.wait()
            except asyncio.CancelledError:
                self.cancelled = True
                raise
        if self.fail:
            raise EmbedServiceError(f"embedding refused {SECRET}", status_code=503)
        return await self.fake(texts)


def _door(embedding: HeldEmbedding) -> tuple[Any, InMemoryStore]:
    store = InMemoryStore(index={"dims": 8, "embed": embedding, "fields": ["content"]})
    context = ServerContext(
        store=store, writer=DeterministicWriter(store=store, settings=SETTINGS), settings=SETTINGS
    )
    door = create_mcp_server(context)
    register_all(door, context)
    return door, store


def _outcome(identifier: str = "outcome_1") -> dict[str, Any]:
    return {
        "payload_type": "build_outcome",
        "project": "demo",
        "identifier": identifier,
        "source_ref": "test",
        "status": "success",
        "duration_seconds": 3,
        "lessons": SECRET,
    }


async def _call_then_cancel(client: Client, embedding: HeldEmbedding, tool: str, args: dict):
    """Start one call, wait until its storing step is held, then cancel it."""
    session = client.session
    request_id = session._request_id  # the id the next request is sent with
    call = asyncio.create_task(client.call_tool(tool, args, raise_on_error=False))
    await asyncio.wait_for(embedding.started.wait(), 5)
    await session.send_notification(
        types.ClientNotification(
            types.CancelledNotification(
                params=types.CancelledNotificationParams(requestId=request_id, reason="gone")
            )
        )
    )
    await asyncio.sleep(0.2)  # the door acts on the notice
    call.cancel()
    await asyncio.gather(call, return_exceptions=True)


async def _settle() -> None:
    for _ in range(50):
        if not carry_on_module._running:
            return
        await asyncio.sleep(0.05)


async def _stored(store: InMemoryStore) -> list[str]:
    return [item.key for item in await store.asearch(("fleet_memory",), limit=1000)]


@pytest.mark.asyncio
async def test_a_cancelled_typed_write_is_stored(caplog) -> None:
    embedding = HeldEmbedding()
    door, store = _door(embedding)
    with caplog.at_level(logging.INFO, logger="fleet_memory.mcp.carry_on"):
        async with Client(door) as client:
            await _call_then_cancel(client, embedding, "memory_write_payload",
                                    {"payload": _outcome()})
            assert await _stored(store) == []  # still held: nothing yet
            embedding.release.set()
            await _settle()
    assert len(await _stored(store)) == 1
    assert not embedding.cancelled
    assert "stopped waiting for a build_outcome write" in caplog.text
    assert "build_outcome write the caller left is stored" in caplog.text
    assert SECRET not in caplog.text


@pytest.mark.asyncio
async def test_a_cancelled_prose_write_is_stored() -> None:
    embedding = HeldEmbedding()
    door, store = _door(embedding)
    envelope = {
        "episode_id": "document:demo:notes_1",
        "project_id": "demo",
        "episode_type": "document",
        "content_format": "markdown",
        "body": "## Notes\n\nA short prose record about one build.",
    }
    async with Client(door) as client:
        await _call_then_cancel(client, embedding, "memory_publish_envelope",
                                {"envelope": envelope})
        embedding.release.set()
        await _settle()
    assert len(await _stored(store)) >= 1
    assert not embedding.cancelled


@pytest.mark.asyncio
async def test_a_cancelled_supersede_is_carried_out() -> None:
    embedding = HeldEmbedding()
    embedding.release.set()  # the earlier record is written at full speed
    door, store = _door(embedding)
    async with Client(door) as client:
        await client.call_tool("memory_write_payload", {"payload": _outcome("old_1")})
        embedding.release.clear()
        await _call_then_cancel(
            client, embedding, "memory_supersede",
            {"successor_key": "build_outcome:demo:new_1",
             "predecessor_keys": ["build_outcome:demo:old_1"]},
        )
        embedding.release.set()
        await _settle()
    [old] = await store.asearch(("fleet_memory",), limit=10)
    assert old.value.get("superseded_by") == "build_outcome:demo:new_1"


@pytest.mark.asyncio
async def test_a_cancelled_search_is_still_stopped() -> None:
    embedding = HeldEmbedding()
    door, _store = _door(embedding)
    async with Client(door) as client:
        await _call_then_cancel(client, embedding, "memory_search_items",
                                {"project": "demo", "query": "anything"})
        await asyncio.sleep(0.2)
    assert embedding.cancelled


@pytest.mark.asyncio
async def test_a_waiting_caller_gets_the_same_reply() -> None:
    embedding = HeldEmbedding()
    embedding.release.set()
    door, _store = _door(embedding)
    async with Client(door) as client:
        result = await client.call_tool("memory_write_payload", {"payload": _outcome()})
    assert result.structured_content["value"] == "build_outcome:demo:outcome_1"
    assert result.structured_content["is_error"] is False


@pytest.mark.asyncio
async def test_a_left_write_that_fails_logs_the_kind_of_failure_only(caplog) -> None:
    embedding = HeldEmbedding(fail=True)
    door, store = _door(embedding)
    with caplog.at_level(logging.INFO, logger="fleet_memory.mcp.carry_on"):
        async with Client(door) as client:
            await _call_then_cancel(client, embedding, "memory_write_payload",
                                    {"payload": _outcome()})
            embedding.release.set()
            await _settle()
    assert await _stored(store) == []
    assert "build_outcome write the caller left failed (EmbedServiceError)" in caplog.text
    assert SECRET not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("finishes", [True, False])
async def test_shutdown_waits_for_a_left_write_then_completes(monkeypatch, caplog, finishes):
    """The door's own lifespan: a left write finishes in the wait, or is logged as not stored."""
    embedding = HeldEmbedding()
    store = InMemoryStore(index={"dims": 8, "embed": embedding, "fields": ["content"]})

    @asynccontextmanager
    async def stand_in_store(_settings):
        yield store

    monkeypatch.setattr("fleet_memory.store.async_store_context", stand_in_store)
    monkeypatch.setattr(carry_on_module, "SHUTDOWN_WAIT_SECONDS", 0.5)
    context = ServerContext(store=None, writer=None, settings=SETTINGS)
    door = create_mcp_server(context)
    register_all(door, context)

    with caplog.at_level(logging.INFO, logger="fleet_memory.mcp.carry_on"):
        async with Client(door) as client:
            await _call_then_cancel(client, embedding, "memory_write_payload",
                                    {"payload": _outcome()})
            if finishes:
                asyncio.get_running_loop().call_later(0.2, embedding.release.set)
        # leaving the client shuts the door down; it must get here
        assert not carry_on_module._running

    stored = await store.asearch(("fleet_memory",), limit=10)
    if finishes:
        assert len(stored) == 1
        assert "not stored" not in caplog.text
    else:
        assert stored == []
        assert "shutting down before a build_outcome write finished; it is not stored" in (
            caplog.text
        )
    assert SECRET not in caplog.text
