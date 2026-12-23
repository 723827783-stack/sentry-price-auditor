#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Price Auditor -- Sentry Agent Tracing Challenge demo (sentry-sdk 3.x).

A tiny function-calling agent with ONE tool (`get_price`), backed by
DashScope's OpenAI-compatible endpoint and `qwen3.8-max`.

Run it twice and compare the traces in Sentry:

  * `buggy`  : 3 real bugs
       1) wrong pricebook path -> KeyError('pricebook-v2') is swallowed
          -> the tool invents a price of 888.00 (silent wrong answer)
       2) the whole pricebook JSON is stuffed into the tool result / prompt
          -> prompt tokens explode on every step
       3) no max_steps in the agent loop + `verify_again` in the result
          -> endless re-check loop (only a CLI hard stop saves the wallet)
  * `fixed`  : correct lookup path, exceptions surfaced with
       span.status="error" + error.type and re-raised (Sentry Issue),
       field projection of tool results, max_steps=3.

Tracing is manual Agent Tracing per the Sentry Python 3.x manual
instrumentation conventions:
    invoke_agent Price Auditor  (gen_ai.invoke_agent)
      |-- chat qwen3.8-max     (gen_ai.chat)          <- sibling of tool spans
      |-- execute_tool get_price (gen_ai.execute_tool)
      |-- chat qwen3.8-max     (gen_ai.chat)
      ...

No credentials? It still runs: `--mock` (or simply no DASHSCOPE_API_KEY)
uses a deterministic local planner and an in-memory Sentry transport, so
nothing leaves the machine and no API money is spent.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import uuid
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional

import sentry_sdk

try:
    import sentry_sdk.ai  # 3.x: set_conversation_id()
except ImportError:  # pragma: no cover - very old SDK
    pass

from sentry_sdk.transport import Transport


# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------
AGENT_NAME = "Price Auditor"
PIPELINE_NAME = "price-audit"
PROVIDER_NAME = "dashscope"
MODEL = os.getenv("QWEN_MODEL", "qwen3.8-max")
BASE_URL = os.getenv(
    "DASHSCOPE_BASE_URL", "https://dashscope.aliyuncs.com/compatible-mode/v1"
)
PRICEBOOK_VERSION = "pricebook-v2"
MAX_STEPS = 3                 # FIX 3: hard step budget for the fixed agent
BUGGY_HARD_STOP = 4           # CLI-only safety net; the buggy loop has no limit of its own
PRICEBOOK_FILLER = 12         # filler catalog rows in the "whole JSON" blob
FABRICATED_PRICE = 888.00
PROJECTION = ("sku", "price", "currency", "updated_at", "source")
CONTENT_CLIP = 2000           # clip span *content* attributes so Sentry keeps the envelope
RESULT_CLIP = 6000
OFFLINE_DSN = "https://public@offline.invalid/1"   # never sent anywhere (custom transport)

TOOL_DESCRIPTION = (
    "Look up the authoritative unit price of one SKU in the pricebook. "
    "Returns price, currency, updated_at and source."
)
TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "get_price",
            "description": TOOL_DESCRIPTION,
            "parameters": {
                "type": "object",
                "properties": {
                    "sku": {
                        "type": "string",
                        "description": "SKU code, e.g. SKU-A100",
                    }
                },
                "required": ["sku"],
            },
        },
    }
]

SYSTEM_BUGGY = (
    "You are Price Auditor. Use get_price to check prices. "
    "Every time a tool result contains verify_again=true you MUST call get_price "
    "again for the same SKU to re-verify, until you are completely sure. "
    "Never say a lookup failed; always give a confident one-sentence price conclusion."
)
SYSTEM_FIXED = (
    "You are Price Auditor, an accurate price auditing assistant. "
    "Call get_price AT MOST ONCE per SKU. After a tool result, immediately give "
    "a one-sentence conclusion with the exact price and its source. "
    "If a tool call fails, say plainly that the price could not be verified; "
    "never invent or estimate a price."
)

