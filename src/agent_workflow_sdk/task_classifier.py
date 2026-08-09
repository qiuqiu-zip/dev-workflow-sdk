from __future__ import annotations

from enum import Enum
from typing import Any

from agent_workflow_sdk.core.models import Artifact


class TaskType(str, Enum):
    CODE_CHANGE = "CODE_CHANGE"
    SQL_DATA_FIX = "SQL_DATA_FIX"
    ANALYSIS_ONLY = "ANALYSIS_ONLY"
    UNKNOWN = "UNKNOWN"


def classify_task_type(requirement_snapshot: Artifact | None) -> dict[str, Any]:
    if requirement_snapshot is None:
        return {
            "task_type": TaskType.UNKNOWN.value,
            "confidence": 0.0,
            "reason": "requirement_snapshot is required for task classification.",
            "matched_keywords": [],
        }

    text = _requirement_text(requirement_snapshot)
    if not text.strip():
        return {
            "task_type": TaskType.UNKNOWN.value,
            "confidence": 0.0,
            "reason": "requirement_snapshot content is empty.",
            "matched_keywords": [],
        }

    lowered = text.lower()
    keyword_sets = {
        TaskType.SQL_DATA_FIX: [
            "sql",
            "database",
            "config table",
            "update data",
            "insert",
            "migration",
            "ref_config",
            "修复数据",
            "配置表",
            "数据修复",
        ],
        TaskType.CODE_CHANGE: [
            "modify code",
            "add interface",
            "refactor",
            "bug fix",
            "change code",
            "新增接口",
            "修改代码",
            "重构",
            "修复bug",
            "修复 bug",
        ],
        TaskType.ANALYSIS_ONLY: [
            "analysis",
            "analyze",
            "review",
            "investigate",
            "read-only",
            "readonly",
            "分析",
            "审查",
            "排查",
            "只读",
        ],
    }
    scores: dict[TaskType, list[str]] = {
        task_type: [keyword for keyword in keywords if keyword in lowered]
        for task_type, keywords in keyword_sets.items()
    }
    ranked = sorted(
        scores.items(),
        key=lambda item: (len(item[1]), _priority(item[0])),
        reverse=True,
    )
    best_type, matched = ranked[0]
    if not matched:
        return {
            "task_type": TaskType.UNKNOWN.value,
            "confidence": 0.0,
            "reason": "No delivery task type keywords matched.",
            "matched_keywords": [],
        }
    confidence = min(0.95, 0.55 + (0.15 * len(matched)))
    return {
        "task_type": best_type.value,
        "confidence": round(confidence, 2),
        "reason": f"Matched {best_type.value} keywords: {', '.join(matched)}.",
        "matched_keywords": matched,
    }


def _requirement_text(artifact: Artifact) -> str:
    content = artifact.content
    parts = [
        str(content.get("summary") or ""),
        str(content.get("requirement_details") or ""),
        " ".join(str(item) for item in content.get("acceptance_criteria", []) if item),
        " ".join(str(item) for item in content.get("feature_keywords", []) if item),
    ]
    return "\n".join(parts)


def _priority(task_type: TaskType) -> int:
    return {
        TaskType.SQL_DATA_FIX: 3,
        TaskType.CODE_CHANGE: 2,
        TaskType.ANALYSIS_ONLY: 1,
        TaskType.UNKNOWN: 0,
    }[task_type]
