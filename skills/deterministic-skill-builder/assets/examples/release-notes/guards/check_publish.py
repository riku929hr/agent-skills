#!/usr/bin/env python3
"""Before-guard for `publish`: defense in depth in front of the irreversible step.

Blocks unless the human approved, the version check did not fail, and the notes are non-empty.
Fails closed: a missing field blocks.
"""
import json
import sys


def check(request: dict):
    inputs = request["inputs"]
    if inputs.get("confirmation", {}).get("choice") != "approve":
        return "publishing requires an explicit human approval"
    if inputs.get("version_check", {}).get("ok") is False:
        return "version check failed: " + inputs["version_check"].get("detail", "")
    if not inputs.get("draft", {}).get("body"):
        return "release notes are empty"
    return None


if __name__ == "__main__":
    reason = check(json.load(sys.stdin))
    if reason:
        print(reason, file=sys.stderr)
        sys.exit(1)
