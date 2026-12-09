"""OpenAI 兼容转发 + 故障转移 + SSE 流式透传。

核心策略：
- 非流式请求：完整缓冲响应后再返回 —— 失败可完全无缝切换
- 流式请求：等首字节（first_byte_timeout）确认站点存活后才开始透传；
  首字节之前可切换，首字节之后若卡死/断开只能向客户端补发错误事件
  （SSE 协议下无法中途换站）
- 每站并发信号量限流，超限站点跳过
"""
from __future__ import annotations

import asyncio
import codecs
import json
import math
import time
import weakref
from dataclasses import dataclass

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from .config import GatewayConfig
from .errors import (
    STUCK_MSG,
    UpstreamError,
    classify_error,
    connect_error,
    first_byte_error,
    INVALID_ENCRYPTED_CONTENT,
    timeout_error,
)
from .router import Router, RoutePermit
from .http_cleanup import close_resource, protect_response, CLOSE_TIMEOUT
from .state import Registry, StationState, STATUS_DOWN
from .stats import EventLog
from .wire import ChatStreamToResponsesTranslator, NamespaceMemory, chat_to_responses, prepare_request
from .health import _retry_after_seconds
from .protocols import MESSAGES, GENERATE, STREAM_GENERATE, GEMINI_PATHS, completed_result, inference_url, native_text, error_body
from .providers import MissingOpenCodeSession, inference_headers, request_context
from .wire import UnsupportedWireRequest
from .model_mappings import pending_catalogs, resolve_target_stations, target_groups
from .mapping_wire import (chat_to_responses as mapped_chat_to_responses,
                           ChatStreamToResponsesTranslator as MappedStreamTranslator)

from .juice import response_model, response_text

SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}

MAPPING_DISCOVERY_GRACE = 2.0


@dataclass(frozen=True)
class _RouteChoice:
    station: StationState
    model: str
    mapped: bool = False


class _RetryBudget:
    def __init__(self):
        self.deadline: float | None = None
        self.sent_attempts = 0
        self.breaker_observations: set[str] = set()


class _RequestBody(dict):
    """Keep subscription attempts scoped to one client request, across rounds."""
    def __init__(self, body):
        super().__init__(body)
        self.subscription_attempts = getattr(body, "subscription_attempts", set())
        self.retry_budget = getattr(body, "retry_budget", _RetryBudget())

    def copy(self):
        return _RequestBody(self)


class _MappedBody(_RequestBody):
    """Pin a rule snapshot to one request, including retries and streaming."""
    def __init__(self, body, mapping):
        super().__init__(body)
        self.mapping = mapping

    def copy(self):
        return _MappedBody(self, self.mapping)


async def _shielded_close(resp, registry: Registry) -> None:
    if resp is not None:
        await asyncio.shield(registry.start_cleanup(close_resource(resp)))


class _StreamRouteLease:
    """Idempotently release a committed stream route on every exit path."""

    def __init__(self, registry: Registry, router: Router, st: StationState,
                 route_id: int, resp: httpx.Response, stream_iter, permit: RoutePermit,
                 on_close=None) -> None:
        self.registry = registry
        self.router = router
        self.st = st
        self.route_id = route_id
        self.resp = resp
        self.stream_iter = stream_iter
        self.permit = permit
        self.on_close = on_close
        self.closed = False
        self.pending_read: asyncio.Future | None = None
        self._close_task: asyncio.Task | None = None

    def start_close(self, outcome: str = "cancelled",
                    error: str = "client_stream_closed") -> asyncio.Task:
        """Schedule cleanup on an independent task and return it.

        Cancellation of the calling ASGI task must not abort the upstream
        socket close, so the task is created directly on the loop rather than
        inside the response's (possibly cancelled) task group.
        """
        if self._close_task is None:
            self._close_task = self.registry.start_cleanup(
                self._close_now(outcome, error))
        return self._close_task

    async def _close_now(self, outcome: str, error: str) -> None:
        try:
            pending = self.pending_read
            if pending is not None:
                if not pending.done():
                    pending.cancel()
                try:
                    async with asyncio.timeout(CLOSE_TIMEOUT):
                        await asyncio.gather(pending, return_exceptions=True)
                except TimeoutError:
                    pass
            await close_resource(self.stream_iter)
        finally:
            try:
                await close_resource(self.resp)
            finally:
                self.closed = True
                try:
                    if self.on_close is not None:
                        outcome, error = self.on_close(outcome, error)
                finally:
                    try:
                        self.registry.end_route(self.route_id, outcome, error)
                    finally:
                        self.router.release(self.st, self.permit, outcome, error)

    async def close(self, outcome: str = "cancelled",
                    error: str = "client_stream_closed") -> None:
        task = self.start_close(outcome, error)
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            raise

    def abandon(self, loop: asyncio.AbstractEventLoop) -> None:
        """Best-effort safety net when a response is dropped before ASGI starts it."""
        if self._close_task is not None or loop.is_closed():
            return

        def schedule() -> None:
            if self._close_task is None:
                self._close_task = self.registry.start_cleanup(
                    self._close_now("cancelled", "response_dropped"))

        try:
            loop.call_soon_threadsafe(schedule)
        except RuntimeError:
            pass


class _LeasedStreamingResponse(StreamingResponse):
    """Release the route even if ASGI send fails before/after yielding a chunk."""

    def __init__(self, *args, lease, **kwargs):
        super().__init__(*args, **kwargs)
        self.lease = lease

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            await self.lease.close()


def _error_response(status: int, message: str, err_type: str = "upstream_error", *, code=None) -> JSONResponse:
    """OpenAI 兼容的错误响应格式。"""
    return JSONResponse(
        status_code=status,
        content={"error": {"message": message, "type": err_type, "param": None, "code": status if code is None else code}},
    )


def _encrypted_history_response(err: UpstreamError, attempts: int) -> Response:
    return _annotate_attempts(_error_response(400, err.message, "invalid_request_error", code=err.code), attempts)


def _error_sse(message: str, path="") -> bytes:
    """SSE 流中途出错的回补事件。"""
    obj = error_body(502, message, path)
    prefix = "event: error\n" if path == MESSAGES else ""
    return f"{prefix}data: {json.dumps(obj, ensure_ascii=False)}\n\n".encode("utf-8")


def _all_failed_message(attempts: list[str]) -> str:
    """Build a useful error when routing found no eligible station."""
    if not attempts:
        return "本轮没有可用中转站"
    return f"所有 {len(attempts)} 个中转站均失败: " + " | ".join(attempts)


def _annotate_attempts(response: Response, attempts: int) -> Response:
    """Attach internal routing metadata without exposing it as an HTTP header."""
    response._zg_attempts = max(0, int(attempts))  # type: ignore[attr-defined]
    return response


def _response_error_message(response: Response) -> str:
    try:
        payload = json.loads(response.body.decode("utf-8", errors="replace"))
        error = payload.get("error") if isinstance(payload, dict) else None
        if isinstance(error, dict) and error.get("message"):
            return str(error["message"])
    except (AttributeError, UnicodeDecodeError, json.JSONDecodeError):
        pass
    return "中转站请求失败"


# 参数类错误关键词：不同中转站对同一模型的参数支持不一致（如 reasoning effort），
# 命中时网关可剥离对应参数降级重试，保证跨站兼容
PARAM_ERROR_KEYWORDS = ("invalid value", "unsupported", "not supported",
                        "reasoning", "effort", "参数", "不支持")


def _is_param_error(result) -> bool:
    """判断 400 响应是否为参数类错误（模型参数不被该站支持）。"""
    try:
        body = json.loads(result.body.decode("utf-8", errors="replace"))
    except (json.JSONDecodeError, AttributeError, UnicodeDecodeError):
        return False
    err = body.get("error") if isinstance(body, dict) else None
    if not isinstance(err, dict) or err.get("code") == INVALID_ENCRYPTED_CONTENT:
        return False
    msg = str(err.get("message", "")).lower()
    return any(k in msg for k in PARAM_ERROR_KEYWORDS)


def _strip_reasoning(body: dict):
    """剥离 reasoning 字段降级重试；无该字段返回 None（不降级）。"""
    if "reasoning" in body:
        degraded = body.copy()
        degraded.pop("reasoning", None)
        return degraded
    return None


def _build_headers(st: StationState, client_headers=None, path=None) -> dict:
    return inference_headers(st.cfg, client_headers, path=path)


def _chunk_has_content(chunk: bytes) -> bool:
    """判断块内是否包含首个内容 token（chat delta.content / responses output_text.delta）。"""
    text = chunk.decode("utf-8", errors="replace")
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            obj = json.loads(payload)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        if obj.get("error") or obj.get("type") == "error" or obj.get("code") == INVALID_ENCRYPTED_CONTENT:
            return True
        if obj.get("type") == "content_block_delta":
            delta = obj.get("delta") or {}
            if isinstance(delta, dict) and (delta.get("text") or delta.get("partial_json") or delta.get("thinking")):
                return True
        block = obj.get("content_block")
        if obj.get("type") == "content_block_start" and isinstance(block, dict) and block.get("type") in ("tool_use", "server_tool_use"):
            return True
        candidates = obj.get("candidates")
        if isinstance(candidates, list):
            for candidate in candidates:
                if isinstance(candidate, dict):
                    content = candidate.get("content")
                    if candidate.get("finishReason") or isinstance(content, dict) and content.get("parts"):
                        return True
        # responses 流式事件
        if obj.get("type") == "response.output_text.delta":
            return True
        if obj.get("type") == "response.output_text.done":
            return True
        if obj.get("type") in ("response.reasoning_summary_text.delta", "response.reasoning_text.delta",
                               "response.refusal.delta") and obj.get("delta"):
            return True
        if obj.get("type") in {"response.function_call_arguments.delta", "response.function_call_arguments.done",
                               "response.custom_tool_call_input.delta", "response.custom_tool_call_input.done",
                               "response.completed", "response.failed", "response.incomplete"}:
            return True
        item = obj.get("item")
        if (obj.get("type") in {"response.output_item.added", "response.output_item.done"}
                and isinstance(item, dict) and item.get("type") in {"function_call", "custom_tool_call", "tool_search_call"}):
            return True
        # Chat, reasoning-capable relays and legacy Completions can start with different output fields.
        choices = obj.get("choices")
        if isinstance(choices, list):
            for choice in choices:
                if not isinstance(choice, dict):
                    continue
                if choice.get("text") or choice.get("finish_reason"):
                    return True
                delta = choice.get("delta")
                if isinstance(delta, dict) and any(delta.get(field) for field in
                        ("content", "refusal", "reasoning_content", "reasoning", "tool_calls", "function_call")):
                    return True
    return False


