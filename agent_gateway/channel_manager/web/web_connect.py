# Copyright (c) Huawei Technologies Co., Ltd. 2025-2026. All rights reserved.

"""WebChannel - WebSocket 通道实现.

提供可扩展的方法处理器注册机制 (`register_method`) 和连接钩子 (`on_connect`)，
使上层应用可以灵活控制每个 req method 的行为，而无需修改通道本身。
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import ssl
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Iterable, KeysView, Mapping
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlparse
from weakref import WeakKeyDictionary, WeakSet, WeakValueDictionary

import aiohttp
from e2a.message import EventType, Message, Mode, ReqMethod
from websockets.exceptions import ConnectionClosed as WebSocketConnectionClosed

from agent_gateway.channel_manager.base import (
    ChannelMetadata,
    ConnectHook,
    RobotMessageRouter,
)
from agent_gateway.channel_manager.protocol.web_proxy.web_proxy_connect import (
    new_web_proxy_client_session,
)
from agent_gateway.channel_manager.web import trusted_header_authenticator as _trusted
from agent_gateway.channel_manager.web.outbound import HttpJsonOutbound, HttpSseOutbound
from agent_gateway.channel_manager.web.trusted_header_authenticator import TrustedHeaderAuthenticator
from agent_gateway.common.mode_matrix import is_team_mode
from agent_gateway.common.paths import get_logs_dir
from agent_gateway.common.protocol_compat import ensure_req_method
from agent_gateway.common.protocol_ids import (
    InvalidProtocolId,
    validate_session_id,
    validate_swarmflow_control_params,
)
from agent_gateway.common.protocol_methods import (
    SWARMFLOW_CONTROL_METHODS,
    is_dynamic_req_method_denied,
)
from agent_gateway.common.request_identity import read_cookie_value, read_header_value, resolve_auth_session
from agent_gateway.common.session_ids import make_session_id
from agent_gateway.common.session_message import (
    SESSION_MESSAGE_ANONYMOUS_OWNER_METADATA_KEY,
    SESSION_MESSAGE_OWNER_SCOPE_METADATA_KEY,
)
from agent_gateway.common.ws_diagnostics import (
    describe_ws_exception,
    describe_ws_peer,
    format_ws_diagnostics,
)
from agent_gateway.enterprise.capabilities.skill_upload.guard import schedule_pending_install_result
from agent_gateway.extensions.auth.gate import GateEntry, GateRequest, UnifiedGate
from agent_gateway.routing import outbound_policy
from agent_gateway.routing.base_ws_channel import BaseWsChannel
from agent_gateway.routing.keys import AgentRef, RoutingKey
from agent_gateway.routing.outbound_resolution import (
    REATTACH_GRACE_SECONDS,
    OutboundOutcome,
    OutboundResolution,
    TargetLevel,
    log_outbound_resolution,
)
from agent_gateway.routing.session_sharing import RoutingTarget
from agent_gateway.trace_context import trace_context_from_headers

if TYPE_CHECKING:
    from agent_gateway.auth.credential_access import CredentialUpdateSink
    from agent_gateway.auth.service import AuthService
    from agent_gateway.transport.uvicorn_listener import UvicornListener

logger = logging.getLogger(__name__)

_WEB_CONNECTION_USER_ID_ATTR = "_web_connection_user_id"
# 连接注册时刻：断连清理晚于新连接注册时，用它区分「重连后继」与「早已在的其他窗口」。
_WEB_REGISTERED_AT_ATTR = "_web_registered_at"
# 断连窗口的重连宽限期：原连接的在途输出只允许沿同一主体、同一会话的
# 后继连接续投，宽限之外或其他窗口一律不再继承。与 TUI 共用同一取值。
_WEB_REATTACH_GRACE_SECONDS = REATTACH_GRACE_SECONDS
_WEB_DETACHED_ORIGINS_KEPT = 64


@dataclass
class _DetachedWebOrigin:
    """一个已断开 Web 连接为哪些会话保留在途输出续投资格."""

    user_id: str | None
    session_ids: frozenset[str]
    expires_at: float
    successor_ws_id: str = ""
    registered_at: float | None = None  # 被断开连接自身的建立时刻，用于「后注册」判定。


def _trace_context_from_ws(ws: Any) -> dict[str, str]:
    """Read caller trace headers from the WebSocket handshake."""
    headers = getattr(ws, "headers", None) or getattr(ws, "request_headers", None)
    return trace_context_from_headers(headers)


def _resolve_ws_auth_session(
    ws: Any,
    query: dict[str, list[str]] | None = None,
) -> str:
    """从 WS 握手里取登录会话 id：头优先，其次 cookie，最后 query 参数。

    两种来源对应两类客户端：浏览器靠 cookie（``jiuwenswarm_auth``，登录回调时
    种下、path=/，同源握手会自动带上），TUI / CLI 这类没有 cookie jar 的客户端
    用请求头。鸿蒙 WebView 既拿不到系统浏览器的 cookie，也不能给原生 WebSocket
    设置自定义请求头，因此再用 ``auth_session`` query 参数承载本地 localStorage
    里的会话 id。和 ``/api/v1/auth/*`` 的双通道是同一套约定。

    取不到返回空串——这不是错误，只是"这条连接没有登录身份"。

    **只在握手时读一次，之后这条连接就一直用这份值。** 而登录走的是 HTTP、发生在
    握手之后，所以「WS 已连上再去登录」时这里拿到的是登录前那份（空串或已被顶掉的
    旧会话 id），凭据会挂不上。前端因此在登录态变化后主动重连一次
    """
    headers = _trusted.ws_header_source(ws)
    if headers is None:
        return ""
    return resolve_auth_session(headers, query)


def _ws_cluster_id(ws: Any) -> str:
    return read_cookie_value(getattr(ws, "request_headers", None), "cluster_id")


# Manager 登录态会把 JWT 同步进这个 cookie，浏览器 new WebSocket 又无法设置
# Authorization 头，所以 WS 握手只能靠它携带凭据。
_WS_ACCESS_TOKEN_COOKIE = "openjiuwen_access_token"


def _ws_authorization(ws: Any) -> str | None:
    """Return the upload credential carried by the WS handshake.

    Prefer a real ``Authorization`` header (native clients can set one). Browsers
    cannot set headers on ``new WebSocket``, so fall back to the login cookie the
    Manager session keeps in sync; otherwise an authorized browser would be
    rejected as "permission check unavailable".
    """
    request_headers = getattr(ws, "request_headers", None)
    header = read_header_value(request_headers, "authorization")
    if header:
        return header
    token = read_cookie_value(request_headers, _WS_ACCESS_TOKEN_COOKIE)
    return f"Bearer {token}" if token else None


_HANDLER_BEFORE_CALLBACK_METHODS = frozenset({ReqMethod.CHAT_SEND.value})
_LOCAL_ONLY_METHODS: frozenset[str] = frozenset()

_STREAM_COALESCE_EVENT_TYPES = frozenset({"chat.delta", "chat.reasoning"})
_STREAM_COALESCE_MAX_FRAMES = 32
# Bound the pause in the shared dispatcher if a browser stops reading.
_OUTBOUND_DRAIN_TIMEOUT = 0.25
_TRAJECTORY_HINT_COALESCE_SECONDS = 0.016

_WEB_FULL_PAYLOAD_EVENT_TYPES = frozenset(
    {
        "connection.ack",
        "extensions.v2.installed",
        "todo.updated",
        "chat.tool_call",
        "chat.tool_update",
        "chat.tool_result",
        "client.attachments_changed",
        "chat.processing_status",
        "chat.moa_status",
        "jiuwenmate.chat.stream",
        "chat.llm_call_start",
        "chat.llm_call_end",
        "chat.interrupt_result",
        "chat.evolution_status",
        "chat.error",
        "health_check.relay",
        "heartbeat.relay",
        "context.usage",
        "context.compression_state",
        "personal_context.context.start",
        "personal_context.context.nodes",
        "personal_context.context.edges",
        "personal_context.context.end",
        "chat.ask_user_question",
        "chat.client_tool_request",
        "chat.subtask_update",
        "chat.subagent_activity",
        "chat.ptc_activity",
        "chat.symphony_status",
        "chat.notice",
        "chat.message_updated",
        "session.message.updated",
        "a4p.authorization_request",
        "a4p.authorization_terminated",
        "history.message",
        "chat.session_result",
        "chat.usage_metadata",
        "chat.usage_summary",
        # App 角色 NPC 成员阶段事件。npc 命名空间目前仅有 npc.member 一种，
        # 故用精确匹配而非前缀；若未来新增 npc.* 事件，需同时补
        # _should_backfill_request_id 的回填判断。
        "npc.member",
        "chat.file",
        "chat.retract",
        "security.alert",
        "goal.snapshot",
        "goal.updated",
        # Web 的 Plan 开关靠该事件在计划执行后自动复位，需要完整 payload
        # 才能拿到退出后应回到的 mode。
        "plan.mode_exited",
        "runtime.accepted",
        "execution.error",
        "proactive_recommendation",
        # RSI pushes contain the complete node/progress payload.  Reducing
        # them to {session_id, content} would make the evolution tree appear
        # empty in the browser.
        "rsi.training.status.changed",
        "rsi.training.progress",
        "rsi.training.tree.delta",
        # The suggestion names the request it follows and its own id for the page's outcome events.
        "prompt_suggestion.ready",
    }
)

# Downstream extension frames whose payload schema is fixed by the extensions v2
# webui contract (render/clear/error, appearance, download, splash, presentation).
# Only these names are forwarded verbatim; other webui.* events keep the reduced
# payload because they may carry internal management data that must not reach the
# browser.
_WEBUI_FULL_PAYLOAD_EVENTS = frozenset(
    {
        "webui.render",
        "webui.render.clear",
        "webui.render.error",
        "webui.appearance",
        "webui.download",
        "webui.splash.play",
        "webui.presentation.start",
    }
)

_CONTEXT_USAGE_JSONL_FILENAME = "context_usage.jsonl"
_CONTEXT_USAGE_MAX_BYTES = 10 * 1024 * 1024
_CONTEXT_USAGE_BACKUP_COUNT = 3
_CONTEXT_USAGE_FILE_LOCK = threading.Lock()

# ── 类型别名 ──────────────────────────────────────────────
# 方法处理器签名: (ws, req_id, params, session_id) -> None
MethodHandler = Callable[..., Awaitable[None]]


@dataclass(frozen=True)
class _MethodHandlerInvocation:
    ws: Any
    method: str
    req_id: str
    params: dict[str, Any]
    session_id: str
    handler: MethodHandler


@dataclass
class WebChannelConfig:
    """WebChannel 配置."""

    enabled: bool = False
    host: str = "127.0.0.1"
    port: int = 19000
    path: str = "/ws"
    allow_from: list[str] = field(default_factory=list)
    # ws permessage-deflate compresses every frame with zlib; on loopback/LAN
    # the CPU cost outweighs the bandwidth saving, so it stays off by default.
    # Public-network deployments can re-enable it with WEB_WS_PERMESSAGE_DEFLATE=1.
    ws_permessage_deflate: bool = False
    # Serves 19000; may require client certificates.
    ssl_context: ssl.SSLContext | None = field(default=None, repr=False, compare=False)
    # Serves browser-facing third-party web-proxy ports. It shares the
    # certificate but stays one-way when 19000 enables client certificates.
    web_proxy_listener_ssl_context: ssl.SSLContext | None = field(
        default=None, repr=False, compare=False,
    )


class WebChannel(BaseWsChannel):
    """Web 前端 WebSocket 通道.

    核心职责：
    1. 管理 WebSocket 连接生命周期
    2. 解析帧协议 (req / res / event)
    3. 将入站消息发布到 RobotMessageRouter
    4. 将方法路由委托给通过 `register_method` 注册的处理器
    5. V2: 基于 _clients_by_key[RoutingKey] 的 5 维精确路由
    """

    name = "web"
    channel_id = "web"

    def __init__(
        self, config: WebChannelConfig, router: RobotMessageRouter, agent_client: Any = None,
        *, auth_service_provider: Callable[[], AuthService] | None = None,
        credential_update_sink: CredentialUpdateSink | None = None,
        frame_projector: Callable[[Any], Any] | None = None,
        attachment_overwrite: bool | None = None,
    ):
        super().__init__(config, router)
        self.config: WebChannelConfig = config
        # Phase 2：注入 AgentServerClient，供 _process_files 文件导入 E2A 转发使用
        self._bind_agent_client(
            agent_client, frame_projector=frame_projector,
            attachment_overwrite=attachment_overwrite,
        )
        self.auth_service_provider = auth_service_provider
        self.credential_update_sink = credential_update_sink
        self._listener: UvicornListener | None = None
        self._listener_available = asyncio.Event()
        self._listener_start_error: Exception | None = None
        self._starting = False
        # Extension runtime starts on first use: its cold Core import can take seconds
        # and must never delay listener readiness or shutdown.
        self._extensions_active = False
        # The runtime may be started by handshake/HTTP entries before the first
        # business frame; shutdown must own it even if ``_extensions_active`` is
        # still False because no connection was announced yet.
        self._extensions_installed = False
        self._extensions_lock = asyncio.Lock()
        self._extensions_bootstrap_task: asyncio.Task | None = None
        self._extensions_announced: WeakSet = WeakSet()
        self._on_message_cb: Callable[[Message], Any] | None = None
        self._method_handlers: dict[str, MethodHandler] = {}
        self._local_only_methods: set[str] = set(_LOCAL_ONLY_METHODS)
        self._connect_hooks: list[ConnectHook] = []
        self._disconnect_hooks: list[ConnectHook] = []
        # ws -> set[session_id]: 追踪每个连接上活跃的 session
        self._ws_sessions: dict[int, set[str]] = {}
        # session_id -> is_processing: 由 chat.processing_status 事件维护,
        # 供 /ws/git 写操作(如 discard_turn_changes)查询 agent 是否正在执行。
        # 未跟踪的 session 默认返回 False(不忙碌)。
        self._session_busy: dict[str, bool] = {}
        self._session_event_listeners: list[Callable[[str, str, dict], Any]] = []
        # archive/delete 完成时触发的会话关闭清理, 由 MessageHandler 的
        # completion wait 表持有者注册。
        self._session_close_hook: Callable[[str], Any] | None = None
        self._queued_moa_notices: WeakKeyDictionary[asyncio.Queue, int] = WeakKeyDictionary()
        self._drain_locks: WeakValueDictionary[asyncio.Queue, asyncio.Lock] = WeakValueDictionary()
        self._expert_processing_requests: dict[str, set[tuple[str, str]]] = {}
        # session_id -> 重新绑定的 ws_id: 刷新后经新连接完成 A4P 授权
        # (complete/reject) 时登记，把该恢复 turn 的迟到事件只投给这个 ws。
        # 未登记时，请求级目标失效且无同主体重连谱系的事件明确丢弃。
        # turn 的终态事件送达后解除绑定。
        self._a4p_rebound_ws: dict[str, str] = {}
        # 已断连连接为在途输出保留的续投资格，仅同一主体、同一会话的后继连接可接管。
        self._detached_origins: dict[str, _DetachedWebOrigin] = {}
        # Bounded, connection-independent hints; Host remains authorization authority.
        self._a4p_request_routes: OrderedDict[tuple[str, str, str, str], RoutingKey] = OrderedDict()
        # Git diff 监控注册表(设计文档阶段10):由 app_gateway 在启动期注入,
        # handler 通过 ``getattr(channel, "git_watcher_registry", None)`` 防御性读取。
        self.git_watcher_registry: Any = None
        # AgentOSRouterClient for same-port HTTP container file APIs (set by handlers).
        self.container_file_client: Any = None
        # Agent client the diagnosis HTTP proxy uses to reach the AgentServer
        # service; bound by the web handler registration.
        self.diagnosis_agent_client: Any = None
        self.trajectory_agent_client: Any = None
        self._trajectory_pending_updates: dict[tuple[str, str], Any] = {}
        self._trajectory_send_task: asyncio.Task[None] | None = None
        # 企业北向 HTTP/SSE 的请求级 Outbound 注册表。
        from agent_gateway.channel_manager.web.web_delivery_registry import (
            WebDeliveryRegistry,
        )

        self.delivery = WebDeliveryRegistry()
        # 3rd-agent Web UI proxy: one northbound port per agent_type.
        self.web_proxy_enabled: bool = False
        self.web_proxy_auth_enabled: bool = True
        self.web_proxy_config: Any = None
        self.web_port_manager: Any = None
        self.web_registry_watcher: Any = None
        self.web_resolver: Any = None
        self.web_runtime_release: Any = None
        self.web_proxy_session: Any = None
        self.web_proxy_http_session: Any = None
        # Trust settings for the upstream the resolver points at (ADX ingress).
        self.web_proxy_ssl_context: ssl.SSLContext | None = None
        self._web_proxy_session_lock = asyncio.Lock()


    @property
    def agent_client(self) -> Any:
        return self._agent_client

    @agent_client.setter
    def agent_client(self, client: Any) -> None:
        self._bind_agent_client(client)

    def _bind_agent_client(
        self, client: Any, *,
        frame_projector: Callable[[Any], Any] | None = None,
        attachment_overwrite: bool | None = None,
    ) -> None:
        """Bind a client together with its deployment-specific Web policies."""
        from agent_gateway.application.client_policies import (
            select_attachment_overwrite,
            select_web_frame_projector,
        )

        self._agent_client = client
        self._project_frame = (
            select_web_frame_projector(client) if frame_projector is None else frame_projector
        )
        self._attachment_overwrite = (
            select_attachment_overwrite(client)
            if attachment_overwrite is None else attachment_overwrite
        )

    @staticmethod
    def _coalescible_stream_frame(
        frame: Any,
    ) -> tuple[dict[str, Any], str] | None:
        """Return (decoded frame, content) for a merge-safe stream frame.

        帧已是 dict（入队时不预序列化），故无需 json.loads；返回 decoded 与
        content 供 _coalesce 直接在 dict 层合并，省去 str↔dict 往返。
        """
        if not isinstance(frame, dict) or frame.get("type") != "event":
            return None
        if frame.get("event") not in _STREAM_COALESCE_EVENT_TYPES:
            return None
        payload = frame.get("payload")
        if not isinstance(payload, dict):
            return None
        content = payload.get("content")
        if not isinstance(content, str):
            return None
        return frame, content

    @staticmethod
    def _same_stream_identity(
        a: dict[str, Any],
        b: dict[str, Any],
    ) -> bool:
        """两帧除 payload.content 外是否同流（可合并）。

        逐键比对 payload 非 content 字段 + 外层 event 等键，避免构造 comparable
        dict 副本与整 dict 哈希比对的开销。
        """
        a_payload = a["payload"]
        b_payload = b["payload"]
        if a.get("event") != b.get("event"):
            return False
        if a.get("type") != b.get("type"):
            return False
        for key in set(a_payload) | set(b_payload):
            if key == "content":
                continue
            if a_payload.get(key) != b_payload.get(key):
                return False
        return True

    def _coalesce(
        self,
        first_frame: Any,
        queue: asyncio.Queue,
    ) -> list[Any]:
        """Merge only contiguous stream frames with identical non-content data."""
        parsed = self._coalescible_stream_frame(first_frame)
        if parsed is None:
            self._consume_moa_notice(first_frame, queue)
            return [first_frame]

        decoded, merged_content = parsed
        merged_count = 1
        traced_operation = getattr(first_frame, "operation", None)
        pending_count = getattr(first_frame, "pending_count", 0)
        trailing: list[Any] = []

        while merged_count < _STREAM_COALESCE_MAX_FRAMES:
            try:
                candidate = queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            if candidate is None:
                trailing.append(None)
                break
            candidate_parsed = self._coalescible_stream_frame(candidate)
            if (
                candidate_parsed is None
                or getattr(candidate, "operation", None) is not traced_operation
                or not self._same_stream_identity(decoded, candidate_parsed[0])
            ):
                self._consume_moa_notice(candidate, queue)
                trailing.append(candidate)
                break
            merged_content += candidate_parsed[1]
            pending_count += getattr(candidate, "pending_count", 0)
            merged_count += 1

        if merged_count == 1:
            return [first_frame, *trailing]

        merged_payload = {**decoded["payload"], "content": merged_content}
        if traced_operation is not None:
            first_frame["payload"] = merged_payload
            first_frame.pending_count = pending_count
            return [first_frame, *trailing]
        return [{**decoded, "payload": merged_payload}, *trailing]

    # ── 公共属性 ──────────────────────────────────────────

    # channel_id 属性由 name 提供，BaseWsChannel.channel_id 通过 __init_subclass__ 或直接赋值为 "web"

    @property
    def clients(self) -> set[Any]:
        """当前活跃的 WebSocket 客户端集合（从 _clients_by_key 推导，只读副本）."""
        result: set[Any] = set()
        for ws_list in self._clients_by_key.values():
            result.update(ws_list)
        return result

    # ── 扩展注册 API ──────────────────────────────────────

    def register_method(
        self,
        method: str,
        handler: MethodHandler,
        *,
        local_only: bool = False,
    ) -> None:
        """注册 req method 处理器.

        handler 签名: ``async def handler(ws, req_id, params, session_id) -> None``
        handler 应通过 `send_response` / `send_event` 向客户端回复。
        """
        self._method_handlers[method] = handler
        if local_only:
            self._local_only_methods.add(method)

    def unregister_method(self, method: str) -> None:
        """Remove a dynamically registered method and its routing metadata."""
        self._method_handlers.pop(method, None)
        self._local_only_methods.discard(method)

    def registered_methods(self) -> KeysView[str]:
        """已注册方法名的只读视图，供入站转发策略判断本地方法。"""
        return self._method_handlers.keys()

    def on_message(self, callback: Callable[[Message], None]) -> None:
        """注册消息接收回调（替代默认的 router.publish_user_messages）。"""
        self._on_message_cb = callback

    def wrap_message_callback(
        self, wrapper: Callable[[Callable[[Message], Any] | None, Message], Any],
    ) -> None:
        """包装现有的消息回调。wrapper 接收 (original_callback, msg) 并返回处理结果。"""
        original = self._on_message_cb

        def wrapped(msg):
            return wrapper(original, msg)

        self._on_message_cb = wrapped

    async def reject_inbound(
        self,
        msg: Message,
        *,
        error: str = "系统繁忙，请稍后重试",
        code: str = "SERVER_BUSY",
    ) -> bool:
        """Tell the originating WebSocket that its request was not queued.

        Returns false when the peer is already gone; the caller then falls
        back to normal queue backpressure instead of dropping the message.
        """
        metadata = msg.metadata if isinstance(msg.metadata, dict) else {}
        ws_id = str(metadata.get("ws_id") or "").strip()
        ws = self._lookup_peer(ws_id) if ws_id else None
        if ws is None:
            logger.warning(
                "[WebChannel] reject_inbound: peer gone, id=%s ws_id=%s",
                msg.id,
                ws_id,
            )
            return False
        await self.send_response(
            ws,
            str(msg.id or ""),
            ok=False,
            error=error,
            code=code,
        )
        return True

    def _project_outbound(self, ws: Any, data: Any) -> list[Any]:
        # All unary, streamed and pushed frames converge here, after internal
        # callbacks and busy-state tracking have consumed the canonical values.
        data = self._project_frame(data)
        # 内容脱敏只作用于网页展示副本；失败必须放行原帧，不能影响投递。
        tail_frames, data = self._apply_content_masking_frame(ws, data)
        frames = [self._project_frame(tail) for tail in tail_frames]
        frames.append(data)
        return frames

    def _enqueue_send(self, ws: Any, data: Any) -> None:
        for frame in self._project_outbound(ws, data):
            self._enqueue_projected(ws, frame)

    async def _deliver_web_frame(self, frame: dict[str, Any], clients: Iterable[Any]) -> None:
        """Serve ready peers immediately and wait for congested writers in parallel."""
        waiting = []
        for ws in clients:
            ws_id = getattr(ws, "_jiuwen_ws_id", "")
            queue = self._send_queues.get(ws_id)
            if queue is None or self._is_moa_status_frame(frame):
                self._enqueue_send(ws, frame)
                continue
            writer = self._writers.get(ws_id)
            if writer is None or self._is_writer_unavailable(ws, queue, writer):
                self._enqueue_send(ws, frame)
                continue
            # Do not let a later producer jump ahead of a suspended put. Once
            # the last waiter finishes, the weak value releases the fast path.
            lock = self._drain_locks.get(queue)
            if lock is None and not queue.full() and frame.get("event") != "chat.final":
                self._enqueue_send(ws, frame)
                continue
            if lock is None:
                lock = asyncio.Lock()
                self._drain_locks[queue] = lock
            waiting.append((ws, queue, writer, lock))
        if len(waiting) == 1:
            await self._deliver_in_order(frame, *waiting[0])
        elif waiting:
            await asyncio.gather(*(self._deliver_in_order(frame, *peer) for peer in waiting))

    async def _deliver_in_order(
        self, frame: dict[str, Any], ws: Any, queue: asyncio.Queue, writer: asyncio.Task, lock: asyncio.Lock,
    ) -> None:
        # A final may flush several masked tails. Keep them ahead of the final
        # even when the writer must free a slot between two frames.
        async with lock:
            for item in self._project_outbound(ws, frame):
                if writer.done() or getattr(ws, "closed", False):
                    return
                if not queue.full() or self._queued_moa_notices.get(queue, 0):
                    self._enqueue_projected(ws, item)
                    continue
                data, op = self._trace_outbound_frame(ws, item)
                try:
                    async with asyncio.timeout(_OUTBOUND_DRAIN_TIMEOUT):
                        await queue.put(data)
                except TimeoutError:
                    if op is not None:
                        op.release_delivery(reason="queue_full")
                    if not writer.done() and not getattr(ws, "closed", False):
                        await self._close_stalled_peer(ws)
                    return
                except asyncio.CancelledError:
                    if op is not None:
                        op.release_delivery(reason="send_cancelled")
                    raise

    @staticmethod
    async def _close_stalled_peer(ws: Any) -> None:
        """Make a persistent overflow visible to the browser without blocking other peers."""
        close = getattr(ws, "close", None)
        if not callable(close):
            logger.warning("[web] stalled outbound has no close handler ws_id=%s", ws._jiuwen_ws_id)
            return
        logger.warning("[web] outbound queue stalled, closing ws_id=%s", ws._jiuwen_ws_id)
        try:
            async with asyncio.timeout(_OUTBOUND_DRAIN_TIMEOUT):
                await close(code=1013, reason="Outbound queue stalled")
        except (TimeoutError, OSError, RuntimeError, WebSocketConnectionClosed):
            logger.warning("[web] stalled socket close failed ws_id=%s", ws._jiuwen_ws_id)

    @staticmethod
    def _mask_scope(ws: Any) -> str:
        """同一帧会分发给多个连接，脱敏副本与流式缓冲都按连接隔离。"""
        scope = getattr(ws, "_jiuwen_ws_id", "") or getattr(ws, "outbound_id", "")
        return str(scope or id(ws))

    def _apply_content_masking_frame(
        self, ws: Any, data: Any,
    ) -> tuple[list[dict[str, Any]], Any]:
        """对网页出站事件帧做内容脱敏，返回（收尾补发帧, 脱敏后的帧副本）。

        帧由多个连接共享，不能就地改写；每个连接拿独立 payload 副本，
        流式缓冲也按连接隔离，避免多端重复推送同一段文本。
        """
        if not isinstance(data, dict) or data.get("type") != "event":
            return [], data
        payload = data.get("payload")
        if not isinstance(payload, dict):
            return [], data
        event = str(data.get("event") or "")
        request_id = str(payload.get("request_id") or "")
        scope = self._mask_scope(ws)
        masked_frame: dict[str, Any] = {**data, "payload": dict(payload)}
        masked_payload = masked_frame["payload"]
        try:
            from agent_gateway.channel_manager.web.sensitive_mask import (
                apply_web_event_mask,
                pop_final_tail_frames,
            )

            tails = (
                pop_final_tail_frames(masked_payload, request_id, scope)
                if event == "chat.final"
                else []
            )
            apply_web_event_mask(event, masked_payload, request_id, scope)
        except Exception:  # noqa: BLE001 - 脱敏失败不能阻断消息投递
            logger.warning(
                "[WebChannel] content masking failed; sending original frame",
                exc_info=True,
            )
            return [], data
        return tails, masked_frame

    def _enqueue_projected(self, ws: Any, data: Any) -> None:
        # HTTP/SSE Outbound：不入 WS writer 队列，直接投递到请求级队列。
        if getattr(ws, "is_http_outbound", False):
            from agent_gateway.channel_manager.web.outbound import _normalize_frame

            frame = _normalize_frame(data)
            if frame is None:
                return
            accept = getattr(ws, "accept_frame", None)
            if callable(accept):
                accept(frame)
            return
        ws_id = getattr(ws, "_jiuwen_ws_id", "")
        queue = self._send_queues.get(ws_id) if ws_id else None
        if queue is not None and not getattr(ws, "closed", False):
            if self._is_moa_status_frame(data):
                if not queue.full():
                    before = queue.qsize()
                    super()._enqueue_send(ws, data)
                    if queue.qsize() == before:
                        return
                    self._queued_moa_notices[queue] = self._queued_moa_notices.get(queue, 0) + 1
                return
            # Only trim optional notices under congestion; preserve every other
            # frame's order and the existing full-queue policy when none exist.
            if queue.full() and self._queued_moa_notices.get(queue, 0):
                retained = []
                while not queue.empty():
                    frame = queue.get_nowait()
                    queue.task_done()
                    if not self._is_moa_status_frame(frame):
                        retained.append(frame)
                    elif getattr(frame, "operation", None) is not None:
                        frame.operation.release_delivery(reason="queue_full", count=frame.pending_count)
                for frame in retained:
                    queue.put_nowait(frame)
                self._queued_moa_notices.pop(queue, None)
        super()._enqueue_send(ws, data)

    def _consume_moa_notice(self, frame: Any, queue: asyncio.Queue) -> None:
        if not self._is_moa_status_frame(frame):
            return
        remaining = self._queued_moa_notices.get(queue, 0) - 1
        if remaining > 0:
            self._queued_moa_notices[queue] = remaining
        else:
            self._queued_moa_notices.pop(queue, None)

    @staticmethod
    def _is_moa_status_frame(frame: Any) -> bool:
        return isinstance(frame, dict) and frame.get("type") == "event" and frame.get("event") == "chat.moa_status"

    def register_request_outbound(self, outbound: Any) -> str:
        """Register a request-scoped HTTP Outbound for Agent reply routing."""
        return self.delivery.register(outbound)

    async def unregister_request_outbound(self, outbound: Any) -> None:
        await self.delivery.unregister(outbound)

    async def finish_chat_sse(self, outbound_id: str, session_id: str) -> None:
        """End a paused HTTP reply without publishing session state to sibling clients."""
        peer = self.delivery.lookup(outbound_id)
        if isinstance(peer, HttpSseOutbound) and not peer.session_live and peer.session_id == session_id:
            await self.unregister_request_outbound(peer)

    # ── 请求级关联与重连谱系 ──────────────────────────────

    async def register_ws(
        self,
        ws: Any,
        routing_key: RoutingKey | None,
        *,
        evict_previous: bool = False,
    ) -> None:
        if getattr(ws, _WEB_REGISTERED_AT_ATTR, None) is None:
            # 只记连接建立时刻：带显式 session_id 的每条请求都会重新 register_ws，
            # 若每次刷新，早已在的窗口会被误判成「后注册」的重连后继。
            # Consecutive connections may share one 15.6 ms monotonic tick on
            # Windows. Use the high-resolution clock for registration order.
            setattr(ws, _WEB_REGISTERED_AT_ATTR, time.perf_counter())
        await super().register_ws(ws, routing_key, evict_previous=evict_previous)
        if routing_key is not None and routing_key.session_id:
            self._claim_detached_origin(ws, routing_key.session_id)

    async def unregister_ws(self, ws: Any) -> None:
        # The socket's sessions must be read before the shared index drops them.
        sessions = {rk.session_id for rk in self.routing_keys_for(ws) if rk.session_id}
        sessions.update(self._ws_sessions.get(id(ws), ()))
        await super().unregister_ws(ws)
        self._remember_detached_origin(ws, sessions)

    def _remember_detached_origin(self, ws: Any, session_ids: set[str]) -> None:
        ws_id = str(getattr(ws, "_jiuwen_ws_id", "") or "")
        if not ws_id or not session_ids:
            return
        now = time.monotonic()
        for stale in [key for key, record in self._detached_origins.items() if record.expires_at <= now]:
            self._detached_origins.pop(stale, None)
        while len(self._detached_origins) >= _WEB_DETACHED_ORIGINS_KEPT:
            self._detached_origins.pop(next(iter(self._detached_origins)), None)
        record = _DetachedWebOrigin(
            user_id=self.connection_user_id(ws),
            session_ids=frozenset(session_ids),
            expires_at=now + _WEB_REATTACH_GRACE_SECONDS,
            registered_at=getattr(ws, _WEB_REGISTERED_AT_ATTR, None),
        )
        self._detached_origins[ws_id] = record
        self._claim_registered_successor(ws, record)

    def _claim_registered_successor(self, ws: Any, record: _DetachedWebOrigin) -> None:
        """断连清理可能晚于新连接注册，此时在已注册连接里补认领一次.

        只认领比被断开的连接注册更晚、同一主体、同一会话的唯一连接；更早就在的
        其他窗口不算重连后继，不继承在途输出。
        """
        dropped_at = getattr(ws, _WEB_REGISTERED_AT_ATTR, None)
        if dropped_at is None:
            return
        candidates: dict[int, Any] = {}
        for rk, ws_list in self._clients_by_key.items():
            if rk.session_id not in record.session_ids:
                continue
            for peer in ws_list:
                registered_at = getattr(peer, _WEB_REGISTERED_AT_ATTR, None)
                if (
                    peer is ws
                    or getattr(peer, "closed", False)
                    or registered_at is None
                    or registered_at <= dropped_at
                    or self.connection_user_id(peer) != record.user_id
                ):
                    continue
                candidates[id(peer)] = peer
        if len(candidates) != 1:
            return
        record.successor_ws_id = str(
            getattr(next(iter(candidates.values())), "_jiuwen_ws_id", "") or ""
        )
        logger.debug(
            "[WebChannel] outbound lineage adopted on disconnect: successor=%s",
            record.successor_ws_id,
        )

    def _claim_detached_origin(self, ws: Any, session_id: str) -> None:
        """Link a socket registered after the drop to the dropped socket of the same session.

        主体两侧都为空（个人版或未解析出身份的连接）时按同会话认领，无法区分匿名
        连接之间的主体；已知主体不一致时一律不认领。
        """
        if not self._detached_origins:
            return
        now = time.monotonic()
        user_id = self.connection_user_id(ws)
        registered_at = getattr(ws, _WEB_REGISTERED_AT_ATTR, None)
        matches = [
            record for record in self._detached_origins.values()
            if not record.successor_ws_id
            and record.expires_at > now
            and session_id in record.session_ids
            and record.user_id == user_id
            and registered_at is not None
            and record.registered_at is not None
            and registered_at > record.registered_at
        ]
        if len(matches) != 1:
            return
        record = matches[0]
        record.successor_ws_id = str(getattr(ws, "_jiuwen_ws_id", "") or "")
        logger.debug(
            "[WebChannel] outbound lineage adopted: session_id=%s successor=%s",
            session_id, record.successor_ws_id,
        )

    def _lineage_peer(self, origin_ws_id: str, session_id: str) -> Any | None:
        """Follow the successor chain of a dropped request connection.

        后继只由同一主体的连接认领（匿名连接按同会话认领），链条不跨已知主体；
        其他窗口与无会话归属的消息都不继承。
        """
        if not session_id:
            return None
        current = str(origin_ws_id or "")
        seen: set[str] = set()
        while current and current not in seen:
            seen.add(current)
            record = self._detached_origins.get(current)
            if record is None or record.expires_at <= time.monotonic() or not record.successor_ws_id:
                return None
            current = record.successor_ws_id
            peer = self._lookup_peer(current)
            if peer is None:
                continue
            if peer not in self._peers_for_session(session_id):
                return None
            return peer
        return None

    def _inherit_request_target(self, msg: Message, request_ws_id: str) -> Any | None:
        """请求级目标失效时的唯一续投口：A4P 改绑优先，其次同主体重连谱系."""
        rebound_ws = self._rebound_ws_for(msg)
        if rebound_ws is not None:
            return rebound_ws
        return self._lineage_peer(request_ws_id, str(msg.session_id or ""))

    @staticmethod
    def _log_outbound_resolution(msg: Message, resolution: OutboundResolution) -> None:
        log_outbound_resolution(logger, "[WebChannel]", msg, resolution)

    def _lookup_peer(self, peer_id: str) -> Any | None:
        """Resolve WS peer or HTTP outbound by id (metadata.ws_id / delivery.ws_id)."""
        oid = str(peer_id or "").strip()
        if not oid:
            return None
        ws = self._ws_by_id.get(oid)
        if ws is not None and not getattr(ws, "closed", False):
            return ws
        return self.delivery.lookup(oid)

    def _peers_for_session(self, session_id: str) -> set[Any]:
        """WS clients + HTTP outbounds bound to ``session_id``."""
        peers: set[Any] = set()
        sid = str(session_id or "").strip()
        if not sid:
            return peers
        for rk, ws_list in self._clients_by_key.items():
            if rk.session_id == sid:
                for w in ws_list:
                    if not getattr(w, "closed", False):
                        peers.add(w)
        peers.update(self.delivery.peers_for_session(sid))
        return peers

    def _matches_cron_recipient(self, peer: Any, msg: Message) -> bool:
        """Retain application and tenant scope for scheduler-owned output."""
        from agent_gateway.enterprise import is_enterprise

        metadata = msg.metadata if isinstance(msg.metadata, dict) else {}
        payload = msg.payload if isinstance(msg.payload, dict) else {}
        enterprise = is_enterprise()
        owner = str(metadata.get("user_id") or payload.get("user_id") or "").strip()
        if owner and (enterprise or owner != "default"):
            if self.connection_user_id(peer) != owner:
                return False
        routing = metadata.get("routing") or {}
        peer_routing = getattr(peer, "_web_routing", None) or {}
        for key in ("group_id", "bot_id"):
            expected = str(routing.get(key) or "").strip()
            if expected and (enterprise or expected != "default"):
                if str(peer_routing.get(key) or "default").strip() != expected:
                    return False
        if not msg.app_id:
            return True
        return any(
            key.app_id == msg.app_id and peer in clients
            for key, clients in self._clients_by_key.items()
        ) or getattr(peer, "_jiuwen_app_id", None) == msg.app_id

    def _unique_heartbeat_recipient(self, msg: Message, metadata: dict[str, Any]) -> Any | None:
        """Find a single identity-matched WebSocket for an orphaned heartbeat."""
        from agent_gateway.enterprise import is_enterprise

        automation = metadata.get("automation")
        if msg.type != "event" or not isinstance(automation, dict) or automation.get("kind") != "heartbeat":
            return None

        app_id = msg.app_id or metadata.get("app_id")
        if not msg.session_id or not app_id:
            return None
        user_id = str(metadata.get("user_id") or "").strip() or None
        routing = metadata.get("routing", {})
        if routing is None:
            routing = {}
        if not isinstance(routing, dict):
            return None
        group_id = routing.get("group_id") or None
        bot_id = routing.get("bot_id") or None
        if is_enterprise() and not (user_id and group_id and bot_id):
            return None

        # A socket can be registered under several routing keys for the same session.
        session_peers = {
            peer
            for key, peers in self._clients_by_key.items()
            if key.session_id == msg.session_id and key.app_id == app_id
            for peer in peers
        }
        recipient = None
        for peer in session_peers:
            if getattr(peer, "closed", False) or getattr(peer, "is_http_outbound", False):
                continue
            if self.connection_user_id(peer) != user_id:
                continue
            peer_routing = getattr(peer, "_web_routing", None) or {}
            if (peer_routing.get("group_id") or None) != group_id:
                continue
            if (peer_routing.get("bot_id") or None) != bot_id:
                continue
            if recipient is not None:
                return None
            recipient = peer
        return recipient

    # ── 帧发送 API（公开给处理器使用）─────────────────────

    async def send_response(
            self,
            ws: Any,
            req_id: str,
            *,
            ok: bool,
            payload: dict[str, Any] | None = None,
            error: str | None = None,
            code: str | None = None,
    ) -> None:
        """向指定客户端发送 ``res`` 帧."""
        frame: dict[str, Any] = {
            "type": "res",
            "id": req_id,
            "ok": ok,
            "payload": payload or {},
        }
        if not ok:
            frame["error"] = error or "request failed"
            if code:
                frame["code"] = code
        frame = await self._apply_gateway_response(
            ws,
            frame,
            kind="response",
            request_id=req_id,
        )
        if frame is None:
            return
        try:
            await self._deliver_web_frame(frame, (ws,))
        except Exception as e:
            if bool(getattr(ws, "closed", False)):
                logger.debug(
                    "WebChannel send_response skipped on closed websocket: %s",
                    format_ws_diagnostics(
                        {"id": req_id},
                        describe_ws_peer(ws),
                        describe_ws_exception(e),
                    ),
                )
                return
            raise

    async def send_event(
            self,
            ws: Any,
            event: str,
            payload: dict[str, Any],
            *,
            seq: int | None = None,
            stream_id: str | None = None,
    ) -> None:
        """向指定客户端发送 ``event`` 帧."""
        frame: dict[str, Any] = {"type": "event", "event": event, "payload": payload}
        if seq is not None:
            frame["seq"] = seq
        if stream_id is not None:
            frame["stream_id"] = stream_id
        frame = await self._apply_gateway_response(
            ws,
            frame,
            kind="event",
            request_id="",
            method=event,
        )
        if frame is None:
            return
        try:
            await self._deliver_web_frame(frame, (ws,))
        except Exception as e:
            if bool(getattr(ws, "closed", False)):
                logger.debug(
                    "WebChannel send_event skipped on closed websocket: %s",
                    format_ws_diagnostics(
                        {"event": event, "seq": seq, "stream_id": stream_id},
                        describe_ws_peer(ws),
                        describe_ws_exception(e),
                    ),
                )
                return
            raise

    async def _apply_gateway_response(
        self,
        ws: Any,
        frame: dict[str, Any],
        *,
        kind: str,
        request_id: str,
        method: str | None = None,
    ) -> dict[str, Any] | None:
        """Let ``gateway.response`` forward, rewrite or drop one outbound frame.

        Returns the frame to enqueue, or ``None`` when the frame must be dropped.
        Any extension failure keeps the original frame (fail open).
        """
        from agent_gateway.extensions_v2 import intercept_gateway_response

        payload = frame.get("payload")
        try:
            verdict = await intercept_gateway_response(
                ws,
                kind=kind,
                request_id=request_id,
                method=method,
                session_id=getattr(ws, "_jiuwen_initial_sid", None),
                ok=bool(frame.get("ok", True)),
                payload=payload if isinstance(payload, dict) else {},
                error=frame.get("error"),
                code=frame.get("code"),
                stream_id=frame.get("stream_id"),
                seq=frame.get("seq"),
            )
        except Exception as exc:  # noqa: BLE001 - never break the outbound path
            logger.warning("[WebChannel] gateway.response skipped: %s", exc)
            return frame
        if verdict is None:
            return frame
        decision = str(getattr(verdict, "decision", "forward") or "forward").strip().lower()
        if decision == "drop":
            return None
        if decision != "replace":
            return frame
        replacement = getattr(verdict, "payload", None)
        if isinstance(replacement, dict):
            frame["payload"] = dict(replacement)
        error = getattr(verdict, "error", None)
        if error is not None:
            frame["ok"] = False
            frame["error"] = str(error)
        code = getattr(verdict, "code", None)
        if code is not None:
            frame["code"] = str(code)
        return frame

    async def _apply_gateway_stream(self, msg: Message) -> Message | None:
        """Let ``gateway.stream`` forward, rewrite, drop or end one ``chat.delta``.

        Returns the message to route, or ``None`` when the chunk must be dropped.
        Only the incremental delta is in scope; terminal frames keep their path.
        """
        if self._resolve_event_name(msg) != "chat.delta":
            return msg
        from agent_gateway.extensions_v2 import intercept_gateway_stream

        metadata = msg.metadata if isinstance(msg.metadata, dict) else {}
        payload = msg.payload if isinstance(msg.payload, dict) else {}
        try:
            verdict = await intercept_gateway_stream(
                str(metadata.get("ws_id") or ""),
                event="chat.delta",
                payload=payload,
                session_id=msg.session_id,
                done=bool(payload.get("done")),
                chunk_index=int(getattr(msg, "stream_seq", 0) or 0),
            )
        except Exception as exc:  # noqa: BLE001 - never break chat streaming
            logger.warning("[WebChannel] gateway.stream skipped: %s", exc)
            return msg
        if verdict is None:
            return msg
        decision = str(getattr(verdict, "decision", "forward") or "forward").strip().lower()
        if decision == "drop":
            return None
        if decision == "stop":
            final = getattr(verdict, "final", None)
            closing = {**payload}
            if isinstance(final, Mapping):
                closing.update(dict(final))
            closing["done"] = True
            msg.payload = closing
            return msg
        if decision != "replace":
            return msg
        delta = getattr(verdict, "delta", None)
        if isinstance(delta, dict):
            # Override only the incremental fields; event_type and the other frame
            # structure must survive so the chunk still routes as ``chat.delta``.
            merged = {**payload}
            merged.update(delta)
            msg.payload = merged
        return msg

    @staticmethod
    def _extract_query_user_id(flat_query: dict[str, str]) -> str | None:
        return _trusted.query_user_id(flat_query)

    @staticmethod
    def _extract_ws_header_user_id(ws: Any) -> str | None:
        return _trusted.header_user_id(_trusted.ws_header_source(ws))

    @classmethod
    def _resolve_connection_user_id(cls, flat_query: dict[str, str], ws: Any) -> str | None:
        # 会话身份以客户端声明为准（query user_id / X-User-Id 头，值为 username），
        # 与 agent_os 稳定版一致。authenticated_user_id（IAM UUID）只作认证门禁，
        # 不参与工作区/沙箱身份推导：现有部署的用户目录按 username 布局
        # （/home/agentos/users/<username>），用 UUID 会导致建沙箱时目录校验失败。
        # IAM 启用时握手已把声明值绑定到 token，并按同一优先级记下结果；直接使用它，
        # 不再重读 query / 头，避免读到握手未校验的值。
        # 取值规则本身在 TrustedHeaderAuthenticator 里。
        connection_user_id = _trusted.connection_user_id(
            getattr(ws, "verified_user_id", None), flat_query, ws
        )
        setattr(ws, _WEB_CONNECTION_USER_ID_ATTR, connection_user_id)
        return connection_user_id

    @staticmethod
    def connection_user_id(ws: Any) -> str | None:
        """返回 Web 连接建立时缓存的 user_id（query 或 X-User-Id Header）。"""
        uid = getattr(ws, _WEB_CONNECTION_USER_ID_ATTR, None)
        if uid is None:
            return None
        text = str(uid).strip()
        return text or None

    @staticmethod
    def _connection_user_id(ws: Any) -> str | None:
        return WebChannel.connection_user_id(ws)

    def _extract_ws_user_id(self, ws: Any) -> str:
        """WebChannel: 从 ws 提取连接级 user_id。"""
        return self._connection_user_id(ws) or ""

    @staticmethod
    def _routing_key_user_id(connection_user_id: str | None, remote: Any) -> str:
        if connection_user_id:
            return connection_user_id
        return str(remote or "unknown")

    @classmethod
    def _resolve_ws_identity(
        cls,
        ws: Any,
        flat_query: dict[str, str],
        remote: Any,
    ) -> tuple[str | None, str]:
        """解析 ws 连接身份,供 /ws 和 /ws/git 共用(设计文档 §5.3.7)。

        Returns:
            ``(connection_user_id, routing_key_user_id)``
        """
        connection_user_id = cls._resolve_connection_user_id(flat_query, ws)
        routing_key_user_id = cls._routing_key_user_id(connection_user_id, remote)
        return connection_user_id, routing_key_user_id

    @classmethod
    def _bound_connection_identity(
        cls,
        ws: Any,
        flat_query: dict[str, str],
        remote: Any,
    ) -> tuple[str | None, str]:
        """企业版用户面的连接身份取握手时认证出的用户，其余场景按声明值解析。

        用户面的身份在握手被接受之前已经由平台会话认证得出，随连接带入；这里
        直接使用，并把连接身份记在连接上，供后续每条消息读取。
        """
        bound = getattr(ws, "user_plane_identity", None)
        if bound is not None:
            setattr(ws, _WEB_CONNECTION_USER_ID_ATTR, bound.user_id)
            return bound.user_id, bound.user_id
        return cls._resolve_ws_identity(ws, flat_query, remote)

    async def _invoke_method_handler(
            self,
            invocation: _MethodHandlerInvocation,
    ) -> bool:
        kwargs: dict[str, Any] = {}
        if "user_id" in inspect.signature(invocation.handler).parameters:
            kwargs["user_id"] = self._connection_user_id(invocation.ws)
        try:
            await invocation.handler(
                invocation.ws,
                invocation.req_id,
                invocation.params,
                invocation.session_id,
                **kwargs,
            )
            return True
        except Exception as e:
            ws_closed = bool(getattr(invocation.ws, "closed", False))
            if ws_closed:
                logger.warning(
                    "WebChannel method handler aborted on closed websocket: %s",
                    format_ws_diagnostics(
                        {
                            "method": invocation.method,
                            "id": invocation.req_id,
                            "session_id": invocation.session_id,
                        },
                        describe_ws_peer(invocation.ws),
                        describe_ws_exception(e),
                    ),
                )
                return False

            logger.error(
                "WebChannel method handler error: %s",
                format_ws_diagnostics(
                    {
                        "method": invocation.method,
                        "id": invocation.req_id,
                        "session_id": invocation.session_id,
                    },
                    describe_ws_peer(invocation.ws),
                    describe_ws_exception(e),
                ),
            )
            try:
                await self.send_response(
                    invocation.ws, invocation.req_id, ok=False,
                    error=f"handler error: {e}", code="INTERNAL_ERROR",
                )
            except Exception as send_err:
                logger.warning(
                    "WebChannel failed to send handler error response (%s): %s",
                    invocation.method, send_err,
                )
            return False

    # Public alias for gateway dispatch helpers (G.CLS.11).
    invoke_method_handler = _invoke_method_handler

    async def broadcast_event(
            self,
            event: str,
            payload: dict[str, Any],
            *,
            seq: int | None = None,
            stream_id: str | None = None,
            exclude_ws: Any = None,
    ) -> None:
        """向所有已连接客户端广播 ``event`` 帧.

        exclude_ws: 排除单个发起方 ws（如 config.changed 的保存发起方），
        避免发起方收到自身触发的广播而误弹「丢弃草稿」确认框。发起方靠
        保存响应的本地乐观合并自行刷新，无需这条广播。
        """
        frame: dict[str, Any] = {"type": "event", "event": event, "payload": payload}
        if seq is not None:
            frame["seq"] = seq
        if stream_id is not None:
            frame["stream_id"] = stream_id
        clients = self.clients
        if exclude_ws is not None:
            clients = {c for c in clients if c is not exclude_ws}
        await self._broadcast_to(frame, clients)

    async def _process_files(
        self,
        params: dict[str, Any],
        *,
        session_id: str | None = None,
        req_id: str = "",
        user_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """chat.send 上行文件处理（Phase 2：不再 Gateway 下载/落盘）。

        把 ``files`` 中的外部 ``url`` 列表经 E2A ``FILE_IMPORT_URL`` 交给目标
        AgentServer 下载落盘至其注入目录，返回带本地 ``path`` 的元数据供后续
        CHAT_SEND 链路消费。Gateway 全程不接触文件内容（方案 §10.5 传输取舍）。
        AgentServer 不可达时保留原样并记日志（不可达由下游链路返回可重试错误）。
        """
        files = params.get("files")
        if not files or not isinstance(files, list):
            return params

        url_files = [
            file_info
            for file_info in files
            if isinstance(file_info, dict) and (file_info.get("url") or file_info.get("uri"))
        ]
        if not url_files:
            return params

        ac = getattr(self, "agent_client", None)
        from agent_gateway.enterprise import is_enterprise

        if ac is None:
            if is_enterprise():
                raise ValueError("AgentServer unavailable for attachment import")
            logger.warning("[WebChannel] 文件导入跳过：AgentServer 不可用")
            return params

        from agent_gateway.routing.e2a_proxy import fetch_agent_unary

        ok, payload = await fetch_agent_unary(
            agent_client=ac,
            req_method=ReqMethod.FILE_IMPORT_URL,
            # Retain the historic overwrite semantics in the shared-directory
            # single-user deployment.  Per-user AgentOS directories keep
            # collision-safe names so independent uploads never overwrite a
            # user artifact.
            params={
                "files": url_files,
                "overwrite": self._attachment_overwrite,
            },
            session_id=session_id,
            user_id=user_id or None,
            channel_id=self.channel_id,
            label="file.import_url",
            metadata=metadata,
        )
        if not ok:
            if is_enterprise():
                raise ValueError("Attachment import failed")
            logger.warning(
                "[WebChannel] 文件导入失败，保留原 files: %s",
                payload.get("error") or "forward failed",
            )
            return params
        imported = payload.get("files")
        if is_enterprise():
            if not isinstance(imported, list) or len(imported) != len(url_files):
                raise ValueError("Invalid attachment import result")
            records = iter(imported)
            params["files"] = [
                next(records) if isinstance(item, dict) and (item.get("url") or item.get("uri")) else item
                for item in files
            ]
            return params
        if isinstance(imported, list):
            # 按原 files 顺序合并：导入成功项替换为带 path 的元数据
            imported_by_url = {
                str(item.get("url") or item.get("uri") or ""): item
                for item in imported
                if isinstance(item, dict) and (item.get("path") or item.get("error"))
            }
            merged = []
            for file_info in files:
                if isinstance(file_info, dict):
                    key = str(file_info.get("url") or file_info.get("uri") or "")
                    merged.append(imported_by_url.get(key, file_info))
                else:
                    merged.append(file_info)
            params["files"] = merged
        return params

    # ── Channel 生命周期 ──────────────────────────────────

    async def start(self) -> None:
        """启动 WebSocket 服务并监听客户端连接."""
        if self._running or self._starting:
            logger.warning("WebChannel 已在运行")
            return
        if not self.config.enabled:
            logger.warning("WebChannel 未启用（enabled=False）")
            self._listener_start_error = RuntimeError("WebChannel is disabled")
            self._listener_available.set()
            return

        self._starting = True
        self._listener = None
        self._listener_start_error = None
        self._listener_available.clear()
        try:
            # 握手早于任何业务帧，必须在监听前开始装配扩展，否则首个 Upgrade
            # 上 gateway.handshake 会看到空注册表。装配包含同步导入，放到后台
            # 任务里，避免拖慢监听；未就绪时握手按“无 V2 决策”放行。
            try:
                self._extensions_bootstrap_task = asyncio.create_task(self._bootstrap_extensions())
            except Exception as exc:  # noqa: BLE001 - extensions must not block the Gateway
                logger.warning("WebChannel 扩展装配调度失败，按未启用继续: %s", exc)
            await self._start_uvicorn_server()
        except asyncio.CancelledError:
            self._listener_start_error = RuntimeError("WebChannel stopped before becoming ready")
            self._listener_available.set()
            raise
        except Exception as error:
            self._listener_start_error = error
            self._listener_available.set()
            raise
        finally:
            await self._shutdown_extensions()
            self._starting = False
            self._running = False
            self._stop_trajectory_hints()

    async def wait_ready(self) -> None:
        """Wait for the current listener or propagate its startup failure."""
        if self._running:
            if self._listener is None:
                raise RuntimeError("WebChannel stopped before becoming ready")
            return
        await self._listener_available.wait()
        if self._listener_start_error is not None:
            raise self._listener_start_error
        if self._listener is None:
            raise RuntimeError("WebChannel stopped before becoming ready")
        await self._listener.wait_ready()

    async def start_extensions(self) -> None:
        """Start the runtime without consuming the first-frame connect announcement."""

        if self._extensions_installed:
            return
        async with self._extensions_lock:
            if self._extensions_installed:
                return
            from agent_gateway.extensions_v2 import init_gateway_extensions

            await init_gateway_extensions(self)
            self._extensions_installed = True

    async def ensure_extensions(self, ws: Any = None) -> None:
        """Start the extension runtime on first use and announce ``ws`` to it.

        The runtime imports Core and every installed package synchronously, so
        ``start()`` schedules it in the background instead of blocking the
        listener; the first Upgrade then sees the registered handshake handlers.
        ``ws`` is the connection that triggered a lazy start, if any.
        """

        if self._extensions_active:
            await self._announce_extensions_once(ws)
            return
        async with self._extensions_lock:
            if self._extensions_active:
                await self._announce_extensions_once(ws)
                return
            from agent_gateway.extensions_v2 import init_gateway_extensions

            runtime = await init_gateway_extensions(self)
            self._extensions_installed = True
            self._extensions_active = True
            if runtime is not None and ws is not None:
                # The connection that triggered the lazy start missed the channel's
                # on_connect hook; announce it now so it still receives declarations.
                await self._announce_extensions_once(ws)

    async def announce_extensions_once(self, ws: Any) -> None:
        """Connection hook: announce a new connection at most once."""

        await self._announce_extensions_once(ws)

    async def _announce_extensions_once(self, ws: Any) -> None:
        """Announce ``ws`` once the runtime is active, marking it only after a real announcement."""

        if ws is None or not self._extensions_active:
            return
        try:
            if ws in self._extensions_announced:
                return
        except TypeError:
            # A socket that cannot be weak-referenced still deserves declarations;
            # losing the dedup only repeats an idempotent announcement.
            pass
        from agent_gateway.extensions_v2 import notify_gateway_connect

        if not await notify_gateway_connect(ws):
            return
        try:
            self._extensions_announced.add(ws)
        except TypeError:
            return

    async def _bootstrap_extensions(self) -> None:
        """Background wrapper: extension startup never breaks the channel."""

        try:
            await self.ensure_extensions()
        except Exception as exc:  # noqa: BLE001 - extensions must not block the Gateway
            logger.warning("WebChannel 扩展装配失败，按未启用继续: %s", exc)

    async def _shutdown_extensions(self) -> None:
        """Stop the extension runtime if this channel ever started it."""

        bootstrap = self._extensions_bootstrap_task
        if bootstrap is not None:
            self._extensions_bootstrap_task = None
            try:
                await bootstrap
            except asyncio.CancelledError:
                pass
        if not self._extensions_installed:
            return
        async with self._extensions_lock:
            if not self._extensions_installed:
                return
            from agent_gateway.extensions_v2 import shutdown_gateway_extensions

            self._extensions_installed = False
            self._extensions_active = False
            await shutdown_gateway_extensions()

    async def _start_uvicorn_server(self) -> None:
        """同一端口承载 WebChannel 的 WebSocket 与 HTTP 路由（uvicorn/FastAPI）。"""
        from agent_gateway.channel_manager.web.web_channel_app import build_web_channel_app
        from agent_gateway.transport.uvicorn_listener import UvicornListener

        app = build_web_channel_app(self)
        ssl_context = getattr(app.state, "web_listener_ssl_context", self.config.ssl_context)
        ws_enabled = getattr(app.state, "web_listener_ws_enabled", True)
        scheme = ("wss" if ws_enabled else "https") if ssl_context is not None else "ws"
        listener = UvicornListener(
            app,
            host=self.config.host,
            port=self.config.port,
            ws_per_message_deflate=self.config.ws_permessage_deflate,
            ssl_context=ssl_context,
            http_protocol=getattr(app.state, "web_listener_http_protocol", None),
            ws_enabled=ws_enabled,
        )
        self._listener = listener
        self._listener_available.set()
        try:
            await listener.start()
            self._running = True
            logger.info(
                "WebChannel 已启动: %s://%s:%s%s",
                scheme,
                self.config.host,
                self.config.port,
                self.config.path,
            )
            await listener.wait_closed()
        finally:
            await listener.stop()

    async def ensure_web_proxy_session(self) -> aiohttp.ClientSession:
        """Return the shared aiohttp session, creating it once per channel.

        Double-checked under ``_web_proxy_session_lock`` so a burst of HTTP/WS
        proxy requests after start (or after the previous session closed) cannot
        each construct a ClientSession and leak the overwritten ones.
        """
        session = self.web_proxy_session
        if session is not None and not session.closed:
            return session
        async with self._web_proxy_session_lock:
            session = self.web_proxy_session
            if session is not None and not session.closed:
                return session
            session = new_web_proxy_client_session(ssl_context=self.web_proxy_ssl_context)
            self.web_proxy_session = session
            return session

    async def ensure_web_proxy_http_session(self) -> aiohttp.ClientSession:
        """HTTP-only session. Each request closes its socket.

        Some sandbox frontends answer the second request on a keep-alive
        connection with an empty 404 (first seen on the retired YuanRong
        frontend), which shows up as a blank SPA and failed module loads.
        WebSocket stays on ``ensure_web_proxy_session``.
        """
        session = self.web_proxy_http_session
        if session is not None and not session.closed:
            return session
        async with self._web_proxy_session_lock:
            session = self.web_proxy_http_session
            if session is not None and not session.closed:
                return session
            session = new_web_proxy_client_session(
                force_close=True, ssl_context=self.web_proxy_ssl_context,
            )
            self.web_proxy_http_session = session
            return session

    async def stop(self) -> None:
        """停止 WebSocket 服务并清理连接."""
        self._running = False
        self._stop_trajectory_hints()
        await self._shutdown_extensions()

        all_clients = list(self.clients)
        close_tasks = [client.close(code=1001, reason="server shutdown") for client in all_clients]
        if close_tasks:
            await asyncio.gather(*close_tasks, return_exceptions=True)
        self._clients_by_key.clear()
        self._expert_processing_requests.clear()
        self._detached_origins.clear()
        await self.delivery.clear()

        watcher = getattr(self, "web_registry_watcher", None)
        if watcher is not None:
            try:
                await watcher.stop()
            except Exception:  # noqa: BLE001
                logger.debug("[WebChannel] registry watcher shutdown ignored", exc_info=True)
            self.web_registry_watcher = None
        manager = getattr(self, "web_port_manager", None)
        if manager is not None:
            try:
                await manager.close_all()
            except Exception:  # noqa: BLE001
                logger.debug("[WebChannel] web proxy port shutdown ignored", exc_info=True)
        for attr in ("web_proxy_session", "web_proxy_http_session"):
            session = getattr(self, attr, None)
            if session is None:
                continue
            try:
                if not session.closed:
                    await session.close()
            except Exception:  # noqa: BLE001
                pass
            setattr(self, attr, None)
        if self._listener is not None:
            await self._listener.stop()
        else:
            self._listener_start_error = RuntimeError("WebChannel stopped before becoming ready")
            self._listener_available.set()
        # 兜底清理未走正常断连路径的 writer 协程（正常断连已由 unregister_ws 清理）
        await self._shutdown_all_writers()
        logger.info("WebChannel 已停止")

    def _stop_trajectory_hints(self) -> None:
        """Drop queued trajectory hints during every server shutdown path.

        Hints reach this channel from AgentServer over the gateway socket
        (``schedule_trajectory_updates``); nothing here listens in-process.
        """
        send_task = self._trajectory_send_task
        if send_task is not None and not send_task.done():
            send_task.cancel()
        self._trajectory_send_task = None
        self._trajectory_pending_updates.clear()

    def schedule_trajectory_updates(self, updates: tuple[Any, ...]) -> None:
        """Coalesce high-frequency Span revisions before WebSocket fan-out.

        Streaming model spans can commit hundreds of revisions per second. A
        task per commit lets stale ``running`` hints queue ahead of the final
        record on the same socket, so the trajectory can look open after chat
        completion. Keep only the highest committed revision for each
        session/trace during one browser frame and drain it from a single task.
        The HTTP revision feed remains the recoverable source of truth.
        """
        for update in updates:
            session_id = str(getattr(update, "session_id", "") or "").strip()
            trace_id = str(getattr(update, "trace_id", "") or "").strip()
            if not session_id or not trace_id:
                continue
            key = (session_id, trace_id)
            current = self._trajectory_pending_updates.get(key)
            # Records and frames advance on separate watermarks, so a hint
            # bringing new frames for an unchanged record has to outrank the
            # one it is coalesced against rather than tie with it.
            incoming = (
                int(getattr(update, "revision", 0)),
                int(getattr(update, "frame_seq", 0)),
            )
            held = (
                (
                    int(getattr(current, "revision", 0)),
                    int(getattr(current, "frame_seq", 0)),
                )
                if current is not None
                else (-1, -1)
            )
            if incoming >= held:
                self._trajectory_pending_updates[key] = update
        task = self._trajectory_send_task
        if self._trajectory_pending_updates and (task is None or task.done()):
            self._trajectory_send_task = asyncio.create_task(
                self._drain_trajectory_updates()
            )

    async def _drain_trajectory_updates(self) -> None:
        """Drain coalesced hints without allowing concurrent sender backlogs."""
        try:
            while self._trajectory_pending_updates:
                await asyncio.sleep(_TRAJECTORY_HINT_COALESCE_SECONDS)
                updates = tuple(self._trajectory_pending_updates.values())
                self._trajectory_pending_updates.clear()
                await self._send_trajectory_updates(updates)
        finally:
            self._trajectory_send_task = None

    async def _send_trajectory_updates(self, updates: tuple[Any, ...]) -> None:
        """Send trace.updated only to connections registered for each session."""
        for update in updates:
            session_id = str(getattr(update, "session_id", "") or "").strip()
            if not session_id:
                continue
            payload = {
                "session_id": session_id,
                "trace_id": str(getattr(update, "trace_id", "") or ""),
                "revision": int(getattr(update, "revision", 0)),
                "frame_seq": int(getattr(update, "frame_seq", 0)),
                "store_epoch": getattr(update, "store_epoch", None),
                "lifecycle": str(getattr(update, "lifecycle", "final") or "final"),
            }
            await self.send_session_event(session_id, "trace.updated", payload)

    def _clients_for_session(self, session_id: str) -> set[Any]:
        """Return open connections registered for ``session_id``."""
        clients: set[Any] = set()
        for routing_key, ws_list in self._clients_by_key.items():
            if routing_key.session_id != session_id:
                continue
            for ws in ws_list:
                if not getattr(ws, "closed", False):
                    clients.add(ws)
        return clients

    async def send_session_event(
        self,
        session_id: str,
        event: str,
        payload: dict[str, Any],
    ) -> None:
        """Send one event only to the connections registered for a session.

        Args:
            session_id: Target session; connections of other sessions never
                receive the event.
            event: Event name, for example ``trace.updated``.
            payload: JSON-serializable event payload.
        """
        for ws in self._clients_for_session(session_id):
            await self.send_event(ws, event, payload)

    async def connect(self) -> None:
        """兼容方法：调用 start."""
        await self.start()

    async def disconnect(self) -> None:
        """兼容方法：调用 stop."""
        await self.stop()

    @staticmethod
    def _should_preserve_full_payload(event_name: str) -> bool:
        """Keep structured Organization milestones available to the Web client."""
        return (
            event_name in _WEB_FULL_PAYLOAD_EVENT_TYPES
            or event_name in {"chat.input_received", "chat.output_phase", "video.core.result"}
            or event_name.startswith("a4p.")
            or event_name.startswith("team.")
            or event_name.startswith("harness.")
            or event_name.startswith("personal_context.context.")
            or event_name.startswith("org.")
            # designer.* canvas frames carry the whole run/graph snapshot the
            # design page binds to; the {session_id, content} reduction here
            # would blank the canvas (empty canvas / no node progress).
            or event_name.startswith("designer.")
            # webui.* frames carry target/root/revision/theme; the reduction to
            # {session_id, content} drops them, so extension UI (for example the
            # AgentServer token/weather widgets) never renders. Only the four
            # contract events are forwarded in full; other webui.* stay reduced.
            or event_name in _WEBUI_FULL_PAYLOAD_EVENTS
            or event_name == "cron.run.updated"
        )

    @staticmethod
    def _attach_automation_metadata(
        payload: dict[str, Any], msg: Message
    ) -> dict[str, Any]:
        """Expose public replay and automation markers without routing metadata."""
        message_metadata = msg.metadata if isinstance(msg.metadata, dict) else {}
        runtime_event = message_metadata.get("runtime_event")
        if isinstance(runtime_event, dict):
            payload["runtime_event"] = dict(runtime_event)
        automation = message_metadata.get("automation")
        if not isinstance(automation, dict) or automation.get("kind") != "heartbeat":
            return payload
        payload_metadata = (
            dict(payload.get("metadata"))
            if isinstance(payload.get("metadata"), dict)
            else {}
        )
        payload_metadata["automation"] = dict(automation)
        payload["metadata"] = payload_metadata
        return payload

    @staticmethod
    def _should_backfill_request_id(event_name: str) -> bool:
        # goal.snapshot/goal.updated/execution.error 原来没有回填 request_id，导致 Web
        # 前端的事件去重逻辑只能靠内容比对，分不清"同一次操作的重复投递"和"不同操作但
        # 内容碰巧相同"（bug001：同一 session 短时间内被 resume 两次，第二次自己的
        # goal.snapshot 因为跟第一次内容相同被误判为重复丢弃，导致编辑/暂停按钮卡死）。
        # runtime.accepted 的 payload 本身已经带了 request_id（见
        # interface_deep.py `_yield_runtime_accepted`），调用处的 "request_id" not in
        # payload 判断会自动跳过它，不会重复赋值。
        return (
            event_name.startswith("chat.")
            # npc 命名空间目前仅有 npc.member 一种事件，精确匹配；
            # 扩展时与 _WEB_FULL_PAYLOAD_EVENT_TYPES 白名单同步补充。
            or event_name == "npc.member"
            or event_name.startswith("goal.")
            or event_name == "execution.error"
        )

    @classmethod
    def _build_event_payload(cls, msg: Message, event_name: str) -> dict[str, Any]:
        """Build the Web event payload without dropping structured control fields."""
        if isinstance(msg.payload, dict):
            if cls._should_preserve_full_payload(event_name):
                payload = {**msg.payload}
                if "session_id" not in payload and msg.session_id:
                    payload["session_id"] = msg.session_id
                needs_request_id = "request_id" not in payload and msg.id
                if cls._should_backfill_request_id(event_name) and needs_request_id:
                    payload["request_id"] = msg.id
                return cls._attach_automation_metadata(payload, msg)

            content = str(msg.payload.get("content", "") or "")
            if not content and not getattr(msg, "ok", True) and msg.payload.get("error"):
                content = str(msg.payload.get("error", ""))
            payload = {
                "session_id": msg.session_id,
                "content": content,
            }
            for _key in (
                "role", "member_name", "member_action", "source_channel", "user_id", "display_name",
                # 后台跨会话轮必须保留请求边界和来源。前端据此创建独立 turn，
                # 不能把它的流式输出复用到上一轮用户消息上。
                "request_id", "turn_request_id", "execution_id", "final_mode", "segment_id",
                "output_phase_id", "output_suppressed", "output_order", "timestamp",
                "delivery_reconciled",
                "message_origin", "session_message_id", "cross_session",
                "team_name", "team_id",
                # 主动推荐标记需透传到所有 chunk 事件（chat.delta/chat.reasoning/…），
                # 否则前端无法按 source 短路：proactive 的 chat.reasoning 会被当作
                # 用户轮思考流追加进 reasoningSegments，污染上一条消息的思考状态。
                "source", "proactive_type", "proactive_target",
                # proactive_rec_id 必须透传，前端用它关联赞/踩反馈按钮。
                # 不在此白名单会被本分支丢弃 → 卡片虽渲染但 message.proactiveRecId
                # 为空 → 赞/踩按钮不出现（ProactiveRecommendationCard 按 proactiveRecId
                # 条件渲染按钮）。
                "proactive_rec_id",
                # Keep the public-stream marker through payload reduction so the
                # UI can distinguish scheduler output from a cron push message.
                "cron_session_stream",
            ):
                _val = msg.payload.get(_key)
                if _val is not None:
                    payload[_key] = _val
            if cls._should_backfill_request_id(event_name) and "request_id" not in payload and msg.id:
                payload["request_id"] = msg.id
            if event_name in {"chat.delta", "chat.final", "chat.reasoning"}:
                agent_template_name = msg.payload.get("agent_template_name")
                if agent_template_name is not None:
                    payload["agent_template_name"] = agent_template_name
            if event_name == "chat.final":
                cron_extra = msg.payload.get("cron")
                if isinstance(cron_extra, dict):
                    payload["cron"] = cron_extra
                source = msg.payload.get("source")
                if source == "proactive_recommendation":
                    logger.info(
                        "[WebChannel] proactive push frame: source=%s proactive_type=%s "
                        "content_len=%d payload_keys=%s",
                        source, msg.payload.get("proactive_type"),
                        len(str(payload.get("content", ""))), list(payload.keys()),
                    )
            return cls._attach_automation_metadata(payload, msg)

        content = str((msg.params or {}).get("content", "") or "")
        return cls._attach_automation_metadata({
            "session_id": msg.session_id,
            "content": content,
        }, msg)

    async def send(
        self,
        msg: Message,
        *,
        routing_target: RoutingTarget | None = None,
    ) -> None:
        from agent_gateway.telemetry import attach_message_trace, bind_message_trace, get_message_trace

        operation = get_message_trace(msg) or attach_message_trace(msg)
        if operation is None:
            await self._send_message(msg, routing_target=routing_target)
            return
        before = operation.attempted_frames if operation is not None else 0
        with bind_message_trace(msg):
            try:
                await self._send_message(msg, routing_target=routing_target)
            except BaseException:
                if operation is not None:
                    operation.record_outcome("incomplete", reason="channel_send_failed")
                raise
            finally:
                if operation is not None and not operation.finished and operation.attempted_frames == before:
                    operation.record_outcome("incomplete", reason="client_route_miss")

    async def _send_message(
        self,
        msg: Message,
        *,
        routing_target: RoutingTarget | None = None,
    ) -> None:
        """向客户端发送消息。

        V2: 当 routing_target 非空时，按其 routing_keys 精确路由（_clients_by_key）。
        否则回退到全量广播（向后兼容）。
        """
        msg = await self._apply_gateway_stream(msg)
        if msg is None:
            return
        self._remember_a4p_route(msg)
        _pl = getattr(msg, "payload", None) or {}
        _et = _pl.get("event_type", "") if isinstance(_pl, dict) else ""
        _has_fanout = bool((getattr(msg, "metadata", None) or {}).get("fan_out_targets"))
        if logger.isEnabledFor(logging.DEBUG):
            # self.clients is a derived property that rebuilds the full set
            # (O(connections)); evaluate it only when DEBUG is enabled.
            logger.debug(
                "[WebChannel] send() called: id=%s event_type=%s payload_et=%s has_fanout=%s"
                " has_routing_target=%s client_count=%s",
                getattr(msg, "id", ""), getattr(msg, "event_type", None), _et,
                _has_fanout, routing_target is not None, len(self.clients),
            )
        # Maintain the session busy state before any routing branch can return.
        self._track_session_busy(msg)

        # 企业版团队直播只交给登记了这个 session 的浏览器订阅。
        # 没有订阅的网关丢掉，避免多台网关各画一遍。
        if outbound_policy.is_session_live(msg):
            peers = {
                peer
                for peer in self._peers_for_session(str(getattr(msg, "session_id", "") or ""))
                if getattr(peer, "session_live", False) and not getattr(peer, "closed", False)
            }
            if peers:
                frame = self._serialize_frame(msg, None)
                await self._deliver_web_frame(frame, peers)
            else:
                logger.debug(
                    "[WebChannel] session live has no subscriber session_id=%s id=%s",
                    getattr(msg, "session_id", ""),
                    getattr(msg, "id", ""),
                )
            return

        # ── health_check relay：临时 session_id（health_check_{ts}_{suffix}）
        # 不匹配任何前端连接，
        # 按常规 session_id 路由会被当作"无连接"丢弃。探活状态是全局的（非会话级），
        # 前端 setHeartbeatStatus 也是全局 store，因此直接广播给所有 web 客户端。
        # 与 wechat 等 IM 渠道在 send() 中对 HEALTH_CHECK_RELAY 的专属分支对齐。
        if outbound_policy.is_health_check_relay(msg):
            # gateway.heartbeat 仅观察，不参与广播决策；超时/异常内部吞掉。
            from agent_gateway.extensions_v2 import observe_gateway_heartbeat

            await observe_gateway_heartbeat(
                interval_ms=(
                    msg.payload.get("interval_ms")
                    if isinstance(msg.payload, dict) and isinstance(msg.payload.get("interval_ms"), int)
                    else None
                ),
                payload=msg.payload if isinstance(msg.payload, dict) else {},
            )
            frame = self._serialize_frame(msg, None)  # 返回 dict，由 writer 统一序列化
            clients = self.clients
            await self._deliver_web_frame(frame, clients)
            logger.debug(
                "[WebChannel] health_check.relay broadcast to %d client(s) id=%s",
                len(clients), getattr(msg, "id", ""),
            )
            return

        if outbound_policy.is_cron_run_updated(msg):
            frame = self._serialize_frame(msg, None)
            await self._deliver_web_frame(
                frame, (client for client in self.clients if self._matches_cron_recipient(client, msg))
            )
            return

        # ── 定时任务推 web：不绑定旧 session_id，以支持关闭 tab/换设备；但在
        # AgentOS 下必须按 job.user_id 限定接收者。空 user_id 是历史单用户任务，
        # 仍保持原有广播行为。
        if msg.event_type == EventType.CHAT_FINAL and outbound_policy.is_cron_push(msg):
            frame = self._serialize_frame(msg, None)  # 返回 dict，由 writer 统一序列化
            cron_user_id = str(msg.payload.get("user_id") or "").strip()
            # 个人版没填用户是空串；历史误写成 ``default`` 的也当无主。
            # 按登录名过滤会对不上当前网页连接，结果只留在历史里，不刷新就看不到。
            from agent_gateway.enterprise.edition import is_enterprise

            if not is_enterprise() and (not cron_user_id or cron_user_id == "default"):
                clients = list(self.clients)
            else:
                clients = [
                    ws for ws in self.clients
                    if self.connection_user_id(ws) == cron_user_id
                ]
            await self._deliver_web_frame(frame, clients)
            run_id = (msg.payload.get("cron") or {}).get("run_id", "")
            if not clients and self.clients:
                logger.warning(
                    "[WebChannel] cron push matched 0/%d client(s) id=%s run_id=%s user_id=%r",
                    len(self.clients), getattr(msg, "id", ""), run_id, cron_user_id,
                )
            else:
                logger.debug(
                    "[WebChannel] cron push broadcast to %d client(s) id=%s run_id=%s",
                    len(clients), getattr(msg, "id", ""), run_id,
                )
            return

        # ── 主动推荐系统通知推 web：与 cron 推送同理——后端主动推、无前端 session_id 绑定，
        # 按 session_id 路由会被当"无 session"丢弃（旧路径 580 行 if not msg.session_id 兜底丢弃）。
        # proactive notification（"今日已达上限"等系统提醒）带 payload.source ==
        # "proactive_notification" 标记，据此广播给所有 web 客户端。前端 shouldHandleSessionEvent
        # 对无 session_id 的 payload 放行，作为普通 assistant 消息渲染。
        if outbound_policy.is_proactive_notification(msg):
            frame = self._serialize_frame(msg, None)  # 返回 dict，由 writer 统一序列化
            clients = self.clients
            await self._deliver_web_frame(frame, clients)
            logger.debug(
                "[WebChannel] proactive_notification broadcast to %d client(s) id=%s",
                len(clients), getattr(msg, "id", ""),
            )
            return

        if outbound_policy.is_session_message_updated(msg):
            metadata = msg.metadata if isinstance(msg.metadata, dict) else {}
            owner_scope_id = str(metadata.get(SESSION_MESSAGE_OWNER_SCOPE_METADATA_KEY) or "").strip()
            if not owner_scope_id or not msg.session_id:
                logger.warning("[WebChannel] dropping session.message.updated without owner or session")
                return
            anonymous_owner = metadata.get(SESSION_MESSAGE_ANONYMOUS_OWNER_METADATA_KEY)
            if owner_scope_id == "local" and not isinstance(anonymous_owner, bool):
                return
            clients = self._session_message_target_clients(
                msg.session_id, owner_scope_id, anonymous_owner
            )
            await self._broadcast_to(self._serialize_frame(msg), clients)
            return

        if msg.type == "res":
            if isinstance(msg.payload, dict):
                res_payload = {**msg.payload}
            elif msg.payload is None:
                res_payload = {}
            else:
                res_payload = {"content": str(msg.payload)}

            frame: dict[str, Any] = {
                "type": "res",
                "id": msg.id,
                "ok": bool(msg.ok),
                "payload": res_payload,
            }
            if not msg.ok:
                # Prefer explicit error; fall back to message (e.g. command.goal
                # unary failures put the human-readable text in payload.message).
                error_text = res_payload.get("error") or res_payload.get("message")
                if isinstance(error_text, str) and error_text:
                    frame["error"] = error_text
                code_text = res_payload.get("code")
                if isinstance(code_text, str) and code_text:
                    frame["code"] = code_text

            # 企业版 finalize 结果回写：审批单是安装结果的权威账本，仅在
            # 门禁登记过本次请求时触发；失败只记日志，不影响响应投递。
            # 注意：send() 是 WS 和 HTTP 的共用出口，WS peer 和
            # HttpJsonOutbound/HttpSseOutbound 都会经过这里，回写不区分传输。
            # 回写排到后台任务，Manager 抖动不阻塞本次响应投递。
            schedule_pending_install_result(
                msg.id, ok=bool(msg.ok), payload=res_payload
            )

            ws_set: set[Any] = set()
            metadata = msg.metadata if isinstance(msg.metadata, dict) else {}
            request_ws_id = str(metadata.get("ws_id") or "").strip()
            level = TargetLevel.REQUEST if request_ws_id else TargetLevel.SESSION
            if request_ws_id:
                ws = self._lookup_peer(request_ws_id)
                if ws is not None:
                    ws_set.add(ws)

            if not ws_set and routing_target is not None:
                delivery = routing_target.delivery
                if delivery is not None:
                    ws_id = getattr(delivery, "ws_id", "")
                    if ws_id:
                        ws = self._lookup_peer(str(ws_id))
                        if ws is not None:
                            ws_set.add(ws)
                if not ws_set:
                    for rk in routing_target.routing_keys:
                        ws_list = self._clients_by_key.get(rk) or []
                        for w in ws_list:
                            if not getattr(w, "closed", False):
                                ws_set.add(w)
                if ws_set:
                    level = TargetLevel.CONNECTION

            if not ws_set and request_ws_id and routing_target is None:
                peer = self._inherit_request_target(msg, request_ws_id)
                if peer is None:
                    # 请求级目标失效且没有同主体重连谱系：明确丢弃，不再落到会话桶。
                    self._log_outbound_resolution(msg, OutboundResolution(
                        OutboundOutcome.DISCONNECTED, TargetLevel.REQUEST, "web", "request-target-gone",
                    ))
                    return
                ws_set.add(peer)

            if not ws_set and msg.session_id and (not request_ws_id or routing_target is not None):
                # 无请求级目标时按会话投；team fan_out（routing_target）是显式多目标
                # 策略，V2 未命中后同样回退会话桶，与 event 路径一致，不受请求级丢弃影响。
                ws_set |= self._peers_for_session(msg.session_id)
                level = TargetLevel.SESSION

            if not ws_set:
                self._log_outbound_resolution(msg, OutboundResolution(
                    OutboundOutcome.NO_TARGET, TargetLevel.REQUEST, "web", "no-request-target",
                ))
                return
            self._log_outbound_resolution(msg, OutboundResolution(
                OutboundOutcome.DELIVERED, level, "web", "resolved",
            ))
            await self._broadcast_to(frame, ws_set)
            return

        # ── V2 精确路由 ──
        if routing_target is not None:
            routing_keys = routing_target.routing_keys
            member_names = list(routing_target.member_names)

            # ── 优先：按 delivery.ws_id 物理寻址 ──
            ws_set: set[Any] = set()
            delivery = routing_target.delivery
            if delivery is not None:
                ws_id = getattr(delivery, "ws_id", "")
                if ws_id:
                    ws = self._lookup_peer(str(ws_id))
                    if ws is not None:
                        ws_set.add(ws)

            # ── 兜底：按 routing_keys 5 维逻辑查 _clients_by_key ──
            if not ws_set and routing_keys:
                for rk in routing_keys:
                    ws_list = self._clients_by_key.get(rk) or []
                    for w in ws_list:
                        if not getattr(w, "closed", False):
                            ws_set.add(w)
            if ws_set:
                frame_data = self._serialize_frame(msg, routing_target, member_names=member_names)
                # V2 targeted delivery bypasses _broadcast_to(), so persist
                # usage frames here as well for child agents/team members.
                if frame_data.get("event") == "context.usage":
                    await self._persist_frontend_context_usage(frame_data)
                self._log_outbound_resolution(msg, OutboundResolution(
                    OutboundOutcome.DELIVERED, TargetLevel.CONNECTION, "web", "routing-target",
                ))
                await self._deliver_web_frame(frame_data, ws_set)
                return
            # V2 精确路由未命中 —— 回退到 session_id 路由
            logger.debug(
                "[WebChannel] V2 routing miss: looked up %d routing_keys + ws_id=%s,"
                " ws_set empty — falling back to session_id=%s",
                len(routing_keys), getattr(delivery, "ws_id", "") if delivery else "",
                getattr(msg, "session_id", ""),
            )

        # ── 旧路径：优先按请求 metadata.ws_id 物理寻址，再按 session_id 精确路由 ──
        # 普通 stream event（chat.delta/final/usage_summary 等）由 ChannelManager
        # 调 channel.send(msg)，不会携带 RoutingTarget；但原始 Web 请求注入的
        # metadata.ws_id 会经 _chunk_to_message 保留下来。发起连接已断开时，
        # 在途输出优先由同一主体、同一会话的重连后继连接接管。
        # 后台心跳在接管失败时允许定向投递给会话内唯一符合身份的连接。
        ws_set: set[Any] = set()
        metadata = msg.metadata if isinstance(msg.metadata, dict) else {}
        request_ws_id = str(metadata.get("ws_id") or "").strip()
        level = TargetLevel.REQUEST if request_ws_id else TargetLevel.SESSION
        if request_ws_id:
            ws = self._lookup_peer(request_ws_id)
            if ws is not None:
                ws_set.add(ws)
            elif routing_target is None:
                # routing_target 非 None 时保留 team fan_out 的既有回退：team 是显式
                # 多目标策略，V2 未命中后仍投会话桶，不受请求级孤儿丢弃影响。
                peer = self._inherit_request_target(msg, request_ws_id)
                if peer is None:
                    peer = self._unique_heartbeat_recipient(msg, metadata)
                    if peer is not None:
                        level = TargetLevel.CONNECTION
                if peer is None:
                    self._log_outbound_resolution(msg, OutboundResolution(
                        OutboundOutcome.DISCONNECTED, TargetLevel.REQUEST, "web", "request-target-gone",
                    ))
                    return
                ws_set.add(peer)

        if not ws_set and not msg.session_id:
            logger.warning(
                "[WebChannel] msg has no session_id, cannot route -- "
                "dropping msg id=%s to avoid cross-session broadcast",
                getattr(msg, "id", ""),
            )
            return
        if not ws_set:
            level = TargetLevel.SESSION
            cron_stream = bool(metadata.get("cron_session_stream") or (
                isinstance(msg.payload, dict) and msg.payload.get("cron_session_stream")
            ))
            for peer in self._peers_for_session(msg.session_id):
                # An interrupt receipt belongs to its metadata.ws_id HTTP request.
                # Session broadcasts (including stream-cancel notifications) must
                # not settle another pending unary interrupt in the same session.
                if (
                    self._resolve_event_name(msg) == "chat.interrupt_result"
                    and isinstance(peer, HttpJsonOutbound)
                ):
                    continue
                if cron_stream and not self._matches_cron_recipient(peer, msg):
                    continue
                ws_set.add(peer)
        if not ws_set:
            # 只保留一条诊断日志：会话级无目标，携带 session_id 与请求级 ws_id 便于反查。
            logger.info(
                "[WebChannel] session_id=%s has no connected ws, dropping msg id=%s ws_id=%s",
                msg.session_id, getattr(msg, "id", ""), request_ws_id,
            )
            return
        self._log_outbound_resolution(msg, OutboundResolution(
            OutboundOutcome.DELIVERED, level, "web", "resolved",
        ))
        all_clients = ws_set

        # 确定事件名称
        event_name = "chat.final"
        if msg.event_type is not None:
            event_name = msg.event_type.value
        elif isinstance(msg.payload, dict):
            payload_event_type = msg.payload.get("event_type")
            if isinstance(payload_event_type, str) and payload_event_type.strip():
                event_name = payload_event_type.strip()

        payload = self._build_event_payload(msg, event_name)

        # ── V2: 诊断日志 ──
        if routing_target is not None:
            logger.debug(
                "[WebChannel] frame: id=%s event=%s intent=%s",
                getattr(msg, "id", ""), event_name, routing_target.intent,
            )
        if getattr(msg, "agent_ref", None):
            payload["agent_ref"] = msg.agent_ref if isinstance(msg.agent_ref, dict) else {
                "mode": getattr(msg.agent_ref, "mode", ""),
                "id": getattr(msg.agent_ref, "id", ""),
            }

        frame_data: dict[str, Any] = {
            "type": "event",
            "event": event_name,
            "payload": payload,
        }
        await self._broadcast_to(frame_data, all_clients)

        # interrupt_result 根据 intent 决定 is_processing 状态
        # (busy 映射已在 send() 入口 _track_session_busy 统一维护,此处仅补发
        #  合成的 processing_status 事件让前端同步状态)
        # pause 不合成任何帧: 服务端在 pause_session_runtime 成功 park 后显式
        # 广播 processing_status{is_processing:false, paused:true}, 此处合成
        # true 会在服务端权威帧前后到达, 把帧式消费方的状态翻回 true.
        # pause 失败时也不合成 false — 状态未变, 合成会误报.
        # resume 同样不合成: AgentServer 把 resume 当空操作处理 (提示"直接
        # 发送下一条消息即可继续"), 真正的 running 态由下一条消息的新流广播;
        # 无条件合成 true 会在无活跃轮次时把前端翻回转圈, 直到下一次 pause
        # 才能终结 (issue 5762 的二次 pause 场景).
        if event_name == "chat.interrupt_result" and not str(payload.get("source") or "").startswith("org_"):
            intent = payload.get("intent", "cancel") if isinstance(payload, dict) else "cancel"
            if intent in ("pause", "resume"):
                return
            is_processing = intent == "supplement"
            await self._broadcast_to({
                "type": "event",
                "event": "chat.processing_status",
                "payload": {"session_id": msg.session_id, "is_processing": is_processing},
            }, all_clients)

    def _session_message_target_clients(
        self,
        session_id: str,
        owner_scope_id: str,
        anonymous_owner: Any,
    ) -> set[Any]:
        """收集绑定到指定 session 且匹配 owner 归属的活跃 websocket。

        anonymous_owner 为真时无主连接（user_id 为 None）可见，
        否则仅 user_id 等于 owner_scope_id 的连接可见。
        """
        clients: set[Any] = set()
        for rk, ws_list in self._clients_by_key.items():
            if rk.session_id != session_id:
                continue
            for ws in ws_list:
                if getattr(ws, "closed", False):
                    continue
                ws_user_id = self.connection_user_id(ws)
                owner_matched = (
                    ws_user_id is None if anonymous_owner
                    else ws_user_id == owner_scope_id
                )
                if owner_matched:
                    clients.add(ws)
        return clients

    def _remember_a4p_route(self, msg: Message) -> None:
        """Remember only Host-provided request identity, never client parameters."""
        event = self._resolve_event_name(msg)
        if event not in {"a4p.authorization_request", "a4p.authorization_terminated"}:
            return
        payload = msg.payload if isinstance(msg.payload, dict) else {}
        request_id = payload.get("requestId")
        ref = getattr(msg, "agent_ref", None)
        if isinstance(ref, dict):
            mode, agent_id = ref.get("mode"), ref.get("id")
        else:
            mode, agent_id = getattr(ref, "mode", None), getattr(ref, "id", None)
        app_id = getattr(msg, "app_id", None)
        metadata = msg.metadata if isinstance(msg.metadata, dict) else {}
        user_id = getattr(msg, "user_id", None) or metadata.get("user_id")
        source_ws = self._ws_by_id.get(metadata.get("ws_id"))
        if not user_id and source_ws is not None:
            user_id = self._routing_key_user_id(
                self._connection_user_id(source_ws),
                getattr(source_ws, "remote_address", None),
            )
        # A physical connection can carry several logical identities. Fill only
        # missing fields, and only when all known fields select a unique route.
        if not all((app_id, mode, agent_id)) and source_ws is not None:
            candidates = {
                rk for rk, clients in self._clients_by_key.items()
                if source_ws in clients and rk.session_id == msg.session_id
                and rk.agent_ref is not None
                and (not user_id or rk.user_id == user_id)
                and (not app_id or rk.app_id == app_id)
                and (not mode or rk.agent_ref.mode == mode)
                and (not agent_id or rk.agent_ref.id == agent_id)
            }
            if len(candidates) == 1:
                original = next(iter(candidates))
                app_id = app_id or original.app_id
                mode = mode or original.agent_ref.mode
                agent_id = agent_id or original.agent_ref.id
            else:
                logger.debug(
                    "[a4p] route hint skipped requestId=%s session=%s: source candidates=%d",
                    request_id, msg.session_id, len(candidates),
                )
                return
        fields = dict(requestId=request_id, mode=mode, agent_id=agent_id,
                      app_id=app_id, user_id=user_id, session_id=msg.session_id)
        missing = [name for name, value in fields.items()
                   if not isinstance(value, str) or not value]
        if missing:
            logger.debug(
                "[a4p] route hint skipped requestId=%s session=%s: missing=%s",
                request_id, msg.session_id, ",".join(missing),
            )
            return
        key = (user_id, app_id, msg.session_id, request_id)
        if event == "a4p.authorization_terminated":
            self._a4p_request_routes.pop(key, None)
            return
        replaced = payload.get("replacesRequestId")
        if isinstance(replaced, str) and replaced != request_id:
            self._a4p_request_routes.pop((user_id, app_id, msg.session_id, replaced), None)
        self._a4p_request_routes[key] = RoutingKey(
            user_id=user_id, channel_id=self.channel_id, app_id=app_id,
            session_id=msg.session_id, agent_ref=AgentRef(mode=mode, id=agent_id),
        )
        self._a4p_request_routes.move_to_end(key)
        while len(self._a4p_request_routes) > 4096:
            self._a4p_request_routes.popitem(last=False)

    def a4p_request_route(
        self, routes: list[RoutingKey], request_id: str,
        *, ws: Any = None, session_id: str | None = None,
    ) -> RoutingKey | None:
        """Resolve a hint within the connection's user/app/session scope."""
        if ws is not None:
            user_id = self.connection_user_id(ws)
            app_id = getattr(ws, "_jiuwen_app_id", None)
            if user_id and app_id and session_id:
                cached = self._a4p_request_routes.get(
                    (user_id, app_id, session_id, request_id)
                )
                if cached is not None:
                    return cached
        matches: set[RoutingKey] = set()
        for route in routes:
            key = (route.user_id, route.app_id, route.session_id, request_id)
            cached = self._a4p_request_routes.get(key)
            if cached is not None:
                matches.add(cached)
        return next(iter(matches)) if len(matches) == 1 else None

    def forget_a4p_route(self, route: RoutingKey, request_id: str | None) -> None:
        """Remove only a resolved request in its original identity scope."""
        key = (route.user_id, route.app_id, route.session_id, request_id)
        if self._a4p_request_routes.get(key) == route:
            self._a4p_request_routes.pop(key, None)

    def a4p_pending_routes(
        self, routes: list[RoutingKey], *, ws: Any, session_id: str,
    ) -> set[RoutingKey]:
        """Recover Host-provided identities without a request ID after refresh."""
        scopes = {(r.user_id, r.app_id, r.session_id) for r in routes}
        user_id = self.connection_user_id(ws)
        app_id = getattr(ws, "_jiuwen_app_id", None)
        if user_id and app_id and session_id:
            scopes.add((user_id, app_id, session_id))
        return {route for key, route in self._a4p_request_routes.items()
                if key[:3] in scopes}

    def record_a4p_rebound(self, session_id: str | None, ws_id: str) -> None:
        """登记 A4P 恢复 turn 的输出改绑目标（经新连接完成授权时调用）。"""
        sid = str(session_id or "").strip()
        if sid and ws_id:
            self._a4p_rebound_ws[sid] = ws_id

    def clear_a4p_rebound(self, session_id: str | None) -> None:
        """撤销重新绑定（授权转发失败时调用）。"""
        sid = str(session_id or "").strip()
        self._a4p_rebound_ws.pop(sid, None)

    @staticmethod
    def _resolve_event_name(msg: Message) -> str:
        """解析事件名：优先 ``event_type.value``，回退 ``payload["event_type"]``。

        ``_chunk_to_message`` 仅在 payload 的事件名能解析为已知 ``EventType`` 时
        才填充 ``event_type``，否则保持 None；本函数沿用 send() 与
        ``_serialize_frame`` 既有的回退逻辑，避免同一条终态事件在不同分支被识别
        成不同类型。判据与出站策略共用同一实现。
        """
        return outbound_policy.event_name(msg)

    def _rebound_ws_for(self, msg: Message) -> Any | None:
        """孤儿事件若属于刚重新授权的恢复 turn，返回应改投的活动 ws，否则 None。"""
        sid = str(getattr(msg, "session_id", None) or "").strip()
        if not sid:
            return None
        rebound_ws_id = self._a4p_rebound_ws.get(sid)
        if not rebound_ws_id:
            return None
        ws = self._ws_by_id.get(rebound_ws_id)
        if ws is None or getattr(ws, "closed", False):
            self._a4p_rebound_ws.pop(sid, None)
            return None
        if self._resolve_event_name(msg) in {"chat.final", "chat.error"}:
            self._a4p_rebound_ws.pop(sid, None)
        return ws

    def _track_session_busy(self, msg: Message) -> None:
        """在所有路由分支之前维护 session busy 映射(供 /ws/git 写操作查询)。

        与路由路径解耦:集群模式下 chat.processing_status 事件携带
        fan_out_targets,经 SessionDispatcher 以 routing_target 调用 send(),
        走 V2 精确路由提前 return。若只在旧路径维护 busy,该类事件的
        is_processing=false 永远不会写入映射,任务结束后 busy 残留 True。

        事件语义:
          - chat.processing_status: 直接取 payload.is_processing,
            session_id 缺失时回退 msg.session_id
          - 团队 pause 结果不改变 busy，由 chat.processing_status 更新；
            其他中断维持原有 intent 判定。
        """
        if isinstance(msg.payload, dict) and msg.payload.get("output_suppressed") is True:
            return
        if msg.type != "event":
            return
        payload = msg.payload if isinstance(msg.payload, dict) else None
        event_type = getattr(msg, "event_type", None)
        if event_type is not None:
            event_name = event_type.value
        else:
            event_name = str(payload.get("event_type") or "") if payload is not None else ""
        if payload is not None and payload.get("source") == "org_stop":
            sid = payload.get("session_id") or msg.session_id
            if sid and payload.get("success") is True:
                self._session_busy[sid] = False
                requests = self._expert_processing_requests.get(sid, set())
                items = payload.get("cancelled_requests")
                if isinstance(items, list):
                    for item in items:
                        if not isinstance(item, dict):
                            continue
                        team_id = item.get("team_id")
                        request_id = item.get("request_id")
                        if isinstance(team_id, str) and isinstance(request_id, str):
                            requests.discard((team_id, request_id))
                if not requests:
                    self._expert_processing_requests.pop(sid, None)
            return
        if payload is not None and str(payload.get("source") or "").startswith("org_"):
            # Expert terminals cannot clear the owner's busy flag. Keep the
            # aggregate for Git write guards until every expert request exits.
            sid = payload.get("session_id") or msg.session_id
            team_id = str(payload.get("team_id") or payload.get("team_name") or "")
            terminal = event_name in {"org.turn_completed", "chat.error"}
            is_processing_event = event_name == "chat.processing_status" or terminal
            if sid and team_id and is_processing_event:
                request_id = str(payload.get("request_id") or "").strip()
                if not request_id:
                    return
                request = (team_id, request_id)
                requests = self._expert_processing_requests.setdefault(sid, set())
                if not terminal and payload.get("is_processing") is True:
                    requests.add(request)
                else:
                    requests.discard(request)
                if not requests:
                    self._expert_processing_requests.pop(sid, None)
            return
        if event_name == "chat.processing_status" and payload is not None:
            sid = payload.get("session_id") or msg.session_id
            if sid:
                self._session_busy[sid] = bool(payload.get("is_processing", False))
        elif event_name == "chat.interrupt_result":
            intent = payload.get("intent", "cancel") if payload is not None else "cancel"
            if intent == "pause" and is_team_mode((msg.metadata or {}).get("mode")):
                return
            if msg.session_id:
                self._session_busy[msg.session_id] = intent in ("pause", "supplement", "resume")

        if event_name in {"chat.processing_status", "chat.ask_user_question"} and payload is not None:
            sid = payload.get("session_id") or msg.session_id
            if not sid:
                return
            for listener in list(getattr(self, "_session_event_listeners", ())):
                try:
                    listener(event_name, sid, payload)
                except Exception:
                    logger.warning("[WebChannel] session event listener failed", exc_info=True)

    def add_session_event_listener(self, listener: Callable[[str, str, dict], Any]) -> None:
        """Observe ``chat.processing_status`` / ``chat.ask_user_question`` pushes per session."""
        self._session_event_listeners.append(listener)

    async def dispatch_client_request(self, ws: Any, method: str, params: dict) -> None:
        """Run a request as if *ws* had sent it, through the same routing a click uses."""
        frame = {
            "type": "req", "id": f"server-{method}-{time.time_ns()}",
            "method": method, "params": params,
        }
        await self._handle_raw_message(ws, json.dumps(frame), getattr(ws, "_jiuwen_query", {}) or {})

    def is_session_busy(self, session_id: str) -> bool:
        """查询 session 是否正在执行(agent 处理中)。

        基于 ``chat.processing_status`` 事件维护的映射。
        未跟踪的 session 默认返回 False(不忙碌)。

        供 /ws/git 写操作(如 ``project.git.discard_turn_changes``)在执行前
        校验会话非忙碌,避免与正在进行的 agent 文件写入冲突。
        """
        return self._session_busy.get(session_id, False) or bool(self._expert_processing_requests.get(session_id))

    def clear_expert_processing(self, session_id: str) -> None:
        """Release expert request records after a session is closed."""
        self._expert_processing_requests.pop(session_id, None)

    async def reconcile_expert_processing(self, session_id: str, user_id: str | None, ws: Any = None) -> None:
        """Reconcile disconnects with live tasks without declaring running work idle."""
        baseline = set(self._expert_processing_requests.get(session_id, set()))
        if not baseline or self.agent_client is None:
            return
        from agent_gateway.routing.e2a_proxy import fetch_agent_unary
        from agent_gateway.common.request_identity import apply_routing_metadata

        try:
            ok, payload = await fetch_agent_unary(
                agent_client=self.agent_client, req_method=ReqMethod.TEAM_LIST,
                params={"session_id": session_id}, session_id=session_id,
                user_id=user_id, channel_id=self.channel_id, timeout_seconds=2,
                metadata=apply_routing_metadata(None, getattr(ws, "_web_routing", None)),
            )
            snapshot = payload.get("organization_requests", payload.get("expert_requests"))
            if not ok or not isinstance(snapshot, list):
                return
            live = set()
            for item in snapshot:
                if not isinstance(item, dict):
                    continue
                team_id = item.get("team_id")
                request_id = item.get("request_id")
                if not isinstance(team_id, str):
                    continue
                if not isinstance(request_id, str) or not request_id:
                    continue
                live.add((team_id, request_id))
            current = self._expert_processing_requests.get(session_id, set())
            remaining = (current - baseline) | (current & live)
            if remaining:
                self._expert_processing_requests[session_id] = remaining
            else:
                self.clear_expert_processing(session_id)
        except Exception:
            logger.warning(
                "[WebChannel] expert processing reconciliation failed: session=%s",
                session_id,
                exc_info=True,
            )

    def clear_session_busy(self, session_id: str) -> None:
        """Drop the cached busy flag for a Session stopped outside the event flow.

        Archive/delete stop a running turn in the AgentServer without emitting
        ``chat.processing_status(false)``.  Without this, a later
        ``session.get_metadata`` (for example after unarchive) would report a
        stopped Session as still processing.
        """
        if session_id:
            sid = str(session_id)
            self._session_busy.pop(sid, None)
            hook = getattr(self, "_session_close_hook", None)
            if callable(hook):
                hook(sid)

    def set_session_close_hook(self, hook: Callable[[str], Any]) -> None:
        """Register cleanup that runs once a Session is archived or deleted."""
        self._session_close_hook = hook

    def get_metadata(self) -> ChannelMetadata:
        """获取 Channel 元数据."""
        return ChannelMetadata(
            channel_id=self.channel_id,
            source="websocket",
            extra={"host": self.config.host, "port": self.config.port, "path": self.config.path},
        )

    # ── 内部实现 ──────────────────────────────────────────

    async def handle_connection(self, ws: Any, path: str | None = None) -> None:
        """Public entry for serving one accepted WebSocket (FastAPI adapter or tests)."""
        await self._connection_handler(ws, path=path)

    async def _connection_handler(self, ws: Any, path: str | None = None) -> None:
        raw_path = path if path is not None else getattr(ws, "path", "")
        parsed = urlparse(raw_path)
        request_path = parsed.path or raw_path
        query = parse_qs(parsed.query)
        remote = getattr(ws, "remote_address", None)
        _flat_query = {k: (v[0] if v else "") for k, v in query.items()}

        # ── Path 分发(设计文档 §5.3.7) ──
        # /ws/git → GitDiffWebSocketHandler
        # /ws     → 现有主 RPC
        # 其他    → 1008 close
        if request_path == "/ws/git":
            await self._handle_git_ws_connection(ws, _flat_query, remote)
            return

        if request_path != self.config.path:
            await ws.close(code=1008, reason=f"unsupported path: {request_path}")
            return

        # 连接级权威身份：user_id + group/bot/gateway（进站时再拆到顶层 / routing）。
        # 用户面取握手时认证出的用户，其余取解析出的连接身份（IAM 启用时即握手
        # 校验过的值），其余字段取 query。取值规则收在 TrustedHeaderAuthenticator；
        # 每次连接记一行门禁决策。
        _user_plane = getattr(ws, "user_plane_identity", None)
        connection_user_id, _user_id = self._bound_connection_identity(ws, _flat_query, remote)

        from agent_gateway.enterprise import is_enterprise

        if _user_plane is not None:
            identity = _user_plane
        else:
            identity = (
                await UnifiedGate(TrustedHeaderAuthenticator(is_enterprise=is_enterprise)).decide(
                    GateRequest(
                        entry=GateEntry.WS_HANDSHAKE,
                        channel="web",
                        path=raw_path,
                        query=_flat_query,
                        headers=_trusted.ws_header_source(ws),
                        remote=remote,
                        connection_user_id=getattr(ws, "verified_user_id", None),
                    )
                )
            ).identity
        _routing = dict(identity.scope)
        setattr(ws, "_web_routing", _routing)
        # 展示身份（Manager 计算的 agent_name/agent_id/模板 id）随连接保存，
        # 每条消息再写入 metadata.agent_identity 供 AgentServer 落盘。
        # 与 HTTP 入口共用同一个信任开关，且仅企业版采信：个人版（含回环与
        # 显式开启信任开关）不接收展示身份，metadata 与 REST 透传均不携带。
        if identity.extensions["display_trusted"]:
            setattr(ws, "_web_agent_identity", dict(identity.extensions["agent_identity"]))
        if is_enterprise() and not _routing.get("bot_id"):
            logger.warning(
                "WebChannel 新连接缺少 bot_id: remote=%s routing=%s",
                remote,
                _routing,
            )

        # ── V2: 从 query 提取身份字段，构造默认 RoutingKey ──
        # session_id 和 agent_id 可能在首条消息中更新
        _app_id = _flat_query.get("app_id") or "default"
        setattr(ws, "_jiuwen_app_id", _app_id)
        _mode = _flat_query.get("mode", "agent")
        _agent_id = _flat_query.get("agent_id", "default")
        _raw_initial_sid = _flat_query.get("session_id")
        try:
            _initial_sid = (
                validate_session_id(_raw_initial_sid)
                if _raw_initial_sid
                else make_session_id()
            )
        except InvalidProtocolId as exc:
            logger.warning(
                "[WebChannel] rejected websocket with invalid session_id: reason=%s remote=%s path=%s",
                exc,
                remote,
                request_path,
            )
            await ws.close(code=1008, reason=str(exc))
            return
        uid_marker = "" if connection_user_id else " uid_empty=yes"
        logger.info(
            "[WebChannel] ws.connect user_id=%s session_id=%s channel=web remote=%s path=%s%s",
            connection_user_id or "",
            _initial_sid,
            remote,
            request_path,
            uid_marker,
            extra={"session_id": _initial_sid} if _initial_sid else {},
        )
        _initial_rk = RoutingKey(
            user_id=_user_id,
            channel_id=self.channel_id,
            app_id=_app_id,
            agent_ref=AgentRef(mode=_mode, id=_agent_id),
            session_id=_initial_sid,
        )
        # 重连判定：只有客户端显式带上已有 session_id，且该会话仍有在线 peer 时
        # 才视为重连。扩展可在注册前拒绝这次重绑；默认放行，行为与未接入一致。
        _previous_peers = self._peers_for_session(_initial_sid) if _raw_initial_sid else set()
        if _previous_peers:
            from agent_gateway.extensions_v2 import intercept_gateway_reconnect

            _previous_connection_id = next(
                (
                    str(getattr(peer, "_jiuwen_ws_id", "") or "")
                    for peer in _previous_peers
                    if getattr(peer, "_jiuwen_ws_id", "")
                ),
                "",
            )
            reconnect = await intercept_gateway_reconnect(
                ws,
                previous_connection_id=_previous_connection_id,
                user_id=connection_user_id,
                session_id=_initial_sid,
                path=request_path,
                query=_flat_query,
            )
            if reconnect is not None and str(reconnect.decision or "allow").strip().lower() == "deny":
                try:
                    close_code = int(reconnect.close_code or 1008)
                except (TypeError, ValueError):
                    close_code = 1008
                logger.warning(
                    "[WebChannel] websocket reconnect denied: session_id=%s remote=%s",
                    _initial_sid,
                    remote,
                )
                await ws.close(code=close_code, reason="reconnect rejected")
                return
            # 允许扩展把本次连接改绑到同一调用者已存在的会话；只接受通过原生
            # 校验且当前仍有在线 peer 的 session，避免包伪造不存在的会话（RC-02）。
            bind_sid = getattr(reconnect, "bind_session_id", None)
            if isinstance(bind_sid, str) and bind_sid.strip() and bind_sid != _initial_sid:
                try:
                    candidate = validate_session_id(bind_sid)
                except InvalidProtocolId:
                    candidate = ""
                if candidate and self._peers_for_session(candidate):
                    logger.info(
                        "[WebChannel] websocket session rebound by extension: %s -> %s remote=%s",
                        _initial_sid,
                        candidate,
                        remote,
                    )
                    _initial_sid = candidate
                    _initial_rk = replace(_initial_rk, session_id=candidate)

        await self.register_ws(ws, _initial_rk)
        # 将握手阶段占位 session_id 挂到 ws 上，供 _on_connect 等连接级钩子复用，
        # 确保 connection.ack 与 ws 在 _clients_by_key 中的注册 key 一致，
        # 否则 send() 按 session_id 反查会落空导致 ACK 丢弃。
        # 注：此 sid 仅为传输层占位，首条 chat.send 携带真实 session_id 时会 re-register 覆盖。
        setattr(ws, "_jiuwen_initial_sid", _initial_sid)
        # 握手时把调用方的**登录会话**认出来，供后续每条请求判定"这次是谁"。
        # 只能在这里做：登录凭据在握手的 cookie / 头里，之后的每条 WS 消息都没有它。
        setattr(ws, "_jiuwen_auth_session", _resolve_ws_auth_session(ws, query))
        # 连接开始时刻，供 gateway.disconnect 计算生命周期；仅扩展侧读取。
        setattr(ws, "_jiuwen_connected_at", time.monotonic())

        # gateway.connect：注册完成后、connection.ack 之前的连接级策略点。
        # 默认放行；拒绝时先摘除注册再关闭，避免残留在线连接。
        from agent_gateway.extensions_v2 import apply_gateway_connect

        connect_verdict = await apply_gateway_connect(
            ws,
            session_id=_initial_sid,
            user_id=connection_user_id,
            app_id=_app_id,
            agent_mode=_mode,
            agent_id=_agent_id,
            remote=str(remote or ""),
            path=request_path,
            query=_flat_query,
            auth_session_id=getattr(ws, "_jiuwen_auth_session", None),
        )
        if connect_verdict is not None and str(connect_verdict.decision or "allow").strip().lower() == "deny":
            try:
                close_code = int(connect_verdict.close_code or 1008)
            except (TypeError, ValueError):
                close_code = 1008
            logger.warning(
                "[WebChannel] websocket connect denied: session_id=%s remote=%s",
                _initial_sid,
                remote,
            )
            await self.unregister_ws(ws)
            await ws.close(code=close_code, reason="connection rejected")
            return
        welcome = getattr(connect_verdict, "welcome", None) if connect_verdict is not None else None
        if isinstance(welcome, dict) and isinstance(welcome.get("event"), str):
            welcome_payload = welcome.get("payload")
            await self.send_event(
                ws,
                welcome["event"],
                welcome_payload if isinstance(welcome_payload, dict) else {},
            )

        # 上报连接事件
        self.report_connect(ws)

        # 触发连接钩子（如发送 connection.ack）
        for hook in self._connect_hooks:
            try:
                result = hook(ws)
                if inspect.isawaitable(result):
                    await result
            except Exception as e:  # pragma: no cover
                logger.warning(
                    "WebChannel on_connect hook error: %s",
                    format_ws_diagnostics(
                        {"remote": remote, "path": request_path},
                        describe_ws_peer(ws),
                        describe_ws_exception(e),
                    ),
                )

        def _on_message_task_done(task: asyncio.Task) -> None:
            # Retrieve the exception so crashes are logged instead of silently
            # dropped ("Task exception was never retrieved"); issue #4876's
            # "no res and no event" symptom was exactly such a silent drop.
            inflight.discard(task)
            if task.cancelled():
                return
            exc = task.exception()
            if exc is not None:
                logger.error(
                    "WebChannel message handler crashed: %s: %s",
                    type(exc).__name__,
                    exc,
                    exc_info=exc,
                )

        setattr(ws, "_jiuwen_query", query)
        try:
            inflight: set[Any] = set()
            async for raw in ws:
                task = asyncio.create_task(self._handle_raw_message(ws, raw, query))
                inflight.add(task)
                task.add_done_callback(_on_message_task_done)
            # connection closing: let in-flight handlers finish (bounded) to avoid
            # truncating responses mid-flight; cancel if they exceed a grace period.
            if inflight:
                try:
                    await asyncio.wait_for(asyncio.gather(*inflight, return_exceptions=True), timeout=5.0)
                except asyncio.TimeoutError:
                    for t in inflight:
                        t.cancel()
        except WebSocketConnectionClosed as e:  # pragma: no cover - 连接生命周期容错
            logger.info(
                "WebChannel 连接关闭: %s",
                format_ws_diagnostics(
                    {"remote": remote, "path": request_path},
                    describe_ws_peer(ws),
                    describe_ws_exception(e),
                ),
            )
        except Exception as e:  # pragma: no cover - 连接生命周期容错
            logger.warning(
                "WebChannel 连接异常: %s",
                format_ws_diagnostics(
                    {"remote": remote, "path": request_path},
                    describe_ws_peer(ws),
                    describe_ws_exception(e),
                ),
            )
        finally:
            await self.unregister_ws(ws)

            # 上报断连事件
            self.report_disconnect(ws)

            logger.info(
                "WebChannel 连接清理完成: %s",
                format_ws_diagnostics(
                    {"remote": remote, "path": request_path, "clients": len(self._clients_by_key)},
                    describe_ws_peer(ws),
                ),
            )
            # 取出该 ws 关联的 session_ids，清理映射
            ws_id = id(ws)
            disconnected_sessions = self._ws_sessions.pop(ws_id, set())
            await asyncio.gather(*(
                self.reconcile_expert_processing(sid, self.connection_user_id(ws), ws)
                for sid in disconnected_sessions
            ))
            logger.info(
                "WebChannel 连接关闭: remote=%s sessions=%s",
                remote,
                disconnected_sessions or "none",
            )
            # 注意:此处不清理 _session_busy。ws 断开不等价于 agent 已停止——
            # 用户关 tab / 刷新 / 网络断开期间,后端 run 仍可能在写文件。若按
            # ws ownership 清掉 busy,新的 discard_turn_changes 会通过 busy 校验,
            # 与仍在运行的 agent 文件写入并发,造成数据损坏。stale busy 的治理
            # 应基于 TTL / 心跳 / agentserver run 状态源,而非 ws 连接状态。
            # 触发断连钩子,传入 session_ids(签名: (ws, session_ids))
            for hook in self._disconnect_hooks:
                try:
                    result = hook(ws, disconnected_sessions)
                    if inspect.isawaitable(result):
                        await result
                except Exception as e:  # pragma: no cover
                    logger.warning("WebChannel on_disconnect hook error: %s", e)

    async def _handle_git_ws_connection(
        self,
        ws: Any,
        flat_query: dict[str, str],
        remote: Any,
    ) -> None:
        """处理 /ws/git 路由的连接(设计文档 §5.3.7)。

        构建 ``AgentRef(mode="git", id="diff")`` 哨兵 RoutingKey,
        注册后委托 ``GitDiffWebSocketHandler.handle_connection`` 处理消息循环。
        断连 ``finally`` 先后调 ``unregister_ws(ws)`` 和
        ``git_watcher_registry.cleanup_ws(ws)``,避免 watcher 仍继续轮询推送。
        """
        # session_id 为传输层占位,不是聊天会话(设计文档 §5.3.7),但仍是路由键
        # 与日志内容:非法输入须先于 registry 检查与注册被拒绝。
        _raw_git_session_id = flat_query.get("session_id")
        try:
            _session_id = (
                validate_session_id(_raw_git_session_id)
                if _raw_git_session_id
                else f"gitws_{uuid.uuid4().hex[:12]}"
            )
        except InvalidProtocolId as exc:
            logger.warning(
                "[WebChannel] rejected websocket with invalid session_id: reason=%s remote=%s path=/ws/git",
                exc,
                remote,
            )
            await ws.close(code=1008, reason=str(exc))
            return

        registry = getattr(self, "git_watcher_registry", None)
        if registry is None:
            await ws.close(code=1011, reason="git watcher registry not available")
            return

        from agent_gateway.channel_manager.web.git_ws_handler import (
            GitDiffWebSocketHandler,
        )
        handler = GitDiffWebSocketHandler(self, registry)

        connection_user_id, _user_id = self._bound_connection_identity(
            ws, flat_query, remote,
        )
        _app_id = flat_query.get("app_id") or "default"
        _rk = RoutingKey(
            user_id=_user_id,
            channel_id=self.channel_id,
            app_id=_app_id,
            agent_ref=AgentRef(mode="git", id="diff"),
            session_id=_session_id,
        )
        await self.register_ws(ws, _rk)

        logger.info(
            "[WebChannel] ws.connect user_id=%s session_id=%s channel=web remote=%s path=/ws/git%s",
            connection_user_id or "",
            _session_id,
            remote,
            "" if connection_user_id else " uid_empty=yes",
            extra={"session_id": _session_id} if _session_id else {},
        )

        try:
            await handler.handle_connection(ws)
        except WebSocketConnectionClosed as e:
            logger.info(
                "[WebChannel] /ws/git 连接关闭: %s",
                format_ws_diagnostics(
                    {"remote": remote, "path": "/ws/git"},
                    describe_ws_peer(ws),
                    describe_ws_exception(e),
                ),
            )
        except Exception as e:
            logger.warning(
                "[WebChannel] /ws/git 连接异常: %s",
                format_ws_diagnostics(
                    {"remote": remote, "path": "/ws/git"},
                    describe_ws_peer(ws),
                    describe_ws_exception(e),
                ),
            )
        finally:
            await self.unregister_ws(ws)
            try:
                registry.cleanup_ws(ws)
            except Exception as exc:  # noqa: BLE001
                logger.debug(
                    "[WebChannel] /ws/git cleanup_ws failed: %s", exc,
                )
            logger.info(
                "[WebChannel] /ws/git 连接清理完成: remote=%s",
                remote,
            )

    async def _recheck_user_plane(self, ws: Any, bound: Any) -> bool:
        """企业版用户面：转发一条上行消息之前复核会话、组织归属和实例准入。

        通过返回 True；否则关闭连接并返回 False，这条消息不转发。拒绝的关闭码是
        1008；身份中心或 Manager 库不可用不是这条消息违反策略，关闭码用 1011。

        同一连接上同时到达的多条消息共用一次进行中的复核。复核结果不在时间上缓存，
        每一批消息都重新校验，撤销的授权最迟在下一条消息生效。
        """
        pending = getattr(ws, "_user_plane_recheck", None)
        if pending is None or pending.done():
            from agent_gateway.enterprise.user_plane_auth.user_plane_gate import (
                get_user_plane_gate,
            )

            pending = asyncio.ensure_future(get_user_plane_gate().recheck(bound))
            setattr(ws, "_user_plane_recheck", pending)
        # shield：某个消息的处理被取消时，不取消其他消息正在共用的这次复核。
        verdict = await asyncio.shield(pending)
        if verdict.allowed:
            return True
        logger.warning(
            "WebChannel 上行消息复核未通过，关闭连接: code=%s status=%s",
            verdict.code,
            verdict.status,
        )
        await ws.close(
            code=1011 if verdict.status == 503 else 1008,
            reason=verdict.code or "user plane recheck failed",
        )
        return False

    async def _handle_raw_message(self, ws: Any, raw: str, query: dict[str, list[str]]) -> None:
        # 企业版用户面：连接带有握手时认证出的身份时，每条上行消息先复核再转发。
        _bound_plane = getattr(ws, "user_plane_identity", None)
        if _bound_plane is not None and not await self._recheck_user_plane(ws, _bound_plane):
            return
        from agent_gateway.extensions_v2 import filter_gateway_raw_frame

        if isinstance(raw, str):
            size_bytes = len(raw.encode("utf-8", "ignore"))
        elif isinstance(raw, (bytes, bytearray)):
            size_bytes = len(raw)
        else:
            size_bytes = 0
        # FR-01: the default carries no body; only size and peer are exposed.
        frame_gate = await filter_gateway_raw_frame(
            ws,
            size_bytes=size_bytes,
            remote=_format_ws_remote(getattr(ws, "remote_address", None)),
        )
        if frame_gate is not None:
            gate_decision = str(frame_gate.decision or "allow").strip().lower()
            if gate_decision == "drop":
                return
            if gate_decision == "close":
                try:
                    close_code = int(frame_gate.close_code or 1008)
                except (TypeError, ValueError):
                    close_code = 1008
                await ws.close(code=close_code, reason="frame rejected")
                return

        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            await self.send_response(ws, "", ok=False, error="invalid json", code="BAD_REQUEST")
            return

        if not isinstance(data, dict):
            await self.send_response(ws, "", ok=False, error="invalid request", code="BAD_REQUEST")
            return

        req_type = data.get("type")
        req_id = data.get("id")
        method = data.get("method")
        params = data.get("params")

        if req_type != "req" or not isinstance(req_id, str) or not isinstance(method, str):
            await self.send_response(
                ws,
                req_id if isinstance(req_id, str) else "",
                ok=False,
                error="invalid request",
                code="BAD_REQUEST",
            )
            return
        if not isinstance(params, dict):
            params = {}

        from agent_gateway.telemetry import bind_request_trace, bind_request_trace_start, start_request_trace

        operation = None
        started = False
        active = True

        def start(request_id: str, channel: str):
            nonlocal operation, started
            if not active or (request_id, channel) != (req_id, self.channel_id):
                return None
            if not started:
                started = True
                explicit_session = params.get("session_id")
                operation = start_request_trace(
                    req_id, method, channel=self.channel_id, connection_id=str(id(ws)),
                    user_id=self._connection_user_id(ws) or "",
                    session_id=explicit_session if isinstance(explicit_session, str) else "",
                    trace_context=(
                        data.get("trace_context") or _trace_context_from_ws(ws)
                    ),
                )
                if operation is not None and not self._track_request_trace(ws, operation):
                    operation.finish("incomplete", reason="capacity")
                    operation = None
            return operation if operation is not None and not operation.finished else None

        # Preserve early preprocessing observations for the existing paths.
        # Other user requests start when they actually enter E2A dispatch.
        if method in {
            "models.list", "chat.send", "history.get", "chat.interrupt",
            "chat.resume", "chat.user_answer", "chat.swarmflow_reply",
        }:
            start(req_id, self.channel_id)
        with bind_request_trace(operation), bind_request_trace_start(start):
            try:
                await self._handle_request_message(ws, data, query, req_id, method, params)
            except BaseException:
                if operation is not None:
                    operation.finish("incomplete", reason="handler_exception")
                    self._untrack_request_trace(ws, operation)
                raise
            finally:
                active = False
                if operation is not None:
                    if not operation.finished and not operation.accepted:
                        operation.complete("success" if operation.delivery_pending else "incomplete",
                                           reason="" if operation.delivery_pending else "no_response")
                    if operation.finished:
                        self._untrack_request_trace(ws, operation)

    async def _handle_request_message(
        self, ws: Any, data: dict, query: dict[str, list[str]], req_id: str, method: str, params: dict,
    ) -> None:
        # Issue #4876: non-string params.mode / params.agent_id (list / dict / ...)
        # used to flow into AgentRef -> RoutingKey and blow up on hash() inside
        # register_ws. The crash escaped the per-message task, so the client got
        # no res and no event. Reject them up front so a response is guaranteed.
        for _key in ("mode", "agent_id"):
            if _key in params and not isinstance(params[_key], str):
                await self.send_response(
                    ws,
                    req_id,
                    ok=False,
                    error=f"params.{_key} must be a string",
                    code="BAD_REQUEST",
                )
                return

        # 企业版上传门禁与写保护必须在扩展拦截前执行。否则 gateway.request
        # 扩展可通过 consume/local 抢在企业门禁前给出成功应答，绕过管理面策略。
        from agent_gateway.enterprise.capabilities.skill_upload.guard import (
            FINALIZE_METHOD,
            IMPORT_UPLOAD_METHOD,
        )

        if method in {IMPORT_UPLOAD_METHOD, FINALIZE_METHOD}:
            from agent_gateway.channel_manager.web.invoke import (
                enterprise_skill_upload_denial,
            )

            denial = await enterprise_skill_upload_denial(
                method=method,
                params=params,
                request_id=req_id,
                authorization=_ws_authorization(ws),
                cluster_id=_ws_cluster_id(ws) or None,
                agent_template_id=(
                    getattr(ws, "_web_agent_identity", None) or {}
                ).get("agent_template_id"),
            )
            if denial is not None:
                error, code = denial
                logger.warning(
                    "[WebChannel] skill upload denied via ws request_id=%s code=%s",
                    req_id,
                    code,
                )
                await self.send_response(ws, req_id, ok=False, error=error, code=code)
                return

        from agent_gateway.channel_manager.web.invoke import (
            is_enterprise_write_forbidden,
        )

        if is_enterprise_write_forbidden(method):
            await self.send_response(
                ws,
                req_id,
                ok=False,
                error="企业版配置由管理面统一下发",
                code="FORBIDDEN",
            )
            return

        # 扩展运行时先于原生方法分发处理 Gateway 域扩展事件；无 handler 时
        # 原样返回 params，路径与未接入扩展完全一致。request_context.headers
        # 随帧透传，认证类扩展据此判断 authorization 是否存在。
        from agent_gateway.extensions_v2 import intercept_gateway_frame

        request_context = data.get("request_context")
        if request_context is not None and not isinstance(request_context, dict):
            await self.send_response(ws, req_id, ok=False, error="invalid request context", code="BAD_REQUEST")
            return
        await self.ensure_extensions(ws)
        _visited, params = await intercept_gateway_frame(
            ws, req_id, method, params, request_context=request_context
        )
        if _visited:
            return

        # ── V2: session_id 解析 ──
        # 请求自带 session_id（如 chat.send）→ 用它更新 ws 路由注册。
        # 请求未带 session_id（如 memory.compute 心跳、updater.check、config.get
        # 等 ws 层 keepalive / 拉取请求）→ 这类请求与 session 无关，
        # 仅合成一个临时 id 供后续 Message 构造使用，但【不】参与 register_ws，
        # 保留 ws 上一次的真实 RoutingKey，避免把 ws 从其所属 team session 摘除。
        _explicit_session_id = (
            None if method in {"a4p.config.get", "a4p.config.update"} else params.get("session_id")
        )
        has_explicit_session = _explicit_session_id is not None and _explicit_session_id != ""
        try:
            if method in {"chat.send", "chat.resume"} and "group_id" in params:
                group_id = validate_session_id(params["group_id"])
                if has_explicit_session and _explicit_session_id != group_id:
                    raise InvalidProtocolId("group_id and session_id must match")
                _explicit_session_id = group_id
                has_explicit_session = True
            session_id = (
                validate_session_id(_explicit_session_id)
                if has_explicit_session
                else make_session_id()
            )
            if method in SWARMFLOW_CONTROL_METHODS:
                validate_swarmflow_control_params(params)
        except InvalidProtocolId as exc:
            await self.send_response(
                ws,
                req_id,
                ok=False,
                error=str(exc),
                code="BAD_REQUEST",
            )
            return

        # 追踪 ws → 真实 session_id，用于断连清理/日志。
        # 与 register_ws 一致：仅显式 session 入集；临时 id 只供 Message 构造，避免膨胀。
        if has_explicit_session:
            ws_id = id(ws)
            sessions = self._ws_sessions.get(ws_id)
            if sessions is None:
                sessions = set()
                self._ws_sessions[ws_id] = sessions
            sessions.add(session_id)

        if method == "chat.send":
            from agent_gateway.common.request_identity import apply_routing_metadata
            from agent_gateway.telemetry import trace_stage

            try:
                with trace_stage("preprocess.attachments"):
                    params = await self._process_files(
                        params,
                        session_id=session_id,
                        req_id=req_id if isinstance(req_id, str) else "",
                        user_id=self._connection_user_id(ws),
                        metadata=apply_routing_metadata(None, getattr(ws, "_web_routing", None)),
                    )
            except ValueError as exc:
                await self.send_response(ws, req_id, ok=False, error=str(exc), code="BAD_REQUEST")
                return

        # ── V2: 用实际的 session_id / mode / agent_id 更新 ws 注册 ──
        _flat_query = {k: (v[0] if v else "") for k, v in query.items()}
        _mode = params.get("mode", "agent")
        _agent_id = params.get("agent_id", "default")
        _app_id = _flat_query.get("app_id") or "default"
        req_user_id = self._connection_user_id(ws)
        if has_explicit_session and not method.startswith("a4p."):
            _rk = RoutingKey(
                user_id=self._routing_key_user_id(req_user_id, getattr(ws, "remote_address", None)),
                channel_id=self.channel_id,
                app_id=_app_id,
                agent_ref=AgentRef(mode=_mode, id=_agent_id),
                session_id=session_id,
            )
            await self.register_ws(ws, _rk)
        # else: ws 层心跳 / 拉取请求，不更新路由注册，沿用 ws 已有的 RoutingKey。

        # Preserve client top-level is_stream (e.g. command.goal set/resume).
        # chat.send / history.get still become stream in _normalize_gateway_message
        # even when the client omits this field.
        from agent_gateway.common.request_identity import (
            USER_GROUPS_METADATA_KEY,
            build_message_metadata,
            normalize_routing_identity,
        )

        _routing = getattr(ws, "_web_routing", None)
        if not isinstance(_routing, dict):
            _routing = normalize_routing_identity(
                {"user_id": req_user_id} if req_user_id else None,
            )
        # 身份投影统一走 build_message_metadata；这里只提供入口事实与专属键。
        # 登录会话 id 在握手时认出，只用于凭据检索（见 application/inbound.py）。
        # 企业版用户面：把认证得出的组织列表随消息带给 Agent 准入，用于核对组织归属。
        # 与其他身份字段一样取自连接，不取客户端在消息里给出的同名键。
        _plane_groups = getattr(getattr(ws, "user_plane_identity", None), "extensions", None)
        _plane_groups = _plane_groups.get("groups") if isinstance(_plane_groups, dict) else None
        _extra: dict[str, Any] = {
            "query": query,
            "method": method,
            # V2: 注入 ws_id 供 MessageHandler 构造 WebDeliveryTarget(ws_id=真值)。
            "ws_id": getattr(ws, "_jiuwen_ws_id", ""),
        }
        if isinstance(_plane_groups, dict) and _plane_groups:
            _extra[USER_GROUPS_METADATA_KEY] = dict(_plane_groups)
        _meta = build_message_metadata(
            user_id=req_user_id,
            routing=_routing,
            agent_identity=getattr(ws, "_web_agent_identity", None),
            auth_session=getattr(ws, "_jiuwen_auth_session", "") or "",
            # WS 历史基线固定带顶层 user_id（无主体时为 None），保持 E2A 契约不变。
            include_user_id=True,
            extra=_extra,
        )
        user_message = Message(
            id=req_id,
            type="req",
            channel_id=self.channel_id,
            session_id=session_id,
            params=params,
            timestamp=time.time(),
            ok=True,
            # 协议包尚未发布的业务方法在此动态登记，否则 req_method=None 会在
            # 转发门禁（application/inbound.py）处被短路成 METHOD_NOT_FOUND。
            req_method=self._parse_req_method(method),
            mode=self._parse_mode(params.get("mode")),
            is_stream=bool(data.get("is_stream", False)),
            app_id=_app_id,
            agent_ref={"mode": _mode, "id": _agent_id},
            user_id=req_user_id,
            metadata=_meta,
        )

        from agent_gateway.telemetry import attach_message_trace
        attach_message_trace(user_message)

        # HTTP 已经统一走 ``invoke.dispatch_web_request``；WS 此前在内联分发里
        # 重复同一套企业写保护、上传门禁与 handler dispatch 语义，容易出现两
        # 条通道行为漂移。这里复用同一入口，保证错误码、bus/回调与 RPC 感知一致。
        from agent_gateway.channel_manager.web.invoke import dispatch_web_request

        await dispatch_web_request(
            self,
            method=method,
            params=params,
            request_id=req_id,
            outbound=ws,
            session_id=session_id,
            user_message=user_message,
            authorization=_ws_authorization(ws),
            cluster_id=_ws_cluster_id(ws) or None,
        )

    @staticmethod
    def _write_frontend_context_usage(serialized: str) -> None:
        """Append one serialized frontend usage frame from a worker thread."""
        output_path = get_logs_dir() / "agent" / _CONTEXT_USAGE_JSONL_FILENAME
        output_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        serialized_line = f"{serialized}\n"
        serialized_size = len(serialized_line.encode("utf-8"))
        with _CONTEXT_USAGE_FILE_LOCK:
            try:
                current_size = output_path.stat().st_size
            except FileNotFoundError:
                current_size = 0
            if (
                current_size > 0
                and current_size + serialized_size > _CONTEXT_USAGE_MAX_BYTES
            ):
                for index in range(_CONTEXT_USAGE_BACKUP_COUNT - 1, 0, -1):
                    source = output_path.with_name(f"{output_path.name}.{index}")
                    target = output_path.with_name(f"{output_path.name}.{index + 1}")
                    try:
                        source.replace(target)
                    except FileNotFoundError:
                        continue
                output_path.replace(output_path.with_name(f"{output_path.name}.1"))
            output_path.touch(mode=0o600, exist_ok=True)
            output_path.chmod(0o600)
            with output_path.open("a", encoding="utf-8") as output_file:
                output_file.write(serialized_line)

    @staticmethod
    async def _persist_frontend_context_usage(frame: dict[str, Any]) -> None:
        """Append the complete frontend usage frame without blocking the loop."""
        if frame.get("event") != "context.usage":
            return
        try:
            serialized = json.dumps(
                frame,
                ensure_ascii=False,
                separators=(",", ":"),
                default=str,
            )
            await asyncio.to_thread(
                WebChannel._write_frontend_context_usage,
                serialized,
            )
        except (OSError, RuntimeError, TypeError, ValueError):
            # Usage persistence is diagnostic-only and must never block the
            # websocket broadcast.
            logger.warning(
                "[WebChannel][frontend][context.usage] JSONL persist failed",
                exc_info=True,
            )

    async def _broadcast_to(self, frame: dict[str, Any], clients: set[Any]) -> None:
        """向指定 clients 集合广播帧，优先向有空位的连接投递。

        入队 dict，由 writer 统一序列化一次，避免此处预 dumps。
        """
        if not clients:
            return
        # context.usage 是发给前端的完整上下文 Token 使用信息。它同时写入
        # 会话 history；这里额外记录最终发送帧，便于核对前端实际收到的
        # context_window、parts 及兼容别名。
        if frame.get("event") == "context.usage":
            await self._persist_frontend_context_usage(frame)
        await self._deliver_web_frame(frame, clients)

    # ── BaseWsChannel 抽象方法 ──

    def _serialize_frame(
        self,
        msg: Any,
        routing_target: RoutingTarget | None = None,
        *,
        member_names: list[str] | None = None,
    ) -> dict[str, Any]:
        """将 Message 转为 Web 前端帧 dict（由 writer 统一序列化）."""
        event_name = "chat.final"
        if getattr(msg, "event_type", None) is not None:
            event_name = msg.event_type.value
        elif isinstance(getattr(msg, "payload", None), dict):
            et = msg.payload.get("event_type")
            if isinstance(et, str) and et.strip():
                event_name = et.strip()

        payload: dict[str, Any] = {}
        if isinstance(msg.payload, dict):
            payload = {**msg.payload}
            if "session_id" not in payload and getattr(msg, "session_id", None):
                payload["session_id"] = msg.session_id
        elif getattr(msg, "payload", None) is not None:
            payload = {"session_id": getattr(msg, "session_id", None), "content": str(msg.payload)}
        else:
            payload = {"session_id": getattr(msg, "session_id", None), "content": ""}

        payload = self._attach_automation_metadata(payload, msg)

        agent_ref = getattr(msg, "agent_ref", None)
        if agent_ref:
            payload["agent_ref"] = agent_ref if isinstance(agent_ref, dict) else {
                "mode": getattr(agent_ref, "mode", ""),
                "id": getattr(agent_ref, "id", ""),
            }

        frame: dict[str, Any] = {
            "type": "event",
            "event": event_name,
            "payload": payload,
        }
        return frame

    @staticmethod
    def _parse_req_method(method: str) -> ReqMethod | None:
        # 个人版的团队控制面必须保持“未知方法”语义：这些方法不在转发白名单里，
        # 一旦允许动态登记就会被默认透传绕过 edition 门禁。
        if is_dynamic_req_method_denied(method):
            return None
        # 协议包尚未发布的业务方法：运行时补齐枚举成员，避免在
        # _normalize_gateway_message 里被当成 CHAT_SEND 处理。
        return ensure_req_method(method)

    # Public aliases for HTTP dispatch (G.CLS.11).
    parse_req_method = _parse_req_method

    @staticmethod
    def _parse_mode(raw_mode: Any) -> Mode:
        return Mode.from_raw(raw_mode, default=Mode.AGENT_WORK_NORMAL)

    # Public alias for HTTP dispatch (G.CLS.11).
    parse_mode = _parse_mode


def _format_ws_remote(remote: Any) -> str:
    """Format the transport peer for extension input without leaking it elsewhere."""

    if isinstance(remote, (tuple, list)) and len(remote) >= 2:
        return f"{remote[0]}:{remote[1]}"
    return str(remote or "")
