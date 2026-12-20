"""Tests for the `guards.transform` phase (deterministic output normalization)."""
import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

SKILL_DIR = Path(__file__).resolve().parent.parent
FLOW = SKILL_DIR / "scripts" / "flow.py"
sys.path.insert(0, str(SKILL_DIR / "scripts"))
import flow  # noqa: E402


def cli(*args):
    return subprocess.run([sys.executable, str(FLOW), *map(str, args)], capture_output=True, text=True)


def cli_json(*args):
    proc = cli(*args)
    return proc.returncode, json.loads(proc.stdout)


SCRIPTS = {
    # trims the "text" field
    "trim.py": "import json,sys; o=json.load(sys.stdin)['output']; o['text']=o['text'].strip(); json.dump({'output': o}, sys.stdout)",
    "upper.py": "import json,sys; o=json.load(sys.stdin)['output']; o['text']=o['text'].upper(); json.dump({'output': o}, sys.stdout)",
    "noop.py": "import json,sys; json.dump({'output': json.load(sys.stdin)['output']}, sys.stdout)",
    "boom.py": "import sys; sys.stderr.write('transform exploded'); sys.exit(2)",
    "badjson.py": "print('not json')",
    "nokey.py": "import json,sys; json.dump({'result': 1}, sys.stdout)",
    "breaks.py": "import json,sys; json.dump({'output': {'text': 5}}, sys.stdout)",
    "noisy.py": "import json,sys; json.load(sys.stdin); print('lots of stdout noise')",
    "need_trimmed.py": "import json,sys; t=json.load(sys.stdin)['output']['text']; "
                       "sys.stderr.write('not trimmed') if t != t.strip() else None; sys.exit(1 if t != t.strip() else 0)",
    "reject_x.py": "import json,sys; sys.exit(1 if 'X' in json.load(sys.stdin)['output']['text'] else 0)",
    "payload.py": "import json,sys; p=json.load(sys.stdin); "
                  "json.dump({'output': {'text': ','.join(sorted(p))}}, sys.stdout)",
    "gen.py": "import json,sys; json.dump({'text': '  hello  '}, sys.stdout)",
}
SCHEMA = {"type": "object", "required": ["text"], "additionalProperties": False, "properties": {"text": {"type": "string"}}}


def make_wf(kind="llm", transform=(("python3", "trim.py"),), after=(), **extra):
    guards = {"transform": [list(c) for c in transform]}
    if after:
        guards["after"] = [list(c) for c in after]
    if kind == "llm":
        node = {"type": "llm", "instruction": "write", "output_key": "out", "output_schema": SCHEMA, "guards": guards}
    elif kind == "function":
        node = {"type": "function", "command": ["python3", "gen.py"], "output_key": "out",
                "output_schema": SCHEMA, "guards": guards}
    else:
        node = {"type": "human", "prompt": "choose", "options": ["yes", "no"], "output_key": "out", "guards": guards}
    node.update(extra)
    return {"name": "tf", "description": "d", "state": {"out": {}}, "nodes": {"n": node},
            "edges": [{"from": "START", "to": "n"}, {"from": "n", "to": "END"}]}


@pytest.fixture
def proj(tmp_path):
    d = tmp_path / "proj"
    d.mkdir()
    for name, body in SCRIPTS.items():
        (d / name).write_text(body + "\n")
    return d


def start(proj, wf):
    path = proj / "workflow.json"
    path.write_text(json.dumps(wf))
    rd = proj / "run"
    assert cli_json("start", "--workflow", path, "--run-dir", rd, "--reset")[0] == 0
    return path, rd, cli_json("next", "--workflow", path, "--run-dir", rd)[1]


def complete(path, rd, output, node="n"):
    return cli_json("complete", node, "--output", json.dumps(output), "--workflow", path, "--run-dir", rd)


def state_of(path, rd):
    return json.loads((rd / "state.json").read_text())


def events(path, rd):
    return cli_json("trace", "--workflow", path, "--run-dir", rd)[1]


def errors_of(wf):
    return flow.validate_workflow(wf)[0]


# ---- validate -------------------------------------------------------------

def test_valid_transform_workflow():
    assert errors_of(make_wf()) == []


@pytest.mark.parametrize("bad", ["x", [["python3"], "x"], [[]], {"a": 1}])
def test_transform_malformed(bad):
    wf = make_wf()
    wf["nodes"]["n"]["guards"]["transform"] = bad
    assert any("guards.transform must be 'before'/'after'/'transform' holding a list of commands" in e
               for e in errors_of(wf))