def stream_text(chunk: bytes) -> str:
    """从 SSE 首个内容块提取文本（delta.content / output_text.delta）。"""
    text = chunk.decode("utf-8", errors="replace")
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            obj = json.loads(payload)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        native = native_text(obj)
        if native:
            return native
        if obj.get("type") == "content_block_delta":
            return obj.get("delta", {}).get("text", "")
        for choice in obj.get("choices", []) or []:
            if isinstance(choice, dict):
                delta = choice.get("delta")
                if isinstance(delta, dict) and isinstance(delta.get("content"), str):
                    return delta["content"]
        if obj.get("type") == "response.output_text.delta":
            return str(obj.get("delta", ""))
    return ""


def _response_error_payload(chunk: bytes) -> bytes | None:
    """Return the actual error object, whether wrapped in SSE or sent as JSON."""
    if chunk.lstrip().startswith((b":", b"event:", b"data:", b"id:", b"retry:")):
        for line in chunk.splitlines():
            if line.startswith(b"data:") and (payload := line[5:].strip()).startswith(b"{"):
                if _response_error_payload(payload) is not None:
                    return payload
        return None
    if not chunk.lstrip().startswith(b"{"):
        return None
    try:
        obj = json.loads(chunk)
    except (ValueError, UnicodeDecodeError):
        return None
    resp = obj.get("response")
    if (obj.get("error") is not None or obj.get("type") == "error" or obj.get("code") == INVALID_ENCRYPTED_CONTENT
            or isinstance(resp, dict) and resp.get("error") is not None):
        return chunk
    return None


def _usage_int(value) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return max(0, int(value))


def _first_usage_int(*values) -> int | None:
    for value in values:
        parsed = _usage_int(value)
        if parsed is not None:
            return parsed
    return None


def _usage_tokens(usage) -> int | None:
    if not isinstance(usage, dict):
        return None
    total = _usage_int(usage.get("total_tokens"))
    if total is not None:
        return total
    # Responses API also exposes input_tokens + output_tokens.
    input_tokens = _usage_int(usage.get("input_tokens"))
    output_tokens = _usage_int(usage.get("output_tokens"))
    if input_tokens is not None and output_tokens is not None:
        return input_tokens + output_tokens
    return None


class UsageBreakdown:
    """Normalized usage from chat/completions or Responses API."""

    __slots__ = ("tokens", "input_tokens", "output_tokens",
                 "cache_read", "cache_write")

    def __init__(self, tokens: int | None = None,
                 input_tokens: int | None = None,
                 output_tokens: int | None = None,
                 cache_read: int | None = None,
                 cache_write: int | None = None) -> None:
        self.tokens = tokens
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens
        self.cache_read = cache_read
        self.cache_write = cache_write

    def as_kwargs(self) -> dict[str, int | None]:
        return {
            "tokens": self.tokens,
            "input_tokens": self.input_tokens,
            "cache_read": self.cache_read,
            "cache_write": self.cache_write,
        }


def _parse_usage(usage) -> UsageBreakdown | None:
    if not isinstance(usage, dict):
        return None
    tokens = _usage_tokens(usage)
    input_tokens = _first_usage_int(
        usage.get("prompt_tokens"), usage.get("input_tokens"))
    output_tokens = _first_usage_int(
        usage.get("completion_tokens"), usage.get("output_tokens"))
    details = usage.get("prompt_tokens_details")
    if not isinstance(details, dict):
        details = usage.get("input_tokens_details")
    if not isinstance(details, dict):
        details = {}
    cache_read = _first_usage_int(
        usage.get("cache_read_input_tokens"),
        usage.get("cached_tokens"),
        details.get("cached_tokens"),
        details.get("cache_read_tokens"),
        usage.get("prompt_cache_hit_tokens"),
    )
    cache_write = _first_usage_int(
        usage.get("cache_creation_input_tokens"),
        usage.get("cache_write_input_tokens"),
        details.get("cache_creation_tokens"),
        details.get("cache_write_tokens"),
    )
    if (tokens is None and input_tokens is None and output_tokens is None
            and cache_read is None and cache_write is None):
        return None
    return UsageBreakdown(
        tokens=tokens, input_tokens=input_tokens, output_tokens=output_tokens,
        cache_read=cache_read, cache_write=cache_write,
    )


def _usage_from_payload(obj) -> UsageBreakdown | None:
    if isinstance(obj, list):
        return next((usage for item in reversed(obj) if (usage := _usage_from_payload(item)) is not None), None)
    if not isinstance(obj, dict):
        return None
    if isinstance(obj.get("usageMetadata"), dict):
        meta = obj["usageMetadata"]
        inp = _first_usage_int(meta.get("promptTokenCount"))
        out = _first_usage_int(meta.get("candidatesTokenCount"))
        thoughts = _first_usage_int(meta.get("thoughtsTokenCount"))
        if thoughts is not None:
            out = (out or 0) + thoughts
        return UsageBreakdown(tokens=_first_usage_int(meta.get("totalTokenCount")),
                              input_tokens=inp, output_tokens=out,
                              cache_read=_first_usage_int(meta.get("cachedContentTokenCount")))
    if obj.get("type") == "message_start":
        obj = obj.get("message") or {}
    if obj.get("type") in ("message", "message_delta") and isinstance(obj.get("usage"), dict):
        raw = obj["usage"]
        usage = _parse_usage(raw)
        if usage is not None:
            # Anthropic input_tokens excludes both cache reads and cache writes.
            if usage.input_tokens is not None:
                usage.input_tokens += (usage.cache_read or 0) + (usage.cache_write or 0)
            usage.tokens = (usage.input_tokens + usage.output_tokens
                            if usage.input_tokens is not None and usage.output_tokens is not None else None)
        return usage
    usage = obj.get("usage")
    response = obj.get("response")
    if not isinstance(usage, dict) and isinstance(response, dict):
        usage = response.get("usage")
    return _parse_usage(usage)


def _extract_usage(content: bytes) -> UsageBreakdown | None:
    """从完整响应体提取 usage（含缓存命中字段）。"""
    try:
        obj = json.loads(content.decode("utf-8", errors="replace"))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    return _usage_from_payload(obj)


def _extract_tokens(content: bytes) -> int | None:
    """从完整响应体中提取 usage.total_tokens（chat/completions/embeddings/responses 兼容）。"""
    usage = _extract_usage(content)
    return None if usage is None else usage.tokens


def _usage_from_sse_data(payload: str) -> UsageBreakdown | None:
    payload = payload.strip()
    if not payload or payload == "[DONE]":
        return None
    try:
        obj = json.loads(payload)
    except json.JSONDecodeError:
        return None
    return _usage_from_payload(obj)


def _tokens_from_sse_data(payload: str) -> int | None:
    usage = _usage_from_sse_data(payload)
    return None if usage is None else usage.tokens


