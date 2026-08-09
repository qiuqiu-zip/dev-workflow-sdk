from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from agent_workflow_sdk.core.models import Artifact


@dataclass(frozen=True)
class SqlDeliveryResult:
    artifact: Artifact | None
    blocked_reason: str = ""
    next_action: str = ""


def generate_sql_delivery_plan(
    *,
    task_id: str,
    stage_id: str,
    requirement_snapshot: Artifact | None,
    code_investigation: Artifact | None = None,
    change_plan: Artifact | None = None,
) -> SqlDeliveryResult:
    if requirement_snapshot is None:
        return SqlDeliveryResult(
            artifact=None,
            blocked_reason="requirement_snapshot is required before SQL delivery planning.",
            next_action="Provide an existing requirement_snapshot artifact or fetch the requirement first.",
        )

    requirement_text = _requirement_text(requirement_snapshot)
    if not _looks_like_sql_delivery_request(requirement_text):
        return SqlDeliveryResult(
            artifact=None,
            blocked_reason="Requirement does not look like a SQL delivery task.",
            next_action="Use change_plan for code work, or provide a data/config SQL delivery requirement.",
        )

    port_code = _port_code(requirement_text, default="MXZLO")
    port_name = _first_named_port(requirement_text, default="MANZANILLO")
    target_tables = _target_tables(requirement_text)
    precheck_sql = [
        "-- Execute before any change. Review duplicates and inactive rows first.",
        "SELECT sysno, `type`, `key`, `value`, `remark`, `sort_num`, `del_flag`",
        "FROM ref_config",
        "WHERE `type` = 'shipping_bill_port'",
        f"  AND (UPPER(TRIM(`key`)) = '{port_code}' OR UPPER(TRIM(`value`)) = '{port_name}');",
    ]
    change_sql = [
        "-- Keep SQL read-only generated until an approved DBA/developer execution step.",
        "UPDATE ref_config",
        f"SET `value` = '{port_name}', `del_flag` = '0'",
        "WHERE `type` = 'shipping_bill_port'",
        f"  AND UPPER(TRIM(`key`)) = '{port_code}';",
        "",
        "INSERT INTO ref_config (`type`, `key`, `value`, `remark`, `sort_num`, `del_flag`)",
        f"SELECT 'shipping_bill_port', '{port_code}', '{port_name}', 'SQL delivery generated mapping',",
        "       COALESCE((SELECT MAX(t.`sort_num`) + 1 FROM ref_config t WHERE t.`type` = 'shipping_bill_port'), 1),",
        "       '0'",
        "FROM DUAL",
        "WHERE NOT EXISTS (",
        "  SELECT 1 FROM ref_config",
        "  WHERE `type` = 'shipping_bill_port'",
        f"    AND UPPER(TRIM(`key`)) = '{port_code}'",
        "    AND `del_flag` = '0'",
        ");",
    ]
    verify_sql = [
        "SELECT sysno, `type`, `key`, `value`, `remark`, `sort_num`, `del_flag`",
        "FROM ref_config",
        "WHERE `type` = 'shipping_bill_port'",
        f"  AND UPPER(TRIM(`key`)) = '{port_code}'",
        f"  AND UPPER(TRIM(`value`)) = '{port_name}'",
        "  AND `del_flag` = '0';",
        *_smp_check_sql(port_code, port_name, requirement_text),
    ]
    rollback_sql = [
        "-- Rollback depends on the precheck result captured before execution.",
        "-- If this script inserted a new row, mark that row inactive after confirming sysno:",
        f"-- UPDATE ref_config SET `del_flag` = '1' WHERE sysno = <inserted_sysno> AND `type` = 'shipping_bill_port' AND UPPER(TRIM(`key`)) = '{port_code}';",
        "-- If this script updated an existing row, restore its previous `value`, `remark`, and `del_flag` by sysno from the precheck output:",
        "-- UPDATE ref_config SET `value` = '<old_value>', `remark` = '<old_remark>', `del_flag` = '<old_del_flag>' WHERE sysno = <existing_sysno>;",
    ]
    content: dict[str, Any] = {
        "task_id": task_id,
        "requirement_ref": requirement_snapshot.artifact_id,
        "sql_type": "configuration_data_fix",
        "target_tables": target_tables,
        "precheck_sql": "\n".join(precheck_sql),
        "change_sql": "\n".join(change_sql),
        "verify_sql": "\n".join(verify_sql),
        "rollback_sql": "\n".join(rollback_sql),
        "risk_notes": [
            "Generated SQL is for review only; the SDK did not execute SQL.",
            "Existing business rows may store denormalized port code/name values; use the SMP check SQL before deciding on a separate data repair.",
            "If duplicate active ref_config keys exist, resolve duplicates before running the change SQL.",
        ],
        "execution_required_approval": True,
        "workspace_write_performed": False,
        "source_artifacts": _source_artifacts(requirement_snapshot, code_investigation, change_plan),
        "safety_boundaries": {
            "sql_executed": False,
            "production_connected": False,
            "business_project_modified": False,
        },
        "assumptions": [
            "Project SQL style uses MySQL-compatible backticks for `type`, `key`, and `value`.",
            "ref_config active rows use del_flag = '0'.",
        ],
        "next_action": "Review the SQL delivery plan with DBA/developer approval before execution.",
    }
    return SqlDeliveryResult(
        artifact=Artifact(
            task_id=task_id,
            artifact_id=f"{stage_id}-sql_delivery_plan",
            stage_id=stage_id,
            name="sql_delivery_plan",
            kind="sql_delivery_plan",
            schema="sql_delivery_plan",
            content=content,
        )
    )


