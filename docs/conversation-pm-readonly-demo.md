# Conversation PM Readonly Demo

This demo is the safe product-facing baseline for `agent-workflow chat`.
It shows the ordinary user path without asking the user to call lower-level
`start`, `status`, `artifacts`, `approve`, or `resume` commands directly.

Run the smoke from Windows PowerShell:

```powershell
.\scripts\smoke-conversation-pm-readonly-demo.ps1
```

The smoke uses repo-local temporary directories:

- `.awf-conversation-pm-demo-check`
- `.awf-conversation-pm-demo-check\sessions`

It removes prior demo state before running and `scripts\check-local.ps1` removes
the demo directory after the full local check.

The smoke also compares the normalized transcript against
`tests/fixtures/conversation_pm_readonly_demo_golden.txt`. The golden file locks
the terminal chat product experience at the semantic level: task card fields,
approval safety wording, reject/no-write outcome, and sanitized boundaries. It
does not lock dynamic local paths, timestamps, or environment-specific details.
The golden output is a UI baseline, not a write authorization.

## Chat Script

The smoke feeds this conversation to the chat entrypoint:

```text
Title: Conversation PM readonly dogfood; Problem: user needs a safe product-manager style readonly analysis; Expected effect: show task card, plan, approval safety summary, and no write; Acceptance: workspace_write_performed stays false
start
status
artifacts
approve
reject
status
exit
```

## Expected User Experience

The transcript demonstrates that chat:

- recognizes the readonly requirement;
- asks for an explicit start confirmation;
- creates a readonly run;
- shows a user-visible task card;
- shows status as a task card;
- shows a sanitized change plan/artifact summary;
- shows an approval safety summary when the user asks to approve or continue;
- records rejection without resuming;
- keeps `workspace_write_performed=false`.

The demo intentionally does not send `confirm safe execution`, so it never
enters the fixture/common-park resume path. It is a readonly/no-write product
demo, not a write authorization.

## Safety

The task card is a product summary for users and future UI reuse. It is
sanitized: it must not print raw artifacts, source code, credentials, tokens,
cookies, private logs, production addresses, or sensitive configuration.

Real project writes remain unavailable from this demo. The CLI commands remain
available as lower-level debugging and automation tools, but the recommended
ordinary user entrypoint is `agent-workflow chat`.