class _StreamUsageParser:
    """Incrementally parse complete SSE events across arbitrary network chunks."""

    def __init__(self) -> None:
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._buffer = ""
        self._data_lines: list[str] = []
        self.last: UsageBreakdown | None = None
        self.error = ""
        self.error_payload = None
        self._anthropic_usage: dict = {}
        self.messages_finished = False
        self.responses_finished = False
        self.responses_terminal = False
        self.chat_finished = False
        self.chat_choices: set[int] = set()
        self.finished_choices: set[int] = set()
        self.gemini_candidates: set[int] = set()
        self.gemini_finished: set[int] = set()

    def _finish_event(self) -> int | None:
        if not self._data_lines:
            return None
        payload = "\n".join(self._data_lines)
        self._data_lines.clear()
        if payload.strip() == '[DONE]':
            self.chat_finished = True
            return None
        try:
            obj = json.loads(payload)
        except (ValueError, TypeError):
            obj = {}
        if isinstance(obj, dict):
            response = obj.get('response') or {}
            response = response if isinstance(response, dict) else {}
            err = obj.get('error') or response.get('error')
            if not err and (obj.get('type') == 'error' or obj.get('code') == INVALID_ENCRYPTED_CONTENT):
                err = obj
            incomplete = response.get('incomplete_details') or {}
            expected_stop = (isinstance(incomplete, dict)
                             and incomplete.get('reason') in ('max_output_tokens', 'content_filter'))
            if not err and (obj.get('type') == 'response.failed'
                            or obj.get('type') == 'response.incomplete' and not expected_stop):
                err = {'message': '上游响应未完整完成'}
            if err:
                self.error = str(err.get("message", "上游流式错误") if isinstance(err, dict) else err)[:500]
                self.error_payload = json.dumps({'error': err, 'code': obj.get('code')}).encode()
        if isinstance(obj, dict):
            kind = obj.get("type")
            if kind == "message_stop":
                self.messages_finished = True
            if kind == "response.completed":
                self.responses_finished = True
            if kind in ("response.completed", "response.failed", "response.incomplete"):
                self.responses_terminal = True
            for position, choice in enumerate(obj.get("choices") or []):
                if isinstance(choice, dict):
                    index = choice.get("index", position)
                    if isinstance(index, int):
                        self.chat_choices.add(index)
                        if choice.get("finish_reason"):
                            self.finished_choices.add(index)
            for position, candidate in enumerate(obj.get("candidates") or []):
                if not isinstance(candidate, dict):
                    continue
                index = candidate.get("index", position)
                if not isinstance(index, int):
                    continue
                self.gemini_candidates.add(index)
                if candidate.get("finishReason"):
                    self.gemini_finished.add(index)
            if kind in ("message_start", "message_delta"):
                source = (obj.get("message") or {}) if kind == "message_start" else obj
                raw = source.get("usage")
                if isinstance(raw, dict):
                    self._anthropic_usage.update({key: value for key, value in raw.items() if value is not None})
                # Merge cumulative raw fields before adding cached input tokens.
                usage = _usage_from_payload({"type": "message", "usage": self._anthropic_usage})
            else:
                usage = _usage_from_payload(obj)
        else:
            usage = _usage_from_payload(obj)
        if usage is None:
            return None
        self.last = usage
        return usage.tokens

    def terminal(self, path: str) -> bool:
        """Recognize protocol completion without waiting for transport EOF.

        Gemini can send usage after candidate finish reasons, so its stream
        still needs EOF. Chat finish_reason likewise precedes the usage chunk;
        only [DONE] is terminal there.
        """
        if self.error:
            return True
        if path == '/responses':
            return self.responses_terminal
        if path == MESSAGES:
            return self.messages_finished
        return path not in GEMINI_PATHS and self.chat_finished

    def completed_result(self, path: str) -> bool:
        if self.error:
            return False
        if path == "/responses":
            return self.responses_terminal
        if path == MESSAGES:
            return self.messages_finished
        if path in GEMINI_PATHS:
            return bool(self.gemini_candidates) and self.gemini_candidates <= self.gemini_finished
        return bool(self.chat_choices) and (self.chat_finished or self.chat_choices <= self.finished_choices)

    def _consume_line(self, line: str) -> int | None:
        if line.endswith("\r"):
            line = line[:-1]
        if not line:
            return self._finish_event()
        if line.startswith(":"):
            return None
        field, separator, value = line.partition(":")
        if separator and value.startswith(" "):
            value = value[1:]
        if field == "data":
            self._data_lines.append(value if separator else "")
        return None

    def feed(self, chunk: bytes) -> int | None:
        """Consume bytes and return the last usage value from completed events."""
        self._buffer += self._decoder.decode(chunk, final=False)
        result = None
        while "\n" in self._buffer:
            line, self._buffer = self._buffer.split("\n", 1)
            tokens = self._consume_line(line)
            if tokens is not None:
                result = tokens
        return result

    def finish(self) -> int | None:
        """Flush decoder and a final event even when the stream omitted a blank line."""
        self._buffer += self._decoder.decode(b"", final=True)
        result = None
        if self._buffer:
            tokens = self._consume_line(self._buffer)
            self._buffer = ""
            if tokens is not None:
                result = tokens
        tokens = self._finish_event()
        if tokens is not None:
            result = tokens
        return result


class _NamespaceStreamScanner(_StreamUsageParser):
    """Learn tool namespaces from complete SSE frames without changing bytes."""
    def __init__(self, memory):
        super().__init__()
        self.memory = memory

    def _finish_event(self):
        payload = '\n'.join(self._data_lines)
        self._data_lines.clear()
        try:
            self.memory.remember_sse(json.loads(payload))
        except (ValueError, TypeError):
            pass
        return None

    def feed(self, chunk):
        super().feed(chunk)
        if len(self._buffer) + sum(map(len, self._data_lines)) > 2 * 1024 * 1024:
            self._buffer = ''
            self._data_lines.clear()


def _extract_stream_tokens(chunk: bytes) -> int | None:
    """Compatibility helper for a complete SSE byte sequence."""
    parser = _StreamUsageParser()
    result = parser.feed(chunk)
    tail = parser.finish()
    return tail if tail is not None else result


async def _read_first(resp: httpx.Response, timeout: float):
    """取首个数据块（首字节）。返回 (stream_iter, first_bytes)。"""
    stream_iter = resp.aiter_bytes()
    try:
        first = await asyncio.wait_for(stream_iter.__anext__(), timeout=timeout)
    except StopAsyncIteration:
        first = b""  # 空流
    except BaseException:
        await stream_iter.aclose()
        raise
    return stream_iter, first


async def _read_until_content(stream_iter, timeout: float):
    """Buffer pre-content frames once, within the first-content deadline."""
    buffered: list[bytes] = []
    scan = bytearray()
    buffered_size = 0
    async with asyncio.timeout(timeout):
        async for chunk in stream_iter:
            buffered.append(chunk)
            buffered_size += len(chunk)
            scan.extend(chunk)
            if _chunk_has_content(bytes(scan)):
                return buffered, True
            if buffered_size > 2_000_000:
                raise httpx.RemoteProtocolError("上游首个内容事件前的缓冲超过大小限制")
            # A fragmented event needs its preceding bytes on the next read.
            boundary = scan.rfind(b"\n\n")
            if boundary >= 0:
                del scan[:boundary + 2]
    return buffered, False