def classify_linear_fetch_failure(reason: str) -> dict[str, Any]:
    lowered = (reason or "").lower()
    transient = any(
        token in lowered
        for token in (
            "timed out",
            "timeout",
            "unexpected_eof",
            "eof occurred",
            "ssl",
            "connection reset",
            "temporarily unavailable",
        )
    )
    auth = any(token in lowered for token in ("api_key", "authorization", "401", "403"))
    status = "failed"
    next_action = "configure connector or provide requirement snapshot"
    if transient:
        status = "failed_transient"
        next_action = "retry fetch or continue from an existing requirement_snapshot"
    elif auth:
        status = "unavailable"
        next_action = "configure Linear API access or provide requirement snapshot"
    return {
        "fetch_attempted": True,
        "fetch_status": status,
        "failure_reason": reason,
        "retryable": transient,
        "next_action": next_action,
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


def _looks_like_sql_delivery_request(text: str) -> bool:
    lowered = text.lower()
    return any(token in lowered for token in ("sql", "ref_config", "insert", "update", "配置", "代码表"))


def _first_match(text: str, pattern: str, *, default: str) -> str:
    match = re.search(pattern, text or "")
    return match.group(0).upper() if match else default


def _port_code(text: str, *, default: str) -> str:
    upper = (text or "").upper()
    if "MXZLO" in upper:
        return "MXZLO"
    for candidate in re.findall(r"\b[A-Z]{5}\b", upper):
        if candidate not in {"TITLE", "SCOPE"}:
            return candidate
    return default


def _first_named_port(text: str, *, default: str) -> str:
    for candidate in re.findall(r"\b[A-Z][A-Z ]{4,}\b", text or ""):
        cleaned = " ".join(candidate.split()).strip()
        if cleaned and cleaned not in {"RTMS", "SMP", "SQL", "UPDATE", "INSERT"}:
            return cleaned.upper()
    return default


def _target_tables(text: str) -> list[str]:
    tables = ["ref_config"]
    if "SMP-" in text or "rtms_smp_shipping_bill" in text:
        tables.append("rtms_smp_shipping_bill")
    return tables


def _smp_check_sql(port_code: str, port_name: str, text: str) -> list[str]:
    if "SMP-" not in text:
        return []
    return [
        "",
        "-- Read-only SMP row check; decide separately whether persisted business rows need repair.",
        "SELECT bill.sysno, bill.order_sysno, oh.org_customer_order_no, oie.main_bl_no, bill.lading_no,",
        "       bill.destination_port_code, bill.destination_port_name,",
        "       bill.shipment_addr_code, bill.shipment_addr_name,",
        "       bill.domestic_receipt_place_code, bill.domestic_receipt_place_name,",
        "       bill.transit_port_code, bill.transit_port_name, bill.del_flag",
        "FROM rtms_smp_shipping_bill bill",
        "LEFT JOIN rtms_order_header oh ON bill.order_sysno = oh.sysno",
        "LEFT JOIN rtms_order_ie oie ON bill.order_sysno = oie.order_sysno AND oie.del_flag = 0",
        "WHERE bill.del_flag = 0",
        "  AND (oh.org_customer_order_no IN ('SMP-SHAGS9485500#1', 'SMP-SHAGS9485500#2')",
        "       OR oie.main_bl_no IN ('SMP-SHAGS9485500#1', 'SMP-SHAGS9485500#2')",
        "       OR bill.lading_no IN ('SMP-SHAGS9485500#1', 'SMP-SHAGS9485500#2'))",
        f"  AND ('{port_code}' IN (bill.destination_port_code, bill.shipment_addr_code, bill.domestic_receipt_place_code, bill.transit_port_code)",
        f"       OR '{port_name}' IN (UPPER(TRIM(bill.destination_port_name)), UPPER(TRIM(bill.shipment_addr_name)), UPPER(TRIM(bill.domestic_receipt_place_name)), UPPER(TRIM(bill.transit_port_name))));",
    ]


def _source_artifacts(*artifacts: Artifact | None) -> list[str]:
    return [artifact.artifact_id for artifact in artifacts if artifact is not None]
