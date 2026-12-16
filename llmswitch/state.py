"""What the user switched while the relay runs. These values win over config.toml.

Only values that differ from config.toml are written to the state file, so a later edit of config.toml
still reaches everything that was never switched.
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from llmswitch.config import ROLES, Config
from llmswitch.errors import ConfigError

PARALLEL_MIN = 1
PARALLEL_MAX = 512


def _valid_parallel(n: object) -> bool:
    return type(n) is int and PARALLEL_MIN <= n <= PARALLEL_MAX


def _read(path: Path) -> dict[str, Any]:
    """The saved values, or nothing when the file is missing or damaged."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError, ValueError, RecursionError:
        return {}
    return data if isinstance(data, dict) else {}


def _section(data: dict[str, Any], key: str) -> dict[str, Any]:
    value = data.get(key)
    return value if isinstance(value, dict) else {}


@dataclass
class State:
    """Change values through the setters: they validate and save."""

    path: Path
    cfg: Config = field(repr=False)
    preset: str = ""
    roles: dict[str, str] = field(default_factory=dict)  # always all four roles
    parallel: dict[str, int] = field(default_factory=dict)  # every configured model
    translate: dict[str, bool] = field(default_factory=dict)  # every configured model

    @classmethod
    def load(cls, path: Path, cfg: Config) -> State:
        state = cls(path, cfg)
        state._apply(_read(path), cfg)
        return state

    def reconcile(self, cfg: Config) -> None:
        """Follow a reloaded config: keep what was switched, drop removed models, add new ones."""
        self._apply(self._switched(), cfg)

    def _apply(self, switched: dict[str, Any], cfg: Config) -> None:
        """Config values overlaid with every switched value that is still valid."""
        preset = switched.get("preset")
        self.cfg = cfg
        self.preset = preset if isinstance(preset, str) and preset in cfg.presets else cfg.default_preset

        self.roles = {}
        saved = _section(switched, "roles")
        for role in ROLES:
            model = saved.get(role)
            if model is None:
                self.roles[role] = cfg.presets[self.preset][role]
            elif isinstance(model, str) and model in cfg.models:
                self.roles[role] = model
            else:
                self.roles[role] = cfg.presets[cfg.default_preset][role]

        saved = _section(switched, "parallel")
        self.parallel = {
            name: saved[name] if _valid_parallel(saved.get(name)) else spec.parallel
            for name, spec in cfg.models.items()
        }
        saved = _section(switched, "translate")
        self.translate = {
            name: saved[name] if isinstance(saved.get(name), bool) else spec.translate
            for name, spec in cfg.models.items()
        }
        if cfg.translation.translator in self.translate:
            self.translate[cfg.translation.translator] = False

    def _switched(self) -> dict[str, Any]:
        """The values that differ from the config, in the shape of the state file."""
        models = self.cfg.models
        preset = self.cfg.presets[self.preset]
        switched: dict[str, Any] = {
            "preset": "" if self.preset == self.cfg.default_preset else self.preset,
            "roles": {role: model for role, model in self.roles.items() if model != preset[role]},
            "parallel": {name: n for name, n in self.parallel.items() if n != models[name].parallel},
            "translate": {name: on for name, on in self.translate.items() if on != models[name].translate},
        }
        return {key: value for key, value in switched.items() if value}

    def save(self) -> None:
        """Write the file in one step, so a crash never leaves half of it."""
        payload = json.dumps(self._switched(), indent=2, ensure_ascii=False) + "\n"
        temp: Path | None = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile("wb", prefix=".state-", dir=self.path.parent, delete=False) as handle:
                temp = Path(handle.name)
                handle.write(payload.encode("utf-8"))
            os.replace(temp, self.path)
        except OSError as exc:
            if temp is not None:
                temp.unlink(missing_ok=True)
            raise ConfigError("바꾼 값을 %s 파일에 저장하지 못했습니다: %s" % (self.path, exc)) from exc

    def modified(self, cfg: Config) -> bool:
        """Whether the roles no longer match the named preset."""
        return self.roles != cfg.presets.get(self.preset)

    def set_role(self, role: str, model: str) -> None:
        if role not in ROLES:
            raise ConfigError("'%s'은(는) 없는 역할입니다. 쓸 수 있는 역할: %s" % (role, ", ".join(ROLES)))
        self._check_model(model)
        self._change(roles={**self.roles, role: model})

    def use_preset(self, name: str) -> None:
        if name not in self.cfg.presets:
            raise ConfigError(
                "'%s'은(는) 없는 프리셋입니다. 쓸 수 있는 프리셋: %s" % (name, ", ".join(self.cfg.presets))
            )
        self._change(preset=name, roles={role: self.cfg.presets[name][role] for role in ROLES})

    def set_parallel(self, model: str, n: int) -> None:
        self._check_model(model)
        if not _valid_parallel(n):
            raise ConfigError("동시 요청 수는 %d부터 %d까지의 정수여야 합니다." % (PARALLEL_MIN, PARALLEL_MAX))
        self._change(parallel={**self.parallel, model: n})

    def set_translate(self, model: str, on: bool) -> None:
        self._check_model(model)
        if on and model == self.cfg.translation.translator:
            raise ConfigError("'%s'은(는) 번역을 맡은 모델이라 영어 변환을 켤 수 없습니다." % model)
        self._change(translate={**self.translate, model: on})

    def _check_model(self, model: str) -> None:
        if model not in self.cfg.models:
            raise ConfigError("'%s'은(는) 없는 모델입니다. 쓸 수 있는 모델: %s" % (model, ", ".join(self.cfg.models)))

    def _change(self, **values: Any) -> None:
        """Set and save. When saving fails, the old values stay in use."""
        before = {name: getattr(self, name) for name in values}
        for name, value in values.items():
            setattr(self, name, value)
        try:
            self.save()
        except ConfigError:
            for name, value in before.items():
                setattr(self, name, value)
            raise
