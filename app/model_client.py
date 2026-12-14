import asyncio
import urllib.request
from contextlib import nullcontext
import logging
import time
import json
import re
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import httpx
from .errors import invalid_if


MODEL_ERRORS = {
    "MODEL_LENGTH": "模型达到输出长度上限，返回内容被截断。已保存完整段落，请确认后分小批继续。",
    "MODEL_JSON": "模型 JSON 不完整，已保留完整段落。请确认后继续。",
    "MODEL_MISSING": "模型漏返段落，请按缺失清单补译。",
    "MODEL_MARKER": "公式或占位符不匹配，请核对原文标记或人工校订。",
    "MODEL_CONTENT": "疑似漏译、重复或夹带英文正文，请对照原文校订。",
    "MODEL_QUOTA": "账户余额或配额不足，请核实账户后继续。",
    "MODEL_NOT_FOUND": "模型不可用，请核对模型名称和访问权限。",
    "MODEL_NETWORK": "网络连接中断，结果未知。请先核对服务商用量再继续。",
    "MODEL_UNKNOWN": "请求中断，扣费结果未知。请先核对服务商用量再继续。",
    "MODEL_CONFIG_REQUIRED": "请配置本机模型地址、模型名与 API Key，重启后可重试。",
    "MODEL_REBIND_REQUIRED": "原模型连接版本或凭据不可用，请为选定范围重新绑定。",
    "MODEL_AUTH": "模型服务未通过身份验证，检查本机 API Key 后重试。",
    "MODEL_ENDPOINT": "模型服务拒绝请求，检查 Base URL 和模型名后重试。",
    "MODEL_REASONING": "当前连接不支持所选思考强度，或服务商拒绝该档位。请核对档位和模型后重新确认。",
    "MODEL_TIMEOUT": "模型调用超时，结果未知。请先核对服务商用量再继续。",
    "MODEL_RATE_LIMITED": "模型服务限流，可稍后重试。",
    "MODEL_UNAVAILABLE": "暂时无法连接模型服务，可重试。",
    "MODEL_OUTPUT_INVALID": "模型返回的内容无法使用，可重试。",
    "REVIEW_INTERRUPTED": "初筛任务上次被中断，可恢复。",
    "TRANSLATION_INTERRUPTED": "正文翻译已中断，可恢复未完成的段落。",
    "TRANSLATION_PROCESS_FAILED": "保存正文译文时处理失败，可重试。",
}


def model_error_data(code):
    return {"code": code, "message": MODEL_ERRORS[code], "retryable": True} if code in MODEL_ERRORS else None


class ModelError(Exception):
    def __init__(self, code, automatic=False, retry_after=0.0):
        self.code = code
        self.automatic = automatic
        self.retry_after = retry_after


@dataclass(frozen=True)
class ModelUsage:
    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    source: str = "unknown"
    finish_reason: str | None = None
    reasoning_tokens: int | None = None
    reasoning_effort: str | None = None
    reasoning_parameters: dict | None = None
    output_limit: int | None = None
    http_status: int | None = field(default=None, compare=False)
    provider_id: str | None = field(default=None, compare=False)
    elapsed_ms: int = field(default=0, compare=False)
    timeout_phase: str | None = field(default=None, compare=False)


def estimate_tokens(text):
    """Approximate mixed-language input reproducibly when no tokenizer is available."""
    ascii_chars = sum(character.isascii() for character in text)
    return (ascii_chars + 3) // 4 + len(text) - ascii_chars


