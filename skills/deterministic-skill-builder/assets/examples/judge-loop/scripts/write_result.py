#!/usr/bin/env python3
"""Function node `write_result`: writes the approved tagline to a relative file under the caller's cwd."""
import json
import os
import sys

OUT = "tagline.txt"


def run(inputs: dict, caller_cwd: str) -> dict:
    path = os.path.join(caller_cwd, OUT)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(inputs["draft"]["tagline"] + "\n")
    return {"path": OUT}


if __name__ == "__main__":
    payload = json.load(sys.stdin)
    json.dump(run(payload["inputs"], payload["caller_cwd"]), sys.stdout)
