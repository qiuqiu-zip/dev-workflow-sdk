---
name: agent-workflow-sdk-interface
description: Use for Agent Workflow SDK interface work in C:\Users\admin\Documents\c-sdk. Trigger for Agent Workflow SDK interface requests, AI-200 flow testing, one-click dogfood, Linear requirement analysis, conversation PM checks, or c-sdk requirement handling. Automates readonly chat, Linear readonly analysis, AI-200 one-click dogfood, preflight, and recent result summaries without requiring the user to remember PowerShell, UTF-8, session-root, run-root, or script paths.
---

# Agent Workflow SDK Interface

Chinese trigger examples include: "Agent Workflow SDK 接口", "测试 AI-200 流程是否跑通", "跑一键 dogfood", "帮我分析 Linear 需求", "检查 conversation PM 是否跑通", and "用 c-sdk 处理这个需求".

## Defaults

- Work from `C:\Users\admin\Documents\c-sdk`.
- Default to readonly validation and planning.
- Do not modify RTMS/TMS/cstar-rtms-web.
- Do not run `workspace_write`.
- Do not approve or resume runs.
- Do not touch production.
- Do not commit or push.
- Do not print `LINEAR_API_KEY`, tokens, cookies, credentials, `.env` contents, raw artifact bodies, private source excerpts, or sensitive logs.
- Treat real writes as closed unless the user gives a new explicit task and the project safe gates allow it.

## Environment Setup

Before running commands:

1. `Set-Location C:\Users\admin\Documents\c-sdk`
2. Set UTF-8 environment for the current process:
   - `$env:PYTHONUTF8 = "1"`
   - `$env:PYTHONIOENCODING = "utf-8"`
   - `[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)` when running PowerShell interactively.
3. Check `.venv\Scripts\agent-workflow.exe` exists.
4. Check `.env` exists only as configured/missing; never print its content.
5. Check `LINEAR_API_KEY` as configured/missing only; never print the value.

## Intent Mapping

### AI-200 One-Click Dogfood

Use when the user asks to test AI-200, run one-click dogfood, or verify the conversation PM flow.

Run:

```powershell
.\scripts\smoke-conversation-pm-ai200-one-click-dogfood.ps1
```

Report:

- command executed
- final verdict
- key parsed result fields
- transcript, sanitized transcript, evidence, parsed result, and summary paths
- safety boundary
- failed step and next fix if the result is not PASS

### Chat Entry

Use when the user asks to use Agent Workflow SDK chat or conversation PM directly.

Create an isolated run root and session root under a repo-local temp folder, then run:

```powershell
.\.venv\Scripts\agent-workflow.exe chat --chat-backend codex --chat-input-file <utf8-input-file> --session-id <isolated-id> --session-root <temp-sessions> --run-root <temp-runs>
```

Codex should generate the UTF-8 input file for the user. Do not ask the user to type long command lines.

### Linear Readonly Analysis

Use when the user gives a Linear URL and asks to analyze a requirement.

- Send the Linear URL through the chat entry.
- Let the tool attempt Linear fetch.
- If fetch succeeds, answer from `requirement_snapshot`, memory, code investigation, and change plan artifacts.
- If fetch is unavailable or blocked, return BLOCKED with the reason and do not invent a code plan.
- Keep `workspace_write_performed=false`.

### Requirement Workflow Preflight

Use when the user asks whether the requirement workflow or conversation PM readiness is healthy.

Run the repo's existing preflight or smoke command, such as:

```powershell
.\scripts\smoke-conversation-pm-requirement-workflow-preflight.ps1
```

If that script is unavailable, use the closest repo-local preflight command and report the exact command.

### Recent Result Summary

Use when the user asks what happened in the latest dogfood run.

Read the newest directory under:

```text
.awf-oneclick-dogfood\ai200-*
```

Summarize, in this order:

- `summary.md`
- `parsed_result.json`
- `sanitized-transcript.txt` only when needed

Do not read or print raw transcript content unless needed for debugging and after checking for secrets.

## User-Facing Result Format

When this skill runs a command, answer with:

- `command executed`
- `final_verdict`
- `key parsed_result`
- `artifact paths`
- `safety boundary`
- `failed_step / next fix` when failed or blocked

Keep the response concise. Prefer PASS/FAIL/BLOCKED with evidence paths over long logs.