def response_usage(payload, request):
    if not isinstance(payload, dict):
        return ModelUsage()
    choices = payload.get("choices")
    choice = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else {}
    reason = choice.get("finish_reason")
    reason = reason if isinstance(reason, str) else None
    usage = payload.get("usage")
    if isinstance(usage, dict):
        values = [usage.get(name, usage.get(alias)) for name, alias in (
            ("prompt_tokens", "input_tokens"), ("completion_tokens", "output_tokens"), ("total_tokens", "total_tokens"),
        )]
        values = [value if type(value) is int and value >= 0 else None for value in values]
        if any(value is not None for value in values):
            details = usage.get("completion_tokens_details") or usage.get("output_tokens_details")
            reasoning = details.get("reasoning_tokens") if isinstance(details, dict) else None
            if type(reasoning) is not int or reasoning < 0 or (values[1] is not None and reasoning > values[1]):
                reasoning = None
            return ModelUsage(*values, source="api", finish_reason=reason, reasoning_tokens=reasoning)
    message = choice.get("message")
    if isinstance(message, dict) and isinstance(message.get("content"), str):
        input_count = estimate_tokens(json.dumps(request, ensure_ascii=False))
        output_count = estimate_tokens(message["content"])
        return ModelUsage(input_count, output_count, input_count + output_count, "estimate", reason)
    return ModelUsage(finish_reason=reason)


def recover_complete_items(content, field):
    """Read complete array items in order from a truncated JSON object."""
    opening = re.match(r'\s*\{\s*' + re.escape(json.dumps(field)) + r'\s*:\s*\[', content)
    if opening is None:
        return []
    items = []
    decoder = json.JSONDecoder()
    remainder = content[opening.end():].lstrip()
    while remainder:
        try:
            item, end = decoder.raw_decode(remainder)
        except json.JSONDecodeError:
            break
        if not isinstance(item, dict):
            break
        items.append(item)
        remainder = remainder[end:].lstrip()
        if not remainder.startswith(","):
            break
        remainder = remainder[1:].lstrip()
    return items


def retry_delay(value):
    if not value:
        return 0.0
    try:
        return max(0.0, float(int(value)))
    except ValueError:
        try:
            date = parsedate_to_datetime(value)
            if date.tzinfo is None:
                date = date.replace(tzinfo=timezone.utc)
            return max(0.0, (date - datetime.now(timezone.utc)).total_seconds())
        except (TypeError, ValueError, OverflowError):
            return 0.0


def deepseek_flash(settings):
    return (settings.model_base_url.rstrip("/") in {"https://api.deepseek.com", "https://api.deepseek.com/v1"}
            and settings.model_name.lower() in {"deepseek-flash", "deepseek-v4-flash", "deepseek-v4-flash-vision-exp"})


GPT6 = {"gpt-6-luna", "gpt-6.1-terra", "gpt-6.2-sol", "gpt-6.2-astra", "gpt-6.3-astra"}
GPT6_WITH_OFF = {"gpt-6-luna", "gpt-6.1-terra"}
DEEPSEEK = {"https://api.deepseek.com", "https://api.deepseek.com/v1"}
DEEPSEEK_REASONING = {"deepseek-flash", "deepseek-v4-pro", "deepseek-v4-flash", "deepseek-v4-flash-vision-exp"}
EFFORT_LABELS = dict(legacy="沿用原策略", none="关闭思考", minimal="最低", low="低", medium="中",
                     high="高", xhigh="很高", max="最高")
DEEPSEEK_LEGACY_OFF = {"Boundaries", "Duplicates", "TranslationOutput", "ReviewOutput"}


def openai(settings):
    return settings.model_base_url.rstrip("/") in {"https://api.openai.com/v1", "https://api.openai.com"}