def test_unknown_phase_still_rejected_and_text_kept():
    wf = make_wf()
    wf["nodes"]["n"]["guards"]["during"] = []
    assert any("guards.during must be" in e for e in errors_of(wf))


def test_guards_all_does_not_allow_transform():
    wf = make_wf()
    wf["guards_all"] = {"transform": [["python3", "trim.py"]]}
    errs = errors_of(wf)
    assert any("guards_all.transform must be 'before'/'after' holding" in e for e in errs)


# ---- runtime: llm ----------------------------------------------------------

def test_transform_changes_output_and_state(proj):
    path, rd, _ = start(proj, make_wf())
    code, out = complete(path, rd, {"text": "  hi  "})
    assert code == 0 and out["status"] == "accepted"
    assert state_of(path, rd)["out"] == {"text": "hi"}


def test_chain_of_two_in_order(proj):
    path, rd, _ = start(proj, make_wf(transform=[("python3", "trim.py"), ("python3", "upper.py")]))
    complete(path, rd, {"text": "  hi  "})
    assert state_of(path, rd)["out"] == {"text": "HI"}
    evs = [e for e in events(path, rd) if e["event"] == "output_transformed"]
    assert [e["guard"] for e in evs] == ["trim.py", "upper.py"] and all(e["changed"] for e in evs)


@pytest.mark.parametrize("script,needle", [("boom.py", "transform exploded"), ("badjson.py", "invalid JSON"),
                                           ("nokey.py", "'output' key")])
def test_failing_transform_rejects_llm(proj, script, needle):
    path, rd, _ = start(proj, make_wf(transform=[("python3", script)]))
    code, out = complete(path, rd, {"text": "a"})
    assert code == 2 and out["status"] == "rejected" and needle in out["errors"][0]
    assert "out" not in state_of(path, rd)


def test_revalidation_failure_rejects_llm(proj):
    path, rd, _ = start(proj, make_wf(transform=[("python3", "breaks.py")]))
    code, out = complete(path, rd, {"text": "a"})
    assert code == 2 and "transformed output violates output_schema" in out["errors"][0]


def test_retry_accounting_for_failed_transform(proj):
    path, rd, _ = start(proj, make_wf(transform=[("python3", "boom.py")], max_retries=1))
    assert complete(path, rd, {"text": "a"})[1]["retries_left"] == 0
    code, out = complete(path, rd, {"text": "a"})
    assert code == 4 and out["status"] == "failed"


def test_after_guard_sees_transformed_output(proj):
    path, rd, _ = start(proj, make_wf(after=[("python3", "need_trimmed.py")]))
    code, out = complete(path, rd, {"text": "  hi  "})
    assert code == 0 and out["status"] == "accepted"


def test_after_guard_failure_after_transform_is_not_overridden(proj):
    path, rd, _ = start(proj, make_wf(transform=[("python3", "upper.py")], after=[("python3", "reject_x.py")]))
    code, out = complete(path, rd, {"text": "x"})
    assert code == 2 and out["status"] == "rejected"
    code, out = complete(path, rd, {"text": "y"})
    assert code == 0


def test_unchanged_output_reports_changed_false(proj):
    path, rd, _ = start(proj, make_wf(transform=[("python3", "noop.py")]))
    complete(path, rd, {"text": "same"})
    ev = [e for e in events(path, rd) if e["event"] == "output_transformed"][0]
    assert ev["changed"] is False and ev["before_sha256"] == ev["after_sha256"]


