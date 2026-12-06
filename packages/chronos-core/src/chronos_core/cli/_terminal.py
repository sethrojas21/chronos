"""Shared terminal output, error reporting, and CLI policy choices."""
from __future__ import annotations

import base64
import json
import sys
from enum import Enum
from pathlib import Path
from typing import Any, NoReturn

import typer

from chronos_core.control.encoding import json_default
from chronos_core.control.redaction import redact_message


class MergePolicy(str, Enum):
    api_default = "api-default"
    abort_on_conflict = "abort_on_conflict"
    snapshot_isolation = "snapshot_isolation"
    source_wins = "source_wins"
    target_wins = "target_wins"
    manual_review = "manual_review"

    @property
    def api_value(self) -> str | None:
        return None if self is MergePolicy.api_default else self.value


def read_json_input(text: str | None, file: Path | None, stdin: bool) -> Any:
    if sum((text is not None, file is not None, stdin)) > 1:
        raise typer.BadParameter("Choose JSON text, --file, or --stdin, not multiple sources.")
    try:
        if file is not None:
            text = file.read_text(encoding="utf-8")
        elif stdin or (text is None and not sys.stdin.isatty()):
            text = sys.stdin.read()
    except (OSError, UnicodeError) as error:
        raise typer.BadParameter(f"Cannot read JSON input: {error}") from error
    if text is None or not text.strip():
        raise typer.BadParameter("Provide JSON text, --file, or JSON on stdin.")
    try:
        return json.loads(text, parse_constant=_reject_constant)
    except ValueError as error:
        raise typer.BadParameter(f"Invalid JSON: {error}") from error


def _reject_constant(value: str) -> None:
    raise ValueError(f"{value} is not a finite JSON number")


def json_object_option(value: str | None, param_hint: str) -> dict[str, Any] | None:
    if value is None:
        return None
    try:
        result = json.loads(value, parse_constant=_reject_constant)
    except ValueError as error:
        raise typer.BadParameter("Expected a JSON object.", param_hint=param_hint) from error
    if not isinstance(result, dict):
        raise typer.BadParameter("Expected a JSON object.", param_hint=param_hint)
    return result


def resolution_option(text: str | None, file: Path | None) -> dict[str, Any] | None:
    """The merge resolution from --resolve JSON or --resolve-file, or None when neither is given."""
    if text is not None and file is not None:
        raise typer.BadParameter("Choose --resolve or --resolve-file, not both.")
    if file is not None:
        try:
            text = file.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as error:
            raise typer.BadParameter(f"Cannot read resolution file: {error}", param_hint="--resolve-file") from error
    return json_object_option(text, "--resolve" if file is None else "--resolve-file")


def decode_bytes(values: dict[str, Any], param_hint: str | None = None) -> dict[str, Any]:
    """Turn tagged base64 objects, the form print_result uses for bytes, back into bytes.

    Only an object with exactly the keys "encoding": "base64" and "data" is decoded,
    and only as a top-level value of a parameter object or row.
    """
    decoded = dict(values)
    for key, value in values.items():
        if isinstance(value, dict) and set(value) == {"encoding", "data"} and value["encoding"] == "base64":
            if not isinstance(value["data"], str):
                raise typer.BadParameter(f"{key}: base64 data must be a string.", param_hint=param_hint)
            try:
                decoded[key] = base64.b64decode(value["data"], validate=True)
            except (ValueError, TypeError) as error:
                raise typer.BadParameter(f"{key}: invalid base64 data.", param_hint=param_hint) from error
    return decoded


def print_result(result: Any) -> None:
    if result is not None:
        typer.echo(json.dumps(result, default=json_default, ensure_ascii=False, indent=2, allow_nan=False))


def report_error(
    error: Exception, *, secrets: tuple[str | None, ...] = (), urls: tuple[str | None, ...] = (),
) -> NoReturn:
    """Report an operational failure without exposing configured credentials."""
    typer.echo(f"Error: {redact_message(str(error), secrets=secrets, urls=urls)}", err=True)
    raise typer.Exit(1) from error
