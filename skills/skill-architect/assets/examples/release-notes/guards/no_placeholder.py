#!/usr/bin/env python3
"""After-guard for `draft_notes`: reject drafts that still contain placeholders."""
import json
import sys

FORBIDDEN = ("TODO", "TBD", "lorem ipsum")


def check(request: dict):
    body = request["output"]["body"].lower()
    for word in FORBIDDEN:
        if word.lower() in body:
            return f"draft contains the placeholder '{word}'; write the real content"
    return None


if __name__ == "__main__":
    reason = check(json.load(sys.stdin))
    if reason:
        print(reason, file=sys.stderr)
        sys.exit(1)
