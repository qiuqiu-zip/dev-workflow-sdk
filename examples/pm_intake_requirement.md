# PM intake lifecycle demo

## Problem

Users need a safe way to verify the Agent Workflow lifecycle commands without
touching a production repository.

## Expected effect

The SDK should normalize this requirement, create read-only artifacts, pause at
HumanApproval, accept an explicit approval decision, and resume through the
local safe common-park fixture workflow.

## Acceptance

- `requirement_intake_result` is generated.
- `change_plan` is generated before approval.
- `human_approval_record` is required before resume.
- `final_safe_conclusion` is generated after approved resume.

## Constraints

- Do not modify RTMS, TMS, cstar-rtms-web, or any production repository.
- Do not call real Codex/OpenAI.
- Do not read credentials.
- Do not commit or push.
