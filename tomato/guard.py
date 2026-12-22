"""Redact before any request leaves the gateway, including function arguments."""
import json
import re
import unicodedata

from jsonschema import Draft202012Validator, SchemaError

from .limits import Denied

PATTERNS = [
    ("EMAIL", re.compile(r"[\w.+-]+@[\w.-]+\.[a-zA-Z]{2,}")),
    ("PAN", re.compile(r"(?<![a-zA-Z0-9])[a-zA-Z]{5}\d{4}[a-zA-Z](?![a-zA-Z0-9])")),
    ("AADHAAR", re.compile(r"(?<!\d)\d{4}[\s-]?\d{4}[\s-]?\d{4}(?!\d)")),
    ("PHONE", re.compile(r"(?<!\d)(?:\+?91[ .-]?|0)?(?:\(?\d{3}\)?[ .-]?\d{3}[ .-]?\d{4}|\d{5}[ .-]?\d{5})(?!\d)")),
    ("PHONE", re.compile(r"(?<!\d)\+\d(?:[ ().-]?\d){9,14}(?!\d)")),
]


def sanitize(value, topics=()):
    count = 0
    blocked = [re.compile(r"(?<!\w)" + re.escape(" ".join(t.casefold().split())) + r"(?!\w)") for t in topics]

    def clean(item):
        nonlocal count
        if isinstance(item, dict):
            return {k: clean(v) for k, v in item.items()}
        if isinstance(item, list):
            return [clean(v) for v in item]
        if not isinstance(item, str):
            return item
        text = unicodedata.normalize("NFKC", item)
        text = re.sub(r"[\u200b-\u200d\ufeff]", "", text)
        if any(pattern.search(" ".join(text.casefold().split())) for pattern in blocked):
            raise Denied("content_policy_violation", "A topic is blocked by this team", 403)
        for name, pattern in PATTERNS:
            text, matches = pattern.subn("[" + name + "]", text)
            count += matches
        return text

    result = clean(value)
    return result, count


def schema_validator(payload):
    fmt = payload.get("response_format") or {}
    if not isinstance(fmt, dict):
        raise Denied("invalid_response_format", "Expected an object", 400)
    if fmt.get("type") != "json_schema":
        return None
    try:
        schema = fmt["json_schema"]["schema"]
        def check_refs(node):
            if isinstance(node, dict):
                for key, value in node.items():
                    if key in ("$ref", "$dynamicRef") and (not isinstance(value, str) or not value.startswith("#")):
                        raise ValueError("External references are disabled")
                    check_refs(value)
            elif isinstance(node, list):
                for value in node:
                    check_refs(value)
        check_refs(schema)
        Draft202012Validator.check_schema(schema)
        return Draft202012Validator(schema)
    except (SchemaError, TypeError, ValueError, KeyError, RecursionError):
        raise Denied("invalid_schema", "Provide a valid self-contained JSON Schema", 400) from None


def validated(validator, answer):
    if not validator:
        return True
    msg = answer["choices"][0]["message"]
    if msg.get("refusal") or msg.get("tool_calls"):
        return True
    try:
        return validator.is_valid(json.loads(msg.get("content") or ""))
    except (ValueError, TypeError, RecursionError):
        return False
