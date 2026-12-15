"""Unified OpenAI Images JSON/multipart ingress; model selects the image source."""

from __future__ import annotations

import base64
import json
import mimetypes
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from fastapi import Request
from fastapi.responses import JSONResponse
from python_multipart.exceptions import MultipartParseError
from starlette.exceptions import HTTPException
from starlette.formparsers import MultiPartException

from .. import apikey_guard, apikey_limiter, auth, errors, model_validation, model_mapping, model_state, image_catalog
from .images_simple import (
    _DEFAULTS,
    _ImageParameterError,
    _json_error,
    _normalize_image_input,
    settings,
)


_VALID_RESPONSE_FORMATS = ("b64_json", "url")
# 透传到 image_generation tool 的字符串字段（值非空才透传）。
_NATIVE_STR_FIELDS = (
    "quality", "background", "output_format",
    "moderation", "style", "input_fidelity",
)
# 透传到 image_generation tool 的整数字段。
_NATIVE_INT_FIELDS = ("output_compression", "partial_images")


# ── 内部解析结果 ───────────────────────────────────────────────────────────


@dataclass
class _ParsedRequest:
    prompt: str = ""
    model: str | None = None
    size: str | None = None
    response_format: str = "b64_json"
    response_format_explicit: bool = False
    requested_n: int = 1
    input_images: list[str] = field(default_factory=list)
    mask_url: str | None = None
    native_options: dict[str, Any] = field(default_factory=dict)
    xai_options: dict[str, Any] = field(default_factory=dict)
    stream: bool = False
    # Prepared once by runtime before paid attempts; never accepted from JSON.
    _api_edit_files: list | None = field(default=None, repr=False)
    requested_model: str | None = None
    _recheck_key: Callable[[], None] | None = field(default=None, repr=False)


# ── 公共小工具 ─────────────────────────────────────────────────────────────


def _bad_request(msg: str, *, param: str | None = None) -> JSONResponse:
    return errors.json_error_openai(
        400, errors.ErrTypeOpenAI.INVALID_REQUEST, msg, param=param,
    )


