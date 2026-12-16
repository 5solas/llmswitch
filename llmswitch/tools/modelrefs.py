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
    """Which settings of one tool hold a model or an address.

    An entry of ``models`` and ``addresses`` is the end of a dotted name: "baseUrl" is found in every section,
    "live.endpoint" only there. A general word needs its section, or settings of other kinds match as well.
    """

    models: frozenset[str]
    addresses: frozenset[str]
    skip: frozenset[str] = frozenset()  # sections without models, or that belong to other programs
    endings: tuple[str, ...] = ()  # a key that is not listed but ends like this probably holds a model too
    harmless: frozenset[str] = frozenset()  # full names that end like that and hold no model


@dataclass(frozen=True)
class Relay:
    """What counts as going through the relay for one tool."""

    names: frozenset[str]
    address: str
    reached: bool = True  # False: the tool's own "llmswitch" entry points somewhere else
    aliases: frozenset[str] = frozenset()  # other words for a model, used by a setting that is judged itself

    def takes(self, found: Found) -> bool:
        if not found.is_model:
            return isinstance(found.value, str) and found.value.rstrip("/") == self.address
        if not isinstance(found.value, str):
            return False
        model = _LEVEL_RE.sub("", found.value)
        provider, _, name = model.partition("/")
        ours = provider == PROVIDER and (name in self.names or name == "*")
        return self.reached and (ours or model in self.aliases)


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
        listed = _listed(name, value, keys)
        if listed is not None:
            yield from listed
        else:
            yield from _guessed(name, value, keys)
            yield from find(value, keys, name + ".")


def _listed(name: str, value: Any, keys: Keys) -> list[Found] | None:
    """What a setting known to hold models or an address refers to; None for any other setting."""
    if _ends_with(name, keys.models):
        return list(_models(value, keys, name))
    if _ends_with(name, keys.addresses):
        return [Found(name, False, value)]
    return None


def _ends_with(name: str, endings: frozenset[str]) -> bool:
    return name in endings or any(name.endswith("." + ending) for ending in endings)


def _guessed(name: str, value: Any, keys: Keys) -> list[Found]:
    """Models in a setting that is not listed but is named like one. Inside it only "<provider>/<id>" is clear."""
    if not keys.endings or not name.endswith(keys.endings) or name in keys.harmless:
        return []
    if isinstance(value, str):
        return [Found(name, True, value)] if value else []
    inside = [Found("%s.%s" % (name, key), True, item) for key, item in _items(value) if _is_model_path(item)]
    # A key below that is listed or named like a model itself is found on its own.
    return [
        item for item in inside if _listed(item.name, item.value, keys) is None and not item.name.endswith(keys.endings)
    ]


def _is_model_path(value: Any) -> bool:
    return isinstance(value, str) and "/" in value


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
        name = prefix + str(key)
        if key in keys.skip:
            result[key] = value
            continue
        # Deeper settings are judged one by one. A guess is removed only when it is certainly a model.
        own = _listed(name, value, keys)
        if own is None:
            own = [item for item in _guessed(name, value, keys) if _is_model_path(item.value)]
        if is_clear_key(key, value) or not all(map(relay.takes, own)):
            removed.append(name)
        else:
            result[key] = _clean(value, keys, relay, name + ".", removed)
    if "model" in data and "model" not in result:
        result.pop("variant", None)  # a variant belongs to the model it was chosen for
    return result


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
    return [
        path
        for folder in project_folders(home, with_home=with_home)
        for names in variants
        for path in [folder / name for name in names if (folder / name).is_file()][:1]
    ]


def project_folders(home: Path, *, with_home: bool = False) -> list[Path]:
    """The current folder and its parents, nearest first, up to the home folder."""
    stop = home.resolve()
    here = Path.cwd().resolve()
    folders = [here, *here.parents]
    if stop in folders:
        folders = folders[: folders.index(stop) + with_home]
    return folders


def removed_note(file: Path, removed: list[str]) -> list[str]:
    if not removed:
        return []
    return ["%s: 중계기를 거치지 않거나 키가 그대로 적힌 항목을 지웁니다: %s" % (file.name, ", ".join(removed))]
