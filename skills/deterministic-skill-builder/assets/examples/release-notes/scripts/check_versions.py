#!/usr/bin/env python3
"""Function node `check_versions`: a breaking release must bump the major version."""
import json
import sys


def major(version: str) -> int:
    return int(version.split(".")[0])


def run(inputs: dict) -> dict:
    previous = inputs["commits"]["previous_version"]
    version = inputs["version"]
    if major(version) > major(previous):
        return {"ok": True, "detail": f"major bump {previous} -> {version}"}
    return {"ok": False, "detail": f"breaking changes need a major bump, but {previous} -> {version}"}


if __name__ == "__main__":
    json.dump(run(json.load(sys.stdin)["inputs"]), sys.stdout)
