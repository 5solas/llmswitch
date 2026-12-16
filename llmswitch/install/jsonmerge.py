"""Three-way managed merge for shared JSON/JSONC configuration files."""

from __future__ import annotations

import copy
import json
from typing import Any

from llmswitch.errors import InstallError


def json_equal(left: Any, right: Any) -> bool:
    """Compare two JSON values strictly, distinguishing booleans from integers."""
    if isinstance(left, bool) or isinstance(right, bool):
        return type(left) is type(right) and left == right
    if isinstance(left, dict) and isinstance(right, dict):
        if left.keys() != right.keys():
            return False
        return all(json_equal(left[key], right[key]) for key in left)
    if isinstance(left, list) and isinstance(right, list):
        if len(left) != len(right):
            return False
        return all(json_equal(a, b) for a, b in zip(left, right, strict=True))
    return type(left) is type(right) and left == right


def _contains_item(items: list[Any], candidate: Any) -> bool:
    return any(json_equal(existing_item, candidate) for existing_item in items)


def _short_value(value: Any) -> str:
    text = json.dumps(value, ensure_ascii=False)
    if len(text) > 80:
        return text[:77] + "..."
    return text


def _merge_lists(current_list: list[Any], managed_list: list[Any], previous_list: list[Any]) -> list[Any]:
    kept: list[Any] = []
    for item in current_list:
        if not _contains_item(previous_list, item) and not _contains_item(managed_list, item):
            kept.append(copy.deepcopy(item))
    for item in managed_list:
        if not _contains_item(kept, item):
            kept.append(copy.deepcopy(item))
    return kept


def _merge_dicts(
    current: dict[str, Any],
    managed: dict[str, Any],
    previous: dict[str, Any] | None,
    prefix: str,
    changes: list[str],
) -> dict[str, Any]:
    result = copy.deepcopy(current)
    previous_dict = previous if isinstance(previous, dict) else {}

    # 1. Remove keys dropped since the previous install if unchanged by the user.
    for key, previous_value in previous_dict.items():
        if key in managed or key not in result:
            continue
        path = "%s.%s" % (prefix, key) if prefix else key
        current_value = result[key]
        if json_equal(current_value, previous_value):
            del result[key]
            changes.append("removed %s" % path)
        elif isinstance(current_value, dict) and isinstance(previous_value, dict):
            pruned = _merge_dicts(current_value, {}, previous_value, path, changes)
            if pruned:
                result[key] = pruned
            else:
                del result[key]
        elif isinstance(current_value, list) and isinstance(previous_value, list):
            remaining = [copy.deepcopy(item) for item in current_value if not _contains_item(previous_value, item)]
            if not json_equal(remaining, current_value):
                if remaining:
                    result[key] = remaining
                    changes.append("updated %s" % path)
                else:
                    del result[key]
                    changes.append("removed %s" % path)

    # 2. Apply currently managed keys.
    for key, managed_value in managed.items():
        path = "%s.%s" % (prefix, key) if prefix else key
        has_current = key in result
        current_value = result.get(key)
        previous_value = previous_dict.get(key)

        if isinstance(managed_value, dict):
            if has_current and isinstance(current_value, dict):
                prev_sub = previous_value if isinstance(previous_value, dict) else None
                result[key] = _merge_dicts(current_value, managed_value, prev_sub, path, changes)
            else:
                result[key] = copy.deepcopy(managed_value)
                if not has_current:
                    changes.append("added %s" % path)
                else:
                    changes.append("replaced %s (was %s)" % (path, _short_value(current_value)))
        elif isinstance(managed_value, list):
            if has_current and isinstance(current_value, list):
                prev_list = previous_value if isinstance(previous_value, list) else []
                merged_list = _merge_lists(current_value, managed_value, prev_list)
                if not json_equal(merged_list, current_value):
                    changes.append("updated %s" % path)
                result[key] = merged_list
            else:
                result[key] = copy.deepcopy(managed_value)
                if not has_current:
                    changes.append("added %s" % path)
                else:
                    changes.append("replaced %s (was %s)" % (path, _short_value(current_value)))
        else:
            if not has_current:
                result[key] = copy.deepcopy(managed_value)
                changes.append("added %s = %s" % (path, _short_value(managed_value)))
            elif not json_equal(current_value, managed_value):
                result[key] = copy.deepcopy(managed_value)
                changes.append(
                    "replaced %s: %s -> %s" % (path, _short_value(current_value), _short_value(managed_value))
                )

    return result


def merge_managed(
    existing: Any,
    managed: dict[str, Any],
    previous: dict[str, Any] | None,
) -> tuple[dict[str, Any], list[str]]:
    """Merge ``managed`` keys into ``existing`` preserving user keys and list items."""
    if existing is None:
        base: dict[str, Any] = {}
    elif isinstance(existing, dict):
        base = existing
    else:
        raise InstallError("existing JSON root must be an object")
    if not isinstance(managed, dict):
        raise InstallError("managed JSON subtree must be an object")

    changes: list[str] = []
    merged = _merge_dicts(base, managed, previous, "", changes)
    return merged, changes
