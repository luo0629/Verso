"""Describe rejected model responses without copying response data."""

import re
from collections.abc import Sequence

from pydantic_core import ErrorDetails

_FIELD_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_-]{0,47}")
_ERROR_TYPES = frozenset(
    {
        "bool_type",
        "assertion_error",
        "date_from_datetime_parsing",
        "date_type",
        "datetime_parsing",
        "datetime_type",
        "dict_type",
        "enum",
        "extra_forbidden",
        "finite_number",
        "float_type",
        "greater_than",
        "greater_than_equal",
        "int_type",
        "invalid_key",
        "less_than",
        "less_than_equal",
        "list_type",
        "literal_error",
        "missing",
        "model_type",
        "multiple_of",
        "none_required",
        "string_pattern_mismatch",
        "string_too_long",
        "string_too_short",
        "string_type",
        "too_long",
        "too_short",
        "tuple_type",
        "union_tag_invalid",
        "union_tag_not_found",
        "uuid_parsing",
        "uuid_type",
        "value_error",
    }
)


def _resolve(schema: dict, definitions: dict) -> dict:
    for _ in range(8):
        reference = schema.get("$ref")
        if reference is None:
            return schema
        if not isinstance(reference, str) or not reference.startswith("#/$defs/"):
            break
        definition = reference.removeprefix("#/$defs/").replace("~1", "/").replace("~0", "~")
        resolved = definitions.get(definition)
        if not isinstance(resolved, dict):
            break
        schema = resolved
    return {}


def _union_branch(schema: dict, definitions: dict, segment: str | int) -> tuple[dict, bool]:
    for _ in range(8):
        options = schema.get("oneOf") or schema.get("anyOf")
        if not options:
            return schema, False

        branches = [
            (option, _resolve(option, definitions))
            for option in options
            if isinstance(option, dict)
        ]
        non_null = [branch for _, branch in branches if branch.get("type") != "null"]
        if len(non_null) == 1 and len(branches) > 1:
            # An optional value can report the inner location without a union label.
            schema = non_null[0]
            continue

        discriminator = schema.get("discriminator", {}).get("mapping", {})
        for option, branch in branches:
            reference = option.get("$ref", "")
            if discriminator:
                mapped = discriminator.get(str(segment))
                if mapped and mapped in (reference, option):
                    return branch, True
            elif segment in (branch.get("title"), reference.rsplit("/", 1)[-1]):
                return branch, True
        break
    return {}, False


def _field_path(schema: dict, location: tuple[str | int, ...]) -> str:
    definitions = schema.get("$defs", {})
    path = "$"
    for segment in location[:16]:
        schema, branch_label = _union_branch(_resolve(schema, definitions), definitions, segment)
        if branch_label:
            continue

        properties = schema.get("properties", {})
        if isinstance(segment, str) and segment in properties and _FIELD_NAME.fullmatch(segment):
            child = properties[segment]
            suffix = f".{segment}"
        elif isinstance(segment, int) and schema.get("type") == "array":
            prefix_items = schema.get("prefixItems", [])
            child = (
                prefix_items[segment]
                if 0 <= segment < len(prefix_items)
                else schema.get("items", {})
            )
            suffix = "[]"
        elif (
            isinstance(schema.get("additionalProperties"), dict)
            or schema.get("additionalProperties") is True
        ):
            child = schema["additionalProperties"]
            suffix = "[*]"
        else:
            break

        if len(path) + len(suffix) > 120:
            break
        path += suffix
        if not isinstance(child, dict):
            break
        schema = child
    return path


def schema_validation_issues(schema: dict, errors: Sequence[ErrorDetails]) -> tuple[str, ...]:
    """Return up to five distinct schema paths with allowlisted validation codes."""
    issues: list[str] = []
    for error in errors[:32]:
        code = error["type"]
        location = error["loc"]
        if code == "extra_forbidden":
            location = location[:-1]
        path = _field_path(schema, location)
        issue = f"{path}:{code if code in _ERROR_TYPES else 'validation_error'}"
        if issue not in issues:
            issues.append(issue)
        if len(issues) == 5:
            break
    return tuple(issues)
