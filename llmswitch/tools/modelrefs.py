"""Finds every model name and address in a tool's settings, and tells whether it leads to the relay."""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NamedTuple

from llmswitch.config import ROLES, Config, advertised_context
from llmswitch.router import NAMES
from llmswitch.tools import relay_url

PROVIDER = "llmswitch"  # the name under which every tool knows the relay
LOCAL_KEY = "local"  # the tools insist on a key; the relay ignores it

_LEVEL_RE = re.compile(r":(off|minimal|low|medium|high|xhigh|max|auto)$")
_ENV_REFERENCE_RE = re.compile(r"\$\w+|\$\{\w+\}|\{env:\w+\}")

Route = tuple[str, bool]


class Found(NamedTuple):
    name: str  # dotted
    is_model: bool
    value: Any


@dataclass(frozen=True)
class Keys:
    """Which settings of one tool hold a model or an address: key names, wherever they appear."""

    models: frozenset[str]
    addresses: frozenset[str]
    skip: frozenset[str] = frozenset()  # sections without models, or that belong to other programs


@dataclass(frozen=True)
class Relay:
    """What counts as going through the relay for one tool."""

    names: frozenset[str]
    address: str
    reached: bool = True  # False: the tool's own "llmswitch" entry points somewhere else

    def takes(self, found: Found) -> bool:
        if not found.is_model:
            return isinstance(found.value, str) and found.value.rstrip("/") == self.address
        if not isinstance(found.value, str):
            return False
        provider, _, name = _LEVEL_RE.sub("", found.value).partition("/")
        return self.reached and provider == PROVIDER and (name in self.names or name == "*")


def relay_for(cfg: Config, tool: str, providers: list[Any] | None = None, keys: Keys | None = None) -> Relay:
    """``providers`` are the installed ``llmswitch`` entries; without them the relay is taken as reached."""
    relay = Relay(frozenset(NAMES(cfg)), relay_url(tool))
    if providers is None or keys is None:
        return relay
    usable = [entry for entry in providers if not _is_disabled(entry)]
    addresses = [found for entry in usable for found in find(entry, _addresses_only(keys))]
    return Relay(relay.names, relay.address, bool(addresses) and all(map(relay.takes, addresses)))


def find(data: Any, keys: Keys, prefix: str = "") -> Iterator[Found]:
    """Every model and address below ``data``, also values of a wrong type."""
    for key, value in _items(data):
        name = prefix + str(key)
        if key in keys.skip:
            continue
        if key in keys.models:
            yield from _models(value, keys, name)
        elif key in keys.addresses:
            yield Found(name, False, value)
        else:
            yield from find(value, keys, name + ".")


def _models(value: Any, keys: Keys, name: str) -> Iterator[Found]:
    """A model is written as text, as {"model": ...}, or inside lists and name tables of these."""
    if not isinstance(value, dict | list):
        yield Found(name, True, value)
        return
    entries = _items(value)
    if isinstance(value, dict) and not keys.models.isdisjoint(value):
        entries = [(key, item) for key, item in entries if key in keys.models]
    for key, item in entries:
        yield from _models(item, keys, "%s.%s" % (name, key))


def _items(data: Any) -> list[tuple[Any, Any]]:
    if isinstance(data, dict):
        return list(data.items())
    return list(enumerate(data)) if isinstance(data, list) else []


def without_bypass(data: dict[str, Any], keys: Keys, relay: Relay) -> tuple[dict[str, Any], list[str]]:
    """A copy without the settings that lead past the relay and without keys in clear text, and their names."""
    removed: list[str] = []
    return _clean(data, keys, relay, "", removed), removed