def model_capability(base_url, model):
    endpoint = base_url.rstrip("/")
    name = model.lower()
    provider, efforts, default, context, output = "OpenAI 兼容", (), None, None, None
    if endpoint in DEEPSEEK:
        provider = "DeepSeek"
        if name in DEEPSEEK_REASONING:
            efforts, default, context, output = ("none", "low", "high", "max"), "high", 1048576, 393216
    elif endpoint in {"https://api.openai.com/v1", "https://api.openai.com"}:
        provider = "OpenAI"
        if name in GPT6:
            efforts = ("low", "medium", "high", "xhigh", "max")
            if name in GPT6_WITH_OFF:
                efforts = ("none", *efforts)
            default = "medium"
            if name in {"gpt-6.2-astra", "gpt-6.2-sol", "gpt-6.3-astra"}:
                default = None
            context, output = 1050000, 128000
    return dict(provider=provider, base_url=endpoint, protocol="chat_completions", model=model,
                efforts=efforts, can_disable="none" in efforts, provider_default=default,
                context_tokens=context, max_output_tokens=output,
                output_parameter="max_completion_tokens" if provider == "OpenAI" else "max_tokens")


def reasoning_parameters(settings, output_name):
    endpoint = settings.model_base_url.rstrip("/")
    name = settings.model_name.lower()
    effort = settings.model_reasoning_effort
    if effort is not None:
        if effort not in model_capability(endpoint, name)["efforts"]:
            raise ModelError("MODEL_REASONING")
        if endpoint in DEEPSEEK:
            if effort == "none":
                return {"thinking": {"type": "disabled"}}
            return {"thinking": {"type": "enabled"}, "reasoning_effort": effort}
        return {"reasoning_effort": effort}
    if openai(settings) and name in GPT6:
        return {"reasoning_effort": "none" if name in GPT6_WITH_OFF else "low"}
    if deepseek_flash(settings) and output_name in DEEPSEEK_LEGACY_OFF:
        return {"thinking": {"type": "disabled"}}
    return {}


def reasoning_view(settings, output_name):
    params = reasoning_parameters(settings, output_name)
    effective = "none" if params.get("thinking", {}).get("type") == "disabled" else params.get("reasoning_effort")
    return {"selected": settings.model_reasoning_effort or "legacy", "parameters": params,
            "label": EFFORT_LABELS[effective] if effective else "服务商默认（沿用原策略）"}


def request_timeouts(settings, scoped):
    """Use the resolved task connection, not the client's startup connection."""
    connect, read, total = settings.model_connect_timeout, settings.model_read_timeout, settings.model_total_timeout
    if scoped and openai(settings):
        # Preserve explicit short deadlines used by callers and offline tests.
        if connect == 5:
            connect = 15
        if read == 60:
            read = 300
        if total == 75:
            total = 360
    return httpx.Timeout(read, connect=connect), total


def local_openai_proxy():
    """Honor only loopback HTTP CONNECT proxies. TLS still terminates at OpenAI."""
    proxy = urllib.request.getproxies().get("https", "")
    match = re.fullmatch(r"http://(?:127[.]0[.]0[.]1|localhost|\[::1\]):([0-9]{1,5})/?", proxy, re.I)
    if match and 0 < int(match[1]) <= 65535 and not urllib.request.proxy_bypass("api.openai.com"):
        return proxy
    return None


