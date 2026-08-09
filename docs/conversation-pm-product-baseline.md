# Conversation PM Product Baseline

This is the product baseline for the current conversation-first PM experience
in `agent-workflow-sdk`. It is the reference point before future Web/UI work or
any real-project safe write profile design.

## User Entry

The recommended user entrypoint is:

```powershell
.\.venv\Scripts\agent-workflow.exe chat
```

The chat surface is for ordinary users. The lower-level `start`, `status`,
`artifacts`, `approve`, `resume`, and `project-registry-*` commands remain
debugging and automation interfaces.

## Current Capabilities

- conversation-first PM chat.
- PM-style requirement intake for natural-language readonly requests.
- Session persistence with `--session-id` and `--resume-last`.
- Task cards for status, plan, blockers, clarification, and approval review.
- Approval safety summaries before any approval/resume path.
- `confirm safe execution` only for the local fixture/common-park fake flow.
- Real readonly profiles stay blocked/no-write.
- Readonly dogfood smoke for the terminal chat flow.
- Golden output fixture for terminal product semantics.

## Minimal User Flow

1. Open chat.
2. Enter a clear readonly requirement.
3. Reply `start` or `开始`.
4. Read the task card.
5. Ask for `status` or `查看状态`.
6. Ask for `artifacts`, `看计划`, or `看产物`.
7. Ask to approve or continue and read the approval safety summary.
8. Reject/cancel, or only in the fixture/common-park fake flow reply
   `confirm safe execution`.

## Task Card

The task card is the stable user-facing summary. It is not a write
authorization. It summarizes:

- `task_id` / `session_id`
- current stage / checkpoint
- intake status
- artifact count
- `workspace_write_performed`
- safety state
- approval state
- blockers / risks
- next actions

Task cards are sanitized summaries. They must not dump raw artifacts, source
code, credentials, tokens, cookies, private logs, production addresses, or
sensitive configuration.

## Safety Boundary

- Default behavior is readonly.
- The chat flow must not modify RTMS, TMS, cstar-rtms-web, or other business
  repositories.
- It must not touch production systems.
- It must not read real credentials.
- It must not call real Codex/OpenAI.
- It must not commit or push.
- Chat does not bypass HumanApproval.
- Task cards are summaries, not write authorization.
- A real readonly profile cannot enter `workspace_write` even if the user says
  approve, continue, or confirms execution.

## Validation Baseline

The current baseline is guarded by:

- `scripts\smoke-conversation-pm-readonly-demo.ps1`
- `tests\fixtures\conversation_pm_readonly_demo_golden.txt`
- `scripts\check-local.ps1`
- targeted chat tests in `tests\test_cli.py`

The dogfood smoke demonstrates readonly/no-write behavior through the chat
surface and intentionally does not execute `confirm safe execution`.

## Known Limits

- The current chat is terminal stdin, not a Web/UI surface.
- Intent routing is simple local routing, not an external model conversation.
- A real-project safe write profile has not been designed.
- Real business writes are not enabled.

## Evolution Path

- Web/UI task card rendering.
- Multi-task and multi-session management.
- Richer PM questioning and requirement refinement.
- Safe write profile design for explicitly approved projects.
- Real-project readonly onboarding with explicit user confirmation.
