# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Bounded WebSocket queues, delivery under pressure and writer teardown."""

from __future__ import annotations

import asyncio
import gc
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from weakref import ref

import pytest

from agent_gateway.channel_manager.web.web_connect import WebChannel
from agent_gateway.routing import base_ws_channel
from tests.unit_tests.channel._web_channel_factory import make_web_channel


def _channel() -> WebChannel:
    return make_web_channel()


class _RecordingSocket:
    closed = False

    def __init__(self):
        self.sent = []
        self.release = asyncio.Event()
        self.started = asyncio.Event()

    async def send(self, data):
        self.started.set()
        await self.release.wait()
        self.sent.append(json.loads(data))

    async def close(self, code, reason):
        self.closed = True
        self.close_code = code
        self.release.set()


@pytest.mark.asyncio
async def test_interleaved_chat_burst_reaches_the_socket_in_order(monkeypatch):
    monkeypatch.setattr(base_ws_channel, "_SEND_QUEUE_MAX_FRAMES", 8)
    channel = _channel()
    ws = _RecordingSocket()
    ws.release.set()
    await channel.register_ws(ws, None)
    expected = []
    try:
        for index in range(32):
            for session in ("a", "b"):
                payload = {"session_id": session, "request_id": f"r-{session}", "content": str(index)}
                await channel.send_event(ws, "chat.reasoning", payload)
                expected.append(("chat.reasoning", payload))
        for session in ("a", "b"):
            for event, extra in (
                ("chat.delta", {"content": "answer"}),
                ("chat.final", {"content": "answer"}),
                ("chat.processing_status", {"is_processing": False}),
            ):
                payload = {"session_id": session, "request_id": f"r-{session}", **extra}
                await channel.send_event(ws, event, payload)
                expected.append((event, payload))
        await channel.send_response(ws, "rpc", ok=True)
        assert channel._send_queues[ws._jiuwen_ws_id].maxsize == 8
    finally:
        await channel.unregister_ws(ws)
    assert len(ws.sent) == len(expected) + 1
    assert [(frame["event"], frame["payload"]) for frame in ws.sent[:-1]] == expected
    assert ws.sent[-1] == {"type": "res", "id": "rpc", "ok": True, "payload": {}}


@pytest.mark.asyncio
async def test_blocked_socket_does_not_hide_other_clients_final(monkeypatch):
    monkeypatch.setattr(base_ws_channel, "_SEND_QUEUE_MAX_FRAMES", 1)
    channel = _channel()
    slow, fast = _RecordingSocket(), _RecordingSocket()
    fast.release.set()
    await channel.register_ws(slow, None)
    await channel.register_ws(fast, None)
    try:
        await channel.send_event(slow, "chat.delta", {"content": "in flight"})
        await asyncio.wait_for(slow.started.wait(), timeout=1)
        await channel.send_event(slow, "chat.delta", {"content": "queued"})
        final = {"type": "event", "event": "chat.final", "payload": {"content": "done"}}
        await asyncio.wait_for(channel._broadcast_to(final, {slow, fast}), timeout=2)
        await asyncio.wait_for(fast.started.wait(), timeout=1)
        assert fast.sent == [final]
        assert slow.closed and slow.close_code == 1013
    finally:
        slow.release.set()
        await channel._shutdown_all_writers()


@pytest.mark.asyncio
async def test_full_queue_drains_before_disconnect(monkeypatch):
    monkeypatch.setattr(base_ws_channel, "_SEND_QUEUE_MAX_FRAMES", 1)
    channel = _channel()
    ws = _RecordingSocket()
    await channel.register_ws(ws, None)
    await channel.send_event(ws, "chat.delta", {"content": "first"})
    await asyncio.wait_for(ws.started.wait(), timeout=1)
    await channel.send_event(ws, "chat.final", {"content": "last"})
    ws.release.set()
    await asyncio.wait_for(channel.unregister_ws(ws), timeout=1)
    assert [frame["event"] for frame in ws.sent] == ["chat.delta", "chat.final"]
    assert not channel._writers and not channel._send_queues


@pytest.mark.asyncio
async def test_full_queue_cleanup_stops_when_writer_fails(monkeypatch):
    class FailingSocket(_RecordingSocket):
        async def send(self, data):
            self.started.set()
            await self.release.wait()
            raise OSError("peer disconnected")

    monkeypatch.setattr(base_ws_channel, "_SEND_QUEUE_MAX_FRAMES", 1)
    channel = _channel()
    ws = FailingSocket()
    await channel.register_ws(ws, None)
    try:
        await channel.send_event(ws, "chat.delta", {"content": "in flight"})
        await asyncio.wait_for(ws.started.wait(), timeout=1)
        await channel.send_event(ws, "chat.final", {"content": "queued"})
        cleanup = asyncio.create_task(channel.unregister_ws(ws))
        await asyncio.sleep(0)
        ws.release.set()
        await asyncio.wait_for(cleanup, timeout=1)
        assert not channel._writers and not channel._send_queues
    finally:
        ws.release.set()
        await channel._shutdown_all_writers()


