"""What the user switched while the relay runs. These values win over config.toml.

Only the switches themselves are written to the state file, so a later edit of config.toml still reaches
everything that was never switched. The values in use are always worked out from the switches and the config
of the moment, so a restart gives the same values as following every config edit while running.
"""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any

from llmswitch.config import QUICK_ONLY, ROLES, Config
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


def _with[T](values: dict[str, T], key: str, value: T, config_value: T) -> dict[str, T]:
    """A copy with one switch set. Switching to the config value removes it, so the config is followed again."""
    others = {name: old for name, old in values.items() if name != key}
    return others if value == config_value else {**others, key: value}


@dataclass(frozen=True)
class Switches:
    """What the user switched, in the shape of the state file. Only a setter of State changes it.

    A switch may name a model or preset that config.toml lacks right now, or a model that may not have the role:
    it is not in use, but it is kept.
    """

    preset: str = ""
    roles: dict[str, str] = field(default_factory=dict)
    parallel: dict[str, int] = field(default_factory=dict)
    translate: dict[str, bool] = field(default_factory=dict)

    @classmethod
    def read(cls, path: Path) -> Switches:
        """The well-formed values of the file."""
        data = _read(path)
        preset = data.get("preset")
        roles = _section(data, "roles")
        return cls(
            preset=preset if isinstance(preset, str) else "",
            roles={role: model for role, model in roles.items() if role in ROLES and isinstance(model, str)},
            parallel={name: n for name, n in _section(data, "parallel").items() if _valid_parallel(n)},
            translate={name: on for name, on in _section(data, "translate").items() if isinstance(on, bool)},
        )

    def to_json(self) -> str:
        values = {key: value for key, value in asdict(self).items() if value}
        return json.dumps(values, indent=2) + "\n"


@dataclass
class State:
    """Change values through the setters: they validate and save."""

    path: Path
    cfg: Config = field(repr=False)
    preset: str = ""
    roles: dict[str, str] = field(default_factory=dict)  # always all of ROLES
    parallel: dict[str, int] = field(default_factory=dict)  # every configured model
    translate: dict[str, bool] = field(default_factory=dict)  # every configured model
    changed: Callable[[], None] = field(default=lambda: None, repr=False)  # called after every change
    _switches: Switches = field(default_factory=Switches)

    @classmethod
    def load(cls, path: Path, cfg: Config) -> State:
        state = cls(path, cfg, _switches=Switches.read(path))
        state.reconcile(cfg)
        return state

    def reconcile(self, cfg: Config) -> None:
        """Follow a reloaded config: its values, overlaid with every switch it has a model or preset for."""
        switches = self._switches
        self.cfg = cfg
        self.preset = switches.preset if switches.preset in cfg.presets else cfg.default_preset
        self.roles = {role: self._role_model(role) for role in ROLES}
        self.parallel = {name: switches.parallel.get(name, spec.parallel) for name, spec in cfg.models.items()}
        self.translate = {name: switches.translate.get(name, spec.translate) for name, spec in cfg.models.items()}
        if cfg.translation.translator in self.translate:
            self.translate[cfg.translation.translator] = False
        self.changed()

    def _role_model(self, role: str) -> str:
        model = self._switches.roles.get(role)
        if model is not None and model not in self.cfg.models:
            return self.cfg.presets[self.cfg.default_preset][role]
        if model is None or not self.cfg.models[model].may_have(role):
            return self.cfg.presets[self.preset][role]
        return model

    def save(self) -> None:
        """Write the file in one step, so a crash never leaves half of it."""
        payload = self._switches.to_json()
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
        if not self.cfg.models[model].may_have(role):
            raise ConfigError(QUICK_ONLY % model)
        preset = self.cfg.presets[self.preset]
        self._change(roles=_with(self._switches.roles, role, model, preset[role]))

    def use_preset(self, name: str) -> None:
        if name not in self.cfg.presets:
            raise ConfigError(
                "'%s'은(는) 없는 프리셋입니다. 쓸 수 있는 프리셋: %s" % (name, ", ".join(self.cfg.presets))
            )
        self._change(preset="" if name == self.cfg.default_preset else name, roles={})

    def set_parallel(self, model: str, n: int) -> None:
        self._check_model(model)
        if not _valid_parallel(n):
            raise ConfigError("동시 요청 수는 %d부터 %d까지의 정수여야 합니다." % (PARALLEL_MIN, PARALLEL_MAX))
        self._change(parallel=_with(self._switches.parallel, model, n, self.cfg.models[model].parallel))

    def set_translate(self, model: str, on: bool) -> None:
        self._check_model(model)
        if on and model == self.cfg.translation.translator:
            raise ConfigError("'%s'은(는) 번역을 맡은 모델이라 영어 변환을 켤 수 없습니다." % model)
        self._change(translate=_with(self._switches.translate, model, on, self.cfg.models[model].translate))

    def _check_model(self, model: str) -> None:
        if model not in self.cfg.models:
            raise ConfigError("'%s'은(는) 없는 모델입니다. 쓸 수 있는 모델: %s" % (model, ", ".join(self.cfg.models)))

    def _change(self, **values: Any) -> None:
        """Set and save. When saving fails, the old values stay in use."""
        before = self._switches
        self._switches = replace(before, **values)
        try:
            self.save()
        except ConfigError:
            self._switches = before
            raise
        self.reconcile(self.cfg)
