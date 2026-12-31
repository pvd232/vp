"""Evidence required to release submitted work and report publication."""

import re


def _hex(value, length):
    return (
        isinstance(value, str)
        and len(value) == length
        and bool(re.fullmatch("[0-9a-f]+", value))
    )


def admitted(stage):
    """Only the worker's complete, nonempty save can authorize release."""
    return (
        stage.get("submitted") is True
        and "empty_save" not in stage
        and _hex(stage.get("save_id"), 12)
        and _hex(stage.get("operation"), 32)
    )


def valid_receipt(stage, receipt):
    """Bind the trusted publisher's readback to this operation and target."""
    return (
        isinstance(receipt, dict)
        and set(receipt)
        == {"operation", "repository", "copies", "commit", "manifest", "proof"}
        and _hex(receipt["operation"], 32)
        and receipt["operation"] == stage.get("operation")
        and isinstance(receipt["repository"], str)
        and receipt["repository"] != ""
        and receipt["repository"] == stage.get("repository")
        and type(receipt["copies"]) is int
        and receipt["copies"] > 0
        and (_hex(receipt["commit"], 40) or _hex(receipt["commit"], 64))
        and _hex(receipt["manifest"], 64)
        and _hex(receipt["proof"], 64)
    )


def published(record):
    """An interrupted continuation stays pending even with a saved receipt."""
    stage = record["handoff"]
    return (
        admitted(stage)
        and record.get("status") == "released"
        and type(stage.get("cpu_exit")) is int
        and stage["cpu_exit"] == 0
        and valid_receipt(stage, stage.get("receipt"))
    )
