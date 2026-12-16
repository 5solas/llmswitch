"""Whether the key of a model can be used. The value never becomes part of a message."""

from __future__ import annotations

import re

from llmswitch.config import ModelSpec
from llmswitch.errors import LlmSwitchError


class KeyProblem(LlmSwitchError):
    """The key is missing, or it cannot be sent. The message is Korean and names the environment variable only."""


def usable_key(spec: ModelSpec) -> str:
    """The provider's key, "" when it needs none."""
    key = spec.api_key()
    name = spec.provider.api_key_env
    if name and not key:
        raise KeyProblem("API 키가 없습니다. 환경 변수 %s에 키를 넣은 뒤 다시 시도하세요." % name)
    if not re.fullmatch("[!-~]*", key):  # it could not be sent, and the failure would quote it
        raise KeyProblem(
            "API 키에 빈칸이나 한글처럼 키에 쓸 수 없는 글자가 있습니다. 환경 변수 %s의 값을 다시 넣으세요." % name
        )
    return key