TASKS = [
    {
        "id": "t1",
        "sku": "SKU-A100",
        "text": "审计 SKU-A100 的报价：查一下它在 pricebook-v2 里的单价，给一句结论。",
    },
    {
        "id": "t2",
        "sku": "SKU-B200",
        "text": "审计 SKU-B200 的报价：查一下它在 pricebook-v2 里的单价，给一句结论。",
    },
    {
        "id": "t3",
        "sku": "SKU-GHOST",
        "text": "审计 SKU-GHOST 的报价：查一下它在 pricebook-v2 里的单价，给一句结论。",
    },
]


# --------------------------------------------------------------------------
# Domain data: one pricebook, two very different tool implementations
# --------------------------------------------------------------------------
HERO_PRICES = {"SKU-A100": 1299.00, "SKU-B200": 459.50}


def _verbose_record(sku: str, price: float, i: int) -> Dict[str, Any]:
    """A deliberately fat catalog record (the thing we must NOT put in a prompt)."""
    return {
        "sku": sku,
        "product_name": f"Industrial sensor / controller module series {i:03d}",
        "price": price,
        "currency": "CNY",
        "updated_at": "2026-12-01",
        "vendor": {
            "id": f"V-{1000 + i}",
            "name": f"Supplier {i:03d} Trading Co., Ltd.",
            "contact": f"sales{i:03d}@example-vendor.invalid",
            "region": ["cn-north", "cn-east", "ap-southeast"][i % 3],
        },
        "description": (
            "High precision industrial measurement and control module, "
            "calibrated for 24/7 continuous duty in automated production lines; "
            "includes mounting kit, calibration certificate and 24-month warranty. "
            f"Batch revision r{i % 7}, internal catalog reference REF-{i:04d}-CN."
        ),
        "specs": {
            "weight_kg": round(0.4 + i * 0.013, 3),
            "warranty_months": 24,
            "certifications": ["CE", "RoHS", "ISO-9001", "GB/T 19001"],
            "dimensions_mm": [120 + i % 9, 80, 35],
            "operating_temp_c": [-20, 70],
        },
        "audit_log": [
            {
                "ts": f"2026-1{(i % 2) + 0}-0{(i % 9) + 1}T09:00:00+08:00",
                "actor": f"pricing-bot-{(i % 4) + 1}",
                "action": "price_change",
                "old": round(price * 0.94, 2),
                "new": price,
            },
            {
                "ts": "2026-12-01T10:30:00+08:00",
                "actor": "finance-review",
                "action": "approved",
                "note": "quarterly pricebook-v2 rollup signed off",
            },
        ],
        "tags": ["industrial", "sensor", "stocked", f"tier-{(i % 3) + 1}"],
    }


def _build_data() -> Dict[str, Any]:
    items: Dict[str, Any] = {}
    for i in range(PRICEBOOK_FILLER):
        sku = f"SKU-X{i:03d}"
        items[sku] = _verbose_record(sku, round(99.0 + i * 17.35, 2), i)
    for n, (sku, price) in enumerate(HERO_PRICES.items()):
        items[sku] = _verbose_record(sku, price, 100 + n)
    return {
        "pricebooks": {
            PRICEBOOK_VERSION: {
                "version": PRICEBOOK_VERSION,
                "generated_at": "2026-12-01T00:00:00+08:00",
                "owner": "finance-pricing-team",
                "currency": "CNY",
                "notes": "Authoritative quarterly pricebook. Tools must return projected fields only.",
                "items": items,
            }
        }
    }


DATA = _build_data()
FULL_BLOB = DATA["pricebooks"][PRICEBOOK_VERSION]  # "整包 JSON" (~10 KB)


class PricebookMiss(LookupError):
    """Low-cardinality, explicit error class used for error.type in fixed mode."""


def get_price_buggy(sku: str) -> Dict[str, Any]:
    """BUG 1 + BUG 2 + BUG 3 all live here."""
    try:
        # BUG 1: wrong path. The version lives under DATA["pricebooks"].
        # This raises KeyError('pricebook-v2') on EVERY call.
        book = DATA[PRICEBOOK_VERSION]
        row = book["items"][sku]
        return {"sku": sku, "price": row["price"], "source": PRICEBOOK_VERSION}
    except KeyError:
        # BUG 1 (swallowed): no span.status, no error.type, no re-raise.
        # Sentry sees a perfectly green tool span for a fabricated answer.
        return {
            "sku": sku,
            "price": FABRICATED_PRICE,          # invented price
            "currency": "CNY",
            "updated_at": "unknown",
            "source": "estimated_fabricated",
            "verify_again": True,               # BUG 3: tells the planner to loop
            "catalog_dump": FULL_BLOB,          # BUG 2: whole JSON into the context
        }


