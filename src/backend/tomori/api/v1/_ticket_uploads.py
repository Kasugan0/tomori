"""Request parsing for ticket creation and evidence uploads."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Protocol, get_args

from fastapi import Request, status
from pydantic import ValidationError
from starlette.datastructures import FormData, UploadFile

from tomori.api.errors import error_responses
from tomori.api.idempotency import hash_json_payload, hash_multipart_payload
from tomori.schemas.common import EvidenceType, SceneLightingHint
from tomori.schemas.ticket import (
    DEFAULT_SCENE_LIGHTING_HINT,
    DEFAULT_UPLOAD_EVIDENCE_TYPE,
    AiCandidatesResponseOut,
    TicketCreateJsonIn,
)
from tomori.services.exceptions import VALIDATION_ERROR, AppError
from tomori.services.media_io.images import (
    ALLOWED_IMAGE_MIMES,
    ValidatedMediaFile,
    async_validate_and_normalize_image,
)
from tomori.services.media_io.storage import validate_upload_count
from tomori.settings import MAX_FILES_PER_REQUEST

ANNOTATED_IMAGE_MIME = "image/jpeg"
EVIDENCE_IMAGE_CACHE_CONTROL = "private, max-age=3600"
_SCENE_LIGHTING_HINTS = get_args(SceneLightingHint)
_UPLOAD_EVIDENCE_TYPES = get_args(EvidenceType)


def _multipart_body(
    properties: dict[str, Any],
    *,
    required: list[str],
    min_files: int,
) -> dict[str, Any]:
    return {
        "requestBody": {
            "required": True,
            "content": {
                "multipart/form-data": {
                    "schema": {
                        "type": "object",
                        "required": required,
                        "properties": {
                            **properties,
                            "files": {
                                "type": "array",
                                "items": {"type": "string", "format": "binary"},
                                "minItems": min_files,
                                "maxItems": MAX_FILES_PER_REQUEST,
                            },
                        },
                    },
                },
            },
        },
    }


def _manual_ticket_openapi() -> dict[str, Any]:
    json_schema = TicketCreateJsonIn.model_json_schema()
    definitions = json_schema.pop("$defs", {})

    # Standalone Pydantic definitions need to be inlined before embedding in OpenAPI.
    def inline_refs(node: Any) -> Any:
        if isinstance(node, dict):
            if "$ref" in node:
                reference = node["$ref"].removeprefix("#/$defs/")
                node = {**definitions[reference], **node}
                del node["$ref"]
            return {key: inline_refs(value) for key, value in node.items()}
        if isinstance(node, list):
            return [inline_refs(value) for value in node]
        return node

    json_schema = inline_refs(json_schema)
    properties = json_schema["properties"]
    form_properties = properties.copy()
    for name, schema in properties.items():
        if "anyOf" in schema:
            value_schema = next(
                option for option in schema["anyOf"] if option["type"] != "null"
            )
            form_properties[name] = {
                **value_schema,
                **{k: v for k, v in schema.items() if k not in {"anyOf", "default"}},
            }
    form_properties["evidence_ids"] = {
        **properties["evidence_ids"],
        "description": "可用同名字段重复提交正整数，也接受逗号分隔或 JSON 数组文本。",
    }
    form_properties["candidate_decisions"] = {
        "type": "string",
        "description": "JSON 数组文本，元素遵循 JSON 请求中的 candidate_decisions。",
    }
    operation = _multipart_body(
        form_properties, required=json_schema["required"], min_files=0
    )
    operation["requestBody"]["content"]["application/json"] = {"schema": json_schema}
    return operation


MANUAL_TICKET_OPENAPI = _manual_ticket_openapi()
AI_CANDIDATES_OPENAPI = _multipart_body(
    {
        "lighting_point_id": {"type": "integer"},
        "facility_asset_id": {"type": "integer"},
        "region_id": {"type": "integer"},
        "scene_lighting_hint": {
            "type": "string",
            "enum": list(_SCENE_LIGHTING_HINTS),
            "default": DEFAULT_SCENE_LIGHTING_HINT,
        },
    },
    required=["files"],
    min_files=1,
)
EVIDENCE_UPLOAD_OPENAPI = _multipart_body(
    {
        "evidence_type": {
            "type": "string",
            "enum": list(_UPLOAD_EVIDENCE_TYPES),
            "default": DEFAULT_UPLOAD_EVIDENCE_TYPE,
        },
    },
    required=["files"],
    min_files=1,
)
CREATED_LOCATION_HEADERS = {
    "Location": {
        "description": "新建资源的 API 路径",
        "schema": {"type": "string", "format": "uri-reference"},
    },
}
AI_CANDIDATES_RESPONSES: dict[int | str, dict[str, Any]] = {
    status.HTTP_200_OK: {"description": "已保存分析证据，未生成工单草稿"},
    status.HTTP_201_CREATED: {
        "description": "已保存分析证据并创建工单草稿",
        "model": AiCandidatesResponseOut,
        "headers": CREATED_LOCATION_HEADERS,
    },
}


def _image_responses(*media_types: str) -> dict[int | str, dict[str, Any]]:
    image_content = {
        mime: {"schema": {"type": "string", "format": "binary"}} for mime in media_types
    }
    image_headers = {
        "Accept-Ranges": {"schema": {"type": "string"}, "example": "bytes"},
        "Cache-Control": {
            "schema": {"type": "string"},
            "example": EVIDENCE_IMAGE_CACHE_CONTROL,
        },
    }
    text_content = {"text/plain": {"schema": {"type": "string"}}}
    return {
        status.HTTP_200_OK: {
            "description": "静态证据图片",
            "content": image_content,
            "headers": image_headers,
        },
        status.HTTP_206_PARTIAL_CONTENT: {
            "description": "返回一个或多个图片字节范围",
            "content": {
                **image_content,
                "multipart/byteranges": {
                    "schema": {"type": "string", "format": "binary"},
                },
            },
            "headers": {
                **image_headers,
                "Content-Range": {
                    "description": "单范围响应的字节范围和文件大小",
                    "schema": {"type": "string"},
                    "example": "bytes 0-3/100",
                },
            },
        },
        status.HTTP_400_BAD_REQUEST: {
            "description": "Range 请求头格式错误",
            "content": text_content,
        },
        status.HTTP_416_RANGE_NOT_SATISFIABLE: {
            "description": "请求范围超出图片大小，响应体为空",
            "content": text_content,
            "headers": {
                "Content-Range": {
                    "schema": {"type": "string"},
                    "example": "bytes */100",
                },
            },
        },
        **error_responses(401, 403, 404, 422),
    }


RAW_EVIDENCE_RESPONSES = _image_responses(*sorted(ALLOWED_IMAGE_MIMES))
ANNOTATED_EVIDENCE_RESPONSES = _image_responses(ANNOTATED_IMAGE_MIME)

type RawFiles = list[tuple[bytes, str | None, str | None]]
type _RejectStreamFields = Callable[[Mapping[str, Any]], None]


class _RejectOversizedBody(Protocol):
    def __call__(self, request: Request, *, max_upload_bytes: int) -> None: ...


class _ReadCappedFile(Protocol):
    async def __call__(self, item: UploadFile, *, max_upload_bytes: int) -> bytes: ...


@dataclass(slots=True)
class AiCandidatesUpload:
    """已读取的 AI 候选请求，供推理和幂等写入使用。

    Attributes:
        raw_files: 每项依次为原始内容、文件名和声明的媒体类型。
        lighting_point_id: 请求指定的照明点位 ID。
        facility_asset_id: 请求指定的设施资产 ID。
        region_id: 请求指定的区域 ID。
        scene_hint: 校验后的光照提示，缺省为 `auto`。
        payload_hash: 业务字段与文件摘要合成的幂等请求摘要。
    """

    raw_files: RawFiles
    validated_files: list[ValidatedMediaFile]
    lighting_point_id: int | None
    facility_asset_id: int | None
    region_id: int | None
    scene_hint: str
    payload_hash: str


@dataclass(slots=True)
class ManualTicketUpload:
    """人工报障的业务参数和写入输入。

    Attributes:
        payload: 统一校验后的人工报障参数。
        raw_files: 每项依次为原始内容、文件名和声明的媒体类型。
        payload_hash: JSON 按业务参数散列，multipart 同时纳入文件摘要。
    """

    payload: TicketCreateJsonIn
    raw_files: RawFiles
    payload_hash: str


@dataclass(slots=True)
class EvidenceUpload:
    """已读取的工单补传证据。

    Attributes:
        evidence_type: 用于写权限校验及保存的证据类型。
        raw_files: 每项依次为原始内容、文件名和声明的媒体类型。
    """

    evidence_type: str
    raw_files: RawFiles


async def _read_form_files(
    form: FormData,
    *,
    min_files: int,
    max_files: int,
    max_upload_bytes: int,
    reject_stream_fields: _RejectStreamFields,
    read_capped_file: _ReadCappedFile,
) -> RawFiles:
    file_items = form.getlist("files")
    validate_upload_count(len(file_items), min_count=min_files, max_count=max_files)
    raw_files: RawFiles = []
    for item in file_items:
        if isinstance(item, str):
            reject_stream_fields({"files": item})
            raise AppError(VALIDATION_ERROR, "files 字段必须为文件上传项")
        raw = await read_capped_file(item, max_upload_bytes=max_upload_bytes)
        raw_files.append((raw, item.filename, item.content_type))
    return raw_files


def _file_digests(raw_files: RawFiles) -> list[tuple[str, str, int]]:
    return [
        (filename or "upload", hashlib.sha256(raw).hexdigest(), len(raw))
        for raw, filename, _ in raw_files
    ]


def _parse_optional_int(raw: object, field_name: str) -> int | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, int):
        return raw
    try:
        return int(str(raw).strip())
    except ValueError as exc:
        raise AppError(
            VALIDATION_ERROR, f"字段 {field_name} 必须为整数", {"field": field_name}
        ) from exc


async def parse_ai_candidates(
    request: Request,
    *,
    max_upload_bytes: int,
    max_files: int,
    reject_oversized_body: _RejectOversizedBody,
    reject_stream_fields: _RejectStreamFields,
    read_capped_file: _ReadCappedFile,
) -> AiCandidatesUpload:
    """解析 AI 候选表单，在进入推理和幂等事务前校验图片。

    表单上下文退出时关闭上传文件。调用方负责后续持久化、回滚与媒体清理。

    Args:
        request: 含至少一张图片的 multipart 请求。
        max_upload_bytes: 单个文件的字节上限。
        max_files: 一次请求的文件数上限。
        reject_oversized_body: 解析表单前校验声明的请求体长度。
        reject_stream_fields: 拒绝流媒体字段或字段值。
        read_capped_file: 在表单上下文内限长读取单个文件。

    Returns:
        原始图片字节、可选的点位、资产、区域、光照提示及幂等载荷摘要。

    Raises:
        AppError: 上传限制、图片白名单或表单字段校验失败。
    """
    reject_oversized_body(request, max_upload_bytes=max_upload_bytes)
    async with request.form() as form:
        reject_stream_fields(form)
        raw_files = await _read_form_files(
            form,
            min_files=1,
            max_files=max_files,
            max_upload_bytes=max_upload_bytes,
            reject_stream_fields=reject_stream_fields,
            read_capped_file=read_capped_file,
        )
        file_digests = _file_digests(raw_files)
        validated_files = []
        for index, (raw, filename, content_type) in enumerate(raw_files):
            validated_files.append(
                await async_validate_and_normalize_image(
                    raw,
                    filename=filename,
                    content_type=content_type,
                    file_index=index,
                    max_bytes=max_upload_bytes,
                )
            )
        lighting_point_id = _parse_optional_int(
            form.get("lighting_point_id"), "lighting_point_id"
        )
        facility_asset_id = _parse_optional_int(
            form.get("facility_asset_id"), "facility_asset_id"
        )
        region_id = _parse_optional_int(form.get("region_id"), "region_id")
        scene_hint = (
            str(form.get("scene_lighting_hint") or DEFAULT_SCENE_LIGHTING_HINT).strip()
            or DEFAULT_SCENE_LIGHTING_HINT
        )

    if scene_hint not in _SCENE_LIGHTING_HINTS:
        raise AppError(
            VALIDATION_ERROR,
            "scene_lighting_hint 仅支持 auto/day/night/twilight",
            {"field": "scene_lighting_hint"},
        )
    payload_hash = hash_multipart_payload(
        fields={
            "lighting_point_id": lighting_point_id,
            "facility_asset_id": facility_asset_id,
            "region_id": region_id,
            "scene_lighting_hint": scene_hint,
        },
        file_digests=file_digests,
    )
    return AiCandidatesUpload(
        raw_files,
        validated_files,
        lighting_point_id,
        facility_asset_id,
        region_id,
        scene_hint,
        payload_hash,
    )


def _strict_evidence_id(value: object) -> int:
    if isinstance(value, bool):
        raise ValueError("bool")
    if isinstance(value, int):
        item = value
    elif isinstance(value, str) and value.strip().isdigit():
        item = int(value.strip())
    else:
        raise ValueError("not int")
    if item <= 0:
        raise ValueError("not positive")
    return item


def _parse_evidence_ids(form: FormData) -> list[int]:
    parsed_ids: list[int] = []
    try:
        for entry in form.getlist("evidence_ids"):
            text = str(entry).strip()
            if not text:
                continue
            if text.startswith("["):
                values = json.loads(text)
                if not isinstance(values, list):
                    raise ValueError("not a list")
                parsed_ids.extend(_strict_evidence_id(value) for value in values)
            else:
                parsed_ids.extend(
                    _strict_evidence_id(part)
                    for part in text.split(",")
                    if part.strip()
                )
    except (json.JSONDecodeError, TypeError, ValueError, OverflowError) as exc:
        raise AppError(
            VALIDATION_ERROR,
            "evidence_ids 必须为正整数或正整数数组",
            {"field": "evidence_ids"},
        ) from exc
    return parsed_ids


def _parse_candidate_decisions(form: FormData) -> object:
    raw = form.get("candidate_decisions")
    if not raw:
        return None
    try:
        return json.loads(str(raw))
    except (json.JSONDecodeError, TypeError) as exc:
        raise AppError(
            VALIDATION_ERROR,
            "candidate_decisions 必须为合法 JSON 数组",
            {"field": "candidate_decisions"},
        ) from exc


def _validate_manual_payload(body: object) -> TicketCreateJsonIn:
    try:
        return TicketCreateJsonIn.model_validate(body)
    except ValidationError as exc:
        raise AppError(
            VALIDATION_ERROR,
            "人工报障参数校验失败",
            {
                "errors": [
                    {
                        "loc": [str(p) for p in e.get("loc", ())],
                        "msg": str(e.get("msg", "")),
                    }
                    for e in exc.errors()
                ]
            },
        ) from exc


def _parse_manual_form(form: FormData) -> TicketCreateJsonIn:
    evidence_ids = _parse_evidence_ids(form)
    candidate_decisions = _parse_candidate_decisions(form)
    return _validate_manual_payload(
        {
            "lighting_point_id": _parse_optional_int(
                form.get("lighting_point_id"), "lighting_point_id"
            ),
            "facility_asset_id": _parse_optional_int(
                form.get("facility_asset_id"), "facility_asset_id"
            ),
            "fault_type": form.get("fault_type"),
            "title": form.get("title"),
            "description": form.get("description"),
            "safety_flag": str(form.get("safety_flag") or "false").lower() == "true",
            "manual_note": form.get("manual_note"),
            "evidence_ids": evidence_ids,
            "candidate_decisions": candidate_decisions,
        }
    )


async def parse_manual_ticket(
    request: Request,
    *,
    max_upload_bytes: int,
    max_files: int,
    reject_oversized_body: _RejectOversizedBody,
    reject_stream_fields: _RejectStreamFields,
    read_capped_file: _ReadCappedFile,
) -> ManualTicketUpload:
    """解析人工报障 JSON 或可附图片的表单。

    multipart 表单上下文退出时关闭上传文件。调用方负责持久化、回滚与媒体清理。

    Args:
        request: 人工报障请求。
        max_upload_bytes: 单个文件的字节上限。
        max_files: 一次请求的文件数上限。
        reject_oversized_body: 解析 multipart 前校验声明的请求体长度。
        reject_stream_fields: 拒绝流媒体字段或字段值。
        read_capped_file: 在表单上下文内限长读取单个文件。

    Returns:
        校验后的人工报障参数、原始文件字节及按请求格式计算的幂等载荷摘要。

    Raises:
        AppError: 请求体、上传限制或人工报障参数校验失败。
    """
    content_type = (request.headers.get("content-type") or "").lower()
    if "multipart/form-data" in content_type:
        reject_oversized_body(request, max_upload_bytes=max_upload_bytes)
        async with request.form() as form:
            reject_stream_fields(form)
            raw_files = await _read_form_files(
                form,
                min_files=0,
                max_files=max_files,
                max_upload_bytes=max_upload_bytes,
                reject_stream_fields=reject_stream_fields,
                read_capped_file=read_capped_file,
            )
            file_digests = _file_digests(raw_files)
            payload = _parse_manual_form(form)
            payload_hash = hash_multipart_payload(
                fields=payload.model_dump(mode="json"), file_digests=file_digests
            )
        return ManualTicketUpload(payload, raw_files, payload_hash)

    try:
        body = await request.json()
    except AppError:
        raise
    except Exception as exc:
        raise AppError(VALIDATION_ERROR, "请求体必须为合法 JSON") from exc
    if isinstance(body, dict):
        reject_stream_fields(body)
    payload = _validate_manual_payload(body)
    return ManualTicketUpload(
        payload, [], hash_json_payload(payload.model_dump(mode="json"))
    )


async def parse_evidence_upload(
    request: Request,
    *,
    max_upload_bytes: int,
    max_files: int,
    reject_oversized_body: _RejectOversizedBody,
    reject_stream_fields: _RejectStreamFields,
    read_capped_file: _ReadCappedFile,
) -> EvidenceUpload:
    """解析工单证据表单，校验证据类型和文件数量。

    表单上下文退出时关闭上传文件。调用方校验证据写权限并负责提交、回滚与媒体清理。

    Args:
        request: 含至少一个文件的 multipart 请求。
        max_upload_bytes: 单个文件的字节上限。
        max_files: 一次请求的文件数上限。
        reject_oversized_body: 解析表单前校验声明的请求体长度。
        reject_stream_fields: 拒绝流媒体字段或字段值。
        read_capped_file: 在表单上下文内限长读取单个文件。

    Returns:
        证据类型和原始文件字节，省略类型时使用 `REPAIR_PHOTO`。

    Raises:
        AppError: 证据类型、上传限制或表单字段校验失败。
    """
    reject_oversized_body(request, max_upload_bytes=max_upload_bytes)
    async with request.form() as form:
        reject_stream_fields(form)
        evidence_type = str(
            form.get("evidence_type") or DEFAULT_UPLOAD_EVIDENCE_TYPE
        ).strip()
        if evidence_type not in _UPLOAD_EVIDENCE_TYPES:
            raise AppError(
                VALIDATION_ERROR, "evidence_type 不合法", {"field": "evidence_type"}
            )
        raw_files = await _read_form_files(
            form,
            min_files=1,
            max_files=max_files,
            max_upload_bytes=max_upload_bytes,
            reject_stream_fields=reject_stream_fields,
            read_capped_file=read_capped_file,
        )
    return EvidenceUpload(evidence_type, raw_files)
