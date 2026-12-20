#!/usr/bin/env python3
"""Function node `gather_commits` (fake): returns the fixture in data/commits.json.

A real implementation would run `git log <last tag>..HEAD` inside `inputs["repo_path"]`,
resolved against the payload's `caller_cwd` (the script's own cwd is the workflow directory):
`Path(caller_cwd) / inputs["repo_path"]` (an absolute path stays absolute).
"""
import json
import sys
from pathlib import Path

FIXTURE = Path(__file__).resolve().parent.parent / "data" / "commits.json"


def run(inputs: dict) -> dict:
    data = json.loads(FIXTURE.read_text(encoding="utf-8"))
    return {"previous_version": data["previous_version"], "count": len(data["items"]), "items": data["items"]}


if __name__ == "__main__":
    json.dump(run(json.load(sys.stdin)["inputs"]), sys.stdout)