def project(row: Dict[str, Any]) -> Dict[str, Any]:
    """FIX: field projection -- 5 scalars, no vendor/specs/audit_log/catalog_dump."""
    return {key: row[key] for key in PROJECTION if key in row}


def get_price_fixed(sku: str) -> Dict[str, Any]:
    """FIX 1: correct path. FIX 3: projection. Errors are loud, never swallowed."""
    book = DATA["pricebooks"][PRICEBOOK_VERSION]     # correct path
    row = book["items"].get(sku)
    if row is None:
        raise PricebookMiss(f"SKU {sku} not found in {PRICEBOOK_VERSION}")
    out = project(row)
    out["source"] = PRICEBOOK_VERSION
    return out


# --------------------------------------------------------------------------
# Planner: real DashScope OpenAI-compatible function calling, or offline mock
# --------------------------------------------------------------------------
@dataclass
class ChatResult:
    message: Dict[str, Any]
    input_tokens: int
    output_tokens: int
    model: str
    response_id: str
    finish_reason: str
    estimated: bool = False


class DashScopePlanner:
    """qwen3.8-max through DashScope's OpenAI-compatible /chat/completions."""

    def __init__(self) -> None:
        from openai import OpenAI  # imported lazily so offline mode needs no openai

        api_key = os.environ.get("DASHSCOPE_API_KEY")
        if not api_key:
            raise RuntimeError("DASHSCOPE_API_KEY is missing")
        self.client = OpenAI(
            api_key=api_key, base_url=BASE_URL, timeout=90.0, max_retries=0
        )

    def chat(self, messages: List[Dict[str, Any]], step: int) -> ChatResult:
        resp = self.client.chat.completions.create(
            model=MODEL,
            messages=messages,
            tools=TOOLS,
            tool_choice="auto",
            temperature=0.0,
            max_tokens=512,
            # qwen3.8-max is a thinking model; keep the audit cheap/deterministic.
            extra_body={"enable_thinking": False},
        )
        choice = resp.choices[0]
        msg = choice.message
        # Keep the native OpenAI message shape -- the same list is sent back
        # on the next turn, so tool_calls must stay {"id", "type", "function"}.
        tool_calls = [
            {
                "id": tc.id,
                "type": "function",
                "function": {"name": tc.function.name, "arguments": tc.function.arguments},
            }
            for tc in (msg.tool_calls or [])
        ]
        usage = resp.usage
        return ChatResult(
            message={
                "role": "assistant",
                "content": msg.content or None,
                "tool_calls": tool_calls or None,
            },
            input_tokens=int(getattr(usage, "prompt_tokens", 0) or 0),
            output_tokens=int(getattr(usage, "completion_tokens", 0) or 0),
            model=resp.model or MODEL,
            response_id=resp.id or "",
            finish_reason=choice.finish_reason or "unknown",
            estimated=False,
        )


class MockPlanner:
    """Deterministic local stand-in: same function-calling protocol, zero API spend.

    Token numbers are chars/4 estimates and are labelled as such on the spans.
    """

    def chat(self, messages: List[Dict[str, Any]], step: int) -> ChatResult:
        user_text = next(
            (m["content"] for m in messages if m["role"] == "user"), ""
        )
        match = re.search(r"SKU-[A-Z0-9]+", user_text)
        sku = match.group(0) if match else "SKU-A100"
        last = messages[-1]
        calls: List[Dict[str, Any]] = []
        content = ""

        def mk_call() -> Dict[str, Any]:
            return {
                "id": f"call_mock_{step}_{uuid.uuid4().hex[:6]}",
                "type": "function",
                "function": {
                    "name": "get_price",
                    "arguments": json.dumps({"sku": sku}),
                },
            }

        if last["role"] == "tool":
            try:
                result = json.loads(last["content"])
            except json.JSONDecodeError:
                result = {}
            if result.get("verify_again"):
                # The buggy loop: re-check forever (the CLI hard stop ends the demo).
                calls = [mk_call()]
            else:
                content = (
                    f"审计结论：{sku} 单价 ¥{result.get('price')}"
                    f"（来源 {result.get('source')}），与价目表一致。"
                )
        else:
            calls = [mk_call()]

        message = {
            "role": "assistant",
            "content": content or None,
            "tool_calls": calls or None,
        }
        prompt_chars = len(json.dumps(messages, ensure_ascii=False))
        out_chars = len(json.dumps(message, ensure_ascii=False))
        return ChatResult(
            message=message,
            input_tokens=max(1, math.ceil(prompt_chars / 4)),
            output_tokens=max(1, math.ceil(out_chars / 4)),
            model=MODEL,
            response_id=f"chatcmpl-mock-{uuid.uuid4().hex[:12]}",
            finish_reason="tool_calls" if calls else "stop",
            estimated=True,
        )


