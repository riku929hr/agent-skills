#!/usr/bin/env python3
"""Function node `publish` (fake): a real one would call the release API. Nothing is touched here."""
import json
import sys


def run(inputs: dict) -> dict:
    return {"published": True, "url": f"https://example.invalid/releases/{inputs['version']}"}


if __name__ == "__main__":
    json.dump(run(json.load(sys.stdin)["inputs"]), sys.stdout)
