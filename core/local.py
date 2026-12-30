"""Offline tasks parse text only. Never import or execute user modules."""

import ast
import json
import re

from .api import Problem


def invalid_number(value):
    raise ValueError("Invalid number " + value)


def format_json(text):
    # Preserve string escapes, duplicate keys and exact number representations.
    tokens = re.findall(r'"(?:\\.|[^"\\])*"|[^\s"\[\]{},:]+|[][{},:]', text)
    depth = size = 0
    result = []
    previous = ""
    for token in tokens:
        prefix = ""
        if token in ("}", "]"):
            depth -= 1
            if previous not in ("{", "["):
                prefix = "\n" + "  " * depth
        elif previous in ("{", "[", ","):
            prefix = "\n" + "  " * depth
        elif previous == ":":
            prefix = " "
        if token in ("{", "["):
            depth += 1
        size += len(prefix) + len(token)
        if size >= 60000:
            raise Problem("Formatted file exceeds the 60,000 character limit.")
        result.append(prefix + token)
        previous = token
    return "".join(result) + "\n"


def local_tools(run, sources):
    prompt = run.prompt.strip().lower()
    formatting = prompt == "format json"
    if not formatting and prompt not in (
        "check syntax",
        "check python and json syntax",
    ):
        raise Problem(
            "Local tools accept “Check syntax” or “Format JSON”. Configure a model for other requests."
        )
    paths = sorted(
        path
        for path in sources
        if path.lower().endswith((".json",) if formatting else (".py", ".json"))
    )
    if not paths:
        raise Problem(
            "Add a JSON file first."
            if formatting
            else "Add Python or JSON files first."
        )
    if run.mode == "plan":
        return {
            "reply": (
                "Validate and reformat JSON with two-space indentation"
                if formatting
                else "Check Python and JSON syntax"
            )
            + " in:\n"
            + "\n".join(paths)
        }
    issues, changes = [], []
    for path in paths:
        body = sources[path]
        try:
            if path.lower().endswith(".py"):
                ast.parse(body)
            else:
                json.loads(body, parse_constant=invalid_number)
                if formatting:
                    content = format_json(body)
                    if body != content:
                        changes.append({"path": path, "content": content})
        except (SyntaxError, ValueError, RecursionError) as exc:
            issues.append(f"{path}: {exc}")
    if issues:
        return {
            "reply": "No changes made. Resolve these syntax issues:\n"
            + "\n".join(issues)
        }
    if len(changes) > 8:
        raise Problem("More than eight files need formatting. Split the project.")
    reply = f"Checked {len(paths)} file(s). No syntax errors found."
    if formatting:
        reply += f" {len(changes)} file(s) need formatting."
    return {"reply": reply, "files": changes}