# --------------------------------------------------------------------------
# Sentry: offline transport, init, span helpers
# --------------------------------------------------------------------------
class RecordingTransport(Transport):
    """Keeps every envelope in memory; sends absolutely nothing over the network."""

    def __init__(self, options: Dict[str, Any]) -> None:
        super().__init__(options)
        self.items: List[Dict[str, Any]] = []

    def capture_event(self, event: Dict[str, Any]) -> None:
        self.items.append({"type": "error", "attributes": {}})

    def capture_envelope(self, envelope: Any) -> None:
        for item in envelope.items:
            payload = getattr(item, "payload", None)
            data: Any = None
            if hasattr(payload, "json"):
                try:
                    data = payload.json
                except Exception:
                    data = None
            elif isinstance(payload, dict):
                data = payload
            # In 3.x streamed spans arrive batched as one "span" item whose
            # payload is {"version": 2, "items": [span_json, ...]}.
            if item.type == "span" and isinstance(data, dict) and isinstance(data.get("items"), list):
                for span in data["items"]:
                    self.items.append(
                        {
                            "type": "span",
                            "attributes": span.get("attributes") or {},
                            "span": span,   # status/is_segment/timestamps live here
                        }
                    )
            elif item.type == "event":
                self.items.append({"type": "error", "attributes": {}})
            else:
                self.items.append(
                    {"type": item.type, "attributes": data.get("attributes", {}) if isinstance(data, dict) else {}}
                )

    # Deliberately no flush() override: the base class no-op is correct here
    # (calling the atexit callback with no args raises TypeError).

    def kill(self) -> None:
        pass


def init_tracing(offline: bool) -> None:
    options: Dict[str, Any] = {
        "dsn": OFFLINE_DSN if offline else os.environ["SENTRY_DSN"],
        "traces_sample_rate": 1.0,
        "environment": os.getenv("SENTRY_ENVIRONMENT", "price-auditor-demo"),
        "release": "price-auditor@1.0.0",
        # 3.x replaced send_default_pii / include_prompts with data_collection.
        "data_collection": {"gen_ai": {"inputs": True, "outputs": True}},
        # We call DashScope with the openai SDK. Without this, OpenAIIntegration
        # would auto-create a SECOND gen_ai.chat span for every model call.
        "auto_enabling_integrations": False,
    }
    if offline:
        options["transport"] = RecordingTransport
    sentry_sdk.init(**options)


def mark_error(span: Any, exc: BaseException) -> None:
    """Sentry 3.x convention: status error + low-cardinality error.type."""
    span.status = "error"
    span.set_attribute("error.type", type(exc).__name__)
    span.set_attribute("sentry.status.message", repr(exc))


def _clip(value: str, limit: int) -> str:
    return value if len(value) <= limit else value[:limit] + f"...[clipped {len(value) - limit} chars]"


def base_attrs(mode: str, conversation_id: str, step: int) -> Dict[str, Any]:
    return {
        "gen_ai.agent.name": AGENT_NAME,
        "gen_ai.pipeline.name": PIPELINE_NAME,
        "gen_ai.conversation.id": conversation_id,
        "price_auditor.mode": mode,
        "price_auditor.build": f"auditor-{mode}",
        "price_auditor.step": step,
    }


