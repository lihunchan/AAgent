"""Gemini 适配器：用 AI Studio 的 API key 直连 Interactions API，只做文字顾问。

- 没有工具，天然只读：出方案、当顾问、做审查、核查，材料都由内核打包进提示词。
- 在服务进程里用线程直接发请求，不经过包装进程。服务重启会中断这次调用；它没有副作用，重试即可。
- 请求一律带 store:false，不让服务端留存。
- 密钥只从本机的 secrets.json 读，只放进请求头；不进参数、不进日志、不进账本。
- 按量计费：用量按本地价格表估算花费，每日预算由内核把关。
"""
import json
import math
import re
import socket
import ssl
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, List, Optional

from .. import schemas
from ..config import load_secrets
from .base import Adapter, RunResult, RunSpec, ev

API_REVISION = "2026-05-20"
DEFAULT_BASE = "https://generativelanguage.googleapis.com"
MAX_OUTPUT_TOKENS = 16000
THINKING_LEVELS = ("low", "medium", "high")
READ_TIMEOUT_S = 150


def retry_seconds(headers: Any, body: Any) -> float:
    """429 时服务端给的等待时间：先看 Retry-After，再看错误详情里的 retryDelay。取不到返回 0。"""
    try:
        value = headers.get("Retry-After") if headers is not None else None
        if value and str(value).strip().isdigit():
            return float(str(value).strip())
    except Exception:
        pass
    details = ((body or {}).get("error") or {}).get("details") if isinstance(body, dict) else None
    for item in details or []:
        delay = str((item or {}).get("retryDelay") or "") if isinstance(item, dict) else ""
        match = re.match(r"^(\d+(?:\.\d+)?)s$", delay)
        if match:
            return float(match.group(1))
    return 0.0


