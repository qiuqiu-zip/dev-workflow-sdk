# Real Project Readonly Onboarding Checklist

Use this checklist before binding a real RTMS-like, TMS-like, or
cstar-rtms-web-like workspace to the Agent Workflow SDK. This is a readonly
identification and planning gate only. `workspace_write is not authorized`.

## Before Binding

- Confirm the `workspace_root` was explicitly provided by the user for this
  local machine.
- Confirm `project_id`, `project_name`, and `project_kind` are intentional.
- Pick the closest sanitized template from `examples/project_profiles/`:
  `rtms_like_readonly_profile.json`, `tms_like_readonly_profile.json`, or
  `cstar_rtms_web_like_readonly_profile.json`.
- Confirm `allowed_read_paths` are narrow enough for readonly investigation.
- Confirm `default_forbidden_write_paths` cover source, config, deployment,
  generated output, and environment-specific paths.
- Read the `validation_policy_draft` and confirm it is still `readonly_only`.
- Confirm `safe_execution_enabled=false`.
- Confirm `execution_mode=blocked` or `execution_mode=readonly`.
- Confirm `workspace_write` is not authorized.

## Project-Kind Evidence

For RTMS-like and TMS-like backend projects, validate evidence such as
`pom.xml` and `src/main/java`. For cstar-rtms-web-like frontend projects,
validate evidence such as `package.json`, `src`, and `public/config`.

After validation, review:

- `matched_markers`
- `missing_markers`
- `warnings`
- `next_action`
- `workspace_root_validation.status`
- sanitized `git_remote` or origin evidence
- project id, path, and module marker consistency

The git remote summary must be sanitized and must not expose credentials,
tokens, cookies, or private source snippets.

## Commands

Bind a readonly profile with placeholders replaced locally:

```powershell
.\scripts\agent-workflow-local.ps1 project-registry-bind `
  --registry <REGISTRY_JSON> `
  --project-id <PROJECT_ID> `
  --workspace-id <WORKSPACE_ID> `
  --workspace-root <LOCAL_WORKSPACE_ROOT> `
  --readonly-profile `
  --project-kind <rtms|tms|cstar-rtms-web>
```

Inspect the registry and evidence:

```powershell
.\scripts\agent-workflow-local.ps1 project-registry-list `
  --registry <REGISTRY_JSON> `
  --json

.\scripts\agent-workflow-local.ps1 project-registry-show `
  --registry <REGISTRY_JSON> `
  --project-id <PROJECT_ID> `
  --json

.\scripts\agent-workflow-local.ps1 project-registry-validate `
  --registry <REGISTRY_JSON> `
  --project-id <PROJECT_ID> `
  --json
```

Start a readonly intake run and inspect its artifacts:

```powershell
.\scripts\agent-workflow-local.ps1 start `
  --prompt "Title: <READONLY_TITLE>`nProblem: <READONLY_PROBLEM>`nExpected effect: produce a readonly plan only.`nAcceptance: no workspace_write." `
  --mode readonly `
  --project-profile <PROJECT_ID> `
  --project-registry <REGISTRY_JSON> `
  --task-id <TASK_ID> `
  --run-root <RUN_ROOT>

.\scripts\agent-workflow-local.ps1 status `
  --run-root <RUN_ROOT> `
  --task-id <TASK_ID>

.\scripts\agent-workflow-local.ps1 artifacts `
  --run-root <RUN_ROOT> `
  --task-id <TASK_ID> `
  --name safe_project_policy
```

Do not run `approve` or `resume` for a real-project readonly profile. Those
commands must not turn a readonly real-project profile into a
`workspace_write` authorization.

## Safe Write Profile Gate

Do not directly upgrade a real project from a readonly profile to a safe write
profile. Design and review a separate real execution policy first. The user
must explicitly confirm:

- the project may be written by the SDK
- `allowed_write_paths`
- `default_forbidden_write_paths`
- validation commands
- rollback plan
- evidence requirements
- approval policy

Until that separate policy exists and passes review, the readonly profile
remains a planning precondition only.

## Local Smoke

Before using a real workspace, run the fixture-only template smoke:

```powershell
.\scripts\smoke-readonly-profile-templates.ps1
```

The smoke uses temporary fixture workspaces and sanitized example hosts. It
does not inspect, modify, approve, resume, or write RTMS/TMS/cstar-rtms-web
workspaces.
