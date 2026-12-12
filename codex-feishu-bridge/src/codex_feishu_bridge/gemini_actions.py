"""Strict JSON action envelope for the explicitly selected file-tool protocol."""

import json

from .groups import SECRET


RESULT_PREFIX = "YINSHI_FILE_TOOL_RESULT "
FILE_TOOLS = {"read_file", "list_dir", "write_file"}


def action_schema(names, ticket):
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["ticket", "action", "path", "text"],
        "properties": {
            "ticket": {"type": "string", "enum": [ticket]},
            "action": {"type": "string", "enum": sorted((names & FILE_TOOLS) | {"final"})},
            "path": {"type": "string"},
            "text": {"type": "string"},
        },
    }


def _unique_pairs(pairs):
    fields = {}
    for key, value in pairs:
        if key in fields:
            raise ValueError("duplicate field")
        fields[key] = value
    return fields


def parse_action(parts, names, ticket):
    if not parts or any(
        not isinstance(part.get("text"), str) or set(part) - {"text", "thoughtSignature"}
        for part in parts
    ):
        raise ValueError("structured text expected")
    raw = "".join(part["text"] for part in parts)
    if len(raw.encode()) > 192 * 1024 or SECRET.search(raw):
        raise ValueError("oversize or private data")
    fields = json.loads(raw, object_pairs_hook=_unique_pairs)
    if (
        not isinstance(fields, dict) or set(fields) != {"ticket", "action", "path", "text"}
        or any(not isinstance(value, str) or "\x00" in value or SECRET.search(value) for value in fields.values())
        or fields["ticket"] != ticket
    ):
        raise ValueError("invalid envelope")
    name, path, body = fields["action"], fields["path"], fields["text"]
    if name == "final" and not path and body.strip():
        return body, None
    if name not in (names & FILE_TOOLS) or not path or len(path.encode()) > 4096:
        raise ValueError("unknown operation or path")
    if name == "write_file":
        return None, {"name": name, "args": {"path": path, "text": body}}
    if body:
        raise ValueError("unexpected argument")
    return None, {"name": name, "args": {"path": path}}