def test_trace_has_hashes_not_content(proj):
    path, rd, _ = start(proj, make_wf())
    complete(path, rd, {"text": "  secret-value  "})
    raw = (rd / "trace.jsonl").read_text()
    assert "secret-value" not in raw
    ev = [e for e in events(path, rd) if e["event"] == "output_transformed"][0]
    canon = lambda v: hashlib.sha256(json.dumps(v, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
    assert ev["before_sha256"] == canon({"text": "  secret-value  "})
    assert ev["after_sha256"] == canon({"text": "secret-value"})
    assert ev["node"] == "n" and "duration_ms" in ev and ev["changed"] is True


def test_transform_payload_fields(proj):
    path, rd, _ = start(proj, make_wf(transform=[("python3", "payload.py")]), )
    # payload.py returns {'text': 'keys...'} built from the payload keys
    complete(path, rd, {"text": "a"})
    assert state_of(path, rd)["out"]["text"] == "caller_cwd,inputs,node,output,phase,state"


def test_stdout_noise_of_existing_guards_is_ignored(proj):
    wf = make_wf(transform=[("python3", "noop.py")], after=[("python3", "noisy.py")])
    wf["nodes"]["n"]["guards"]["before"] = [["python3", "noisy.py"]]
    path, rd, _ = start(proj, wf)
    code, out = complete(path, rd, {"text": "  keep  "})
    assert code == 0 and state_of(path, rd)["out"] == {"text": "  keep  "}


def test_schema_failure_happens_before_transform(proj):
    path, rd, _ = start(proj, make_wf())
    code, out = complete(path, rd, {"text": 5})
    assert code == 2
    assert not [e for e in events(path, rd) if e["event"] == "output_transformed"]


# ---- runtime: human and function -------------------------------------------

def test_human_transform_applies_and_fails_closed(proj):
    wf = make_wf("human", transform=[("python3", "noop.py")])
    path, rd, _ = start(proj, wf)
    assert complete(path, rd, {"choice": "yes"})[1]["status"] == "accepted"
    wf = make_wf("human", transform=[("python3", "boom.py")])
    path, rd, _ = start(proj, wf)
    code, out = complete(path, rd, {"choice": "yes"})
    assert code == 2 and "transform exploded" in out["errors"][0]


def test_function_transform_changes_state(proj):
    path, rd, out = start(proj, make_wf("function"))
    assert out["status"] == "done" and out["state"]["out"] == {"text": "hello"}


@pytest.mark.parametrize("script", ["boom.py", "badjson.py", "nokey.py"])
def test_function_transform_failure_blocks(proj, script):
    path, rd, out = start(proj, make_wf("function", transform=[("python3", script)]))
    assert out["status"] == "blocked" and out["node"] == "n"


def test_function_revalidation_failure_fails(proj):
    path, rd, out = start(proj, make_wf("function", transform=[("python3", "breaks.py")]))
    assert out["status"] == "failed" and "transformed output violates" in out["reason"]


def test_function_after_guard_sees_transformed(proj):
    path, rd, out = start(proj, make_wf("function", after=[("python3", "need_trimmed.py")]))
    assert out["status"] == "done"


def test_function_transform_failure_not_routed_by_on_error(proj):
    wf = make_wf("function", transform=[("python3", "boom.py")], on_error="h")
    wf["state"]["last_error"] = {}
    wf["nodes"]["h"] = {"type": "function", "command": ["python3", "noop.py"]}
    wf["edges"].append({"from": "h", "to": "END"})
    path, rd, out = start(proj, wf)
    assert out["status"] == "blocked"


# ---- report and scaffold ----------------------------------------------------

def test_report_shows_transform_rows(proj):
    path, rd, _ = start(proj, make_wf())
    complete(path, rd, {"text": " a "})
    proc = cli("report", "--workflow", path, "--run-dir", rd)
    assert "| transform |" in proc.stdout and "trim.py" in proc.stdout and "changed" in proc.stdout


def test_scaffold_creates_transform_stub_and_test(tmp_path):
    wf = make_wf(transform=[("python3", "scripts/normalize.py")])
    src = tmp_path / "wf.json"
    src.write_text(json.dumps(wf))
    out = tmp_path / "skill"
    assert cli("scaffold", src, out).returncode == 0
    stub = out / "scripts" / "normalize.py"
    assert stub.exists()
    proc = subprocess.run([sys.executable, str(stub)], input=json.dumps({"output": {"text": "x"}}),
                          capture_output=True, text=True)
    assert json.loads(proc.stdout) == {"output": {"text": "x"}}
    assert (out / "tests" / "test_normalize.py").exists()
    md = (out / "SKILL.md").read_text()
    assert "scripts/normalize.py" in md


def test_scaffold_function_table_lists_transform(tmp_path):
    wf = make_wf("function", transform=[("python3", "scripts/normalize.py")])
    src = tmp_path / "wf.json"
    src.write_text(json.dumps(wf))
    out = tmp_path / "skill"
    assert cli("scaffold", src, out).returncode == 0
    assert "transform: python3 scripts/normalize.py" in (out / "SKILL.md").read_text()
