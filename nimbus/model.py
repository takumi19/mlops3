import asyncio
import json
import os

import httpx

from .common import SETTINGS, canonical


class Limit(Exception):
    pass


class ProviderError(Exception):
    def __init__(self, status, retry_after=0):
        self.status = status
        self.retry_after = retry_after


class Budget:
    def __init__(self):
        self.attempts = 0
        self.remaining = SETTINGS["output_tokens"]
        self.tools = 0


async def completion(client, messages, budget, trace, purpose, prompt_hash, fault=""):
    encoded = canonical(messages).encode()
    if len(encoded) > SETTINGS["input_bytes"]:
        raise Limit("Размер входа модели")
    # Reserve the full max_tokens, including failed attempts with unknown usage.
    per_call = SETTINGS["plan_tokens"] if purpose == "plan" else SETTINGS["answer_tokens"]
    emitted = False
    for attempt in range(SETTINGS["retries"] + 1):
        cap = min(per_call, budget.remaining)
        if budget.attempts >= SETTINGS["llm_attempts"] or cap < 1:
            raise Limit("Бюджет модели")
        budget.attempts += 1
        budget.remaining -= cap
        try:
            with trace.step("llm", purpose=purpose, attempt=attempt + 1,
                            model=SETTINGS["model"], revision=SETTINGS["model_revision"],
                            prompt=prompt_hash, max_tokens=cap, temperature=SETTINGS["temperature"],
                            seed=SETTINGS["seed"], context=messages, first_ms=None, usage=None,
                            cost_reason="local_gpu_no_monetary_rate") as event:
                start = trace.ms()
                body = dict(model=SETTINGS["model"], messages=messages, max_tokens=cap,
                            temperature=SETTINGS["temperature"], seed=SETTINGS["seed"],
                            stream=True, stream_options={"include_usage": True})
                if purpose == "plan" and os.getenv("MODEL_MODE") != "fake":
                    body["structured_outputs"] = {"choice": ["search_knowledge", "get_account", "get_service_status", "none"]}
                headers = {"x-fault": fault} if fault and os.getenv("MODEL_MODE") == "fake" else {}
                headers["x-attempt"] = str(attempt + 1)
                async with client.stream("POST", "/v1/chat/completions", json=body, headers=headers,
                                         timeout=SETTINGS["model_timeout"]) as response:
                    event["http_status"] = response.status_code
                    if response.status_code != 200:
                        delay = response.headers.get("retry-after", "0")
                        raise ProviderError(response.status_code, float(delay) if delay.isdecimal() else 0)
                    done = False
                    async for line in response.aiter_lines():
                        if not line.startswith("data: "):
                            continue
                        value = line[6:]
                        if value == "[DONE]":
                            done = True
                            break
                        data = json.loads(value)
                        if data.get("usage"):
                            event["usage"] = data["usage"]
                        if not data.get("choices"):
                            continue
                        choice = data["choices"][0]
                        if choice.get("finish_reason"):
                            event["finish_reason"] = choice["finish_reason"]
                        content = choice.get("delta", {}).get("content")
                        if content:
                            if not emitted:
                                event["first_ms"] = round(trace.ms() - start, 3)
                            emitted = True
                            yield content
                    if not done:
                        raise httpx.RemoteProtocolError("unfinished SSE")
                if event["usage"] is not None:
                    budget.remaining += max(0, cap - event["usage"]["completion_tokens"])
                if event.get("finish_reason") == "length":
                    raise Limit("Превышен лимит вывода")
            return
        except (httpx.TransportError, ProviderError, json.JSONDecodeError) as exc:
            if isinstance(exc, ProviderError) and exc.status == 429:
                budget.remaining += cap
            retryable = not isinstance(exc, ProviderError) or exc.status == 429 or exc.status >= 500
            if emitted or not retryable or attempt == SETTINGS["retries"]:
                raise
            delay = exc.retry_after if isinstance(exc, ProviderError) else 0
            await asyncio.sleep(max(0.2 * (attempt + 1), delay))
