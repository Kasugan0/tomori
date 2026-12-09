"""视觉推理与故障候选选择。"""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path
from typing import Any

from tomori.models.account import Account
from tomori.models.audit_log import AuditLog
from tomori.services.exceptions import VISION_DISABLED, AppError
from tomori.services.media_journal import FileJournal
from tomori.services.state_machine.support import build_audit_entry

_FAULT_TYPES_WITH_TICKET: frozenset[str] = frozenset(
    {"LAMP_OUT", "FIXTURE_DAMAGED", "OCCLUDED", "OTHER"}
)


async def _run_vision_on_file(
    full_path: Path,
    *,
    upload_dir: Path,
    original_image_url: str,
    scene_lighting_hint: str,
    journal: FileJournal,
) -> tuple[dict[str, Any], str, bool, Path | None]:
    """函数内延迟导入视觉包并在工作线程推理（`asyncio.to_thread` 不阻塞事件循环）。

    视觉包整体不可导入（未装 `--extra vision` 或依赖损坏）归 `503 VISION_DISABLED`：
    按 `docs/DESIGN.md` §5.2，特性不可用只有三条互斥 `503`，且必须带
    `analysis_stage=CONFIG_CHECK` 与 `details.fallback`（D3），
    绝不裸抛 `ImportError` 成 `500`。
    此时 `tomori.vision.errors` 亦不可导入，故用纯领域 `AppError` 承载同一码值。
    """
    try:
        from tomori.vision.client import analyze_image
        from tomori.vision.errors import (
            VISION_INFERENCE_FAILED,
            VisionError,
            make_degraded_error,
        )
    except ImportError as exc:
        raise AppError(
            VISION_DISABLED,
            f"视觉推理组件不可用: {exc}",
            {
                "analysis_stage": "CONFIG_CHECK",
                "fallback": {"action": "MANUAL_REPORT", "resubmit_required": True},
            },
            message_key="vision.disabled.manual_fallback",
        ) from exc

    analysis_id, candidate = journal.reserve_annotation(upload_dir)
    try:
        result = await journal.run_worker(
            analyze_image,
            full_path,
            original_image_url=original_image_url,
            scene_lighting_hint=scene_lighting_hint,
            save_annotated=True,
            analysis_id=analysis_id,
            annotation_reservation=(candidate, journal.owned_identity(candidate)),
        )
    except VisionError:
        raise
    except Exception as exc:
        raise make_degraded_error(
            VISION_INFERENCE_FAILED,
            f"视觉分析执行失败: {exc}",
            analysis_stage="INFERENCE",
        ) from exc

    payload = result.to_json_dict()
    # 标注图在库内只留 API URL（输出期注入），绝不写入服务器本地绝对路径。
    payload["annotated_image_url"] = None
    annotated = candidate if result.annotated_image_url is not None else None
    if annotated is None:
        journal.discard_owned(candidate)
    return payload, str(result.analysis_id), bool(result.ai_is_baseline_mode), annotated


def _pick_primary_candidate(results: Iterable[dict[str, Any]]) -> dict[str, Any] | None:
    """取全批 `is_fault_candidate=true` 中 `fused_confidence` 最高的候选。"""
    fault_candidates = (
        candidate
        for payload in results
        for candidate in payload.get("candidates") or []
        if candidate.get("is_fault_candidate") is True
        and candidate.get("candidate_fault_type") in _FAULT_TYPES_WITH_TICKET
    )
    return max(
        fault_candidates,
        key=lambda item: float(item.get("fused_confidence") or 0.0),
        default=None,
    )


def build_zero_candidate_audit(
    actor: Account, actor_role_code: str, target_region_id: int, evidence_count: int
) -> AuditLog:
    return build_audit_entry(
        action="AI_CANDIDATE_GENERATED",
        resource_type="FAULT_EVIDENCE",
        resource_id=None,
        ticket_id=None,
        actor_account_id=actor.id,
        actor_username=actor.username,
        actor_role_code=actor_role_code,
        snapshot={
            "zero_candidate": True,
            "evidence_count": evidence_count,
            "target_region_id": target_region_id,
        },
    )
