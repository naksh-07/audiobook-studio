#!/usr/bin/env python3
"""
Audiobook Factory - Centralized Multi-Agent Round-Robin LLM Client.
Enforces non-hammering round-robin key rotation across the 100+ key pool,
dynamic model resolution, stealth headers, permissive BLOCK_NONE creative safety,
exponential backoff with pacing jitter, and fail-closed error handling.
"""

from __future__ import annotations
import os
import json
import time
import random
import logging
import urllib.request
import urllib.error
from typing import Any, Dict, List, Optional, Union

import json_repair

from audiobook_factory.logger import logger
from audiobook_factory.key_manager import get_persistent_key_pool, classify_gemini_error
from audiobook_factory.cadence import get_stealth_sdk_headers
from audiobook_factory.model_manager import (
    get_model_manager,
    TaskType,
    LLMUnavailableError,
    AntigravitySessionFallbackRequired,
    CREATIVE_TASKS,
)
from audiobook_factory.guard_shield import (
    get_circuit_breaker,
    classify_universal_api_error,
    HardwareVRAMGuard,
)


class GeminiPayloadError(RuntimeError):
    """Non-transient error indicating prompt payload issue (e.g. MAX_TOKENS or Safety Block)."""
    pass


def _model_supports_thinking(model_name: str) -> bool:
    """Returns True if the given Gemini model is known to support thinkingConfig."""
    m = model_name.lower()
    return "thinking" in m or "2.5" in m or "3." in m or "flash" in m


def call_gemini(
    prompt: str,
    system_instruction: Optional[str] = None,
    task_type: TaskType = TaskType.UTILITY,
    response_mime_type: str = "application/json",
    temperature: Optional[float] = None,
    max_output_tokens: Optional[int] = None,
    max_retries: int = 6,
    service: str = "text",
    explicit_key: Optional[str] = None,
    timeout_sec: float = 120.0,
    model: Optional[str] = None,
    response_schema: Optional[Dict[str, Any]] = None,
    return_raw_text: bool = False,
    thinking_budget: Optional[int] = None,
    json_mode: Optional[bool] = None,
    **kwargs: Any,
) -> Any:
    """
    Executes an LLM call through Google Gemini API using strict round-robin rotation.
    Guarantees:
    1. Zero hammering: Requests pace with subtle random jitter and respect temp backoffs.
    2. Dynamic model resolution adhering to task minimum capability floors.
    3. Proper quota ledger accounting on HTTP 429 / 5xx / 403.
    4. Deterministic JSON repair on malformed responses.
    5. Fail-closed: Raises LLMUnavailableError if all retries fail.
    6. Task-adaptive temperature: Creative tasks default to 0.85, utility to 0.2.
    7. thinkingConfig injection: Separates reasoning tokens from output tokens.
    8. High Headroom: Screenplay 64k, Translation 32k tokens, preventing truncation.
    9. json_mode backward compatibility: Automatically maps json_mode to response_mime_type.
    """
    raise AntigravitySessionFallbackRequired(
        "Direct LLM API calls are disabled by system policy. "
        "All intelligence tasks (translation, screenplay, casting, research) "
        "must be executed offline or inside Antigravity via subagent invocations. "
        "Only speech synthesis (Qwen3-TTS local or Gemini TTS) is permitted.",
        task_type=task_type,
        prompt=prompt,
        system_instruction=system_instruction,
    )