@pytest.mark.asyncio
async def test_reconnect_after_overflow_can_inherit_the_request(monkeypatch):
    from agent_gateway.channel_manager.web import web_connect
    from agent_gateway.routing.keys import AgentRef, RoutingKey

    # Windows can register the replacement in the same monotonic clock tick.
    monkeypatch.setattr(web_connect, "time", Mock(wraps=web_connect.time))
    web_connect.time.monotonic.return_value = 12.0
    monkeypatch.setattr(base_ws_channel, "_SEND_QUEUE_MAX_FRAMES", 1)
    route = RoutingKey(
        user_id="alice", channel_id="web", app_id="default",
        agent_ref=AgentRef(mode="agent", id="default"), session_id="s1",
    )
    channel = _channel()
    old, replacement = _RecordingSocket(), _RecordingSocket()
    old._web_connection_user_id = replacement._web_connection_user_id = "alice"
    await channel.register_ws(old, route)
    try:
        await channel.send_event(old, "chat.delta", {"content": "first"})
        await asyncio.wait_for(old.started.wait(), timeout=1)
        await channel.send_event(old, "chat.delta", {"content": "queued"})
        await channel.send_event(old, "chat.delta", {"content": "overflow"})
        assert old.closed and old.close_code == 1013
        await channel.unregister_ws(old)
        await channel.register_ws(replacement, route)
        assert channel._lineage_peer(old._jiuwen_ws_id, "s1") is replacement
    finally:
        await channel._shutdown_all_writers()


@pytest.mark.asyncio
async def test_cancelled_sender_cannot_leave_a_late_frame(monkeypatch):
    monkeypatch.setattr(base_ws_channel, "_SEND_QUEUE_MAX_FRAMES", 1)
    channel = _channel()
    ws = _RecordingSocket()
    await channel.register_ws(ws, None)
    try:
        await channel.send_event(ws, "chat.delta", {"content": "first"})
        await asyncio.wait_for(ws.started.wait(), timeout=1)
        await channel.send_event(ws, "chat.delta", {"content": "queued"})
        pending = asyncio.create_task(channel.send_response(ws, "cancelled", ok=True))
        await asyncio.sleep(0)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        ws.release.set()
        await channel.send_response(ws, "next", ok=True)
    finally:
        ws.release.set()
        await channel.unregister_ws(ws)
    assert [frame.get("id") for frame in ws.sent if frame["type"] == "res"] == ["next"]


@pytest.mark.asyncio
async def test_pending_final_and_later_response_keep_wire_order(monkeypatch):
    monkeypatch.setattr(base_ws_channel, "_SEND_QUEUE_MAX_FRAMES", 1)
    channel = _channel()
    ws = _RecordingSocket()
    await channel.register_ws(ws, None)
    try:
        await channel.send_event(ws, "chat.delta", {"content": "start"})
        await asyncio.wait_for(ws.started.wait(), timeout=1)
        await channel.send_event(ws, "chat.reasoning", {"content": "queued"})
        final = asyncio.create_task(channel.send_event(ws, "chat.final", {"content": "done"}))
        await asyncio.sleep(0)
        assert not final.done()
        later = asyncio.create_task(channel.send_response(ws, "rpc", ok=True))
        ws.release.set()
        await asyncio.gather(final, later)
    finally:
        ws.release.set()
        await channel.unregister_ws(ws)
    assert [item.get("event", item["type"]) for item in ws.sent] == [
        "chat.delta", "chat.reasoning", "chat.final", "res",
    ]
    assert not channel._drain_locks


@pytest.mark.asyncio
async def test_register_ws_bounds_the_outbound_queue():
    from agent_gateway.routing.keys import AgentRef, RoutingKey

    channel = _channel()
    ws = SimpleNamespace(closed=False)

    await channel.register_ws(
        ws,
        RoutingKey(
            user_id="u",
            channel_id="web",
            app_id="default",
            agent_ref=AgentRef(mode="agent", id="default"),
            session_id="s1",
        ),
    )

    queue = channel._send_queues[ws._jiuwen_ws_id]
    assert queue.maxsize == base_ws_channel._SEND_QUEUE_MAX_FRAMES


def test_enqueue_send_drops_frames_once_the_queue_is_full(monkeypatch):
    channel = _channel()
    ws = SimpleNamespace(closed=False, _jiuwen_ws_id="ws-1")
    channel._send_queues["ws-1"] = asyncio.Queue(maxsize=2)
    queue = channel._send_queues["ws-1"]
    dequeue = Mock(wraps=queue.get_nowait)
    monkeypatch.setattr(queue, "get_nowait", dequeue)

    for i in range(5):
        channel._enqueue_send(ws, f"f{i}")

    dequeue.assert_not_called()
    assert queue.qsize() == 2
    assert [queue.get_nowait(), queue.get_nowait()] == ["f0", "f1"]


@pytest.mark.parametrize("frame", ["frame", {"type": "event", "event": "chat.moa_status", "payload": {}}])
def test_enqueue_send_ignores_closed_ws(frame):
    channel = _channel()
    ws = SimpleNamespace(closed=True, _jiuwen_ws_id="ws-1")
    channel._send_queues["ws-1"] = asyncio.Queue()

    channel._enqueue_send(ws, frame)

    assert channel._send_queues["ws-1"].qsize() == 0
    assert not channel._queued_moa_notices