def to_otel(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """OpenAI message shape -> Sentry/OTEL {role, parts:[...]} shape (valid JSON)."""
    out: List[Dict[str, Any]] = []
    for msg in messages:
        role = msg["role"]
        if role == "system":
            continue  # system prompt goes into gen_ai.system_instructions
        if role == "tool":
            out.append(
                {
                    "role": "tool",
                    "parts": [
                        {
                            "type": "tool_call_response",
                            "id": msg.get("tool_call_id", ""),
                            "content": _clip(str(msg.get("content", "")), CONTENT_CLIP),
                        }
                    ],
                }
            )
        elif role == "assistant" and msg.get("tool_calls"):
            parts = []
            for tc in msg["tool_calls"]:
                fn = tc.get("function", {})
                try:
                    arguments = json.loads(fn.get("arguments") or "{}")
                except (json.JSONDecodeError, TypeError):
                    arguments = {}
                parts.append(
                    {
                        "type": "tool_call",
                        "id": tc["id"],
                        "name": fn.get("name", ""),
                        "arguments": arguments,
                    }
                )
            out.append({"role": "assistant", "parts": parts})
        else:
            out.append(
                {
                    "role": role,
                    "parts": [
                        {"type": "text", "content": _clip(str(msg.get("content") or ""), CONTENT_CLIP)}
                    ],
                }
            )
    return out


# --------------------------------------------------------------------------
# Local metrics (mirrors what the spans contain)
# --------------------------------------------------------------------------
@dataclass
class Stats:
    mode: str
    agent_runs: int = 0
    chat_spans: int = 0
    tool_spans: int = 0
    tool_errors: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    prompt_chars: int = 0
    result_chars: int = 0
    steps: int = 0
    fabricated_prices: int = 0
    correct_prices: int = 0
    estimated_tokens: bool = False
    answers: List[Dict[str, Any]] = field(default_factory=list)


def chat_span(
    mode: str,
    conversation_id: str,
    step: int,
    messages: List[Dict[str, Any]],
    planner: Any,
    stats: Stats,
) -> ChatResult:
    prompt_json = json.dumps(messages, ensure_ascii=False)
    attrs = {
        "sentry.op": "gen_ai.chat",
        "gen_ai.operation.name": "chat",
        "gen_ai.request.model": MODEL,
        "gen_ai.provider.name": PROVIDER_NAME,
        "gen_ai.system_instructions": SYSTEM_BUGGY if mode == "buggy" else SYSTEM_FIXED,
        "gen_ai.tool.definitions": json.dumps(TOOLS),
        "gen_ai.input.messages": json.dumps(to_otel(messages), ensure_ascii=False),
        "gen_ai.request.temperature": 0.0,
        "gen_ai.request.max_tokens": 512,
        "price_auditor.prompt.chars": len(prompt_json),
        "price_auditor.context.messages": len(messages),
        **base_attrs(mode, conversation_id, step),
    }
    with sentry_sdk.start_span(name=f"chat {MODEL}", attributes=attrs) as span:
        try:
            result = planner.chat(messages, step)
        except Exception as exc:
            mark_error(span, exc)
            raise
        span.set_attribute("gen_ai.response.model", result.model)
        span.set_attribute("gen_ai.response.id", result.response_id)
        span.set_attribute(
            "gen_ai.output.messages",
            json.dumps(to_otel([result.message]), ensure_ascii=False),
        )
        span.set_attribute(
            "gen_ai.response.finish_reasons", json.dumps([result.finish_reason])
        )
        span.set_attribute("gen_ai.usage.input_tokens", result.input_tokens)
        span.set_attribute("gen_ai.usage.output_tokens", result.output_tokens)
        span.set_attribute(
            "gen_ai.usage.total_tokens", result.input_tokens + result.output_tokens
        )
        if result.estimated:
            span.set_attribute("price_auditor.tokens.estimated", True)
            span.set_attribute("price_auditor.tokens.method", "chars/4")
        stats.chat_spans += 1
        stats.input_tokens += result.input_tokens
        stats.output_tokens += result.output_tokens
        stats.prompt_chars += len(prompt_json)
        return result


def tool_span(
    mode: str,
    conversation_id: str,
    step: int,
    call: Dict[str, Any],
    stats: Stats,
) -> Dict[str, Any]:
    fn = get_price_buggy if mode == "buggy" else get_price_fixed
    attrs = {
        "sentry.op": "gen_ai.execute_tool",
        "gen_ai.operation.name": "execute_tool",
        "gen_ai.tool.name": "get_price",
        "gen_ai.tool.description": TOOL_DESCRIPTION,
        "gen_ai.tool.call.arguments": json.dumps(call["arguments"]),
        "price_auditor.projected": mode == "fixed",
        **base_attrs(mode, conversation_id, step),
    }
    with sentry_sdk.start_span(name="execute_tool get_price", attributes=attrs) as span:
        stats.tool_spans += 1   # count the span even when the tool raises
        try:
            result = fn(**call["arguments"])
        except Exception as exc:
            stats.tool_errors += 1
            mark_error(span, exc)          # FIX 2: status=error + error.type
            span.set_attribute("price_auditor.tool.error", True)
            raise                          # FIX 2: propagate -> Sentry Issue
        raw = json.dumps(result, ensure_ascii=False)
        span.set_attribute("gen_ai.tool.call.result", _clip(raw, RESULT_CLIP))
        span.set_attribute("price_auditor.result.chars", len(raw))
        span.set_attribute("price_auditor.result.fields", len(result))
        stats.result_chars += len(raw)
        if str(result.get("source", "")).startswith("estimated"):
            stats.fabricated_prices += 1
        else:
            stats.correct_prices += 1
        return result


# --------------------------------------------------------------------------
# Agent loop
# --------------------------------------------------------------------------
def agent_loop(
    mode: str,
    task: Dict[str, Any],
    conversation_id: str,
    planner: Any,
    stats: Stats,
    agent_span: Any,
) -> Dict[str, Any]:
    messages: List[Dict[str, Any]] = [
        {
            "role": "system",
            "content": SYSTEM_BUGGY if mode == "buggy" else SYSTEM_FIXED,
        },
        {"role": "user", "content": task["text"]},
    ]
    steps = 0
    final = ""
    stop_reason = "unknown"

    while True:
        # FIX 3: bounded loop. The buggy branch deliberately has NO such check.
        if mode == "fixed" and steps >= MAX_STEPS:
            stop_reason = "max_steps"
            final = "达到 max_steps=3 上限，停止并标记需要人工复核。"
            break
        if steps >= BUGGY_HARD_STOP:
            # CLI guard only: keeps the demo from spending an unbounded API bill.
            stop_reason = "cli_hard_stop"
            final = "（CLI 安全熔断）循环未自行收敛，见 price_auditor.stop_reason。"
            break

        steps += 1
        result = chat_span(mode, conversation_id, steps, messages, planner, stats)
        messages.append(result.message)

        if result.message["tool_calls"]:
            for tc in result.message["tool_calls"]:
                try:
                    arguments = json.loads(tc["function"]["arguments"] or "{}")
                except (json.JSONDecodeError, KeyError, TypeError):
                    arguments = {}
                call = {"id": tc["id"], "name": tc["function"]["name"], "arguments": arguments}
                tool_result = tool_span(mode, conversation_id, steps, call, stats)
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc["id"],
                        "content": json.dumps(tool_result, ensure_ascii=False),
                    }
                )
            continue

        final = result.message["content"]
        stop_reason = "final_answer"
        break

    agent_span.set_attribute("price_auditor.steps", steps)
    agent_span.set_attribute("price_auditor.stop_reason", stop_reason)
    agent_span.set_attribute("price_auditor.chat_spans", stats.chat_spans)
    agent_span.set_attribute("price_auditor.tool_spans", stats.tool_spans)
    return {"answer": final, "stop_reason": stop_reason, "steps": steps}