class ModelClient:
    def __init__(self, settings, transport=None):
        self.settings = settings
        self.allow_proxy = transport is None
        self.client = httpx.AsyncClient(
            transport=transport, follow_redirects=False, trust_env=False,
            timeout=httpx.Timeout(settings.model_read_timeout, connect=settings.model_connect_timeout),
        )

    async def close(self):
        await self.client.aclose()

    async def complete(self, instructions, source, output_type, *, settings=None, record_usage=None,
                       partial_field=None, max_output_tokens=None):
        settings = settings or self.settings
        if not settings.model_configured:
            raise ModelError("MODEL_CONFIG_REQUIRED")
        request, reasoning = self.payload(settings,instructions,source,output_type,max_output_tokens)
        payload = response = None
        started = time.monotonic()
        phase = None
        try:
            response = await self._send(settings, request, partial_field == "segments")
            if response.is_success or record_usage is not None or response.status_code in (400,403,404,422,429):
                try:
                    payload = response.json()
                except ValueError:
                    pass
            failure = payload.get("error") if isinstance(payload, dict) else None
            if (settings.model_reasoning_effort and response.status_code in (400, 422) and
                    isinstance(failure, dict) and failure.get("param") in {"reasoning_effort", "thinking", "thinking.type"}):
                raise ModelError("MODEL_REASONING")
            if output_type.__name__ in ("FinalReview","Understanding") and response.is_success:
                try:
                    payload = json.loads(response.content, object_pairs_hook=unique_object)
                    invalid_if(not isinstance(payload["choices"],list) or len(payload["choices"]) != 1)
                    reason = payload["choices"][0]["finish_reason"]
                    if reason != "stop":
                        raise ModelError("MODEL_LENGTH" if reason=="length" else "MODEL_OUTPUT_INVALID")
                    json.loads(payload["choices"][0]["message"]["content"],object_pairs_hook=unique_object)
                except (KeyError,IndexError,TypeError,ValueError):
                    raise ModelError("MODEL_OUTPUT_INVALID") from None
            return self._response(response, payload, partial_field)
        except ModelError as error:
            phase = getattr(error, "timeout_phase", None)
            raise
        finally:
            if record_usage is not None:
                record_usage(replace(response_usage(payload, request), reasoning_effort=reasoning["selected"],
                                     reasoning_parameters=reasoning["parameters"], output_limit=max_output_tokens,
                                     elapsed_ms=round(1000*(time.monotonic()-started)), timeout_phase=phase,
                                     http_status=response.status_code if response is not None else None,
                                     provider_id=response.headers.get("x-request-id") if response is not None else None))

    @staticmethod
    def payload(settings,instructions,source,output_type,max_output_tokens):
        request = {
            "model": settings.model_name,
            "stream": False,
            "messages": [
                {"role": "system", "content": instructions},
                {"role": "user", "content": json.dumps(source, ensure_ascii=False, separators=(",",":"))},
            ],
        }
        reasoning = reasoning_view(settings, output_type.__name__)
        request.update(reasoning["parameters"])
        official = openai(settings)
        name = settings.model_name.lower()
        if max_output_tokens is not None:
            request["max_completion_tokens" if official else "max_tokens"] = max_output_tokens
        mode = settings.model_response_format
        if official and name in GPT6:
            mode = "json_schema"
        if deepseek_flash(settings) or settings.model_base_url.rstrip("/") in {
            "https://api.deepseek.com", "https://api.deepseek.com/v1"
        }:
            mode = "json_object"
            request["messages"][0]["content"] += " Return a JSON object."
        if mode == "json_object":
            request["response_format"] = {"type": "json_object"}
        elif mode == "json_schema":
            request["response_format"] = {
                "type": "json_schema", "json_schema": {
                    "name": output_type.__name__, "strict": True,
                    "schema": strict_schema(output_type.model_json_schema()),
                },
            }
        return request, reasoning

    async def _send(self, settings, request, scoped=False):
        timeout, total = request_timeouts(settings, scoped)
        started = time.monotonic()
        try:
            async with asyncio.timeout(total):
                base = settings.model_base_url.rstrip("/")
                if base == "https://api.openai.com":
                    base += "/v1"
                proxy = local_openai_proxy() if self.allow_proxy and openai(settings) else None
                # Read the current setting on each request. Never replay on route failure.
                route = (httpx.AsyncClient(proxy=proxy, trust_env=False, follow_redirects=False)
                         if proxy else nullcontext(self.client))
                async with route as client:
                    response = await client.post(
                        base + "/chat/completions",
                        headers={"Authorization": f"Bearer {settings.model_api_key}"},
                        json=request, timeout=timeout,
                    )
        except (TimeoutError, httpx.TimeoutException) as exc:
            phase = {httpx.ReadTimeout: "read", httpx.ConnectTimeout: "connect",
                     httpx.WriteTimeout: "write", httpx.PoolTimeout: "pool"}.get(type(exc), "total")
            logging.getLogger("workbench").warning(
                "event=model_timeout phase=%s elapsed_ms=%d connect_s=%s read_s=%s total_s=%s",
                phase, round((time.monotonic()-started)*1000), timeout.connect, timeout.read, total)
            error = ModelError("MODEL_TIMEOUT", automatic=not scoped)
            error.timeout_phase = phase
            raise error from None
        except httpx.TransportError:
            raise ModelError("MODEL_NETWORK" if scoped else "MODEL_UNAVAILABLE", automatic=True) from None
        except (httpx.InvalidURL, ValueError):
            raise ModelError("MODEL_ENDPOINT") from None
        return response

    @staticmethod
    def _response(response, payload, partial_field):
        failure = payload.get("error") if isinstance(payload, dict) else None
        code = failure.get("code") if isinstance(failure, dict) else None
        scoped = partial_field == "segments"
        if response.status_code == 402 or code in ("insufficient_quota", "billing_hard_limit_reached"):
            raise ModelError("MODEL_QUOTA")
        if code == "model_not_found" or (scoped and response.status_code == 404):
            raise ModelError("MODEL_NOT_FOUND")
        if response.status_code in {401, 403}:
            raise ModelError("MODEL_AUTH")
        if response.status_code == 429:
            raise ModelError("MODEL_RATE_LIMITED", automatic=True,
                             retry_after=retry_delay(response.headers.get("Retry-After")))
        if response.status_code >= 500:
            raise ModelError("MODEL_UNAVAILABLE", automatic=True,
                             retry_after=retry_delay(response.headers.get("Retry-After")))
        if not response.is_success:
            raise ModelError("MODEL_ENDPOINT")
        try:
            choice = payload["choices"][0]
            reason = choice.get("finish_reason")
            if scoped and reason == "length" and not (choice.get("message") or {}).get("content"):
                raise ModelError("MODEL_LENGTH")
            content = choice["message"]["content"].strip()
            invalid_if(reason == "content_filter" or (reason == "length" and partial_field is None))
            fence = re.fullmatch(r"\x60{3}(?:json)?\s*(.*?)\s*\x60{3}", content, re.I | re.S)
            content = fence[1] if fence else content
            try:
                result = json.loads(content)
            except ValueError:
                if scoped:
                    content = re.sub(r"\A`{3}(?:json)?\s*", "", content, flags=re.I)
                    return {"segments": recover_complete_items(content, partial_field),
                            "_failure": "MODEL_LENGTH" if reason == "length" else
                            "MODEL_JSON" if content.startswith("{") else "MODEL_OUTPUT_INVALID"}
                if reason != "length":
                    raise
                content = re.sub(r"\A\x60{3}(?:json)?\s*", "", content, flags=re.I)
                if not (items := recover_complete_items(content, partial_field)):
                    raise
                result = {partial_field: items}
            invalid_if(not isinstance(result, dict))
            if scoped:
                result.pop("_failure", None)
                if reason == "length":
                    result["_failure"] = "MODEL_LENGTH"
            return result
        except (ValueError, TypeError, KeyError, IndexError, AttributeError):
            raise ModelError("MODEL_OUTPUT_INVALID") from None


def unique_object(pairs):
    result = dict(pairs)
    invalid_if(len(result)!=len(pairs))
    return result


def strict_schema(value):
    """Use the strict object subset while leaving richer checks to Pydantic."""
    if isinstance(value, list):
        return [strict_schema(item) for item in value]
    if not isinstance(value, dict):
        return value
    schema = {}
    for key, item in value.items():
        if key in {"properties", "$defs"}:
            # Entries here are user-facing field or type names, including a field named "title".
            schema[key] = {name: strict_schema(definition) for name, definition in item.items()}
        elif key not in {"default", "title", "minLength", "maxLength", "maxItems"}:
            schema[key] = strict_schema(item)
    if schema.get("type") == "object":
        schema["additionalProperties"] = False
        schema["required"] = list(schema.get("properties", {}))
    return schema
