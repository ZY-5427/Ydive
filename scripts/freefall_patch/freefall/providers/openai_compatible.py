"""OpenAI-compatible Chat Completions streaming: Ollama, LM Studio, vLLM, any
server that speaks /v1/chat/completions. OpenRouter subclasses this."""

from __future__ import annotations

import os

from typing import AsyncIterator, Sequence
from urllib.parse import urlsplit

from ..commands import model_space
from ..config import _is_loopback
from ..redact import redact_provider_text
from ._http import sse_json
from .base import Frame, Message, ProviderError, StreamTiming, ToolSpec

OLLAMA_PORT = 11434
# Thinking off on Ollama. /v1/chat/completions reads `reasoning_effort`
# ("none" turns thinking off; GPT-OSS maps it to "low"); the native /api/chat
# reads `think`. Ollama ignores fields it does not know, so both are sent and
# whichever this Ollama version reads takes effect.
OLLAMA_THINK_OFF = {"reasoning_effort": "none", "think": False}


def build_payload(model: str, messages: list[Message], images: Sequence[Frame], max_tokens: int) -> dict:
    out: list[dict] = [{"role": m.role, "content": m.content} for m in messages]
    if images:
        if not out or out[-1]["role"] != "user":
            out.append({"role": "user", "content": ""})
        text = out[-1]["content"]
        parts: list[dict] = [{"type": "image_url", "image_url": {"url": f.data_url()}} for f in images]
        if text:
            parts.append({"type": "text", "text": text})
        out[-1]["content"] = parts
    return {
        "model": model,
        "messages": out,
        "stream": True,
        "max_tokens": max_tokens,
        "temperature": 0.2,
        "stream_options": {"include_usage": True},
    }


