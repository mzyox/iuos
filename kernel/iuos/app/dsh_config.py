"""Validate provider configuration and produce the upstream provider patch."""

from dataclasses import asdict, dataclass, field
import json
from urllib.parse import urlsplit


_APIS = ("openai-completions", "anthropic-messages", "openai-responses")
_PROVIDERS = {"deepseek": "deepseek-official", "custom": "iuos-custom"}


@dataclass(frozen=True, slots=True)
class AgentConfig:
    provider_mode: str = "deepseek"
    api: str = "openai-completions"
    base_url: str = "https://api.deepseek.com"
    model: str = "deepseek-chat"
    api_key: str = field(default="", repr=False)

    def validate(self):
        if any(not isinstance(value, str) for value in asdict(self).values()):
            raise ValueError("模型配置字段必须是字符串。")
        if self.provider_mode not in _PROVIDERS or self.api not in _APIS:
            raise ValueError("不支持的模型提供商或 API 协议。")
        if not self.model.strip() or any(ord(char) < 32 for char in self.model):
            raise ValueError("请填写有效的模型 ID。")
        if ("\x00" in self.api_key or
                any(char.isspace() or ord(char) < 32 or char in '"\'\\{}#,' for char in self.base_url)):
            raise ValueError("请填写有效的 HTTP 或 HTTPS 模型地址与 API 密钥。")
        url = urlsplit(self.base_url)
        if url.scheme not in ("http", "https") or not url.hostname or url.username is not None:
            raise ValueError("请填写有效的 HTTP 或 HTTPS 模型地址。")
        _ = url.port
        for value in (self.model, self.base_url, self.api_key):
            value.encode("utf-8")

    def custom_patch(self):
        api, base_url, model = (json.dumps(value, ensure_ascii=False) for value in (self.api, self.base_url, self.model))
        return (
            "- id: llm-pi-ai\n  config:\n    providers:\n      iuos-custom:\n"
            f"        displayName: IUOS Custom\n        api: {api}\n        baseURL: {base_url}\n"
            f"        apiKeyEnv: IUOS_LLM_API_KEY\n        models:\n          - id: {model}\n"
        )