class GeminiApiAdapter(Adapter):
    vendor = "gemini"
    label = "Gemini API"
    efforts = THINKING_LEVELS
    in_process = True
    inline_files = True
    resumable = False

    def key(self) -> str:
        return load_secrets(self.home).get("gemini_api_key", "")

    def status(self) -> Dict[str, Any]:
        if not self.key():
            return {"state": "unconfigured", "version": "", "detail": "还没有填 API key。到设置页填上就能用。"}
        return {"state": "ok", "version": "Interactions API " + API_REVISION, "detail": "按量计费，请求不留存"}

    def endpoint(self) -> str:
        base = str(self.vendor_cfg().get("base_url") or DEFAULT_BASE).rstrip("/")
        return base + "/v1beta/interactions"

    def body(self, spec: RunSpec) -> Dict[str, Any]:
        body: Dict[str, Any] = {
            "model": spec.model,
            "input": spec.prompt,
            "store": False,
            "generation_config": {"max_output_tokens": MAX_OUTPUT_TOKENS},
        }
        if spec.system.strip():
            body["system_instruction"] = spec.system
        if spec.effort in THINKING_LEVELS:
            body["generation_config"]["thinking_level"] = spec.effort
        if spec.schema:
            body["response_format"] = {"type": "text", "mime_type": "application/json",
                                       "schema": schemas.for_vendor(spec.schema, self.vendor)}
        return body

    def models(self, local: bool = True) -> List[Dict[str, Any]]:
        """只有本地价格表里有价格的型号才能用。"""
        return [{"id": name, "efforts": list(THINKING_LEVELS)}
                for name in (self.cfg.get("prices") or {}) if self.has_price(name)]

    def has_price(self, model: str) -> bool:
        price = (self.cfg.get("prices") or {}).get(model)
        return (isinstance(price, list) and len(price) == 2
                and all(type(rate) in (int, float) and math.isfinite(rate) and rate >= 0 for rate in price))

    @staticmethod
    def price_problem(model: str) -> str:
        return "缺少 %s 的有效价格，请先在 config.json 的 prices 填入每百万 token 的输入、输出单价" % model

    def cost(self, model: str, usage: Dict[str, int]) -> float:
        if not self.has_price(model):
            raise ValueError(self.price_problem(model))
        rates = self.cfg["prices"][model]
        return (usage["input"] * rates[0] + usage["output"] * rates[1]) / 1e6

    def call(self, spec: RunSpec, emit: Callable[[Dict[str, Any]], None],
             cancelled: Callable[[], bool]) -> RunResult:
        key = self.key()
        if not key:
            return RunResult(ok=False, failure="auth", error="还没有填 Gemini API key。到设置页填上再试。")
        if not spec.model:
            return RunResult(ok=False, failure="crashed", error="席位没有写模型名")
        if not self.has_price(spec.model):
            return RunResult(ok=False, failure="unavailable", error=self.price_problem(spec.model))
        data = json.dumps(self.body(spec), ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(self.endpoint(), data=data, method="POST", headers={
            "Content-Type": "application/json", "x-goog-api-key": key, "Api-Revision": API_REVISION,
        })
        emit(ev("notice", text="已发给 %s，等它回话" % spec.model))
        timeout = max(10, min(READ_TIMEOUT_S, int(spec.timeout_s or READ_TIMEOUT_S)))
        try:
            with urllib.request.urlopen(request, timeout=timeout, context=self._tls()) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            return self._http_error(exc)
        except (urllib.error.URLError, socket.timeout, ssl.SSLError, ConnectionError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            if isinstance(reason, socket.timeout) or isinstance(exc, socket.timeout):
                return RunResult(ok=False, failure="timeout", error="等 Gemini 回话超时")
            return RunResult(ok=False, failure="crashed", error="连不上 Gemini：%s" % reason)
        if cancelled():
            return RunResult(ok=False, failure="interrupted", error="已取消")
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return RunResult(ok=False, failure="crashed", error="Gemini 回的不是 JSON")
        return self._result(spec, payload if isinstance(payload, dict) else {})

    def _tls(self) -> Optional[ssl.SSLContext]:
        return ssl.create_default_context() if self.endpoint().startswith("https://") else None

    def _http_error(self, exc: urllib.error.HTTPError) -> RunResult:
        try:
            body = json.loads(exc.read().decode("utf-8", "replace"))
        except (ValueError, OSError):
            body = {}
        error = (body.get("error") or {}) if isinstance(body, dict) else {}
        message = str(error.get("message") or exc.reason or "")[:500]
        status = str(error.get("status") or "")
        if exc.code == 429 or status == "RESOURCE_EXHAUSTED":
            wait = retry_seconds(exc.headers, body)
            return RunResult(ok=False, failure="rate_limit", error="Gemini 限流：%s" % message,
                             reset_at=(time.time() + wait) if wait else 0.0)
        if exc.code in (401, 403):
            return RunResult(ok=False, failure="auth", error="Gemini 不认这个 API key（%d）：%s" % (exc.code, message))
        return RunResult(ok=False, failure="crashed", error="Gemini 返回 %d：%s" % (exc.code, message))

    def _result(self, spec: RunSpec, payload: Dict[str, Any]) -> RunResult:
        raw_usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
        usage: Dict[str, Any] = {
            "input": int(raw_usage.get("total_input_tokens") or 0),
            "cached": int(raw_usage.get("total_cached_tokens") or 0),
            "output": int(raw_usage.get("total_output_tokens") or 0) + int(raw_usage.get("total_thought_tokens") or 0),
        }
        usage["cost_usd"] = self.cost(spec.model, usage)
        texts: List[str] = []
        for step in payload.get("steps") or []:
            if not isinstance(step, dict) or step.get("type") != "model_output":
                continue
            for part in step.get("content") or []:
                if isinstance(part, dict) and part.get("type") == "text" and part.get("text"):
                    texts.append(str(part["text"]))
        text = "\n".join(texts).strip()
        status = str(payload.get("status") or "")
        errors = [e for e in (payload.get("errors") or []) if isinstance(e, dict)]
        session = str(payload.get("id") or "")

        def fail(kind: str, message: str) -> RunResult:
            return RunResult(ok=False, failure=kind, text=text, usage=usage, session=session, error=message)

        if errors or status in ("failed", "cancelled"):
            message = "；".join(str(e.get("message") or e.get("code") or "") for e in errors) or "状态：%s" % status
            low = message.lower()
            if "quota" in low or "rate" in low or "exhausted" in low:
                return fail("rate_limit", "Gemini 限流：%s" % message[:400])
            if "safety" in low or "blocked" in low or "prohibited" in low:
                return fail("refusal", "Gemini 没有回答：%s" % message[:400])
            return fail("crashed", "Gemini 没有完成：%s" % message[:400])
        if not text:
            # HTTP 200 但没有内容：可能被拦了，也可能输出额度全花在思考上
            return fail("empty", "Gemini 没有交回内容（状态：%s）" % (status or "未知"))
        structured = None
        if spec.schema:
            structured = schemas.parse_json_text(text)
            if structured is None:
                hint = "，输出被截断了" if status == "incomplete" else ""
                return fail("empty", "Gemini 交回的不是合法的 JSON%s" % hint)
        return RunResult(ok=True, text=text, structured=structured, usage=usage, session=session)