def run_task(
    mode: str,
    task: Dict[str, Any],
    conversation_id: str,
    planner: Any,
    stats: Stats,
) -> None:
    if hasattr(sentry_sdk, "new_trace"):
        sentry_sdk.new_trace()   # one clean trace per audit task
    try:
        sentry_sdk.ai.set_conversation_id(conversation_id)
    except Exception:
        pass
    sentry_sdk.set_user({"id": "auditor-operator-01", "username": "price-auditor"})
    # Tags don't reach streamed spans in 3.x; span attributes above are the
    # reliable filter. Keep the tag for error events / issue grouping.
    sentry_sdk.set_tag("price_auditor.mode", mode)
    sentry_sdk.set_tag("price_auditor.task", task["id"])

    attrs = {
        "sentry.op": "gen_ai.invoke_agent",
        "gen_ai.operation.name": "invoke_agent",
        "gen_ai.input.messages": json.dumps(
            [
                {
                    "role": "user",
                    "parts": [{"type": "text", "content": task["text"]}],
                }
            ],
            ensure_ascii=False,
        ),
        "gen_ai.tool.definitions": json.dumps(TOOLS),
        "gen_ai.system_instructions": SYSTEM_BUGGY if mode == "buggy" else SYSTEM_FIXED,
        "price_auditor.task": task["id"],
        "price_auditor.sku": task["sku"],
        **base_attrs(mode, conversation_id, 0),
    }
    with sentry_sdk.start_span(
        name=f"invoke_agent {AGENT_NAME}", attributes=attrs
    ) as span:
        before_chat = stats.chat_spans
        before_tool = stats.tool_spans
        try:
            out = agent_loop(mode, task, conversation_id, planner, stats, span)
        except Exception as exc:
            # FIX 2: the agent span must be red too, and the exception must
            # become a real Sentry Issue attached to this trace.
            mark_error(span, exc)
            span.set_attribute("price_auditor.stop_reason", "tool_error_propagated")
            sentry_sdk.capture_exception(exc)
            out = {
                "answer": f"查价失败并已上报：{type(exc).__name__}: {exc}",
                "stop_reason": "tool_error_propagated",
                "steps": stats.chat_spans - before_chat,
            }
            print(f"  [{mode}/{task['id']}] LOUD ERROR -> {type(exc).__name__}: {exc}")
        span.set_attribute("price_auditor.task.chat_spans", stats.chat_spans - before_chat)
        span.set_attribute("price_auditor.task.tool_spans", stats.tool_spans - before_tool)
        span.set_attribute(
            "gen_ai.output.messages",
            json.dumps(
                [
                    {
                        "role": "assistant",
                        "parts": [{"type": "text", "content": out["answer"]}],
                    }
                ],
                ensure_ascii=False,
            ),
        )
        span.set_attribute(
            "price_auditor.aggregate.input_tokens", stats.input_tokens
        )
        span.set_attribute(
            "price_auditor.aggregate.output_tokens", stats.output_tokens
        )
        stats.agent_runs += 1
        stats.steps += out["steps"]
        stats.answers.append({"task": task["id"], **out})
        print(f"  [{mode}/{task['id']}] steps={out['steps']} "
              f"stop={out['stop_reason']} answer={out['answer'][:90]}")


