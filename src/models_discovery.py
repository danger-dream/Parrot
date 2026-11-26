"""安全、受限的 OpenAI-compatible ``/models`` 自动发现。"""
from __future__ import annotations

from src.safe_diagnostics import diagnose, inherit

import asyncio
import json
from collections.abc import Callable
from urllib.parse import urlsplit

import httpx

from . import network
from .channel.url_utils import _version_directory, resolve_api_endpoint

MAX_RESPONSE_BYTES = 1_000_000
MAX_MODELS = 2_000
MAX_MODEL_ID_LENGTH = 256
ALLOWED_AUTH = {"bearer", "x-api-key", "anthropic-x-api-key", "x-goog-api-key", "none"}
ALLOWED_PARSERS = {"openai-data-id", "dashscope-output-model", "gemini-models"}


class ModelsDiscoveryError(Exception):
    """可安全展示给用户的简短错误；绝不包含上游响应或凭据。"""

    def __init__(self, message, *, status=0, kind=""):
        super().__init__(message)
        self.status_code, self.kind = status, kind
        inherit(self)



def derive_custom_models_url(base_url: str, api_path: str | None = None) -> str:
    """按同源规则从 custom URL 推导 models endpoint。"""
    parts = urlsplit(base_url.strip())
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ModelsDiscoveryError("无法从 URL 推导模型列表地址")
    endpoint = urlsplit(resolve_api_endpoint(base_url, "/models", api_path))
    return endpoint._replace(query="", fragment="").geturl()


def derive_custom_gemini_models_url(base_url: str, api_path: str | None = None) -> str:
    """推导 Gemini Native 模型列表地址（优先复用已有版本目录，默认 /v1beta/models）。"""
    import re
    from urllib.parse import urlunsplit

    parts = urlsplit(base_url.strip())
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ModelsDiscoveryError("无法从 URL 推导模型列表地址")
    raw_path = parts.path.rstrip("/")
    if api_path:
        extra = api_path.strip().rstrip("/")
        if extra and not extra.startswith("/"):
            extra = "/" + extra
        raw_path = raw_path + extra
    raw_path = re.sub(r"/models/[^/]+:(?:stream)?generatecontent\Z", "/models", raw_path, flags=re.IGNORECASE)
    if raw_path.lower().endswith("/models"):
        final_path = raw_path
    elif re.fullmatch(r"v\d+(?:\.\d+)*(?:(?:alpha|beta)\d*)?", raw_path.rsplit("/", 1)[-1]):
        final_path = raw_path + "/models"
    else:
        final_path = raw_path + "/v1beta/models"
    return urlunsplit(parts._replace(path=final_path, query="", fragment=""))


def derive_gemini_openai_models_url(base_url: str, api_path: str | None = None) -> str:
    parts = urlsplit(derive_custom_gemini_models_url(base_url, api_path))
    prefix = parts.path.removesuffix("/models")
    if _version_directory(prefix):
        prefix = prefix.rsplit("/", 1)[0]
    return parts._replace(path=prefix + "/v1/models").geturl()


def _headers(auth: str, api_key: str) -> dict[str, str]:
    if auth not in ALLOWED_AUTH:
        raise ModelsDiscoveryError("不支持的模型发现鉴权方式")
    if auth == "bearer":
        return {"Authorization": f"Bearer {api_key}"}
    if auth == "x-api-key":
        return {"x-api-key": api_key}
    if auth == "anthropic-x-api-key":
        return {"x-api-key": api_key, "anthropic-version": "2023-06-01"}
    if auth == "x-goog-api-key":
        return {"x-goog-api-key": api_key}
    return {}


def _normalize_model_ids(
    items: list[object], field: str, *, strip_models_prefix: bool = False,
) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for item in items[:MAX_MODELS + 1]:
        model_id = item.get(field) if isinstance(item, dict) else None
        if not isinstance(model_id, str):
            continue
        model_id = model_id.strip()
        if strip_models_prefix and model_id.lower().startswith("models/"):
            model_id = model_id[len("models/"):].strip()
        if not model_id or len(model_id) > MAX_MODEL_ID_LENGTH or model_id in seen:
            continue
        seen.add(model_id)
        out.append(model_id)
        if len(out) >= MAX_MODELS:
            break
    if not out:
        raise ModelsDiscoveryError("上游未返回可用模型", kind="invalid_data")
    return out


def _parse_openai_data_id(payload: object, *, strip_models_prefix: bool = False) -> list[str]:
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        raise ModelsDiscoveryError("模型列表响应格式不受支持", kind="invalid_data")
    return _normalize_model_ids(
        payload["data"], "id", strip_models_prefix=strip_models_prefix,
    )


