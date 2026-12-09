"""上游错误分类。

判断一个上游错误是否"可切换重试"：
- 可切换：401/403/404/408/429/5xx/超时/连接错误/容量不足 等站点侧问题
- 不可切换：400/422 等客户端请求本身的问题，重试其他站无意义
"""
from __future__ import annotations

import json
import math
import socket
import ssl
import time
from dataclasses import dataclass

import httpx

# 这些 HTTP 状态码视为站点侧问题，可切换下一站重试
RETRYABLE_STATUS = {401, 403, 404, 408, 409, 429, 500, 501, 502, 503, 504}

# 客户端请求问题：直接返回，不重试
CLIENT_ERROR_STATUS = {400, 422}

# 确定性失败：重试也不会变好的错误（key 错/权限/模型不存在/客户端问题）。
# 站级切换仍会换站（其他站可能正常），但"整体重试轮次"对其无意义（fail fast）。
# 瞬时失败（429/5xx/超时/卡死/连接失败/容量）才会触发整体重试。
DETERMINISTIC_STATUS = {400, 401, 402, 403, 404, 413, 422}

# 即使状态码不在上表（如 200 带错误体、400 报容量），命中关键词也视为可切换
CAPACITY_KEYWORDS = (
    "capacity", "overloaded", "overload", "high demand", "insufficient",
    "quota", "server busy", "temporarily", "try again later", "no available",
    "exhausted", "负载", "繁忙", "排队", "无余量", "容量", "超载", "爆满", "拥堵",
)

# 资金/配额问题关键词：命中即标记为"配额耗尽"（quota_exhausted）
# 余额制：402 / insufficient_quota / 余额不足 / 欠费
# 订阅制：subscription expired / inactive / 套餐到期 / 未续费
QUOTA_KEYWORDS = (
    "insufficient_quota", "insufficient quota", "quota exhausted", "out of quota",
    "exceeded your current quota", "daily quota exceeded", "monthly quota exceeded",
    "insufficient balance", "insufficient funds", "insufficient account funds",
    "out of credits", "credit balance is too low", "balance not enough", "payment required",
    "billing hard limit", "欠费", "余额不足", "额度不足", "配额不足", "额度用尽",
    "配额耗尽", "额度已用完", "余额已用完", "请充值", "透支",
)
SUBSCRIPTION_KEYWORDS = (
    "subscription", "plan", "trial", "membership", "套餐", "订阅", "会员",
)
EXPIRY_KEYWORDS = ("expired", "inactive", "not active", "no active", "renew", "到期", "续费", "未激活", "已失效")

# 429 中的"用量限制"类关键词：部分站用 429 + USAGE_LIMIT_EXCEEDED
# 表示每日/总用量（额度）用尽，属于资金/配额问题而非速率限流
USAGE_LIMIT_KEYWORDS = (
    "usage_limit_exceeded", "usage limit reached", "usage limit exceeded",
    "daily_limit_exceeded", "daily limit reached", "daily limit exceeded", "每日额度用尽",
)

INVALID_ENCRYPTED_CONTENT = "invalid_encrypted_content"
_DECRYPTION_MESSAGE = "encrypted function output content could not be decrypted or decoded"

TIMEOUT_MSG = "请求超时（上游无响应）"
CONNECT_MSG = "连接失败"
STUCK_MSG = "上游卡死（无数据输出）"


@dataclass
class UpstreamError(Exception):
    """一次上游请求失败。retryable=False 表示不应再尝试其他站。

    quota=True 表示资金/配额层面问题（余额不足、订阅到期）：
    该站将被标记为 quota_exhausted 并从路由排除，后台自动探测直到额度恢复。

    deterministic=True 表示确定性失败（key 错/权限/模型不存在等），
    重试不会变好——站级切换仍会换站，但整体重试轮次会跳过它。
    """

    station: str
    status_code: int
    message: str
    retryable: bool = True
    quota: bool = False
    deterministic: bool = False
    code: str = ""
    resets_at: float = 0.0
    retry_after_s: float = 0.0
    limit_id: str = ""

    def __str__(self) -> str:
        code = self.status_code or "-"
        return f"[{self.station}] HTTP {code}: {self.message}"

    @property
    def trips_breaker(self) -> bool:
        """Another channel may accept a request even when this one is healthy."""
        return (self.retryable and not self.deterministic and not self.quota
                and self.code not in {"local_pool_timeout", "model_unavailable"}
                and (self.status_code in (0, 408) or 500 <= self.status_code < 600))


def _extract_message(payload: bytes | str) -> str:
    """从上游响应体中尽量提取 OpenAI 风格的 error.message。"""
    if isinstance(payload, bytes):
        payload = payload.decode("utf-8", errors="replace")
    payload = payload.strip()
    if not payload:
        return "(空响应体)"
    try:
        data = json.loads(payload)
        err = data.get("error") or (data.get("response") or {}).get("error") or data
        if isinstance(err, dict):
            msg = err.get("message")
            if msg:
                return str(msg)[:500]
            if isinstance(err.get("status"), int) and isinstance(err.get("detail"), str):
                # RFC 9457 (including Cloudflare). Show the explanation without echoing request metadata.
                title = err.get("title")
                return (f"{title}: {err['detail']}" if isinstance(title, str) and title else err["detail"])[:500]
        elif isinstance(err, str) and err:
            return err[:500]
    except (json.JSONDecodeError, AttributeError):
        pass
    return payload[:500]