class OpenAIProxy:
    def __init__(self, registry: Registry, gateway: GatewayConfig, eventlog: EventLog,
                 notifier=None):
        self.registry = registry
        self.gateway = gateway
        self.eventlog = eventlog
        self.notifier = notifier
        self.router = Router(registry, gateway)
        self.namespace_memory = NamespaceMemory()
        self.api = APIRouter(prefix="/v1")
        self.api.add_api_route("/chat/completions", self.chat_completions, methods=["POST"])
        self.api.add_api_route("/completions", self.completions, methods=["POST"])
        self.api.add_api_route("/embeddings", self.embeddings, methods=["POST"])
        self.api.add_api_route("/responses", self.responses, methods=["POST"])
        self.api.add_api_route("/models", self.list_models, methods=["GET"])
        self.api.add_api_route("/messages", self.messages, methods=["POST"])
        self.google_api = APIRouter(prefix="/v1beta")
        self.google_api.add_api_route("/models", self.google_models, methods=["GET"])
        for api in (self.api, self.google_api):
            api.add_api_route("/models/{model}:generateContent", self.generate_content, methods=["POST"])
            api.add_api_route("/models/{model}:streamGenerateContent", self.stream_generate_content, methods=["POST"])

    async def _native_dispatch(self, request, path, model=None):
        result = await self._dispatch(request, path, model_override=model)
        if isinstance(result, JSONResponse) and result.status_code >= 400:
            payload = json.loads(result.body)
            message = (payload.get("error") or {}).get("message", "请求失败")
            response = JSONResponse(status_code=result.status_code, content=error_body(result.status_code, message, path))
            if "retry-after" in result.headers:
                response.headers["Retry-After"] = result.headers["retry-after"]
            return response
        return result

    async def messages(self, request: Request):
        return await self._native_dispatch(request, MESSAGES)

    async def generate_content(self, model: str, request: Request):
        return await self._native_dispatch(request, GENERATE, model)

    async def stream_generate_content(self, model: str, request: Request):
        alt = request.query_params.get("alt", "json")
        if alt not in ("json", "sse"):
            return JSONResponse(status_code=400, content=error_body(400, "alt 必须为 sse 或 json", GENERATE))
        path = STREAM_GENERATE + ("?alt=sse" if alt == "sse" else "")
        return await self._native_dispatch(request, path, model)

    async def google_models(self):
        models = sorted({model for st in self.registry.states.values()
                         for model in st.effective_models if st.supports_model(model, GENERATE)})
        return {"models": [{"name": "models/" + model, "displayName": model,
                             "supportedGenerationMethods": ["generateContent", "streamGenerateContent"]}
                            for model in models]}

    def _has_retryable_station(self, model: str, path: str | None = None) -> bool:
        """Whether a configured station may become routeable again.

        ``Router.pick`` intentionally filters stations that are cooling down,
        rate-limited, or otherwise unhealthy.  An empty result therefore does
        not necessarily mean that the model is unsupported: it can also mean
        that every eligible station is temporarily unavailable.  Keep quota
        exhausted and explicitly disabled stations out of this check. Native
        subscription recovery is eligible only after its waiting period.
        """
        for st in self.registry.states.values():
            if not self._station_retryable(st):
                continue
            if (self._station_matches_model(st, model, path)
                    or self._model_discovery_unresolved(st)):
                return True
        return False

    def _station_retryable(self, st: StationState) -> bool:
        return st.enabled and (not st.quota_exhausted
                               or st.native_usage_limited and self.registry.is_routeable(st))

    def _native_usage_wait_response(self, stations) -> JSONResponse | None:
        """A known usage wait is a 429, not an invalid model or retry loop."""
        limited = [st for st in stations if st.enabled and st.native_usage_limited]
        if not limited:
            return None
        now = time.time()
        waits = []
        for st in limited:
            # Reconcile fresh official metadata before returning the wait.
            self.registry.is_routeable(st, now)
            until = max(st.quota_resume_at, st.rate_limit_until,
                        st.recovery_attempt_at + max(1.0, self.gateway.cool_down))
            if st.status == STATUS_DOWN:
                until = max(until, st.breaker_until(self.gateway))
            waits.append(max(1, math.ceil(until - now)))
        response = _error_response(
            429, "匹配渠道受上游用量限制，正在等待恢复或验证；请按 Retry-After 稍后重试",
            "rate_limit_error")
        response.headers["Retry-After"] = str(min(waits))
        return response

    @staticmethod
    def _station_matches_model(st: StationState, model: str, path: str | None = None) -> bool:
        return st.supports_model(model, path)

    @staticmethod
    def _model_discovery_unresolved(st: StationState) -> bool:
        """Model discovery has not produced a trustworthy list yet."""
        return (
            st.cfg.probe_models
            and not st.probed_models
            and st.last_probe_ok is not True
        )

    def _routing_precondition_error(self, model: str, path: str | None = None) -> JSONResponse | None:
        """Classify deterministic no-route states before starting a round."""
        matching = [
            st for st in self.registry.states.values()
            if self._station_matches_model(st, model, path)
        ]
        if any(self._station_retryable(st) for st in matching):
            return None

        # Immediately after startup, probed model lists are empty while the
        # health monitor is fetching them.  Keep the original request waiting
        # instead of misclassifying a discoverable model as invalid.
        if any(
            st.enabled
            and not st.quota_exhausted
            and self._model_discovery_unresolved(st)
            for st in self.registry.states.values()
        ):
            return None

        waiting = self._native_usage_wait_response(matching)
        if waiting is not None:
            return waiting
        if matching:
            return _error_response(
                422,
                "该模型对应的中转站均已停用，或需要先重置配额状态",
                "invalid_request_error",
            )
        return _error_response(
            400,
            f"模型 {model} 没有支持 {path or '当前协议'} 的站点，请检查模型目录与路由范围",
            "invalid_request_error",
        )

    def _mapping_matching_states(self, mapping, model, path):
        names = resolve_target_stations(self.registry.states, mapping, path)
        return [st for name, st in self.registry.states.items()
                if name in names or st.supports_model(model, path)]

    def _admission_summary(self, model, path, mapping):
        stations = (self._mapping_matching_states(mapping, model, path) if mapping else
                    [st for st in self.registry.states.values() if st.supports_model(model, path)])
        reasons = []
        waits = []
        for st in stations:
            if not st.enabled:
                continue
            reason = self.router.unavailable_reason(st)
            if not reason:
                return "", 0
            if reason == "站点正在熔断冷却":
                cause = f"HTTP {st.breaker_status_code}" if st.breaker_status_code else "连接或读取失败"
                reason += f"（{cause}）"
            reasons.append(f"[{st.cfg.name}] {reason}")
            origin = self.registry.ensure_origin_limiter(st)
            until = max(st.breaker_until(self.gateway), st.rate_limit_until, st.quota_resume_at,
                        origin.cooldown_until if origin.covers(st) else 0)
            if st.status == STATUS_DOWN or st.native_usage_limited:
                until = max(until, st.recovery_attempt_at + max(1.0, self.gateway.cool_down))
            waits.append(max(0, math.ceil(until - time.time())))
        return " | ".join(reasons[:12]), min(waits, default=0)

    def _round_failure(self, model, path, mapping, attempts, skipped, sent_attempts):
        wait = 0
        detail = " | ".join(skipped)
        if not sent_attempts:
            blocked, wait = self._admission_summary(model, path, mapping)
            detail = blocked or detail
        message = _all_failed_message(attempts)
        response = _error_response(502, message + ("；跳过: " + detail if detail else ""))
        if wait:
            response.headers["Retry-After"] = str(wait)
        return _annotate_attempts(response, sent_attempts)

    def _mapping_precondition_error(self, mapping, model, path):
        matching = self._mapping_matching_states(mapping, model, path)
        if any(self._station_retryable(st) for st in matching):
            return None
        waiting = self._native_usage_wait_response(matching)
        if waiting is not None:
            return waiting
        if pending_catalogs(self.registry.states, path):
            response = _error_response(503, '模型目录尚未就绪，请稍后重试', 'server_error')
            response.headers['Retry-After'] = '2'
            return response
        return _error_response(422, '映射目标模型与请求模型均无可用渠道；请检查当前账号的映射、渠道状态与模型目录',
                               'invalid_request_error')

    async def _wait_for_mapping_catalog(self, request, body, mapping, path):
        """Give startup discovery one bounded grace period, never trigger probes."""
        until = time.monotonic() + MAPPING_DISCOVERY_GRACE
        if body.retry_budget.deadline is not None:
            until = min(until, body.retry_budget.deadline)
        while pending_catalogs(self.registry.states, path):
            targets = resolve_target_stations(self.registry.states, mapping, path)
            if any(not self.router.unavailable_reason(self.registry.states[name]) for name in targets):
                break
            remaining = until - time.monotonic()
            if remaining <= 0:
                break
            if not await self._wait_for_retry(request, min(.1, remaining)):
                return False
        return True

    def _route_choices(self, model, path, stream, mapping=None):
        """Model order first, health-ranked stations within each model, source last."""
        if mapping is None:
            return [_RouteChoice(st, model) for st in self.router.pick(model, path, stream=stream)]
        choices, seen = [], set()
        for actual, targets in target_groups(self.registry.states, mapping, path):
            if not targets:
                continue
            for st in self.router.pick(model, path, stream=stream, targets=targets):
                # Protect against stale/removed candidates during live edits.
                if st.cfg.name in targets and (st.cfg.name, actual) not in seen:
                    choices.append(_RouteChoice(st, actual, True))
                    seen.add((st.cfg.name, actual))
        for st in self.router.pick(model, path, stream=stream):
            if (st.cfg.name, model) not in seen:
                choices.append(_RouteChoice(st, model))
        return choices

    def _mapping_retryable(self, mapping, model, path):
        return any(self._station_retryable(st)
                   for st in self._mapping_matching_states(mapping, model, path))

    def _round_delay(self, round_index: int) -> float:
        """Return a capped exponential delay before the next retry round."""
        base = self.gateway.round_backoff
        if base <= 0:
            return 0.0
        cap = self.gateway.max_round_backoff
        if cap <= base:
            return cap
        cap_round = math.ceil(math.log2(cap / base))
        if round_index >= cap_round:
            return cap
        return base * (2 ** round_index)

    async def _wait_for_retry(self, request: Request, delay: float) -> bool:
        """Wait in short slices so a disconnected client stops retries promptly."""
        deadline = time.monotonic() + delay
        while True:
            if await request.is_disconnected():
                return False
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return True
            await asyncio.sleep(min(remaining, 0.1))

    def _retry_timeout_response(self, limit: float, model, path, mapping) -> JSONResponse:
        detail, wait = self._admission_summary(model, path, mapping)
        message = f"重试总时限 {limit:g} 秒已到期"
        response = _error_response(502, f"{message}。{detail}" if detail else message)
        if wait:
            response.headers["Retry-After"] = str(wait)
        return response

    @staticmethod
    def _client_disconnected_response() -> JSONResponse:
        return _error_response(499, "客户端已断开，已停止后台重试")

    def _terminal_failure(self, model: str, response: JSONResponse,
                          attempts: int, client_ip: str | None = None) -> JSONResponse:
        """Record one client-visible failure, regardless of internal rounds."""
        if getattr(response, "_zg_failure_recorded", False):
            return response
        self.eventlog.add(
            "-",
            model,
            False,
            0,
            _response_error_message(response),
            attempts=attempts,
            client_ip=client_ip,
        )
        response._zg_failure_recorded = True  # type: ignore[attr-defined]
        return response

    # ------------------------------------------------------------------
    # 入口端点
    # ------------------------------------------------------------------
    async def chat_completions(self, request: Request):
        return await self._dispatch(request, "/chat/completions")

    async def completions(self, request: Request):
        return await self._dispatch(request, "/completions")

    async def embeddings(self, request: Request):
        return await self._dispatch(request, "/embeddings")

    async def responses(self, request: Request):
        """Responses API（Codex/OpenAI 新版客户端使用），透传 + 故障切换。"""
        return await self._dispatch(request, "/responses")

    async def _dispatch(self, request: Request, path: str, model_override: str | None = None):
        peer = getattr(request, 'client', None)
        client_ip = peer.host if peer else None
        client_headers = request_context(getattr(request, 'headers', None))

        def failure(model, response, attempts):
            return self._terminal_failure(model, response, attempts, client_ip)

        try:
            body = await request.json()
        except Exception:
            return _error_response(400, "请求体不是合法的 JSON", "invalid_request_error")
        if not isinstance(body, dict):
            return _error_response(400, "请求体必须是 JSON 对象", "invalid_request_error")
        if model_override is not None:
            if (not model_override or any(ch in model_override for ch in "/\\?#%")
                    or model_override in (".", "..")):
                return _error_response(400, "Gemini 模型 ID 无效", "invalid_request_error")
            body["model"] = model_override
        model = body.get("model")
        if not isinstance(model, str) or not model.strip():
            return _error_response(400, "model 必须是非空字符串", "invalid_request_error")
        body = _RequestBody(body)
        if path == '/responses':
            self.namespace_memory.restore(body)
        try:
            mapping = self.registry.model_mappings.match(model, client_ip, path)
        except ValueError as exc:
            return failure(model, _error_response(503, str(exc)), 0)
        if mapping is not None:
            body = _MappedBody(body, mapping)

        stream = path != "/embeddings" and body.get("stream")
        if path in GEMINI_PATHS:
            stream = path.endswith("?alt=sse")
        max_retry_seconds = self.gateway.max_retry_seconds
        deadline = (time.monotonic() + max_retry_seconds) if max_retry_seconds else None
        body.retry_budget.deadline = deadline
        if mapping is not None and not await self._wait_for_mapping_catalog(request, body, mapping, path):
            return self._client_disconnected_response()
        round_index = 0
        total_attempts = 0
        # 仅瞬时失败继续下一轮；确定性错误立即返回。所有客户端均按
        # 网关显式重试配置执行，不再根据其私有重试头缩减重试预算。
        while self.gateway.max_rounds == 0 or round_index < self.gateway.max_rounds:
            if await request.is_disconnected():
                return self._client_disconnected_response()
            if mapping is not None:
                precondition_error = self._mapping_precondition_error(mapping, model, path)
            else:
                precondition_error = self._routing_precondition_error(model, path)
            if precondition_error is not None:
                return failure(model, precondition_error, total_attempts)
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and remaining <= 0:
                return failure(
                    model, self._retry_timeout_response(max_retry_seconds, model, path, mapping), total_attempts)
            try:
                forward = (self._forward_stream(path, body, model, client_ip, client_headers,
                                                mapping=mapping) if stream
                           else self._forward_json(path, body, model, client_ip, client_headers,
                                                   mapping=mapping))
                if remaining is None:
                    result, has_transient = await forward
                else:
                    result, has_transient = await asyncio.wait_for(forward, remaining)
            except asyncio.TimeoutError:
                return failure(
                    model, self._retry_timeout_response(max_retry_seconds, model, path, mapping),
                    max(total_attempts, body.retry_budget.sent_attempts))
            total_attempts = max(total_attempts + getattr(result, "_zg_attempts", 0), body.retry_budget.sent_attempts)
            if result.status_code == 502:
                # A trial may just have renewed the usage wait, or another
                # real request may have acquired the single recovery permit.
                if mapping is not None:
                    blocked = self._mapping_precondition_error(mapping, model, path)
                else:
                    blocked = self._routing_precondition_error(model, path)
                if blocked is not None and blocked.status_code == 429:
                    return failure(model, blocked, total_attempts)
            if getattr(result, "status_code", 0) != 502:
                # 参数类 400（如 reasoning effort 不被该站支持）：剥离参数降级重试一次
                if result.status_code == 400 and not body.subscription_attempts and _is_param_error(result):
                    degraded = _strip_reasoning(body)
                    if degraded is not None:
                        try:
                            remaining = None if deadline is None else deadline - time.monotonic()
                            if remaining is not None and remaining <= 0:
                                return failure(
                                    model,
                                    self._retry_timeout_response(max_retry_seconds, model, path, mapping),
                                    total_attempts,
                                )
                            forward = self._forward_json(path, degraded, model, client_ip, client_headers,
                                                         mapping=mapping)
                            if remaining is None:
                                result, _ = await forward
                            else:
                                result, _ = await asyncio.wait_for(forward, remaining)
                        except asyncio.TimeoutError:
                            return failure(
                                model,
                                self._retry_timeout_response(max_retry_seconds, model, path, mapping),
                                max(total_attempts, body.retry_budget.sent_attempts),
                            )
                        total_attempts = max(total_attempts, body.retry_budget.sent_attempts)
                if result.status_code >= 400:
                    return failure(model, result, total_attempts)
                return result
            if not has_transient:
                return failure(
                    model, result, total_attempts)  # 确定性失败：快速返回
            if deadline is not None and getattr(result, '_zg_attempts', None) == 0:
                # Waiting for capacity/cooldown/recovery is not an upstream
                # attempt. Poll within the total deadline without exhausting
                # the retry rounds, including when round_backoff is zero.
                delay = max(.1, min(1.0, self.gateway.round_backoff))
            else:
                round_index += 1
                if self.gateway.max_rounds and round_index >= self.gateway.max_rounds:
                    return failure(model, result, total_attempts)
                delay = self._round_delay(round_index - 1)
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return failure(
                        model, self._retry_timeout_response(max_retry_seconds, model, path, mapping), total_attempts)
                delay = min(delay, remaining)
            if not await self._wait_for_retry(request, delay):
                return self._client_disconnected_response()
        return failure(
            model, _error_response(502, "重试已停止"), total_attempts)

    async def list_models(self, request: Request = None):
        if self.registry.model_mappings.error:
            return _error_response(503, self.registry.model_mappings.error)
        merged: dict[str, list[str]] = {}
        for st in self.registry.states.values():
            for m in st.effective_models:
                merged.setdefault(m, []).append(st.cfg.name)
        # Advertise only aliases visible to this peer, so catalog-driven clients
        # can select mapped names even when no channel offers the original model.
        peer = getattr(request, 'client', None)
        for rule in self.registry.model_mappings.rules:
            matched = self.registry.model_mappings.match(rule['source_model'], peer.host if peer else None, '/responses')
            if matched and matched['id'] == rule['id']:
                names = [name for name in resolve_target_stations(
                    self.registry.states, matched, '/responses')
                    if self.registry.states[name].enabled]
                if names:
                    merged[rule['source_model']] = list(dict.fromkeys(names))
        data = [
            {"id": m, "object": "model", "created": 0,
             "owned_by": ",".join(sorted(names))}
            for m, names in sorted(merged.items())
        ]
        return {"object": "list", "data": data}

    # ------------------------------------------------------------------
    # 失败处理（计费模式策略）
    # ------------------------------------------------------------------
    def _local_pool_error(self, st: StationState, client: httpx.AsyncClient) -> UpstreamError:
        """PoolTimeout is local saturation, not evidence against the upstream.

        Rebuild the wedged client, but do not charge this to the station's
        breaker or success-rate statistics: the request never reached upstream.
        """
        self.registry.reset_client(st, expected_client=client)
        return UpstreamError(
            st.cfg.name, 0,
            "网关本地连接池已重置，本次请求未计入站点故障，请重试",
            retryable=True,
            code="local_pool_timeout",
        )

    def _record_request_failure(self, st: StationState, err: UpstreamError, *, breaker_revision=None,
                                origin_recovery=False, origin_epoch=None, retry_budget=None, **evidence):
        st.record_failure(err, **evidence)
        signature = st.connection_signature()
        if evidence.get('signature') is not None and evidence['signature'] != signature:
            return
        if retry_budget is not None and err.trips_breaker:
            if signature in retry_budget.breaker_observations and st.status != STATUS_DOWN and not origin_recovery:
                return
            # Even when a concurrent permit already counted this failure, the
            # request has seen it. Its next round is not independent evidence.
            retry_budget.breaker_observations.add(signature)
        counted = st.mark_transient_failure(err, self.gateway, source='request', revision=breaker_revision)
        if counted or origin_recovery:
            self.registry.note_origin_failure(st, err, recovery_trial=origin_recovery, epoch=origin_epoch)

    def _handle_failure(self, st: StationState, err: UpstreamError, retry_after: str | None = None, **evidence) -> UpstreamError:
        """记录失败并按计费策略处理，返回 err 供调用方判断是否继续换站/重试。

        - quota 错误（余额不足/订阅到期）→ 标记 quota_exhausted，从路由排除，
          后台按来源自动探测恢复（/models 成功不视为有额度）
        - 429 限流 → 短冷却（rate_limit_cooldown 秒内不路由该站），
          订阅制站点尤其重要：避免重试风暴烧掉订阅配额
        """
        if err.code == INVALID_ENCRYPTED_CONTENT:
            return err  # Request-bound history is not evidence about station or origin health.
        self._record_request_failure(st, err, **evidence)
        if evidence.get('signature') is not None and evidence['signature'] != st.connection_signature():
            return err
        wait = _retry_after_seconds(retry_after)
        err.retry_after_s = max(err.retry_after_s, wait)
        if err.quota:
            st.mark_quota_exhausted(err)
            if self.notifier is not None:
                asyncio.create_task(self.notifier.send(
                    "station_quota", st.cfg.name,
                    f"配额问题: {err.message[:120]}（请检查对应计费入口与额度，恢复方式以站点策略为准）"))
        if err.status_code == 429:
            st.mark_rate_limited(max(self.gateway.rate_limit_cooldown, wait), reason=str(err),
                                source='request', wait_source='upstream' if wait > self.gateway.rate_limit_cooldown else 'gateway')
        return err

    # ------------------------------------------------------------------
    # 非流式转发（完整缓冲，可无缝切换）
    # ------------------------------------------------------------------
    def _attempt_deadline(self, body, path, remaining_candidates,
                          sent_attempts, current_subscription=None, client_headers=None):
        """Share only the pre-commit retry window with usable fallback routes.

        No additional cap for a lone channel, unlimited global budgets, or a
        committed stream. Fast failures leave their unused time for successors.
        """
        budget = getattr(body, 'retry_budget', None)
        if budget is None or budget.deadline is None:
            return None
        slots = self.gateway.max_attempts - sent_attempts - 1
        if slots <= 0:
            return None
        subscriptions = set(getattr(body, 'subscription_attempts', ()))
        if current_subscription is not None:
            subscriptions.add(current_subscription)
        fallbacks = 0
        for choice in remaining_candidates:
            st = choice.station
            subscription = st.cfg.chatgpt_account or st.cfg.name
            if st.cfg.provider == 'chatgpt' and subscription in subscriptions:
                continue
            if self.router.unavailable_reason(st):
                continue
            try:
                routed_body = {**body, 'model': choice.model} if choice.mapped else body
                target_path, _, _ = prepare_request(st, path, routed_body, allow_tools=choice.mapped)
                _build_headers(st, client_headers, target_path)
            except (MissingOpenCodeSession, UnsupportedWireRequest, ValueError):
                continue
            fallbacks += 1
            if st.cfg.provider == 'chatgpt':
                subscriptions.add(subscription)
            if fallbacks >= slots:
                break
        if not fallbacks:
            return None
        now = time.monotonic()
        remaining = budget.deadline - now
        # Leave retry delays inside the existing total limit. If configured
        # delays exceed it, still give each route a positive share of the time.
        reserve = min(self.gateway.retry_backoff * fallbacks, max(0, remaining) / 2)
        return now + max(0, remaining - reserve) / (fallbacks + 1)

    async def _forward_json(self, path: str, body: dict, model: str, client_ip: str | None = None,
                            client_headers=None, *, mapping: dict | None = None):
        """非流式转发：完整缓冲 + 站级无缝切换。

        返回 (response, has_transient)：has_transient=True 表示本轮存在瞬时失败，
        值得整体重试一轮（fail-fast 判断依据）。映射目标与原模型共用一次
        候选队列和调用次数预算；同模型内按渠道健康度调度。
        """
        attempts: list[str] = []
        skipped: list[str] = []
        has_transient = False
        local_errors: list[str] = []
        requested_model = model
        log_mapping = {'requested_model': requested_model, 'mapping_id': mapping['id']} if mapping else {}
        candidates = self._route_choices(model, path, False, mapping)
        # No candidates can mean all matching stations are in a temporary
        # cooldown/rate-limit window.  Preserve that signal so _dispatch can
        # apply the configured round retry budget instead of returning 502
        # immediately (which otherwise leaves retries solely to the client).
        if not candidates:
            has_transient = self._mapping_retryable(mapping, model, path) if mapping else self._has_retryable_station(model, path)

        sent_attempts = 0
        for idx, choice in enumerate(candidates):
            st = choice.station
            subscription = st.cfg.chatgpt_account or st.cfg.name
            if st.cfg.provider == "chatgpt" and subscription in getattr(body, "subscription_attempts", ()):
                continue
            if sent_attempts >= self.gateway.max_attempts:
                break
            reason = self.router.unavailable_reason(st)
            if reason:
                skipped.append(f"[{st.cfg.name}] {reason}")
                has_transient = True
                continue
            attempt_deadline = self._attempt_deadline(
                body, path, candidates[idx + 1:], sent_attempts,
                subscription if st.cfg.provider == 'chatgpt' else None, client_headers)
            try:
                model = choice.model
                routed_body = {**body, 'model': model} if choice.mapped else body
                signature = st.connection_signature()
                target_path, target_body, adapter = prepare_request(st, path, routed_body, allow_tools=choice.mapped)
                from .chatgpt import authorized_headers
                async with asyncio.timeout_at(attempt_deadline):
                    headers = await authorized_headers(self.registry, st.cfg, _build_headers(st, client_headers, target_path))
                    if sent_attempts:
                        await asyncio.sleep(self.gateway.retry_backoff)
                url = inference_url(st.cfg, target_path, model)
            except asyncio.TimeoutError:
                skipped.append(f"[{st.cfg.name}] 调用准备等待超时，已为后备站保留时间")
                has_transient = True
                continue
            except (MissingOpenCodeSession, UnsupportedWireRequest, ValueError) as exc:
                local_errors.append(str(exc))
                continue  # No upstream I/O, semaphore, or station-health failure.
            permit = await self.router.acquire(st, signature=signature)
            if permit is None:
                skipped.append(f"[{st.cfg.name}] {self.router.unavailable_reason(st) or '站点暂不可路由'}")
                has_transient = True  # 下一轮可能不忙
                continue
            failure_evidence = dict(model=model, path=target_path, stream=False, signature=signature,
                                    breaker_revision=permit.breaker_revision, origin_recovery=permit.origin_recovery,
                                    origin_epoch=permit.origin_epoch, retry_budget=getattr(body, "retry_budget", None))
            sent_attempts += 1
            if hasattr(body, 'retry_budget'):
                body.retry_budget.sent_attempts += 1
            if st.cfg.provider == "chatgpt" and hasattr(body, "subscription_attempts"):
                body.subscription_attempts.add(subscription)
            route_id = self.registry.begin_route(st.cfg.name, model, client_ip, **log_mapping)
            route_outcome = "failed"
            route_error = ""
            resp = None
            try:
                async with asyncio.timeout_at(attempt_deadline) as attempt_timer:
                    client = self.registry.ensure_client(st)
                    timeout = httpx.Timeout(
                        connect=self.gateway.connect_timeout,
                        read=st.cfg.timeout,
                        write=30.0, pool=min(10.0, self.gateway.first_byte_timeout * .8),
                    )
                    t0 = time.perf_counter()
                    req = client.build_request("POST", url, json=target_body,
                                               headers=headers, timeout=timeout)
                    # send 会一直等到响应头返回：用首字节超时兜底卡死站点
                    # （卡死 = 响应头都不回，超时后取消并切换下一站）
                    resp = await asyncio.wait_for(
                        client.send(req, stream=True, follow_redirects=False),
                        timeout=self.gateway.first_byte_timeout,
                    )

                    protect_response(resp, self.registry.start_cleanup)
                    if resp.status_code in (200, 201):
                        # 等首字节（卡死检测），之后缓冲剩余；顺带测量首字时间
                        try:
                            stream_iter, first = await _read_first(
                                resp, timeout=self.gateway.first_byte_timeout)
                        except httpx.PoolTimeout:
                            raise  # Handled by the outer local-pool recovery path.
                        except (asyncio.TimeoutError, httpx.TimeoutException):
                            await _shielded_close(resp, self.registry)
                            err = first_byte_error(st.cfg.name)
                            self._record_request_failure(st, err, **failure_evidence)
                            route_error = str(err)
                            attempts.append(f"[{st.cfg.name}] {STUCK_MSG}")
                            has_transient = True
                            continue
                        except httpx.TransportError as e:
                            await _shielded_close(resp, self.registry)
                            err = connect_error(st.cfg.name, e)
                            self._record_request_failure(st, err, **failure_evidence)
                            route_error = str(err)
                            attempts.append(str(err))
                            has_transient = True
                            continue
                        self.registry.update_route_phase(route_id, "receiving")
                        # 缓冲剩余字节（后续读取超时受 station.timeout 约束）
                        try:
                            chunks = [first] if first else []
                            async for chunk in stream_iter:
                                chunks.append(chunk)
                        except httpx.PoolTimeout:
                            await stream_iter.aclose()
                            raise
                        except httpx.TransportError as e:
                            await stream_iter.aclose()
                            await _shielded_close(resp, self.registry)
                            err = (timeout_error(st.cfg.name, f"读取中断: {type(e).__name__}")
                                   if isinstance(e, httpx.TimeoutException) else connect_error(st.cfg.name, e))
                            self._record_request_failure(st, err, **failure_evidence)
                            route_error = str(err)
                            attempts.append(str(err))
                            has_transient = True
                            continue
                        await _shielded_close(resp, self.registry)

                        latency = (time.perf_counter() - t0) * 1000
                        # 非流式不记录 TTFT（响应体和响应头同时到达，无"首字"体感含义）
                        switched = bool(attempts)
                        detail = "成功" + (f" (经{len(attempts)}次切换)" if switched else "")
                        body_bytes = b"".join(chunks)
                        raw_error = _response_error_payload(body_bytes)
                        if st.cfg.provider == "chatgpt" and raw_error is None:
                            from .chatgpt import completed_response
                            try:
                                completed, subscription_error = completed_response(body_bytes)
                            except (ValueError, TypeError, AttributeError):
                                completed, subscription_error = None, {"message": "ChatGPT 返回了无效的 Responses 事件流"}
                            if subscription_error:
                                raw_error = json.dumps({"error": subscription_error}).encode()
                            else:
                                body_bytes = json.dumps(completed, ensure_ascii=False).encode()
                                raw_error = _response_error_payload(body_bytes)
                        if raw_error is not None:
                            err = self._handle_failure(st, classify_error(st.cfg.name, 200, raw_error),
                                                       retry_after=resp.headers.get('retry-after'), **failure_evidence)
                            route_error = str(err)
                            if err.code == INVALID_ENCRYPTED_CONTENT:
                                return _encrypted_history_response(err, sent_attempts), False
                            if not err.retryable:
                                return _annotate_attempts(_error_response(err.status_code or 400, err.message,
                                                          "invalid_request_error"), sent_attempts), False
                            attempts.append(str(err))
                            has_transient |= not err.deterministic
                            continue
                        # ChatGPT's forced SSE was already checked for response.completed above.
                        if (permit.recovery or permit.origin_recovery) and st.cfg.provider != "chatgpt":
                            try:
                                result = json.loads(body_bytes)
                            except (ValueError, UnicodeDecodeError):
                                result = None
                            if not completed_result(target_path, result):
                                err = UpstreamError(st.cfg.name, 502, "恢复验证未收到该协议的完整响应")
                                self._record_request_failure(st, err, **failure_evidence)
                                route_error = str(err)
                                attempts.append(route_error)
                                has_transient = True
                                continue
                        if target_path == '/responses':
                            try:
                                self.namespace_memory.remember_response(json.loads(body_bytes))
                            except (ValueError, UnicodeDecodeError):
                                pass
                        usage = _extract_usage(body_bytes)
                        tokens = None if usage is None else usage.tokens
                        # 协议翻译：chat 响应 → responses（Codex 入口 + chat 站）
                        if adapter == ("r2c",):
                            try:
                                obj = json.loads(body_bytes.decode("utf-8", errors="replace"))
                                body_bytes = json.dumps(
                                    (mapped_chat_to_responses if choice.mapped else chat_to_responses)(obj, model),
                                    ensure_ascii=False).encode("utf-8")
                            except UnsupportedWireRequest as exc:
                                err = UpstreamError(st.cfg.name, 422, str(exc), deterministic=True, code="unsupported_tool_type")
                                self._record_request_failure(st, err, **failure_evidence)
                                route_error = str(err)
                                attempts.append(route_error)
                                continue
                            except (ValueError, TypeError, KeyError, IndexError, AttributeError):
                                route_error = '上游响应不符合协议，无法转换'
                                self._record_request_failure(st, connect_error(st.cfg.name, route_error),
                                                             **failure_evidence)
                                attempts.append(f'[{st.cfg.name}] {route_error}')
                                has_transient = True
                                continue
                        st.record_success(latency / 1000, switched=switched, model=model, path=target_path,
                                          signature=signature, quota_revision=permit.quota_revision,
                                          breaker_revision=permit.breaker_revision)
                        self.eventlog.add(st.cfg.name, model, True, latency,
                                          detail, attempts=body.retry_budget.sent_attempts if hasattr(body, 'retry_budget') else sent_attempts,
                                          client_ip=client_ip, route_id=route_id, **log_mapping,
                                          **(usage.as_kwargs() if usage else {
                                              "tokens": tokens}))
                        # Juice 被动统计：上游头家族 + model 回显比对 + 真实响应特征指纹
                        resp_model = response_model(body_bytes)
                        st.note_upstream(resp.headers, resp_model, model)
                        self.registry.note_fingerprint(
                            st, model, response_text(body_bytes))
                        self.registry.mark_routed(st.cfg.name, model, latency)
                        route_outcome = "success"
                        return (Response(
                            content=body_bytes,
                            status_code=resp.status_code,
                            media_type="application/json" if st.cfg.provider == "chatgpt" else resp.headers.get("content-type", "application/json"),
                        ), False)
                    # 非 2xx：读错误体（该响应尚未被迭代，可安全 aread）
                    payload = await resp.aread()
                    await _shielded_close(resp, self.registry)
                    err = classify_error(st.cfg.name, resp.status_code, payload)
                    err = self._handle_failure(st, err, resp.headers.get("retry-after"), **failure_evidence)
                    route_error = str(err)
                    if err.code == INVALID_ENCRYPTED_CONTENT:
                        return _encrypted_history_response(err, sent_attempts), False
                    if not err.retryable:
                        # 客户端问题，无需再试其他站
                        return (_error_response(err.status_code or 400, err.message,
                                                "invalid_request_error"), False)
                    attempts.append(str(err))
                    has_transient |= not err.deterministic
            except asyncio.CancelledError:
                route_outcome = "cancelled"
                route_error = "client_cancelled"
                raise
            except asyncio.TimeoutError:
                if attempt_timer.expired():
                    route_outcome = "cancelled"
                    route_error = "为后备站预留时间，已停止本次等待"
                    attempts.append(f"[{st.cfg.name}] {route_error}")
                else:
                    err = first_byte_error(st.cfg.name)
                    self._record_request_failure(st, err, **failure_evidence)
                    route_error = str(err)
                    attempts.append(f"[{st.cfg.name}] {STUCK_MSG}")
                has_transient = True
            except httpx.TimeoutException as e:
                if isinstance(e, httpx.PoolTimeout):
                    err = self._local_pool_error(st, client)
                else:
                    err = timeout_error(st.cfg.name)
                    self._record_request_failure(st, err, **failure_evidence)
                route_error = str(err)
                attempts.append(str(err))
                has_transient = True
            except (httpx.TransportError, httpx.DecodingError) as e:
                err = connect_error(st.cfg.name, e)
                self._record_request_failure(st, err, **failure_evidence)
                route_error = str(err)
                attempts.append(str(err))
                has_transient = True
            finally:
                if route_outcome == "failed" and not route_error:
                    route_error = "request_aborted"
                try:
                    await _shielded_close(resp, self.registry)
                finally:
                    self.registry.end_route(route_id, route_outcome, route_error)
                    self.router.release(st, permit, route_outcome, route_error)

        if local_errors and not attempts and not has_transient:
            return (_error_response(400, local_errors[0], "invalid_request_error"), False)
        response = self._round_failure(requested_model, path, mapping, attempts, skipped, sent_attempts)
        return (response, has_transient)

    # ------------------------------------------------------------------
    # 流式转发（SSE 透传，首字节前可切换）
    # ------------------------------------------------------------------
    async def _forward_stream(self, path: str, body: dict, model: str, client_ip: str | None = None,
                              client_headers=None, *, mapping: dict | None = None):
        """流式转发：SSE 透传 + 首字节前无缝切换 + 长流保活。

        返回 (response, has_transient)，候选顺序与预算语义同 _forward_json。
        """
        attempts: list[str] = []
        skipped: list[str] = []
        has_transient = False
        local_errors: list[str] = []
        requested_model = model
        log_mapping = {'requested_model': requested_model, 'mapping_id': mapping['id']} if mapping else {}
        candidates = self._route_choices(model, path, True, mapping)
        if not candidates:
            has_transient = self._mapping_retryable(mapping, model, path) if mapping else self._has_retryable_station(model, path)

        sent_attempts = 0
        for idx, choice in enumerate(candidates):
            st = choice.station
            subscription = st.cfg.chatgpt_account or st.cfg.name
            if st.cfg.provider == "chatgpt" and subscription in getattr(body, "subscription_attempts", ()):
                continue
            if sent_attempts >= self.gateway.max_attempts:
                break
            reason = self.router.unavailable_reason(st)
            if reason:
                skipped.append(f"[{st.cfg.name}] {reason}")
                has_transient = True
                continue
            attempt_deadline = self._attempt_deadline(
                body, path, candidates[idx + 1:], sent_attempts,
                subscription if st.cfg.provider == 'chatgpt' else None, client_headers)
            try:
                model = choice.model
                routed_body = {**body, 'model': model} if choice.mapped else body
                signature = st.connection_signature()
                target_path, target_body, adapter = prepare_request(st, path, routed_body, allow_tools=choice.mapped)
                from .chatgpt import authorized_headers
                async with asyncio.timeout_at(attempt_deadline):
                    headers = await authorized_headers(self.registry, st.cfg, _build_headers(st, client_headers, target_path))
                    if sent_attempts:
                        await asyncio.sleep(self.gateway.retry_backoff)
                url = inference_url(st.cfg, target_path, model)
            except asyncio.TimeoutError:
                skipped.append(f"[{st.cfg.name}] 调用准备等待超时，已为后备站保留时间")
                has_transient = True
                continue
            except (MissingOpenCodeSession, UnsupportedWireRequest, ValueError) as exc:
                local_errors.append(str(exc))
                continue  # No upstream I/O, semaphore, or station-health failure.
            permit = await self.router.acquire(st, signature=signature)
            if permit is None:
                skipped.append(f"[{st.cfg.name}] {self.router.unavailable_reason(st) or '站点暂不可路由'}")
                has_transient = True
                continue

            failure_evidence = dict(model=model, path=target_path, stream=True, signature=signature,
                                    breaker_revision=permit.breaker_revision, origin_recovery=permit.origin_recovery,
                                    origin_epoch=permit.origin_epoch, retry_budget=getattr(body, "retry_budget", None))
            sent_attempts += 1
            if hasattr(body, 'retry_budget'):
                body.retry_budget.sent_attempts += 1
            if st.cfg.provider == "chatgpt" and hasattr(body, "subscription_attempts"):
                body.subscription_attempts.add(subscription)
            route_id = self.registry.begin_route(st.cfg.name, model, client_ip, **log_mapping)
            route_outcome = "failed"
            route_error = ""
            transferred = False
            resp = None
            try:
                async with asyncio.timeout_at(attempt_deadline) as attempt_timer:
                    client = self.registry.ensure_client(st)
                    timeout = httpx.Timeout(
                        connect=self.gateway.connect_timeout,
                        read=self.gateway.read_timeout,
                        write=30.0, pool=min(10.0, self.gateway.first_byte_timeout * .8),
                    )
                    t0 = time.perf_counter()
                    req = client.build_request("POST", url, json=target_body,
                                               headers=headers, timeout=timeout)
                    try:
                        # send 会一直等到响应头返回：用首字节超时兜底卡死站点
                        resp = await asyncio.wait_for(
                            client.send(req, stream=True, follow_redirects=False),
                            timeout=self.gateway.first_byte_timeout,
                        )
                    except asyncio.TimeoutError:
                        err = first_byte_error(st.cfg.name)
                        self._record_request_failure(st, err, **failure_evidence)
                        route_error = str(err)
                        attempts.append(f"[{st.cfg.name}] {STUCK_MSG}")
                        has_transient = True
                        continue
                    except httpx.TimeoutException as e:
                        if isinstance(e, httpx.PoolTimeout):
                            err = self._local_pool_error(st, client)
                        else:
                            err = timeout_error(st.cfg.name)
                            self._record_request_failure(st, err, **failure_evidence)
                        route_error = str(err)
                        attempts.append(str(err))
                        has_transient = True
                        continue
                    except httpx.TransportError as e:
                        err = connect_error(st.cfg.name, e)
                        self._record_request_failure(st, err, **failure_evidence)
                        route_error = str(err)
                        attempts.append(str(err))
                        has_transient = True
                        continue

                    protect_response(resp, self.registry.start_cleanup)
                    # ---- 状态码检查（首字节之前，可切换） ----
                    if resp.status_code != 200:
                        payload = await resp.aread()
                        err = classify_error(st.cfg.name, resp.status_code, payload)
                        err = self._handle_failure(st, err, resp.headers.get("retry-after"), **failure_evidence)
                        route_error = str(err)
                        if err.code == INVALID_ENCRYPTED_CONTENT:
                            return _encrypted_history_response(err, sent_attempts), False
                        if not err.retryable:
                            return (_error_response(err.status_code or 400, err.message,
                                                    "invalid_request_error"), False)
                        attempts.append(str(err))
                        has_transient |= not err.deterministic
                        continue

                    # ---- 等首个内容事件（卡死检测点 + 首字时间测量） ----
                    stream_iter = resp.aiter_bytes()
                    try:
                        buffered, has_content = await _read_until_content(
                            stream_iter, timeout=self.gateway.first_token_timeout)
                    except httpx.PoolTimeout:
                        await stream_iter.aclose()
                        raise
                    except (asyncio.TimeoutError, httpx.TimeoutException):
                        await stream_iter.aclose()
                        err = first_byte_error(st.cfg.name)
                        self._record_request_failure(st, err, **failure_evidence)
                        route_error = str(err)
                        attempts.append(f"[{st.cfg.name}] {STUCK_MSG}")
                        has_transient = True
                        continue
                    except httpx.TransportError as e:
                        await stream_iter.aclose()
                        err = connect_error(st.cfg.name, e)
                        self._record_request_failure(st, err, **failure_evidence)
                        route_error = str(err)
                        attempts.append(str(err))
                        has_transient = True
                        continue
                    first = buffered[0] if buffered else b""

                    # ---- 首块校验（200 + error JSON 的情况） ----
                    raw_error = _response_error_payload(b"".join(buffered))
                    if raw_error is not None:
                        await stream_iter.aclose()
                        err = classify_error(st.cfg.name, 200, raw_error)
                        err = self._handle_failure(st, err, resp.headers.get("retry-after"), **failure_evidence)
                        route_error = str(err)
                        if err.code == INVALID_ENCRYPTED_CONTENT:
                            return _encrypted_history_response(err, sent_attempts), False
                        if not err.retryable:
                            return (_error_response(400, err.message,
                                                    "invalid_request_error"), False)
                        attempts.append(str(err))
                        has_transient |= not err.deterministic
                        continue
                    verify_completion = permit.recovery or permit.origin_recovery
                    if verify_completion and not has_content:
                        # EOF before commit: an empty stream/login page can still fail over.
                        prefix = _StreamUsageParser()
                        for chunk in buffered:
                            prefix.feed(chunk)
                        prefix.finish()
                        if not prefix.completed_result(target_path):
                            err = UpstreamError(st.cfg.name, 502, "恢复验证未收到完整的流式响应")
                            self._record_request_failure(st, err, **failure_evidence)
                            route_error = str(err)
                            attempts.append(route_error)
                            has_transient = True
                            continue

                # ===== 已提交：开始透传（此后不可切换） =====
                latency = (time.perf_counter() - t0) * 1000
                ttft_ms = latency  # End-to-end: request start -> first useful content.
                if signature == st.connection_signature():
                    st.record_ttft(ttft_ms / 1000)
                switched = bool(attempts)
                # Account now; reliability is recorded at protocol completion.
                st.calls += 1
                if switched:
                    st.switch_in += 1
                st._persist_state()
                detail = "流式成功" + (f" (经{len(attempts)}次切换)" if switched else "")
                event_time = self.eventlog.add(
                    st.cfg.name, model, True, latency,
                    detail, attempts=body.retry_budget.sent_attempts if hasattr(body, 'retry_budget') else sent_attempts,
                    ttft_ms=ttft_ms, client_ip=client_ip, route_id=route_id, **log_mapping)
                st.note_upstream(resp.headers, None, model)  # Juice: 上游头家族（流式）
                self.registry.note_fingerprint(st, model, stream_text(first))
                self.registry.mark_routed(st.cfg.name, model, latency)
                self.registry.update_route_phase(route_id, "streaming")

                keepalive = self.gateway.sse_keepalive_interval
                eventlog = self.eventlog
                route_model = model
                route_event_time = event_time
                registry = self.registry
                router = self.router
                usage_parser = _StreamUsageParser()
                needs_subscription_completion = verify_completion and st.cfg.provider == "chatgpt"
                translator = ((MappedStreamTranslator if choice.mapped else ChatStreamToResponsesTranslator)(model)
                              if adapter == ("r2c",) else None)
                transport_failure = None
                stream_outcome = 'cancelled'
                stream_error = 'client_stream_closed'

                def finish_stream(outcome, error):
                    # ASGI can fail in send() while gen() is suspended at a
                    # yield. Finalize from the lease exactly once, using the
                    # frame parsed before that yield rather than socket EOF.
                    if usage_parser.error:
                        outcome, error = 'stream_error', usage_parser.error
                    elif needs_subscription_completion and usage_parser.responses_terminal and not usage_parser.responses_finished:
                        outcome, error = 'failed', '订阅恢复验证未收到 response.completed'
                    elif usage_parser.terminal(target_path) and (not verify_completion or usage_parser.completed_result(target_path)):
                        outcome, error = 'success', ''
                    elif stream_outcome != 'cancelled':
                        outcome, error = stream_outcome, stream_error
                    if outcome == 'success':
                        st.record_success(latency / 1000, model=model, path=target_path, stream=True,
                                          counted=True, signature=signature, quota_revision=permit.quota_revision,
                                          breaker_revision=permit.breaker_revision)
                    elif outcome == 'stream_error':
                        if usage_parser.error_payload:
                            err = classify_error(st.cfg.name, 200, usage_parser.error_payload)
                        elif getattr(translator, "error_code", "") in ("content_policy_violation", "unsupported_tool_type"):
                            err = UpstreamError(st.cfg.name, 422, error, retryable=False, deterministic=True,
                                                code=translator.error_code)
                        else:
                            err = transport_failure or UpstreamError(st.cfg.name, 502, error)
                        self._handle_failure(st, err, retry_after=resp.headers.get('retry-after'),
                                             counted=True, switched=False, **failure_evidence)
                    usage = usage_parser.last
                    if usage is not None and usage.tokens is not None:
                        eventlog.add_tokens(
                            st.cfg.name, route_model, usage.tokens, occurred_at=route_event_time,
                            input_tokens=usage.input_tokens, cache_read=usage.cache_read,
                            cache_write=usage.cache_write, route_id=route_id)
                    return outcome, error

                lease = _StreamRouteLease(
                    registry, router, st, route_id, resp, stream_iter, permit, on_close=finish_stream)

                async def gen(resp=resp, st=st, prefetch=buffered,
                              stream_iter=stream_iter, route_id=route_id,
                              adapter=adapter, model=model):
                    nonlocal stream_outcome, stream_error, transport_failure
                    namespace_scanner = _NamespaceStreamScanner(self.namespace_memory) if target_path == '/responses' else None
                    pending_read = None
                    try:
                        for chunk in prefetch:
                            if namespace_scanner:
                                namespace_scanner.feed(chunk)
                            usage_parser.feed(chunk)
                            if translator:
                                out = translator.feed(chunk)
                                if getattr(translator, 'error', '') and not usage_parser.error:
                                    usage_parser.error = translator.error
                                if out:
                                    yield out
                            else:
                                yield chunk
                            if usage_parser.terminal(target_path):
                                return
                        while True:
                            try:
                                if pending_read is None:
                                    pending_read = asyncio.ensure_future(stream_iter.__anext__())
                                    lease.pending_read = pending_read
                                if keepalive:
                                    done, _ = await asyncio.wait((pending_read,), timeout=keepalive)
                                    if not done:
                                        yield b": keep-alive\n\n"
                                        continue
                                chunk = await asyncio.shield(pending_read)
                                pending_read = None
                                lease.pending_read = None
                                if namespace_scanner:
                                    namespace_scanner.feed(chunk)
                                usage_parser.feed(chunk)
                                if translator:
                                    out = translator.feed(chunk)
                                    if getattr(translator, 'error', '') and not usage_parser.error:
                                        usage_parser.error = translator.error
                                    if out:
                                        yield out
                                else:
                                    yield chunk
                                if usage_parser.terminal(target_path):
                                    return
                            except StopAsyncIteration:
                                pending_read = None
                                lease.pending_read = None
                                if namespace_scanner:
                                    namespace_scanner.finish()
                                usage_parser.finish()
                                incomplete = (verify_completion and not usage_parser.completed_result(target_path) or
                                    st.cfg.provider == "chatgpt" and not usage_parser.responses_finished
                                    or
                                    target_path == MESSAGES and not usage_parser.messages_finished
                                    or target_path in GEMINI_PATHS and (
                                        not usage_parser.gemini_candidates
                                        or not usage_parser.gemini_candidates <= usage_parser.gemini_finished))
                                if incomplete and not usage_parser.error:
                                    usage_parser.error = "上游流提前结束，未收到完整结束事件"
                                    yield _error_sse(usage_parser.error, path)
                                tail = b''
                                if translator:
                                    tail = translator.finish()
                                    if getattr(translator, 'error', '') and not usage_parser.error:
                                        usage_parser.error = translator.error
                                stream_outcome = "stream_error" if usage_parser.error else "success"
                                stream_error = usage_parser.error
                                if tail:
                                    yield tail
                                break
                    except asyncio.CancelledError:
                        stream_outcome = "cancelled"
                        stream_error = "client_cancelled"
                        raise
                    except httpx.PoolTimeout:
                        stream_outcome = "failed"
                        stream_error = self._local_pool_error(st, client).message
                        yield _error_sse(stream_error, path)
                    except (TimeoutError, httpx.TransportError, httpx.DecodingError, httpx.StreamError) as e:
                        # 流中途断开：SSE 协议下无法切换，补发错误事件
                        stream_outcome = "stream_error"
                        transport_failure = connect_error(st.cfg.name, e)
                        stream_error = transport_failure.message
                        yield _error_sse(
                            f"上游 {st.cfg.name} 流中断: {type(e).__name__}", path)
                    finally:
                        # Cleanup and bookkeeping share one independent task,
                        # including ASGI send errors while suspended at yield.
                        await lease.close(stream_outcome, stream_error)

                response = _LeasedStreamingResponse(
                    gen(), media_type="text/event-stream", headers=dict(SSE_HEADERS), lease=lease)
                response._route_lease_finalizer = weakref.finalize(
                    response, lease.abandon, asyncio.get_running_loop())
                transferred = True
                return (response, False)
            except asyncio.CancelledError:
                route_outcome = "cancelled"
                route_error = "client_cancelled"
                raise
            except asyncio.TimeoutError:
                # This is our scheduling deadline, not the upstream's timeout.
                route_outcome = "cancelled"
                route_error = "为后备站预留时间，已停止本次等待"
                attempts.append(f"[{st.cfg.name}] {route_error}")
                has_transient = True
            except httpx.TimeoutException as e:
                err = (self._local_pool_error(st, client) if isinstance(e, httpx.PoolTimeout)
                       else timeout_error(st.cfg.name))
                if not isinstance(e, httpx.PoolTimeout):
                    self._record_request_failure(st, err, **failure_evidence)
                route_error = str(err)
                attempts.append(str(err))
                has_transient = True
            except (httpx.TransportError, httpx.DecodingError) as e:
                err = connect_error(st.cfg.name, e)
                self._record_request_failure(st, err, **failure_evidence)
                route_error = str(err)
                attempts.append(str(err))
                has_transient = True
            finally:
                if not transferred:
                    try:
                        await _shielded_close(resp, self.registry)
                    finally:
                        if route_outcome == "failed" and not route_error:
                            route_error = "request_aborted"
                        self.registry.end_route(route_id, route_outcome, route_error)
                        self.router.release(st, permit, route_outcome, route_error)

        # ---- 全部失败 ----
        if local_errors and not attempts and not has_transient:
            return (_error_response(400, local_errors[0], "invalid_request_error"), False)
        response = self._round_failure(requested_model, path, mapping, attempts, skipped, sent_attempts)
        return (response, has_transient)
