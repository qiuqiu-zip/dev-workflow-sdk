from __future__ import annotations

import importlib.util
import os
from pathlib import Path


HOOK_LIB = Path.home() / ".codex" / "hooks" / "experience_lib.py"


def load_lib(tmp_path: Path):
    os.environ["EXPERIENCE_CODEX_ROOT"] = str(tmp_path / ".codex")
    os.environ["EXPERIENCE_AGENTS_ROOT"] = str(tmp_path / ".agents")
    spec = importlib.util.spec_from_file_location("experience_lib_under_test", HOOK_LIB)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_capture_candidate_updates_registry_and_mirrors_to_agents(tmp_path: Path):
    lib = load_lib(tmp_path)
    analysis = lib.analyze_experience_value(
        "ChatGPT assistant returned CODEX_CONTROL but poller timeout failed; fixed by nonce readback success.",
        prompt="gpt-review-loop poller CODEX_CONTROL nonce transport failure success",
        event_name="Stop",
    )

    candidate = lib.write_candidate_recipe(tmp_path, analysis, "poller evidence")

    assert candidate.exists()
    assert (tmp_path / ".agents" / "experience-skill-maintainer" / "candidates" / candidate.name).exists()
    registry = (tmp_path / ".codex" / "skills" / "skill-candidate-registry.json").read_text(encoding="utf-8")
    assert candidate.stem in registry


def test_review_and_promote_dry_run(tmp_path: Path):
    lib = load_lib(tmp_path)
    analysis = {
        "title": "ChatGPT transport and experience capture lesson",
        "score": 88,
        "decision": "recommend_active_review",
        "keywords": ["gpt-review-loop", "poller", "CODEX_CONTROL"],
        "event_name": "Stop",
        "worth": True,
    }
    candidate = lib.write_candidate_recipe(tmp_path, analysis, "poller evidence")

    quality = lib.candidate_quality(candidate.name)
    dry_run = lib.promote_candidate(candidate.name, dry_run=True)

    assert quality["ok"] is True
    assert dry_run["status"] == "PROMOTE_DRY_RUN"
    assert dry_run["would_write"] is True
    assert all("confirmed" in path for path in dry_run["target_paths"])


def test_confirmed_experience_is_injected_once(tmp_path: Path):
    lib = load_lib(tmp_path)
    confirmed = """CONFIRMED_EXPERIENCE
TITLE: ChatGPT 已返回但 poller 不退出
STATUS: confirmed
KEYWORDS: gpt-review-loop, poller, CODEX_CONTROL, nonce, pasted text
INJECTION_SUMMARY: Use assistant CODEX_CONTROL / GPT_VERDICT / nonce; long user payload may be folded as pasted text.
"""
    for root_name in (".codex", ".agents"):
        path = tmp_path / root_name / "experience-skill-maintainer" / "confirmed" / "poller.confirmed.md"
        path.parent.mkdir(parents=True)
        path.write_text(confirmed, encoding="utf-8")

    context = lib.build_injection_context(
        tmp_path,
        "gpt-review-loop poller stuck after ChatGPT returned CODEX_CONTROL nonce",
    )

    assert "CONFIRMED_EXPERIENCE_CONTEXT" in context
    assert context.count("ChatGPT 已返回但 poller 不退出") == 1


def test_gpt_review_loop_startup_contains_confirmed_experience_guard():
    for skill_path in (
        Path.home() / ".codex" / "skills" / "gpt-review-loop" / "SKILL.md",
        Path.home() / ".agents" / "skills" / "gpt-review-loop" / "SKILL.md",
    ):
        text = skill_path.read_text(encoding="utf-8")
        assert "Relevant confirmed experience" in text
        assert "ChatGPT 已返回但 poller 不退出" in text
        assert "PARSE_FAILED_WITH_TAIL_SUMMARY" in text


def find_fresh_control_after_folded_payload(page_text: str, sup: str, res: str, nonce: str) -> str | None:
    assistant_tail = page_text.split("ASSISTANT:", 1)[-1]
    if all(token in assistant_tail for token in (sup, res, nonce, "CODEX_CONTROL", "GPT_VERDICT")):
        return assistant_tail
    return None


def test_poller_smoke_accepts_folded_user_payload_but_assistant_control():
    sup = "SUP-X"
    res = "RES-X"
    nonce = "NONCE-X"
    page = f"""USER:
粘贴的文本
ASSISTANT:
REVIEW_FINDINGS:
ok
CODEX_CONTROL:
SUPERVISION_RUN_ID: {sup}
SUPERVISION_RESULT_ID: {res}
CONTROL_NONCE: {nonce}
GPT_VERDICT: CONTINUE
NEXT_CODEX_INSTRUCTION: continue
"""

    control = find_fresh_control_after_folded_payload(page, sup, res, nonce)

    assert control is not None
    assert "GPT_VERDICT: CONTINUE" in control