def _is_quota_error(status_code: int, lowered: str) -> bool:
    """判断是否为资金/配额层面问题（余额不足、订阅到期、用量限制等）。"""
    if status_code == 402:
        return True
    if status_code == 429:
        # 429 通常是速率限流（RPM/TPM），不判配额；
        # 但部分站用 429 + USAGE_LIMIT_EXCEEDED 表示每日/总用量（额度）用尽
        if any(k in lowered for k in QUOTA_KEYWORDS):
            return True
        if any(k in lowered for k in USAGE_LIMIT_KEYWORDS):
            return True
        return False
    if any(k in lowered for k in QUOTA_KEYWORDS):
        return True
    if (status_code in (401, 403) and any(k in lowered for k in SUBSCRIPTION_KEYWORDS)
            and any(k in lowered for k in EXPIRY_KEYWORDS)):
        # 订阅到期常表现为 401/403 + 订阅关键词
        return True
    return False


def is_expired_token(message: str, code: str = "") -> bool:
    text = message.casefold()
    return code in {"token_expired", "expired_token", "access_token_expired", "refresh_token_expired"} or any(
        marker in text for marker in ("token has expired", "token is expired", "token expired",
                                      "expired token", "token has been expired", "令牌已过期",
                                      "token 已过期", "token已过期"))


def is_short_rate_limit(message: str) -> bool:
    text = message.casefold()
    if any(term in text for term in ("insufficient_quota", "insufficient balance", "payment required",
                                     "billing", "daily limit", "daily quota", "余额不足", "每日额度")):
        return False
    return any(term in text for term in ("concurrency", "concurrent", "per minute", "per second",
                                         "requests/min", "tokens/min", "rpm", "tpm",
                                         "too many requests", "并发", "每分钟", "每秒"))