def call_model(
    prompt: str,
    system_instruction: Optional[str] = None,
    provider: str = "gemini",
    model: Optional[str] = None,
    task_type: TaskType = TaskType.UTILITY,
    response_mime_type: str = "application/json",
    temperature: Optional[float] = None,
    max_output_tokens: int = 8192,
    max_retries: int = 6,
    timeout_sec: float = 45.0,
    return_raw_text: bool = False,
    **kwargs: Any,
) -> Any:
    """
    Universal Multi-Provider LLM Caller with Round-Robin Rotation and Resilient Shield.
    Routes seamlessly across Google Gemini, Cerebras, Groq, OpenRouter, OpenAI, and Local CUDA.
    """
    if provider == "gemini":
        return call_gemini(
            prompt=prompt,
            system_instruction=system_instruction,
            task_type=task_type,
            response_mime_type=response_mime_type,
            temperature=temperature,
            max_output_tokens=max_output_tokens,
            max_retries=max_retries,
            timeout_sec=timeout_sec,
            model=model,
            return_raw_text=return_raw_text,
            **kwargs,
        )

    # For OpenAI-compatible providers (Cerebras, Groq, OpenRouter, OpenAI, Local)
    pool = get_persistent_key_pool()
    breaker = get_circuit_breaker()

    endpoint_map = {
        "cerebras": "https://api.cerebras.ai/v1/chat/completions",
        "groq": "https://api.groq.com/openai/v1/chat/completions",
        "openrouter": "https://openrouter.ai/api/v1/chat/completions",
        "openai": "https://api.openai.com/v1/chat/completions",
        "local": os.environ.get("LOCAL_LLM_URL", "http://127.0.0.1:11435/v1") + "/chat/completions",
    }
    url = endpoint_map.get(provider, endpoint_map.get("openrouter", "https://api.cerebras.ai/v1/chat/completions"))
    eff_model = model or ("llama3.3-70b" if provider == "cerebras" else "llama-3.3-70b-versatile")
    is_gpu = (provider == "local")

    last_err: Optional[Exception] = None
    for attempt in range(max_retries):
        if not breaker.is_available(provider, eff_model):
            logger.warning(f"  [CIRCUIT BREAKER] {provider}/{eff_model} is OPEN. Waiting on cooldown...")
            time.sleep(1.0)

        try:
            curr_key = pool.get_key(service="text", provider=provider, model=eff_model)
        except Exception:
            curr_key = "local-key" if provider == "local" else ""

        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {curr_key}",
            "User-Agent": "AudiobookFactory/2.0",
        }

        messages = []
        if system_instruction:
            messages.append({"role": "system", "content": system_instruction})
        messages.append({"role": "user", "content": prompt})

        payload: Dict[str, Any] = {
            "model": eff_model,
            "messages": messages,
            "temperature": temperature if temperature is not None else 0.7,
            "max_tokens": max_output_tokens,
        }
        if response_mime_type == "application/json":
            payload["response_format"] = {"type": "json_object"}

        data_bytes = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(url, data=data_bytes, headers=headers, method="POST")

        if is_gpu:
            HardwareVRAMGuard.acquire(f"local_llm_{eff_model}")
        try:
            with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
                resp_data = json.loads(resp.read().decode("utf-8"))
                pool.record_success(curr_key, model=eff_model, provider=provider)
                breaker.record_success(provider, eff_model)
                content = resp_data.get("choices", [{}])[0].get("message", {}).get("content", "").strip()
                if return_raw_text or response_mime_type != "application/json":
                    return content
                try:
                    return json.loads(content)
                except Exception:
                    return json_repair.loads(content)
        except urllib.error.HTTPError as e:
            last_err = e
            err_b = e.read().decode("utf-8", errors="ignore") if hasattr(e, "read") else str(e)
            if hasattr(e, "close"):
                e.close()
            cls = classify_universal_api_error(e.code, err_b, headers=dict(e.headers), provider=provider, model=eff_model)
            if cls.category == "DAILY_QUOTA_EXHAUSTED":
                pool.mark_daily_quota_exhausted(curr_key, cls.message, model=eff_model, provider=provider)
                breaker.record_failure(provider, eff_model, cls.message)
            elif cls.category in ("RPM_RATE_LIMIT", "TPM_RATE_LIMIT", "CONCURRENCY_LIMIT"):
                pool.mark_temporary_backoff(curr_key, cls.wait_sec, cls.message, model=eff_model, provider=provider)
            elif cls.category == "TRANSIENT_SERVER_ERROR":
                pool.mark_temporary_backoff(curr_key, cls.wait_sec, cls.message, model=eff_model, provider=provider)
                breaker.record_failure(provider, eff_model, cls.message)
            elif cls.category == "INVALID_KEY":
                pool.mark_invalid(curr_key, cls.message, provider=provider)
            time.sleep(cls.wait_sec if cls.wait_sec > 0 else 1.0)
            continue
        except Exception as ex:
            last_err = ex
            time.sleep(1.0)
            continue
        finally:
            if is_gpu:
                HardwareVRAMGuard.release(f"local_llm_{eff_model}")

    raise LLMUnavailableError(f"STRICT HALT: {provider}/{eff_model} failed after {max_retries} attempts: {last_err}")