def _coerce_int(value: Any, *, field_name: str, minimum: int | None = None) -> int:
    if isinstance(value, bool):
        raise _ImageParameterError(f"invalid {field_name}: must be a number")
    if isinstance(value, int):
        n = value
    elif isinstance(value, float):
        if not value.is_integer():
            raise _ImageParameterError(f"invalid {field_name}: must be an integer")
        n = int(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise _ImageParameterError(f"invalid {field_name}: empty")
        try:
            n = int(text)
        except ValueError as exc:
            raise _ImageParameterError(f"invalid {field_name}: {text!r}") from exc
    else:
        raise _ImageParameterError(f"invalid {field_name}: unsupported type")
    if minimum is not None and n < minimum:
        raise _ImageParameterError(f"invalid {field_name}: must be >= {minimum}")
    return n


def _coerce_bool(value: Any, *, field_name: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        text = value.strip().lower()
        if text in {"true", "1", "yes", "on"}:
            return True
        if text in {"false", "0", "no", "off"}:
            return False
    raise _ImageParameterError(f"invalid {field_name}: must be a boolean")


def _output_format_to_mime(fmt: str | None) -> str:
    f = (fmt or "png").strip().lower()
    if f in {"jpg", "jpeg"}:
        return "image/jpeg"
    if f == "webp":
        return "image/webp"
    if f == "gif":
        return "image/gif"
    return "image/png"


def _str_or_none(value: Any) -> str | None:
    """统一字段空值处理：仅当值为非空字符串时返回 strip 后的值，否则 None。"""
    if value is None:
        return None
    if not isinstance(value, str):
        return str(value).strip() or None
    text = value.strip()
    return text or None


# ── multipart 文件读取 ─────────────────────────────────────────────────────


async def _read_form_file(upload: Any, *, max_bytes: int, label: str) -> tuple[bytes, str]:
    if not hasattr(upload, "read"):
        raise _ImageParameterError(f"invalid {label}: not a file")
    raw = await upload.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise ValueError(f"{label} is too large; max {max_bytes} bytes")
    filename = getattr(upload, "filename", "") or ""
    ctype = (
        getattr(upload, "content_type", None)
        or mimetypes.guess_type(filename)[0]
        or "application/octet-stream"
    )
    return raw, ctype


def _bytes_to_data_url(raw: bytes, content_type: str) -> str:
    return f"data:{content_type};base64," + base64.b64encode(raw).decode("ascii")


# ── 主解析 ─────────────────────────────────────────────────────────────────


async def _parse_body(request: Request, *, action: str, cfg: dict) -> _ParsedRequest:
    parsed = _ParsedRequest()
    max_image_bytes = int(cfg.get("maxInputImageBytes") or _DEFAULTS["maxInputImageBytes"])
    ctype = (request.headers.get("content-type") or "").lower()

    try:
        if ctype.startswith("multipart/form-data"):
            await _parse_multipart(request, parsed=parsed, action=action, max_image_bytes=max_image_bytes)
        else:
            await _parse_json(request, parsed=parsed, action=action, max_image_bytes=max_image_bytes)
        if action == "generate" and parsed.mask_url:
            raise _ImageParameterError("mask requires the edits endpoint")
    except _ImageParameterError:
        apikey_guard.mark_error("parameter", parsed.requested_model or "")
        raise

    return parsed


async def _parse_multipart(
    request: Request, *, parsed: _ParsedRequest, action: str, max_image_bytes: int,
) -> None:
    try:
        form = await request.form()
    except (MultiPartException, MultipartParseError):
        apikey_guard.mark_error("format")
        raise
    except HTTPException as exc:
        # Starlette translates parser exceptions when running under an ASGI app.
        if isinstance(exc.__context__, MultiPartException):
            apikey_guard.mark_error("format")
        raise

    if isinstance(form.get("model"), str):
        parsed.requested_model = form["model"].strip()
    prompt_val = form.get("prompt")
    if not isinstance(prompt_val, str):
        # multipart 也可能是 UploadFile；OpenAI 标准要求 string，拒掉。
        raise _ImageParameterError("invalid prompt: must be a string")
    parsed.prompt = prompt_val.strip()

    parsed.stream = _coerce_bool(form.get("stream", False), field_name="stream")
    parsed.model = model_validation.require_explicit_model(form)
    parsed.size = _str_or_none(form.get("size"))
    rf = _str_or_none(form.get("response_format"))
    if rf is not None:
        parsed.response_format = rf.lower()
        parsed.response_format_explicit = True
    if form.get("n") is not None and form.get("n") != "":
        parsed.requested_n = _coerce_int(form.get("n"), field_name="n", minimum=1)

    for fld in _NATIVE_STR_FIELDS:
        v = _str_or_none(form.get(fld))
        if v is not None:
            parsed.native_options[fld] = v
    for fld in _NATIVE_INT_FIELDS:
        v = form.get(fld)
        if v is not None and v != "":
            parsed.native_options[fld] = _coerce_int(v, field_name=fld, minimum=0)
    for fld in ("aspect_ratio", "resolution", "user"):
        v = _str_or_none(form.get(fld))
        if v is not None:
            parsed.xai_options[fld] = v

    if action == "edit":
        file_fields: list[Any] = []
        for key in ("image", "image[]", "images", "images[]"):
            # FormData 提供 getlist；其它 mapping 退化到单值 .get
            if hasattr(form, "getlist"):
                values: list[Any] = list(form.getlist(key))
            else:
                values = [form.get(key)]
            for v in values:
                if v is not None and v != "":
                    file_fields.append(v)
        for upload in file_fields:
            if hasattr(upload, "read"):
                raw, ctype_in = await _read_form_file(
                    upload, max_bytes=max_image_bytes, label="image",
                )
                parsed.input_images.append(_bytes_to_data_url(raw, ctype_in))
            else:
                parsed.input_images.append(
                    _normalize_image_input(str(upload), max_bytes=max_image_bytes)
                )

    mask = form.get("mask")
    if mask is not None and mask != "":
        if hasattr(mask, "read"):
            raw, ctype_in = await _read_form_file(
                mask, max_bytes=max_image_bytes, label="mask",
            )
            parsed.mask_url = _bytes_to_data_url(raw, ctype_in)
        else:
            parsed.mask_url = _normalize_image_input(str(mask), max_bytes=max_image_bytes)


async def _parse_json(
    request: Request, *, parsed: _ParsedRequest, action: str, max_image_bytes: int,
) -> None:
    try:
        body = await request.json()
    except (
        apikey_limiter.RequestBodyTooLarge,
        apikey_limiter.QueuedBodySpoolError,
    ):
        raise
    except Exception as exc:
        if isinstance(exc, (json.JSONDecodeError, UnicodeDecodeError)):
            apikey_guard.mark_error("format")
        raise ValueError(f"invalid json: {exc}") from exc
    if not isinstance(body, dict):
        apikey_guard.mark_error("format")
        raise ValueError("request body must be a JSON object")

    if isinstance(body.get("model"), str):
        parsed.requested_model = body["model"].strip()
    raw_prompt = body.get("prompt")
    if raw_prompt is not None and not isinstance(raw_prompt, str):
        raise _ImageParameterError("invalid prompt: must be a string")
    parsed.prompt = (raw_prompt or "").strip()

    parsed.stream = _coerce_bool(body.get("stream", False), field_name="stream")
    parsed.model = model_validation.require_explicit_model(body)
    parsed.size = _str_or_none(body.get("size"))
    rf = _str_or_none(body.get("response_format"))
    if rf is not None:
        parsed.response_format = rf.lower()
        parsed.response_format_explicit = True
    if body.get("n") is not None:
        parsed.requested_n = _coerce_int(body.get("n"), field_name="n", minimum=1)

    for fld in _NATIVE_STR_FIELDS:
        v = _str_or_none(body.get(fld))
        if v is not None:
            parsed.native_options[fld] = v
    for fld in _NATIVE_INT_FIELDS:
        if body.get(fld) is not None:
            parsed.native_options[fld] = _coerce_int(body.get(fld), field_name=fld, minimum=0)
    for fld in ("aspect_ratio", "resolution", "user"):
        v = _str_or_none(body.get(fld))
        if v is not None:
            parsed.xai_options[fld] = v
    if isinstance(body.get("storage_options"), dict):
        parsed.xai_options["storage_options"] = dict(body["storage_options"])

    if action == "edit":
        # 支持 image 单值 / image 数组 / images 数组
        raw_image = body.get("image", body.get("image_url"))
        if isinstance(raw_image, list):
            for item in raw_image:
                if isinstance(item, str) and item.strip():
                    parsed.input_images.append(
                        _normalize_image_input(item, max_bytes=max_image_bytes)
                    )
        elif isinstance(raw_image, str) and raw_image.strip():
            parsed.input_images.append(
                _normalize_image_input(raw_image, max_bytes=max_image_bytes)
            )
        elif isinstance(raw_image, dict):
            iu = raw_image.get("image_url") or raw_image.get("url")
            if isinstance(iu, str) and iu.strip():
                parsed.input_images.append(
                    _normalize_image_input(iu, max_bytes=max_image_bytes)
                )
            elif raw_image.get("file_id"):
                raise _ImageParameterError(
                    "image.file_id is not supported (use image.url instead)"
                )

        raw_images = body.get("images", body.get("images[]", body.get("image[]")))
        if isinstance(raw_images, list):
            for item in raw_images:
                if isinstance(item, str) and item.strip():
                    parsed.input_images.append(
                        _normalize_image_input(item, max_bytes=max_image_bytes)
                    )
                elif isinstance(item, dict):
                    iu = item.get("image_url") or item.get("url")
                    if isinstance(iu, str) and iu.strip():
                        parsed.input_images.append(
                            _normalize_image_input(iu, max_bytes=max_image_bytes)
                        )
                    elif item.get("file_id"):
                        raise _ImageParameterError(
                            "images[].file_id is not supported (use images[].image_url instead)"
                        )

    mask = body.get("mask")
    if isinstance(mask, str) and mask.strip():
        parsed.mask_url = _normalize_image_input(mask, max_bytes=max_image_bytes)
    elif isinstance(mask, dict):
        iu = mask.get("image_url") or mask.get("url")
        if isinstance(iu, str) and iu.strip():
            parsed.mask_url = _normalize_image_input(iu, max_bytes=max_image_bytes)
        elif mask.get("file_id"):
            raise _ImageParameterError("mask.file_id is not supported (use mask.image_url instead)")


# ── 主入口 ─────────────────────────────────────────────────────────────────


async def _run_handler(request: Request, *, action: str) -> JSONResponse:
    cfg = settings()
    if not cfg.get("enabled", True):
        return _json_error(403, errors.ErrTypeOpenAI.PERMISSION, "image generation is disabled")

    key_name, allowed_models, err = auth.validate(request.headers)
    if err:
        return _json_error(401, errors.ErrTypeOpenAI.AUTH, err)
    if not auth.images_allowed(key_name):
        return _json_error(
            403, errors.ErrTypeOpenAI.PERMISSION,
            "this API key is not allowed to use image endpoints",
        )

    try:
        parsed = await _parse_body(request, action=action, cfg=cfg)
    except model_validation.ExplicitModelError as exc:
        apikey_guard.mark_error("parameter")
        return _bad_request(exc.message, param=exc.param)
    except ValueError as exc:
        return _bad_request(str(exc))

    if not parsed.model:
        apikey_guard.mark_error("parameter")
        return _bad_request("model is required", param="model")
    if not parsed.prompt:
        apikey_guard.mark_error("parameter", parsed.model)
        return _bad_request("prompt is required", param="prompt")

    max_prompt = int(cfg.get("maxPromptChars") or _DEFAULTS["maxPromptChars"])
    if len(parsed.prompt) > max_prompt:
        return _bad_request(f"prompt is too long; max {max_prompt} chars", param="prompt")

    if parsed.response_format not in _VALID_RESPONSE_FORMATS:
        apikey_guard.mark_error("parameter", parsed.model)
        return _bad_request(
            f"invalid response_format {parsed.response_format!r}; must be one of {_VALID_RESPONSE_FORMATS}",
            param="response_format",
        )

    if action == "edit" and not parsed.input_images:
        apikey_guard.mark_error("parameter", parsed.model)
        return _bad_request(
            "image is required for edits (use 'image' or 'images[]')",
            param="image",
        )

    requested_model = parsed.requested_model = parsed.model
    parsed.model = model_mapping.get_global_map().get(requested_model, requested_model)
    # Both an explicitly granted alias and an explicitly granted real model work;
    # neither can bypass model/source disablement.
    if allowed_models and requested_model not in allowed_models and parsed.model not in allowed_models:
        apikey_guard.mark_error("forbidden_model", requested_model)
        return _json_error(403, errors.ErrTypeOpenAI.PERMISSION, "model is not allowed for this API key")
    names = {parsed.model, requested_model}
    if not all(model_state.is_global_enabled(model) for model in names) and not any(
        all(model_state.is_global_enabled(model, source_key=source.key) for model in names)
        for source in image_catalog.sources() if source.model == parsed.model
    ):
        return _json_error(403, errors.ErrTypeOpenAI.PERMISSION, "image model is disabled")
    configured = image_catalog.models()
    if parsed.model not in configured:
        if configured and parsed.model == requested_model:
            apikey_guard.mark_error("unknown_model", requested_model)
        return _bad_request("unknown image model; configure an image source or alias", param="model")
    from .images_runtime import execute
    try:
        return await execute(parsed, request=request, action=action, key_name=key_name, cfg=cfg)
    except ValueError as exc:
        return _bad_request(str(exc))


async def handle_generations(request: Request) -> JSONResponse:
    """POST /v1/images/generations - OpenAI-compatible image generation."""
    return await _run_handler(request, action="generate")


async def handle_edits(request: Request) -> JSONResponse:
    """POST /v1/images/edits - OpenAI-compatible image edit."""
    return await _run_handler(request, action="edit")