def classify_error(station: str, status_code: int, payload: bytes | str = "") -> UpstreamError:
    """根据状态码 + 响应体判断错误类型。"""
    message = _extract_message(payload)
    lowered = message.lower()
    try:
        data = json.loads(payload)
        error = data.get("error") or (data.get("response") or {}).get("error") or data
        if not isinstance(error, dict):
            error = data
        explicit_code = error.get("code") or data.get("code")
        code = explicit_code or error.get("type")
    except (ValueError, TypeError, AttributeError):
        code, explicit_code, error = None, None, {}
    if not isinstance(code, str):
        code = ""
    if (explicit_code == INVALID_ENCRYPTED_CONTENT or lowered.rstrip(".") == _DECRYPTION_MESSAGE
            or lowered.startswith(_DECRYPTION_MESSAGE + ". ")):
        return UpstreamError(station, 400, "Encrypted conversation history could not be opened. "
                             "Use the original upstream account or start a new conversation.",
                             retryable=False, deterministic=True, code=INVALID_ENCRYPTED_CONTENT)
    if code == "usage_limit_reached":
        # Native Codex can report a usage limit inside an already-open stream.
        def positive(value):
            return float(value) if isinstance(value, (float, int)) and not isinstance(value, bool) and math.isfinite(value) and value > 0 else 0.0
        reset = positive(error.get("resets_at") or error.get("reset_at"))
        delay = positive(error.get("resets_in_seconds") or error.get("reset_in_seconds"))
        if delay:
            reset = max(reset, time.time() + delay)
        return UpstreamError(station, status_code, f"{message} ({code})",
                             retryable=True, quota=True, deterministic=True, code=code,
                             resets_at=reset, retry_after_s=positive(error.get("retry_after_seconds")),
                             limit_id=str(error.get("limit_id") or error.get("rate_limit_id") or "")[:128])
    if isinstance(code, str) and code.startswith(("subscription_sharing_", "chatpass_v2_")):
        quota = code == "subscription_sharing_usage_limit_exceeded"
        transient = code in {"subscription_sharing_usage_unavailable", "subscription_sharing_user_unavailable"}
        invalid_body = code == "subscription_sharing_unsupported_capability"
        return UpstreamError(station, status_code, f"{message} ({code})", retryable=not invalid_body,
                             quota=quota, deterministic=not transient, code=code)
    if status_code in (401, 403) and is_expired_token(message, code if isinstance(code, str) else ""):
        return UpstreamError(station, status_code, message, deterministic=True, code="token_expired")
    if code in {"insufficient_quota", "insufficient_funds", "insufficient_balance", "billing_hard_limit_reached",
                "daily_quota_exceeded", "monthly_quota_exceeded"}:
        return UpstreamError(station, status_code, message, quota=True, deterministic=True, code=code)
    if status_code in (200, 429) or 500 <= status_code < 600:
        rate_code = code in ("rate_limit_exceeded", "rate_limit_error", "concurrency_limit_exceeded", "too_many_requests")
        rate_message = status_code in (200, 429) and is_short_rate_limit(message)
        if rate_code or rate_message:
            return UpstreamError(station, 429, message)
    if _is_quota_error(status_code, lowered):
        return UpstreamError(station, status_code, message, quota=True, deterministic=True, code=code)
    # Relays also wrap model refusals in HTTP 400 or 503. Other models on the
    # same credential can still serve requests, even when a relay has no capacity for this one.
    if code in {"model_not_found", "model_not_supported", "unsupported_model", "model_decommissioned"}:
        return UpstreamError(station, 404, message, deterministic=True, code=code)
    if (code in {"model_unavailable", "no_available_channel_for_model"}
            or status_code in (200, 400, 404, 500, 502, 503) and
            ("no available channel for model" in lowered or
             "模型" in message and ("无可用渠道" in message or "没有可用渠道" in message))):
        return UpstreamError(station, 503, message, code="model_unavailable")
    if status_code in (200, 429) or 500 <= status_code < 600:
        # Relays sometimes wrap a request rejection in HTTP 200/SSE or 5xx.
        if code in {"invalid_request_error", "invalid_request", "invalid_value", "unsupported_parameter",
                    "context_length_exceeded", "input_too_long", "content_policy_violation"}:
            return UpstreamError(station, 400, message, retryable=False, deterministic=True, code=code)
        rejection = {"permission_denied": 403, "insufficient_permissions": 403,
                     "invalid_api_key": 401, "authentication_error": 401, "permission_error": 403}
        if code in rejection:
            return UpstreamError(station, rejection[code], message, deterministic=True, code=code)
        if status_code == 200 and (code in {"server_error", "internal_server_error", "overloaded_error",
                                            "service_unavailable"} or any(term in lowered for term in
                ("server error", "server busy", "overload", "temporarily unavailable", "上游繁忙", "服务过载"))):
            return UpstreamError(station, 503, message, code=code)
    # 确定性 = 状态码命中且消息不含容量关键词（容量关键词代表瞬时拥挤）
    deterministic = (status_code in DETERMINISTIC_STATUS
                     and not any(k in lowered for k in CAPACITY_KEYWORDS))

    if status_code in CLIENT_ERROR_STATUS:
        # 客户端错误默认不重试；但若命中容量关键词（如 400 报 quota），仍切换
        if any(k in lowered for k in CAPACITY_KEYWORDS):
            return UpstreamError(station, status_code, message,
                                 retryable=True,
                                 deterministic=False)
        return UpstreamError(station, status_code, message,
                             retryable=False,
                             deterministic=True)

    if status_code in RETRYABLE_STATUS:
        return UpstreamError(station, status_code, message,
                             retryable=True,
                             deterministic=deterministic)

    if status_code == 200 and any(k in lowered for k in CAPACITY_KEYWORDS):
        # 部分中转站用 200 + 错误体 表示容量不足
        return UpstreamError(station, status_code, message,
                             retryable=True,
                             deterministic=False)

    return UpstreamError(station, status_code, message,
                         retryable=True,
                         deterministic=deterministic)


def timeout_error(station: str, kind: str = TIMEOUT_MSG) -> UpstreamError:
    return UpstreamError(station, 0, kind, retryable=True)


def _transport_detail(exc: BaseException) -> str:
    """Keep only diagnostic classes and OS error numbers, never URLs or credentials."""
    parts = [type(exc).__name__]
    seen = set()
    pending = [exc]
    deepest = parts[0]
    while pending and len(seen) < 24:
        cause = pending.pop()
        if id(cause) in seen:
            continue
        seen.add(id(cause))
        deepest = type(cause).__name__
        number = getattr(cause, "winerror", None) or getattr(cause, "errno", None)
        if isinstance(cause, ssl.SSLError):
            parts.append("TLS " + type(cause).__name__)
            break
        if isinstance(cause, socket.gaierror):
            parts.append("DNS" + (f" {number}" if isinstance(number, int) else ""))
            break
        if isinstance(number, int):
            parts.append(f"{type(cause).__name__} {number}")
            break
        if isinstance(cause, BaseExceptionGroup):
            pending.extend(reversed(cause.exceptions[:8]))
        inner = cause.__cause__ or cause.__context__
        if inner is not None:
            pending.append(inner)
    if len(parts) == 1 and deepest != parts[0]:
        parts.append(deepest)
    return ", ".join(parts)


def connect_error(station: str, detail: str | BaseException = "") -> UpstreamError:
    if isinstance(detail, (httpx.LocalProtocolError, httpx.UnsupportedProtocol)):
        return UpstreamError(station, 502, f"网关请求配置不符合传输协议（{type(detail).__name__}）",
                             deterministic=True, code="local_protocol_error")
    if isinstance(detail, BaseException):
        detail = _transport_detail(detail)
    msg = CONNECT_MSG + (f" ({detail})" if detail else "")
    return UpstreamError(station, 0, msg, retryable=True)


def first_byte_error(station: str) -> UpstreamError:
    """流式首字节超时 —— 站点卡死。"""
    return UpstreamError(station, 0, STUCK_MSG, retryable=True)