def _clean(data: Any, keys: Keys, relay: Relay, prefix: str, removed: list[str]) -> Any:
    if isinstance(data, list):
        return [_clean(item, keys, relay, "%s%d." % (prefix, index), removed) for index, item in enumerate(data)]
    if not isinstance(data, dict):
        return data
    result: dict[str, Any] = {}
    for key, value in data.items():
        if key in keys.skip:
            result[key] = value
        elif is_clear_key(key, value) or not all(map(relay.takes, find({key: value}, _here(keys, key)))):
            removed.append(prefix + str(key))
        else:
            result[key] = _clean(value, keys, relay, "%s%s." % (prefix, key), removed)
    if "model" in data and "model" not in result:
        result.pop("variant", None)  # a variant belongs to the model it was chosen for
    return result


def _here(keys: Keys, key: Any) -> Keys:
    """Looks at this key alone; deeper ones are judged one by one."""
    if key in keys.models or key in keys.addresses:
        return keys
    return Keys(frozenset(), frozenset())


def is_clear_key(name: Any, value: Any) -> bool:
    """Whether this is an API key written into the file instead of the name of an environment variable."""
    if not str(name).lower().replace("_", "").replace("-", "").endswith("apikey"):
        return False
    return value not in (None, "", LOCAL_KEY) and not (isinstance(value, str) and _ENV_REFERENCE_RE.fullmatch(value))


def provider_routes(providers: Any, name: str, keys: Keys, relay: Relay) -> list[Route]:
    """One line per address; a provider without one uses its own built-in address. Disabled ones cannot be used."""
    if not isinstance(providers, dict):
        return [(name, False)]
    routes: list[Route] = []
    for provider, entry in providers.items():
        item = "%s.%s" % (name, provider)
        if _is_disabled(entry):
            continue
        addresses = list(find(entry, _addresses_only(keys), item + "."))
        ours = provider == PROVIDER
        routes += [(found.name, ours and relay.takes(found)) for found in addresses] or [(item, False)]
        if ours and isinstance(entry, dict):
            routes += [
                ("%s.models.%s" % (item, model), relay.reached and model in relay.names)
                for model in _model_ids(entry.get("models"))
            ]
    return routes


def _is_disabled(entry: Any) -> bool:
    return isinstance(entry, dict) and entry.get("disabled") is True


def _addresses_only(keys: Keys) -> Keys:
    return Keys(frozenset(), keys.addresses)


def _model_ids(models: Any) -> list[str]:
    if isinstance(models, dict):
        return [str(name) for name in models]
    return [str(entry.get("id") if isinstance(entry, dict) else entry) for _, entry in _items(models)]


@dataclass(frozen=True)
class RelayModel:
    """One name a tool may call, with limits that hold for every model behind it."""

    name: str
    context: int
    output: int


def relay_models(cfg: Config) -> list[RelayModel]:
    """A role can be switched to any model, so it gets the smallest answer length of all."""
    context = advertised_context(cfg)
    shortest = min(spec.output for spec in cfg.models.values())
    roles = [RelayModel(role, context, shortest) for role in ROLES]
    return roles + [RelayModel(name, context, spec.output) for name, spec in cfg.models.items()]


def role_model(role: str) -> str:
    return "%s/%s" % (PROVIDER, role)


def project_files(home: Path, *variants: tuple[str, ...], with_home: bool = False) -> list[Path]:
    """Files in the current folder and its parents, below the home folder, that override the user's settings.

    Every variant lists alternatives of which the tool reads only the first that exists. ``with_home``: the
    tool reads such files in the home folder too, besides the user's settings.
    """
    stop = home.resolve()
    found: list[Path] = []
    here = Path.cwd().resolve()
    for folder in (here, *here.parents):
        if folder == stop and not with_home:
            break
        for names in variants:
            found += [folder / name for name in names if (folder / name).is_file()][:1]
        if folder == stop:
            break
    return found


def removed_note(file: Path, removed: list[str]) -> list[str]:
    if not removed:
        return []
    return ["%s: 중계기를 거치지 않거나 키가 그대로 적힌 항목을 지웁니다: %s" % (file.name, ", ".join(removed))]
