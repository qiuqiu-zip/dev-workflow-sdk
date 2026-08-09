from agent_workflow_sdk import Artifact
from agent_workflow_sdk.sql_delivery import (
    classify_linear_fetch_failure,
    generate_sql_delivery_plan,
)


def _requirement_snapshot(
    text: str,
    *,
    acceptance_criteria: list[str] | None = None,
    feature_keywords: list[str] | None = None,
) -> Artifact:
    return Artifact(
        task_id="AI-253",
        artifact_id="requirement_snapshot",
        stage_id="input",
        name="requirement_snapshot",
        kind="requirement_snapshot",
        schema="requirement_snapshot",
        content={
            "source": "linear",
            "summary": "RTMS maintain MANZANILLO code as MXZLO",
            "requirement_details": text,
            "acceptance_criteria": acceptance_criteria
            if acceptance_criteria is not None
            else [
                "Generate executable SQL script",
                "Do not execute SQL",
            ],
            "feature_keywords": feature_keywords
            if feature_keywords is not None
            else ["shipping_bill_port", "MXZLO", "MANZANILLO"],
        },
    )


def test_sql_delivery_plan_generated_from_existing_requirement_snapshot():
    result = generate_sql_delivery_plan(
        task_id="AI-253-sql",
        stage_id="sql_delivery",
        requirement_snapshot=_requirement_snapshot(
            "SMP booking shipping bill destination port and delivery place MANZANILLO "
            "code should be maintained as MXZLO, involving SMP-SHAGS9485500#1/#2."
        ),
    )

    assert result.artifact is not None
    artifact = result.artifact
    assert artifact.schema == "sql_delivery_plan"
    assert artifact.content["workspace_write_performed"] is False
    assert artifact.content["execution_required_approval"] is True
    assert artifact.content["target_tables"] == ["ref_config", "rtms_smp_shipping_bill"]
    assert "MXZLO" in artifact.content["precheck_sql"]
    assert "MANZANILLO" in artifact.content["change_sql"]
    assert "SMP-SHAGS9485500#1" in artifact.content["verify_sql"]
    assert "UPDATE ref_config" in artifact.content["change_sql"]
    assert "INSERT INTO ref_config" in artifact.content["change_sql"]


def test_sql_delivery_plan_blocks_non_sql_requirement():
    result = generate_sql_delivery_plan(
        task_id="task-a",
        stage_id="sql_delivery",
        requirement_snapshot=_requirement_snapshot(
            "Please improve a frontend button style.",
            acceptance_criteria=[],
            feature_keywords=[],
        ),
    )

    assert result.artifact is None
    assert "does not look like a SQL delivery task" in result.blocked_reason


def test_linear_ssl_eof_is_classified_as_retryable_transient_failure():
    failure = classify_linear_fetch_failure(
        "Linear API request failed: [SSL: UNEXPECTED_EOF_WHILE_READING] EOF occurred in violation of protocol"
    )

    assert failure["fetch_attempted"] is True
    assert failure["fetch_status"] == "failed_transient"
    assert failure["retryable"] is True
    assert failure["next_action"] == "retry fetch or continue from an existing requirement_snapshot"