@pytest.mark.parametrize("event", ["chat.delta", "chat.final", "execution.error", "chat.processing_status"])
def test_congestion_drops_moa_notices_before_normal_frames(event, monkeypatch):
    channel = _channel()
    ws = SimpleNamespace(closed=False, _jiuwen_ws_id="ws-1")
    queue = asyncio.Queue(maxsize=3)
    channel._send_queues["ws-1"] = queue
    first = {"type": "event", "event": "chat.delta", "payload": {"content": "first"}}
    hint = {"type": "event", "event": "chat.moa_status", "payload": {"status": "started"}}
    second = {"type": "event", "event": "chat.delta", "payload": {"content": "second"}}
    incoming = {"type": "event", "event": event, "payload": {"content": "last"}}
    for frame in (first, hint, second):
        channel._enqueue_send(ws, frame)
    assert channel._queued_moa_notices[queue] == 1
    channel._enqueue_send(ws, incoming)
    assert queue not in channel._queued_moa_notices
    dequeue = Mock(wraps=queue.get_nowait)
    monkeypatch.setattr(queue, "get_nowait", dequeue)
    channel._enqueue_send(ws, "dropped after hints were cleared")
    dequeue.assert_not_called()
    assert [queue.get_nowait() for _ in range(queue.qsize())] == [first, second, incoming]


def test_moa_notice_cannot_displace_a_full_queue():
    channel = _channel()
    ws = SimpleNamespace(closed=False, _jiuwen_ws_id="ws-1")
    queue = asyncio.Queue(maxsize=1)
    channel._send_queues["ws-1"] = queue
    queue.put_nowait("ordinary output")
    channel._enqueue_send(ws, {"type": "event", "event": "chat.moa_status", "payload": {}})
    assert not channel._queued_moa_notices
    assert queue.qsize() == 1
    assert queue.get_nowait() == "ordinary output"


@pytest.mark.asyncio
@pytest.mark.parametrize("after_deltas", [False, True])
async def test_consumed_moa_notices_do_not_trigger_future_scans(monkeypatch, after_deltas):
    channel = _channel()
    ws = SimpleNamespace(closed=False, _jiuwen_ws_id="ws-1", send=AsyncMock())
    queue = asyncio.Queue(maxsize=5)
    channel._send_queues["ws-1"] = queue
    hints = [
        {"type": "event", "event": "chat.moa_status", "payload": {"status": status}}
        for status in ("started", "completed")
    ]
    if after_deltas:
        for text in ("first", "second"):
            channel._enqueue_send(ws, {"type": "event", "event": "chat.delta", "payload": {"content": text}})
    for hint in hints:
        channel._enqueue_send(ws, hint)
    assert channel._queued_moa_notices[queue] == 2
    queue.put_nowait(None)

    await asyncio.wait_for(channel._writer_loop(ws, "ws-1"), timeout=1)

    sent = [json.loads(call.args[0]) for call in ws.send.await_args_list]
    assert sent[-2:] == hints
    assert len(sent) == (3 if after_deltas else 2)
    if after_deltas:
        assert sent[0]["payload"]["content"] == "firstsecond"
    assert queue not in channel._queued_moa_notices
    for index in range(5):
        channel._enqueue_send(ws, str(index))
    dequeue = Mock(wraps=queue.get_nowait)
    monkeypatch.setattr(queue, "get_nowait", dequeue)
    channel._enqueue_send(ws, "dropped")
    dequeue.assert_not_called()
    assert [queue.get_nowait() for _ in range(5)] == [str(index) for index in range(5)]


@pytest.mark.asyncio
async def test_disconnected_queue_counts_do_not_survive_reconnect():
    from agent_gateway.routing.keys import AgentRef, RoutingKey

    channel = _channel()
    route = RoutingKey(
        user_id="u", channel_id="web", app_id="default",
        agent_ref=AgentRef(mode="agent", id="default"), session_id="s1",
    )
    ws = SimpleNamespace(closed=False, send=AsyncMock())
    await channel.register_ws(ws, route)
    old_queue = channel._send_queues[ws._jiuwen_ws_id]
    for status in ("started", "completed"):
        channel._enqueue_send(ws, {"type": "event", "event": "chat.moa_status", "payload": {"status": status}})
    assert channel._queued_moa_notices[old_queue] == 2
    ws.closed = True
    await channel.unregister_ws(ws)
    assert ws._jiuwen_ws_id not in channel._send_queues

    replacement = SimpleNamespace(closed=False, send=AsyncMock())
    await channel.register_ws(replacement, route)
    try:
        new_queue = channel._send_queues[replacement._jiuwen_ws_id]
        assert new_queue is not old_queue
        assert new_queue not in channel._queued_moa_notices
        old_queue_ref = ref(old_queue)
        del old_queue
        gc.collect()
        assert old_queue_ref() is None
        assert not channel._queued_moa_notices
    finally:
        await channel.unregister_ws(replacement)
