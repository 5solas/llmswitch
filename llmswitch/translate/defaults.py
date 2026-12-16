"""Translation tuning that users do not edit."""

from __future__ import annotations

from typing import Any

DEFAULT_TRANSLATION: dict[str, Any] = {
    "upstream": {
        "connect_timeout_s": 10,
        "read_timeout_s": 600,
        "keepalive_s": 15,
    },
    "input": {
        "min_hangul_share": 0.2,
        "timeout_s": 30,
        "temperature": 0.2,
        "chunk_chars": 4000,
        "parallel": 4,
        "polarity_check": True,
        "facts_check": True,
        "breaker_failures": 3,
        "breaker_s": 60,
    },
    "answer": {
        "enforce": True,
        "instruction": (
            "The user reads Korean. Write your replies to the user in Korean. This applies to conversational "
            "text only: keep code, file contents, code comments, commit messages, tool arguments, file paths, "
            "identifiers, commands and quoted output in the language they already use or that the user asked for."
        ),
        "hold_chars": 200,
        "hold_max_s": 2.0,
        "hold_extend_s": 10.0,
        "min_letters": 20,
        "min_hangul_share": 0.3,
        "remedy": "translate",
        "timeout_s": 60,
        "failure_notice": False,
    },
}
