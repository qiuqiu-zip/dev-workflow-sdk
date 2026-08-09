from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class CodexErrorClassification:
    error_category: str
    retryable: bool
    next_action: str
    safe_summary: str
    retry_condition: str | None = None
    evidence_url_or_endpoint: str | None = None

    def details(self) -> dict[str, str]:
        details = {"error_category": self.error_category}
        if self.retry_condition:
            details["retry_condition"] = self.retry_condition
        if self.evidence_url_or_endpoint:
            details["evidence_url_or_endpoint"] = self.evidence_url_or_endpoint
        return details


_URL_PATTERN = re.compile(r"https?://[^\s)]+", re.IGNORECASE)


def classify_codex_runtime_error(
    message: str,
    *,
    max_summary_length: int = 500,
) -> CodexErrorClassification:
    summary = summarize_codex_error(message, max_length=max_summary_length)
    lowered = summary.lower()
    endpoint = _extract_url(summary)

    if (
        "stream disconnected before completion" in lowered
        or "error sending request for url" in lowered
        or "api.openai.com/v1/responses" in lowered
    ):
        endpoint = endpoint or "https://api.openai.com/v1/responses"
        return CodexErrorClassification(
            error_category="api_stream_disconnect",
            retryable=True,
            retry_condition="after_network_or_proxy_check",
            next_action=(
                "Check network/proxy/base_url/endpoint reachability before "
                "retrying real Codex read-only call."
            ),
            safe_summary=_truncate(
                (
                    "Codex real read-only handoff hit "
                    "'stream disconnected before completion' while sending a "
                    f"request to {endpoint}."
                ),
                max_length=max_summary_length,
            ),
            evidence_url_or_endpoint=endpoint,
        )

    if (
        "transportclosederror" in lowered
        or "codex process is not running" in lowered
        or "codex process closed stdout" in lowered
    ):
        return CodexErrorClassification(
            error_category="codex_transport_closed",
            retryable=False,
            next_action=(
                "Check whether the Codex runtime exited early and inspect local "
                "session or stderr evidence before retrying the read-only call."
            ),
            safe_summary=_truncate(
                (
                    "Codex local runtime closed its transport before the "
                    "read-only handoff completed."
                ),
                max_length=max_summary_length,
            ),
        )

    if "unsupported model" in lowered:
        return CodexErrorClassification(
            error_category="unsupported_model",
            retryable=False,
            next_action=(
                "Use a supported model, or omit --model to use Codex default "
                "selection, before retrying the real read-only call."
            ),
            safe_summary=_truncate(
                "Codex rejected the requested model as unsupported.",
                max_length=max_summary_length,
            ),
        )

    if "usage limit" in lowered or "quota" in lowered:
        return CodexErrorClassification(
            error_category="usage_or_quota_limit",
            retryable=True,
            retry_condition="after_usage_or_quota_check",
            next_action=(
                "Check Codex account usage or quota status before retrying the "
                "real read-only call."
            ),
            safe_summary=_truncate(
                "Codex reported a usage or quota limit while preparing the real read-only handoff.",
                max_length=max_summary_length,
            ),
        )

    if "attempt to write a readonly database" in lowered:
        return CodexErrorClassification(
            error_category="state_sqlite_readonly",
            retryable=False,
            next_action=(
                "Check Codex state/sqlite home configuration and writable "
                "location before retrying the real read-only call."
            ),
            safe_summary=_truncate(
                (
                    "Codex local sqlite state initialization failed with "
                    "'attempt to write a readonly database'."
                ),
                max_length=max_summary_length,
            ),
        )

    if ".codex\\tmp\\arg0" in lowered or ".codex/tmp/arg0" in lowered:
        return CodexErrorClassification(
            error_category="state_tmp_permission",
            retryable=False,
            next_action=(
                "Check Codex tmp/home path permissions and sandbox mapping "
                "before retrying the real read-only call."
            ),
            safe_summary=_truncate(
                "Codex could not use the configured .codex tmp path for the read-only handoff runtime.",
                max_length=max_summary_length,
            ),
        )

    return CodexErrorClassification(
        error_category="unknown_runtime_error",
        retryable=False,
        next_action=(
            "Check Codex runtime/session evidence before retrying the real "
            "read-only handoff."
        ),
        safe_summary=summary,
    )


def summarize_codex_error(message: str, *, max_length: int = 500) -> str:
    return _truncate(" ".join(message.split()), max_length=max_length)


def _extract_url(message: str) -> str | None:
    match = _URL_PATTERN.search(message)
    if not match:
        return None
    return match.group(0)


def _truncate(text: str, *, max_length: int) -> str:
    if len(text) <= max_length:
        return text
    return text[: max_length - 3].rstrip() + "..."