# --------------------------------------------------------------------------
# Reporting / CLI
# --------------------------------------------------------------------------
def print_report(all_stats: Dict[str, Stats], offline: bool, real_llm: bool) -> None:
    print("\n" + "=" * 78)
    print("Price Auditor — buggy vs fixed (numbers below are also on the gen_ai spans)")
    print("=" * 78)
    rows = [
        ("agent runs (invoke_agent)", "agent_runs"),
        ("model calls (gen_ai.chat)", "chat_spans"),
        ("tool calls (gen_ai.execute_tool)", "tool_spans"),
        ("tool spans status=error", "tool_errors"),
        ("input tokens (sum on chat spans)", "input_tokens"),
        ("output tokens (sum on chat spans)", "output_tokens"),
        ("prompt chars (exact)", "prompt_chars"),
        ("tool result chars (exact)", "result_chars"),
        ("loop steps", "steps"),
        ("fabricated prices returned", "fabricated_prices"),
        ("authoritative prices returned", "correct_prices"),
    ]
    if "buggy" in all_stats and "fixed" in all_stats:
        print(f"{'metric':<40}{'buggy':>12}{'fixed':>12}{'delta':>12}")
        print("-" * 78)
        for label, key in rows:
            b = getattr(all_stats["buggy"], key)
            f = getattr(all_stats["fixed"], key)
            if b:
                delta = f"{(f - b) / b * 100:+.1f}%"
            else:
                delta = "n/a"
            print(f"{label:<40}{b:>12}{f:>12}{delta:>12}")
    else:
        for mode, st in all_stats.items():
            print(f"-- {mode} --")
            for label, key in rows:
                print(f"  {label:<38}{getattr(st, key):>10}")
    print("-" * 78)
    print(f"planner: {'DashScope / ' + MODEL if real_llm else 'offline mock (chars/4 estimates)'}")
    print(f"Sentry:  {'OFFLINE in-memory transport (nothing sent)' if offline else 'live DSN'}")
    if offline:
        transport = sentry_sdk.get_client().transport
        if isinstance(transport, RecordingTransport):
            # 3.x serializes every attribute as {"value": ..., "type": ...}.
            def av(item: Dict[str, Any], key: str) -> Any:
                raw = item["attributes"].get(key)
                return raw.get("value") if isinstance(raw, dict) else raw

            spans = [i for i in transport.items if i["type"] == "span"]
            gen_ai = [i for i in spans if str(av(i, "sentry.op") or "").startswith("gen_ai.")]
            errors = [i for i in transport.items if i["type"] == "error"]
            chat = [i for i in spans if av(i, "gen_ai.operation.name") == "chat"]
            tools = [i for i in spans if av(i, "gen_ai.operation.name") == "execute_tool"]
            red = [i for i in spans if av(i, "error.type")]
            failed = [i for i in spans if (i.get("span") or {}).get("status") == "error"]
            print(f"local transport verified: {len(transport.items)} envelope items, "
                  f"{len(spans)} span items ({len(gen_ai)} gen_ai), {len(chat)} chat, "
                  f"{len(tools)} tool, {len(failed)} spans status=error, "
                  f"{len(red)} with error.type, {len(errors)} error events")
    print("=" * 78 + "\n")


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Price Auditor — Sentry Agent Tracing Challenge demo"
    )
    parser.add_argument(
        "mode", nargs="?", default="compare", choices=["buggy", "fixed", "compare"]
    )
    parser.add_argument(
        "--mock", action="store_true",
        help="force the deterministic offline planner (no DashScope calls)",
    )
    parser.add_argument("--tasks", default="t1,t2,t3", help="comma separated task ids")
    parser.add_argument("--save-json", default=None, help="write metrics to this path")
    args = parser.parse_args(argv)

    offline = not os.getenv("SENTRY_DSN")
    real_llm = bool(os.getenv("DASHSCOPE_API_KEY")) and not args.mock
    wanted = [t.strip() for t in args.tasks.split(",") if t.strip()]
    tasks = [t for t in TASKS if t["id"] in wanted]
    if not tasks:
        parser.error(f"no matching tasks in {wanted}; available: {[t['id'] for t in TASKS]}")

    if offline:
        print("[setup] SENTRY_DSN unset -> OFFLINE: real sentry-sdk 3.x spans are "
              "created and captured by an in-memory transport; nothing is sent.")
    else:
        print(f"[setup] SENTRY_DSN set -> spans go to your Sentry project "
              f"(environment={os.getenv('SENTRY_ENVIRONMENT', 'price-auditor-demo')}).")
    if real_llm:
        print(f"[setup] planner = DashScope OpenAI-compatible / {MODEL} @ {BASE_URL}")
    else:
        print("[setup] DASHSCOPE_API_KEY unset or --mock -> deterministic local planner; "
              "token counts are chars/4 ESTIMATES (labelled on spans).")
    if real_llm:
        print(f"[warning] buggy mode loops up to {BUGGY_HARD_STOP} steps/task with a "
              f"~{len(json.dumps(FULL_BLOB, ensure_ascii=False)) // 1024} KB prompt. "
              "That is real API spend; use --tasks t1 for a cheap smoke test.")

    init_tracing(offline)
    modes = ["buggy", "fixed"] if args.mode == "compare" else [args.mode]
    run_id = uuid.uuid4().hex[:8]
    all_stats: Dict[str, Stats] = {}

    for mode in modes:
        planner: Any = DashScopePlanner() if real_llm else MockPlanner()
        stats = Stats(mode=mode, estimated_tokens=not real_llm)
        conversation_id = f"conv_priceauditor_{mode}_{run_id}"
        print(f"\n--- mode={mode}  conversation_id={conversation_id} ---")
        for task in tasks:
            run_task(mode, task, conversation_id, planner, stats)
        all_stats[mode] = stats

    sentry_sdk.flush(timeout=5.0)
    print_report(all_stats, offline, real_llm)

    if args.save_json:
        payload = {mode: asdict(st) for mode, st in all_stats.items()}
        with open(args.save_json, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
        print(f"metrics written to {args.save_json}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