class OpenAICompatibleProvider:
    supports_images = True
    supports_audio_in = False
    vendor = "openai-compatible"

    def __init__(
        self,
        model: str,
        api_key: str | None,
        base_url: str,
        vendor: str | None = None,
        think_off: bool = False,
        reasoning_effort: str = "",
    ):
        if vendor:
            self.vendor = vendor
        # Ollama thinking models spend seconds thinking before the first
        # command line; off unless config keeps it on (is_ollama, create).
        self.think_off = think_off
        # Config reasoning_effort, only from create() below: the OpenRouter,
        # DeepSeek and Vercel subclasses build their own and never send it.
        self.reasoning_effort = reasoning_effort.strip()
        self.model = model
        self.name = f"{self.vendor}:{model}"
        self._key = api_key
        self.base_url = base_url
        self.timing = StreamTiming()
        if "doubao" in model.lower() or "seed" in model.lower():
            from ..commands import NORM1000
            self.coordinate_space = NORM1000
        else:
            self.coordinate_space = model_space(model)

    def headers(self) -> dict[str, str]:
        h = {"content-type": "application/json"}
        if self._key:
            h["authorization"] = f"Bearer {self._key}"
        return h

    def payload(self, messages: list[Message], images: Sequence[Frame], max_tokens: int) -> dict:
        p = build_payload(self.model, messages, images, max_tokens)
        import os
        ml = self.model.lower()
        is_doubao = "doubao" in ml or "seed" in ml
        if is_doubao:
            # Volcengine Ark Doubao Seed 2.x uses thinking: {type: enabled/disabled};
            # toggle driven by FREEFALL_ARK_THINKING (1=enabled, 0=disabled).
            thk = os.environ.get("FREEFALL_ARK_THINKING", "1").strip().lower()
            if thk in ("0", "off", "no", "false", "disabled"):
                p["thinking"] = {"type": "disabled"}
            else:
                p["thinking"] = {"type": "enabled"}
                eff = os.environ.get("FREEFALL_ARK_EFFORT", "").strip().lower()
                if eff in ("low", "medium", "high"):
                    p["reasoning_effort"] = eff
            p["temperature"] = 0.1
            return p
        # Model does not accept ANY reasoning/thinking parameter: omit them completely.
        if os.environ.get("FREEFALL_THINK_NONE_PARAM") == "1":
            return p
        # Runtime-selected thinking effort from voice settings (env vars) overrides defaults.
        env_eff = os.environ.get("FREEFALL_REASONING_EFFORT", "").strip().lower()
        if env_eff in ("none", "off", "disabled") or os.environ.get("FREEFALL_THINK_OFF") == "1":
            p.update(OLLAMA_THINK_OFF)
            p["reasoning_effort"] = "none"
        elif env_eff:
            if env_eff in ("minimal", "max"):
                # Map extreme labels safely for standard OpenAI-compatible servers
                p["reasoning_effort"] = "low" if env_eff == "minimal" else "high"
            else:
                p["reasoning_effort"] = env_eff
        elif self.think_off:
            p.update(OLLAMA_THINK_OFF)
        elif self.reasoning_effort:
            p["reasoning_effort"] = self.reasoning_effort
        return p

    async def stream(
        self,
        messages: list[Message],
        *,
        images: Sequence[Frame] = (),
        tools: Sequence[ToolSpec] = (),
        max_tokens: int = 800,
    ) -> AsyncIterator[str]:
        if not self.base_url:
            raise ProviderError(f"no base URL for {self.vendor}")
        from ..brain.dsml import DSMLFilter, tool_call_to_line

        dsml_filter = DSMLFilter()
        tc_buf: dict[int, dict] = {}
        emitted_tc: set[int] = set()
        self.timing = StreamTiming()
        async for ev in sse_json(
            f"{self.base_url}/chat/completions",
            headers=self.headers(),
            payload=self.payload(messages, images, max_tokens),
            timing=self.timing,
            base_url=self.base_url,
            model_spec=self.name,
        ):
            if "error" in ev:
                err = ev["error"]
                msg = err.get("message", "") if isinstance(err, dict) else str(err)
                raise ProviderError(f"{self.vendor} error: {redact_provider_text(msg)[:200]}")
            for choice in ev.get("choices") or []:
                delta = choice.get("delta") or {}
                text = delta.get("content")
                if text:
                    self.timing.mark_token()
                    yield dsml_filter.feed(text)
                # Some gateways/models emit OpenAI-style tool_calls instead of content.
                # Buffer per tool index and emit plain command lines as soon as complete.
                for tc in (delta.get("tool_calls") or []):
                    idx = int(tc.get("index") or 0)
                    slot = tc_buf.setdefault(idx, {"name": "", "args": ""})
                    fn = tc.get("function") or {}
                    if fn.get("name"):
                        slot["name"] = fn["name"]
                    if fn.get("arguments"):
                        slot["args"] += fn["arguments"]
                if choice.get("finish_reason") == "length":
                    self.timing.truncated = True
            usage = ev.get("usage")
            if usage:
                self.timing.input_tokens = usage.get("prompt_tokens")
                self.timing.output_tokens = usage.get("completion_tokens")
        tail = dsml_filter.flush()
        if tail:
            yield tail
        for idx in sorted(tc_buf):
            if idx not in emitted_tc and tc_buf[idx]["name"]:
                line = tool_call_to_line(tc_buf[idx]["name"], tc_buf[idx]["args"])
                if line:
                    yield line + "\n"
        self.timing.mark_done()


def is_ollama(vendor: str, base_url: str) -> bool:
    """The `ollama:` spec, or any compatible spec at Ollama's port on this Mac."""
    if vendor == "ollama":
        return True
    try:
        parts = urlsplit(base_url)
        return parts.port == OLLAMA_PORT and _is_loopback(parts.hostname)
    except ValueError:
        return False


def create(model: str, config, vendor: str = "openai-compatible") -> OpenAICompatibleProvider:
    key_vendor = vendor if vendor in config.key_envs else "openai-compatible"
    base_url = config.base_url(vendor)
    think_off = is_ollama(vendor, base_url) and not config.ollama_think(model)
    return OpenAICompatibleProvider(
        model,
        config.api_key(key_vendor),
        base_url,
        vendor=vendor,
        think_off=think_off,
        reasoning_effort=config.reasoning_effort,
    )