def _parse_dashscope_output_model(payload: object) -> list[str]:
    if not isinstance(payload, dict):
        raise ModelsDiscoveryError("模型列表响应格式不受支持", kind="invalid_data")
    output = payload.get("output")
    if not isinstance(output, dict) or not isinstance(output.get("models"), list):
        raise ModelsDiscoveryError("模型列表响应格式不受支持", kind="invalid_data")
    return _normalize_model_ids(output["models"], "model")


def _parse_gemini_models(payload: object) -> list[str]:
    if not isinstance(payload, dict) or not isinstance(payload.get("models"), list):
        raise ModelsDiscoveryError("模型列表响应格式不受支持", kind="invalid_data")
    items = []
    for item in payload["models"]:
        if not isinstance(item, dict):
            continue
        methods = item.get("supportedGenerationMethods")
        if isinstance(methods, list) and methods and "generateContent" not in methods:
            continue
        items.append(item)
    return _normalize_model_ids(items, "name", strip_models_prefix=True)


@diagnose('models', 'discover', 'model_discovery')
async def discover_models(endpoint: str, api_key: str, *, auth: str = "bearer",
                          parser: str = "openai-data-id", total_timeout: float = 12.0,
                          provider: str = "", channel_key: str = "",
                          client_factory: Callable[..., httpx.AsyncClient] | None = None) -> list[str]:
    """发现模型；禁用重定向并限制读取体积，异常仅返回安全摘要。"""
    if parser not in ALLOWED_PARSERS:
        raise ModelsDiscoveryError("不支持的模型列表解析格式")
    factory = client_factory or network.async_client
    timeout = httpx.Timeout(8.0, connect=4.0, read=8.0, write=4.0, pool=4.0)
    try:
        async with asyncio.timeout(total_timeout):
            async with factory(timeout=timeout, follow_redirects=False,
                               proxy_purpose="models-discovery",
                               proxy_provider=provider, proxy_channel=channel_key) as client:
                page_url = endpoint
                headers = _headers(auth, api_key)
                total_bytes = 0
                models: list[object] = []
                seen_tokens: set[str] = set()
                while True:
                    async with client.stream("GET", page_url, headers=headers) as response:
                        if response.is_redirect:
                            raise ModelsDiscoveryError("模型服务返回了重定向，已拒绝携带 Key 跟随", status=response.status_code)
                        if not 200 <= response.status_code < 300:
                            raise ModelsDiscoveryError(f"模型服务请求失败（HTTP {response.status_code}）", status=response.status_code)
                        body = bytearray()
                        async for chunk in response.aiter_bytes():
                            body.extend(chunk)
                            total_bytes += len(chunk)
                            if total_bytes > MAX_RESPONSE_BYTES:
                                raise ModelsDiscoveryError("模型列表响应过大", kind="too_large")
                    try:
                        payload = json.loads(bytes(body))
                    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                        raise ModelsDiscoveryError("模型服务返回了非 JSON 响应") from exc
                    if parser != "gemini-models":
                        break
                    if not isinstance(payload, dict) or not isinstance(payload.get("models"), list):
                        raise ModelsDiscoveryError("模型列表响应格式不受支持", kind="invalid_data")
                    models.extend(payload["models"][:MAX_MODELS - len(models)])
                    next_token = payload.get("nextPageToken")
                    if not next_token or len(models) >= MAX_MODELS:
                        break
                    if not isinstance(next_token, str) or next_token in seen_tokens:
                        raise ModelsDiscoveryError("模型列表分页令牌无效", kind="invalid_data")
                    seen_tokens.add(next_token)
                    page_url = str(httpx.URL(endpoint).copy_set_param("pageToken", next_token))
    except ModelsDiscoveryError:
        raise
    except TimeoutError as exc:
        raise ModelsDiscoveryError("模型发现超时") from exc
    except (httpx.HTTPError, OSError) as exc:
        raise ModelsDiscoveryError("无法连接模型服务") from exc
    except Exception as exc:
        # 代理路由/客户端构造等异常也只能折叠为安全摘要，避免把内部细节带到 UI。
        raise ModelsDiscoveryError("模型发现失败") from exc
    if parser == "dashscope-output-model":
        return _parse_dashscope_output_model(payload)
    if parser == "gemini-models":
        return _parse_gemini_models({"models": models})
    host = (urlsplit(endpoint).hostname or "").lower()
    strip_prefix = provider == "google-ai-studio" or host == "generativelanguage.googleapis.com"
    return _parse_openai_data_id(payload, strip_models_prefix=strip_prefix)
