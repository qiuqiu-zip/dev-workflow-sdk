from __future__ import annotations

from typing import Any


class RetryPolicy:
    def max_retries_for(self, stage_config: dict[str, Any]) -> int:
        value = stage_config.get("max_retries", 0)
        if not isinstance(value, int) or value < 0:
            raise ValueError("max_retries must be a non-negative int")
        return value

    def should_retry(self, stage_config: dict[str, Any], attempt: int) -> bool:
        return attempt <= self.max_retries_for(stage_config)
