"""模型层：OpenAI 兼容接口的最小客户端。

相比第一版，这里只多做两件必要的事（都是从 demo1 那套实现里搬过来的）：

1. **失败要分类型**。原来所有问题都抛同一句 RuntimeException，
   排查「今天日报为什么是空的」时根本分不清是密钥错、限流、还是模型把 token 烧在了思维链上。
   现在统一抛 LLMError，带 kind：auth_error / http_error / timeout / network_error /
   empty_content / reasoning_exhausted / parse_error。

2. **每次调用记一笔 token**。通过 ``usage_tracker`` 注入，不改变调用方的写法。
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any

from .config import get_secret
from .logging_setup import get_logger
from .usage import UsageTracker

logger = get_logger("llm")


class LLMError(RuntimeError):
    """带错误类型的模型调用异常，便于统计与分流处理。"""

    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind


class OpenAICompatibleLLM:
    def __init__(self, config: dict[str, Any], usage_tracker: UsageTracker | None = None):
        self.config = config
        self.base_url = str(config.get("base_url", "")).rstrip("/")
        self.model = str(config.get("model", "")).strip()
        self.api_style = str(config.get("api_style", "chat_completions")).strip()
        self.api_key = str(config.get("api_key", "")).strip() or get_secret(
            config,
            "api_key_env",
            "api_key",
        )
        self.timeout = int(config.get("timeout_seconds", 120))
        self.max_tokens = int(config.get("max_tokens", 4096))
        self.usage_tracker = usage_tracker
        if not self.base_url or not self.model:
            raise ValueError("LLM base_url and model must be configured.")
        if not self.api_key:
            raise LLMError(
                "auth_error",
                "Missing LLM API key. Set llm.api_key in config.json or environment variable "
                f"{config.get('api_key_env', 'AI_JOB_INTEL_LLM_API_KEY')}.",
            )

    def complete(self, system_prompt: str, user_prompt: str) -> str:
        if self.api_style == "responses":
            return self._responses(system_prompt, user_prompt)
        return self._chat_completions(system_prompt, user_prompt)

    def _chat_completions(self, system_prompt: str, user_prompt: str) -> str:
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": 0.2,
            "max_tokens": self.max_tokens,
            "stream": False,
        }
        response = self._post("/chat/completions", payload)
        try:
            message = response["choices"][0]["message"]
        except (KeyError, IndexError, TypeError) as exc:
            raise LLMError("parse_error", f"Unexpected LLM response: {_short(response)}") from exc

        content = str(message.get("content") or "").strip()
        if content:
            return content
        if message.get("reasoning_content"):
            # 推理模型的思维链吃满了 max_tokens，正文为空——这类「空日报」不是采集问题
            raise LLMError(
                "reasoning_exhausted",
                "LLM used the entire completion budget for reasoning. "
                "Increase llm.max_tokens in config.json or switch to a non-reasoning model.",
            )
        raise LLMError("empty_content", f"LLM returned empty content: {_short(response)}")

    def _responses(self, system_prompt: str, user_prompt: str) -> str:
        payload = {
            "model": self.model,
            "input": [
                {
                    "role": "system",
                    "content": [{"type": "input_text", "text": system_prompt}],
                },
                {
                    "role": "user",
                    "content": [{"type": "input_text", "text": user_prompt}],
                },
            ],
            "max_output_tokens": self.max_tokens,
        }
        response = self._post("/responses", payload)
        output_text = response.get("output_text")
        if output_text:
            return str(output_text).strip()
        fragments: list[str] = []
        for output in response.get("output", []):
            for content in output.get("content", []):
                if content.get("type") in {"output_text", "text"} and content.get("text"):
                    fragments.append(str(content["text"]))
        if fragments:
            return "".join(fragments).strip()
        raise LLMError("empty_content", f"Unexpected LLM response: {_short(response)}")

    def _post(self, endpoint: str, payload: dict[str, Any]) -> dict[str, Any]:
        request = urllib.request.Request(
            f"{self.base_url}{endpoint}",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json; charset=utf-8",
                "Accept": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                data = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            details = exc.read().decode("utf-8", errors="replace")[:500]
            kind = "auth_error" if exc.code in (401, 403) else "http_error"
            raise LLMError(kind, f"LLM request failed with HTTP {exc.code}: {details}") from exc
        except TimeoutError as exc:
            raise LLMError("timeout", f"LLM request timed out after {self.timeout}s") from exc
        except urllib.error.URLError as exc:
            raise LLMError("network_error", f"LLM unreachable: {exc.reason}") from exc
        except json.JSONDecodeError as exc:
            raise LLMError("parse_error", "LLM response is not valid JSON") from exc

        # 记账放在成功解析之后：失败请求通常不计费，也不该污染用量统计
        if self.usage_tracker is not None:
            self.usage_tracker.record(data)
        return data


def _short(value: Any, limit: int = 300) -> str:
    text = json.dumps(value, ensure_ascii=False) if not isinstance(value, str) else value
    return text[:limit]
