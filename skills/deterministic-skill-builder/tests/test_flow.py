"""Tests for scripts/flow.py. Run: uv run --with pytest pytest skills/deterministic-skill-builder/tests"""
import copy
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SKILL_DIR = Path(__file__).resolve().parent.parent
FLOW = SKILL_DIR / "scripts" / "flow.py"
EXAMPLE = SKILL_DIR / "assets" / "examples" / "release-notes"
sys.path.insert(0, str(SKILL_DIR / "scripts"))
import flow  # noqa: E402

DRAFT = {"title": "v2.0.0", "body": "Features: export command. Fixes: empty config. Breaking: --out renamed."}
CLASSIFY_BREAKING = {"has_breaking": True, "summary": "Renames a CLI flag."}


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------

def cli(*args, stdin=None):
    proc = subprocess.run([sys.executable, str(FLOW), *map(str, args)], capture_output=True, text=True, input=stdin)
    return proc


def cli_json(*args):
    proc = cli(*args)
    return proc.returncode, json.loads(proc.stdout)


class Example:
    """Drives the release-notes example through the runtime CLI in a temp dir."""

    def __init__(self, tmp_path):
        self.dir = tmp_path / "release-notes"
        shutil.copytree(EXAMPLE, self.dir)
        self.wf = self.dir / "workflow.json"
        self.run_dir = tmp_path / "run"

    def call(self, command, *args):
        return cli_json(command, "--workflow", self.wf, "--run-dir", self.run_dir, *args)

    def start(self, version="2.0.0"):
        return self.call("start", "--input", "repo_path=/repo", "--input", f"version={version}")

    def complete(self, node, output):
        return self.call("complete", node, "--output", json.dumps(output))

    def next(self):
        return self.call("next")

    def to_review(self, breaking=True, version="2.0.0"):
        """Run up to the point where `review` is awaiting; return nothing."""
        assert self.start(version)[0] == 0
        code, out = self.next()
        assert [t["node"] for t in out["tasks"]] == ["classify"]
        self.complete("classify", {**CLASSIFY_BREAKING, "has_breaking": breaking})
        code, out = self.next()
        assert [t["node"] for t in out["tasks"]] == ["draft_notes"]
        self.complete("draft_notes", DRAFT)
        code, out = self.next()
        assert [t["node"] for t in out["tasks"]] == ["review"]

    def happy(self):
        self.to_review()
        self.complete("review", {"verdict": "approve", "feedback": "ok"})
        code, out = self.next()
        assert [t["node"] for t in out["tasks"]] == ["confirm_publish"]
        self.complete("confirm_publish", {"choice": "approve"})
        return self.next()

    def expect(self, tmp_path, spec):
        path = tmp_path / "expected.json"
        path.write_text(json.dumps(spec))
        return self.call("check-trace", "--expected", path)


@pytest.fixture
def ex(tmp_path):
    return Example(tmp_path)


def base():
    return {
        "name": "t", "description": "d",
        "state": {"x": {"initial": True}, "a": {}, "b": {}},
        "nodes": {
            "a": {"type": "llm", "instruction": "i", "inputs": ["x"], "output_key": "a",
                  "output_schema": {"type": "object", "properties": {"ok": {"type": "boolean"}}}},
            "b": {"type": "function", "command": ["python3", "b.py"], "inputs": ["a"], "output_key": "b",
                  "output_schema": {"type": "object", "properties": {"go": {"type": "boolean"}}}},
        },
        "edges": [{"from": "START", "to": "a"}, {"from": "a", "to": "b"}, {"from": "b", "to": "END"}],
    }


def check(wf):
    return flow.validate_workflow(wf)


def has(messages, fragment):
    return any(fragment in m for m in messages)


# --------------------------------------------------------------------------
# validate
# --------------------------------------------------------------------------

def test_base_workflow_is_valid():
    assert check(base()) == ([], [])


def test_example_validates_clean():
    code, out = cli_json("validate", EXAMPLE / "workflow.json")
    assert code == 0 and out == {"ok": True, "errors": [], "warnings": []}


def test_cycle_without_routed_edge():
    wf = base()
    wf["nodes"]["a"]["max_visits"] = 3
    wf["edges"] += [{"from": "b", "to": "a"}]
    errors, _ = check(wf)
    assert has(errors, "no routed")


def test_unbounded_cycle_needs_max_visits():
    wf = base()
    wf["edges"] = [{"from": "START", "to": "a"}, {"from": "a", "to": "b"},
                   {"from": "b", "to": "a", "route": True}, {"from": "b", "to": "END", "route": False}]
    wf["nodes"]["b"]["route_by"] = "go"
    errors, _ = check(wf)
    assert has(errors, "unbounded") and not has(errors, "no routed")
    wf["nodes"]["a"]["max_visits"] = 3
    assert check(wf) == ([], [])


def test_unreachable_node():
    wf = base()
    wf["nodes"]["c"] = {"type": "function", "command": ["python3", "c.py"]}
    wf["edges"].append({"from": "c", "to": "END"})
    errors, _ = check(wf)
    assert has(errors, "'c' is not reachable from START")


def test_end_not_reachable():
    wf = base()
    wf["edges"] = [{"from": "START", "to": "a"}, {"from": "a", "to": "b"}]
    errors, _ = check(wf)
    assert has(errors, "END is not reachable from node 'a'")


def test_routed_edges_need_route_by():
    wf = base()
    wf["edges"] = [{"from": "START", "to": "a"}, {"from": "a", "to": "b", "route": True},
                   {"from": "b", "to": "END"}]
    errors, _ = check(wf)
    assert has(errors, "no route_by")
    wf["nodes"]["a"]["route_by"] = "ok"
    assert check(wf)[0] == []


def test_human_route_by_defaults_to_choice():
    wf = base()
    wf["nodes"]["h"] = {"type": "human", "prompt": "ok?", "options": ["yes", "no"]}
    wf["edges"] = [{"from": "START", "to": "h"}, {"from": "h", "to": "a", "route": "yes"},
                   {"from": "h", "to": "END", "route": "no"}, {"from": "a", "to": "b"}, {"from": "b", "to": "END"}]
    assert check(wf) == ([], [])


def test_side_effect_needs_guard_or_human():
    wf = base()
    wf["nodes"]["b"]["side_effect"] = True
    assert has(check(wf)[0], "side_effect node needs")
    guarded = copy.deepcopy(wf)
    guarded["nodes"]["b"]["guards"] = {"before": [["python3", "g.py"]]}
    assert check(guarded)[0] == []
    gated = copy.deepcopy(wf)
    gated["nodes"]["h"] = {"type": "human", "prompt": "ok?", "options": ["approve"]}
    gated["edges"] = [{"from": "START", "to": "a"}, {"from": "a", "to": "h"}, {"from": "h", "to": "b"},
                      {"from": "b", "to": "END"}]
    assert check(gated)[0] == []


def test_side_effect_on_one_unguarded_path_is_an_error():
    wf = base()
    wf["nodes"]["b"]["side_effect"] = True
    wf["nodes"]["h"] = {"type": "human", "prompt": "ok?", "options": ["approve"]}
    wf["edges"] = [{"from": "START", "to": "a"}, {"from": "START", "to": "h"}, {"from": "a", "to": "b"},
                   {"from": "h", "to": "b"}, {"from": "b", "to": "END"}]
    assert has(check(wf)[0], "side_effect node needs")


def test_undeclared_state_keys():
    wf = base()
    wf["nodes"]["a"]["inputs"] = ["zzz"]
    wf["nodes"]["b"]["output_key"] = "nope"
    errors, _ = check(wf)
    assert has(errors, "input 'zzz' is not declared") and has(errors, "output_key 'nope' is not declared")


def test_input_must_be_written_before_use():
    wf = base()
    wf["nodes"]["a"]["inputs"] = ["b"]
    assert has(check(wf)[0], "input 'b' is never written")


def test_bad_enum_routes():
    wf = base()
    wf["nodes"]["a"]["output_schema"] = {"type": "object", "properties": {"v": {"enum": ["x", "y"]}}}
    wf["nodes"]["a"]["route_by"] = "v"
    wf["edges"] = [{"from": "START", "to": "a"}, {"from": "a", "to": "b", "route": "x"},
                   {"from": "a", "to": "b", "route": "z"}, {"from": "b", "to": "END"}]
    errors, warnings = check(wf)
    assert has(errors, 'route "z" is not in the allowed values')
    assert has(warnings, 'value "y" of \'v\' has no edge')


def test_boolean_route_domain_and_default():
    wf = base()
    wf["nodes"]["a"]["route_by"] = "ok"
    wf["edges"] = [{"from": "START", "to": "a"}, {"from": "a", "to": "b", "route": True},
                   {"from": "a", "to": "END", "route": "DEFAULT"}, {"from": "b", "to": "END"}]
    assert check(wf) == ([], [])
    wf["edges"][1]["route"] = "yes"
    assert has(check(wf)[0], "is not in the allowed values")


def test_node_field_requirements_and_join():
    wf = base()
    del wf["nodes"]["a"]["output_schema"]
    wf["nodes"]["b"]["join"] = True
    del wf["nodes"]["b"]["command"]
    errors, _ = check(wf)
    assert has(errors, "llm nodes require 'output_schema'") and has(errors, "function nodes require 'command'")
    wf = base()
    wf["nodes"]["b"]["join"] = True
    assert has(check(wf)[0], "join requires at least 2 incoming edges")


def test_reserved_ids_and_dangling_edges():
    wf = base()
    wf["nodes"]["END"] = {"type": "function", "command": ["x"]}
    assert has(check(wf)[0], "reserved")
    wf = base()
    wf["edges"].append({"from": "a", "to": "ghost"})
    assert has(check(wf)[0], "unknown target 'ghost'")


def test_validate_cli_exit_code(tmp_path):
    wf = base()
    wf["nodes"]["a"]["inputs"] = ["zzz"]
    path = tmp_path / "workflow.json"
    path.write_text(json.dumps(wf))
    code, out = cli_json("validate", path)
    assert code == 1 and out["ok"] is False


# --------------------------------------------------------------------------
# schema subset and route semantics
# --------------------------------------------------------------------------

@pytest.mark.parametrize("value,schema,ok", [
    (1, {"type": "integer"}, True),
    (True, {"type": "integer"}, False),
    (1.5, {"type": "number", "maximum": 2}, True),
    ("ab", {"type": "string", "minLength": 3}, False),
    ({"a": 1}, {"type": "object", "required": ["a"], "additionalProperties": False, "properties": {"a": {"type": "integer"}}}, True),
    ({"a": 1, "b": 2}, {"type": "object", "additionalProperties": False, "properties": {"a": {}}}, False),
    ([1, "x"], {"type": "array", "items": {"type": "integer"}}, False),
    ([], {"type": "array", "minItems": 1}, False),
    ("c", {"enum": ["a", "b"]}, False),
    (True, {"enum": [1]}, False),
    (None, {"type": "null"}, True),
])
def test_schema_subset(value, schema, ok):
    assert (flow.check_value(value, schema) == []) is ok


def test_route_matching_uses_json_equality():
    wf = {"nodes": {"a": {"type": "llm", "route_by": "v"}}, "edges": [
        {"from": "a", "to": "x", "route": [1, 2]}, {"from": "a", "to": "y", "route": True},
        {"from": "a", "to": "z", "route": "DEFAULT"}, {"from": "a", "to": "always"}]}
    targets = lambda out: sorted(e["to"] for e in flow.select_edges(wf, "a", out))
    assert targets({"v": 2}) == ["always", "x"]
    assert targets({"v": True}) == ["always", "y"]
    assert targets({"v": 3}) == ["always", "z"]
    assert targets({}) == ["always", "z"]


# --------------------------------------------------------------------------
# runtime: end to end
# --------------------------------------------------------------------------

def test_happy_path_with_parallel_branch(ex):
    code, out = ex.happy()
    assert (code, out["status"]) == (0, "done")
    assert out["state"]["publication"] == {"published": True, "url": "https://example.invalid/releases/2.0.0"}
    assert out["state"]["version_check"]["ok"] is True
    # the function branch ran by itself while draft_notes was awaiting
    code, trace = ex.call("trace")
    completed = [e["node"] for e in trace if e["event"] == "node_completed"]
    assert completed == ["gather_commits", "classify", "check_versions", "draft_notes", "review",
                         "confirm_publish", "publish"]
    assert trace[-1]["event"] == "done"


def test_non_breaking_skips_version_check_and_join_does_not_wait(ex):
    ex.to_review(breaking=False)
    code, out = ex.call("status")
    assert out["awaiting"] == ["review"]
    ex.complete("review", {"verdict": "approve", "feedback": "ok"})
    ex.next()
    ex.complete("confirm_publish", {"choice": "approve"})
    code, out = ex.next()
    assert out["status"] == "done" and "version_check" not in out["state"]


def test_revise_loop_then_approve(ex):
    ex.to_review()
    code, out = ex.complete("review", {"verdict": "revise", "feedback": "mention the flag rename"})
    assert code == 0
    code, out = ex.next()
    task = out["tasks"][0]
    assert task["node"] == "draft_notes" and task["inputs"]["review"]["feedback"] == "mention the flag rename"
    assert "2.0.0" in task["instruction"]  # {version} interpolated
    ex.complete("draft_notes", DRAFT)
    code, out = ex.next()
    assert [t["node"] for t in out["tasks"]] == ["review"]  # join did not wait for check_versions again
    ex.complete("review", {"verdict": "approve", "feedback": "ok"})
    ex.next()
    ex.complete("confirm_publish", {"choice": "approve"})
    code, out = ex.next()
    assert out["status"] == "done"
    assert ex.call("status")[1]["visits"]["draft_notes"] == 2


def test_human_reject_ends_without_publishing(ex):
    ex.to_review()
    ex.complete("review", {"verdict": "approve", "feedback": "ok"})
    ex.next()
    ex.complete("confirm_publish", {"choice": "reject", "comment": "not now"})
    code, out = ex.next()
    assert out["status"] == "done" and "publication" not in out["state"]


def test_human_task_exposes_prompt_and_options(ex):
    ex.to_review()
    ex.complete("review", {"verdict": "approve", "feedback": "ok"})
    code, out = ex.next()
    task = out["tasks"][0]
    assert task["type"] == "human" and task["options"] == ["approve", "reject"]
    assert task["output_schema"]["properties"]["choice"]["enum"] == ["approve", "reject"]
    code, out = ex.complete("confirm_publish", {"choice": "maybe"})
    assert code == 2 and out["status"] == "rejected"


def test_schema_rejection_then_retries_exhausted(ex):
    ex.start()
    ex.next()
    code, out = ex.complete("classify", {"has_breaking": "yes", "summary": "x"})
    assert (code, out["status"], out["retries_left"]) == (2, "rejected", 1)
    assert "has_breaking" in out["errors"][0]
    code, out = ex.complete("classify", {"summary": "x"})
    assert (code, out["retries_left"]) == (2, 0)
    code, out = ex.complete("classify", {"has_breaking": True, "summary": "x", "extra": 1})
    assert (code, out["status"]) == (4, "failed")
    assert ex.next()[1]["status"] == "failed"


def test_rejection_does_not_consume_the_node_and_valid_output_still_works(ex):
    ex.start()
    ex.next()
    assert ex.call("complete", "classify", "--output", "not json")[0] == 2
    assert ex.complete("classify", CLASSIFY_BREAKING)[0] == 0


def test_after_guard_rejects_llm_output(ex):
    ex.start()
    ex.next()
    ex.complete("classify", CLASSIFY_BREAKING)
    ex.next()
    code, out = ex.complete("draft_notes", {"title": "t", "body": "Notes with a TODO left inside."})
    assert code == 2 and "placeholder 'TODO'" in out["errors"][0]
    assert ex.complete("draft_notes", DRAFT)[0] == 0


def test_before_guard_blocks_publish(ex):
    ex.to_review(version="1.5.0")  # breaking change without a major bump
    assert ex.next()[1]["tasks"][0]["node"] == "review"
    ex.complete("review", {"verdict": "approve", "feedback": "ok"})
    ex.next()
    ex.complete("confirm_publish", {"choice": "approve"})
    code, out = ex.next()
    assert code == 3 and out["status"] == "blocked" and out["node"] == "publish"
    assert "version check failed" in out["reason"]
    assert ex.next()[1]["status"] == "blocked"  # stays blocked
    events = [e["event"] for e in ex.call("trace")[1]]
    assert "guard_blocked" in events and "done" not in events


def test_max_visits_exceeded_fails(ex):
    ex.to_review()
    for _ in range(2):
        ex.complete("review", {"verdict": "revise", "feedback": "again"})
        ex.next()
        ex.complete("draft_notes", DRAFT)
        ex.next()
    code, out = ex.complete("review", {"verdict": "revise", "feedback": "again"})
    assert code == 4 and out["status"] == "failed" and out["node"] == "draft_notes"
    assert "max_visits exceeded" in out["reason"]


def test_start_requires_inputs_and_refuses_existing_run(ex):
    code, out = ex.call("start", "--input", "repo_path=/repo")
    assert code == 1 and "version" in out["reason"]
    assert ex.start()[0] == 0
    code, out = ex.start()
    assert code == 1 and "--reset" in out["reason"]
    assert ex.call("start", "--reset", "--input", "repo_path=/r", "--input", "version=3.0.0")[0] == 0


def test_complete_on_node_not_awaiting(ex):
    ex.start()
    ex.next()
    code, out = ex.complete("review", {"verdict": "approve", "feedback": ""})
    assert code == 1 and "not awaiting" in out["reason"]


def test_default_route_failure_when_nothing_matches(tmp_path):
    wf = base()
    wf["nodes"]["a"]["route_by"] = "ok"
    wf["edges"] = [{"from": "START", "to": "a"}, {"from": "a", "to": "b", "route": True},
                   {"from": "b", "to": "END"}]
    path = tmp_path / "workflow.json"
    path.write_text(json.dumps(wf))
    (tmp_path / "b.py").write_text("import json; print(json.dumps({'go': True}))")
    run = ["--workflow", path, "--run-dir", tmp_path / "run"]
    cli("start", "--input", "x=1", *run)
    cli("next", *run)
    code, out = cli_json("complete", "a", "--output", '{"ok": false}', *run)
    assert code == 4 and "no outgoing edge matched" in out["reason"]


# --------------------------------------------------------------------------
# check-trace
# --------------------------------------------------------------------------

ACTUAL = ["gather_commits", "classify", "check_versions", "draft_notes", "review", "confirm_publish", "publish"]


@pytest.fixture
def finished(ex):
    ex.happy()
    return ex


def test_check_trace_exact(finished, tmp_path):
    assert finished.expect(tmp_path, {"trajectory": ACTUAL, "match": "EXACT"})[0] == 0
    swapped = [*ACTUAL[:2], ACTUAL[3], ACTUAL[2], *ACTUAL[4:]]
    code, out = finished.expect(tmp_path, {"trajectory": swapped, "match": "EXACT"})
    assert code == 1 and out["pass"] is False
    assert finished.expect(tmp_path, {"trajectory": ACTUAL[:-1], "match": "EXACT"})[0] == 1  # extra call


def test_check_trace_in_order(finished, tmp_path):
    assert finished.expect(tmp_path, {"trajectory": ["classify", "review", "publish"], "match": "IN_ORDER"})[0] == 0
    assert finished.expect(tmp_path, {"trajectory": ["review", "classify"], "match": "IN_ORDER"})[0] == 1
    assert finished.expect(tmp_path, {"trajectory": ["classify", "ghost"], "match": "IN_ORDER"})[0] == 1


def test_check_trace_any_order(finished, tmp_path):
    assert finished.expect(tmp_path, {"trajectory": ["publish", "classify"], "match": "ANY_ORDER"})[0] == 0
    assert finished.expect(tmp_path, {"trajectory": ["classify", "classify"], "match": "ANY_ORDER"})[0] == 1


def test_check_trace_status_and_state(finished, tmp_path):
    spec = {"trajectory": ["publish"], "final_state": {"publication": {"published": True}, "version": "2.0.0"}}
    assert finished.expect(tmp_path, spec)[0] == 0
    code, out = finished.expect(tmp_path, {**spec, "final_state": {"publication": {"published": False}}})
    assert code == 1 and [c["check"] for c in out["checks"] if not c["pass"]] == ["final_state"]
    code, out = finished.expect(tmp_path, {**spec, "final_status": "failed"})
    assert code == 1 and [c["check"] for c in out["checks"] if not c["pass"]] == ["final_status"]


def test_check_trace_expects_blocked_run(ex, tmp_path):
    ex.to_review(version="1.5.0")
    ex.complete("review", {"verdict": "approve", "feedback": "ok"})
    ex.next()
    ex.complete("confirm_publish", {"choice": "approve"})
    ex.next()
    spec = {"trajectory": ["confirm_publish"], "match": "IN_ORDER", "final_status": "blocked"}
    assert ex.expect(tmp_path, spec)[0] == 0
    assert ex.expect(tmp_path, {**spec, "trajectory": ["publish"]})[0] == 1


# --------------------------------------------------------------------------
# mermaid and scaffold
# --------------------------------------------------------------------------

def test_mermaid_output():
    proc = cli("mermaid", EXAMPLE / "workflow.json")
    assert proc.returncode == 0
    text = proc.stdout
    assert text.startswith("flowchart TD")
    assert 'classify(["classify<br/>llm"])' in text            # llm: stadium
    assert 'confirm_publish{{"confirm_publish<br/>human"}}' in text   # human: hexagon
    assert 'gather_commits["gather_commits<br/>function"]' in text    # function: rect
    assert 'review -->|"revise"| draft_notes' in text
    assert "max 3 visits" in text and "side-effect" in text and "class publish sideEffect" in text


def test_overlay_attributes_traversal_to_the_matching_edge(tmp_path):
    wf = base()
    wf["nodes"]["a"]["route_by"] = "ok"
    wf["edges"] = [{"from": "START", "to": "a"},
                   {"from": "a", "to": "b", "route": True},
                   {"from": "a", "to": "b", "route": False},
                   {"from": "b", "to": "END"}]
    path = tmp_path / "workflow.json"
    path.write_text(json.dumps(wf))
    (tmp_path / "b.py").write_text("import json; print(json.dumps({'go': True}))")
    run = ["--workflow", path, "--run-dir", tmp_path / "run"]
    cli("start", "--input", "x=1", *run)
    cli("next", *run)
    cli("complete", "a", "--output", '{"ok": true}', *run)
    cli("next", *run)
    r = flow.Run(wf, tmp_path, tmp_path / "run").load()
    overlay = flow.run_overlay(wf, flow.read_trace(r), r.st)
    assert overlay["edges"][1] == 1 and overlay["edges"][2] == 0
    lines = flow.render_mermaid(wf, overlay).splitlines()
    edge_lines = [l for l in lines if "-->" in l]
    assert "true ×1" in edge_lines[1] and "false" in edge_lines[2] and "×" not in edge_lines[2]
    assert "linkStyle 1 stroke:#2a9d4a" in lines[lines.index("    linkStyle 1 stroke:#2a9d4a,stroke-width:3px")]
    assert "    linkStyle 2 stroke:#bbb,stroke-dasharray:4 3" in lines


def test_scaffold_generates_skill(tmp_path):
    out = tmp_path / "gen"
    code, report = cli_json("scaffold", EXAMPLE / "workflow.json", out)
    assert code == 0 and report["skipped"] == []
    for rel in ["SKILL.md", "workflow.json", "scripts/flow.py", "scripts/gather_commits.py", "scripts/check_versions.py",
                "scripts/publish.py", "guards/no_placeholder.py", "guards/check_publish.py", "evals/evals.json",
                "tests/test_gather_commits.py", "tests/test_check_publish.py", "tests/test_no_placeholder.py"]:
        assert (out / rel).is_file(), rel
    assert (out / "scripts/publish.py").stat().st_mode & 0o100
    skill = (out / "SKILL.md").read_text()
    assert skill.startswith("---\nname: release-notes\n") and "```mermaid" in skill
    assert "## Node `classify` (llm)" in skill and "## Node `confirm_publish` (human)" in skill
    assert "never fabricate" in skill.lower()
    evals = json.loads((out / "evals/evals.json").read_text())
    assert evals["skill_name"] == "release-notes" and len(evals["evals"]) >= 3
    assert evals["evals"][0]["trajectory"]["nodes"][0] == "gather_commits"
    # stubs are runnable and produce schema-valid placeholder output
    proc = subprocess.run([sys.executable, str(out / "scripts/gather_commits.py")], input='{"node":"n","inputs":{},"caller_cwd":"."}',
                          capture_output=True, text=True)
    assert proc.returncode == 0 and "TODO" not in proc.stderr
    # the scaffolded copy of flow.py validates the copied workflow
    proc = subprocess.run([sys.executable, str(out / "scripts/flow.py"), "validate", str(out / "workflow.json")],
                          capture_output=True, text=True)
    assert proc.returncode == 0 and json.loads(proc.stdout)["ok"] is True


def test_scaffold_does_not_overwrite_without_force(tmp_path):
    out = tmp_path / "gen"
    cli("scaffold", EXAMPLE / "workflow.json", out)
    (out / "scripts/publish.py").write_text("# my implementation\n")
    (out / "SKILL.md").write_text("custom\n")
    code, report = cli_json("scaffold", EXAMPLE / "workflow.json", out)
    assert code == 0 and report["created"] == [] and "SKILL.md" in report["skipped"]
    assert (out / "SKILL.md").read_text() == "custom\n"
    code, report = cli_json("scaffold", EXAMPLE / "workflow.json", out, "--force")
    assert "SKILL.md" in report["created"] and "scripts/publish.py" in report["created"]
    assert (out / "SKILL.md").read_text() != "custom\n"


def test_scaffold_in_place_keeps_existing_scripts(tmp_path):
    shutil.copytree(EXAMPLE, tmp_path / "ex")
    code, report = cli_json("scaffold", tmp_path / "ex" / "workflow.json", tmp_path / "ex")
    assert code == 0
    assert "workflow.json" in report["skipped"] and "scripts/publish.py" in report["skipped"]
    assert "SKILL.md" in report["created"]
    assert "fake" in (tmp_path / "ex/scripts/publish.py").read_text()


def test_scaffold_refuses_invalid_workflow(tmp_path):
    wf = base()
    wf["nodes"]["a"]["inputs"] = ["zzz"]
    path = tmp_path / "workflow.json"
    path.write_text(json.dumps(wf))
    code, out = cli_json("scaffold", path, tmp_path / "gen")
    assert code == 1 and out["ok"] is False and not (tmp_path / "gen").exists()


# --------------------------------------------------------------------------
# run dir .gitignore and caller_cwd
# --------------------------------------------------------------------------

def cli_in(cwd, *args):
    return subprocess.run([sys.executable, str(FLOW), *map(str, args)], capture_output=True, text=True, cwd=cwd)


def test_start_writes_gitignore_in_default_and_custom_run_dir(ex, tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    args = ("start", "--workflow", ex.wf, "--input", "repo_path=/repo", "--input", "version=2.0.0")
    assert cli_in(work, *args).returncode == 0
    assert (work / ".flow-run" / ".gitignore").read_text() == "*\n"
    assert ex.start()[0] == 0
    assert (ex.run_dir / ".gitignore").read_text() == "*\n"


def test_start_does_not_overwrite_existing_gitignore(ex, tmp_path):
    work = tmp_path / "work"
    (work / ".flow-run").mkdir(parents=True)
    (work / ".flow-run" / ".gitignore").write_text("keep\n")
    assert cli_in(work, "start", "--workflow", ex.wf, "--input", "repo_path=/repo", "--input", "version=2.0.0").returncode == 0
    assert (work / ".flow-run" / ".gitignore").read_text() == "keep\n"


def test_function_node_and_guard_get_start_cwd_even_from_other_dir(tmp_path):
    root = tmp_path / "wf"
    (root / "scripts").mkdir(parents=True)
    dump = "import json, os, sys\np = json.load(sys.stdin)\n"
    (root / "scripts" / "fn.py").write_text(dump + (
        "json.dump({'cwd': p['caller_cwd'], 'env_cwd': os.environ['FLOW_CALLER_CWD'],"
        " 'env_run': os.environ['FLOW_RUN_DIR'], 'here': os.getcwd()}, sys.stdout)\n"))
    (root / "scripts" / "guard.py").write_text(dump + (
        "sys.exit(0 if p['caller_cwd'] == os.environ['FLOW_CALLER_CWD'] == %r else 1)\n"))
    start_dir, other = tmp_path / "start", tmp_path / "other"
    start_dir.mkdir()
    other.mkdir()
    (root / "scripts" / "guard.py").write_text((root / "scripts" / "guard.py").read_text() % str(start_dir.resolve()))
    props = {k: {"type": "string"} for k in ("cwd", "env_cwd", "env_run", "here")}
    wf = {"name": "cwdflow", "description": "d", "state": {"info": {"description": "i", "schema": {"type": "object"}}},
          "nodes": {"fn": {"type": "function", "description": "d", "command": ["python3", "scripts/fn.py"],
                           "output_key": "info", "output_schema": {"type": "object", "properties": props},
                           "guards": {"before": [["python3", "scripts/guard.py"]],
                                      "after": [["python3", "scripts/guard.py"]]}}},
          "edges": [{"from": "START", "to": "fn"}, {"from": "fn", "to": "END"}]}
    (root / "workflow.json").write_text(json.dumps(wf))
    assert flow.validate_workflow(wf)[0] == [], flow.validate_workflow(wf)
    wfp = root / "workflow.json"
    proc = cli_in(start_dir, "start", "--workflow", wfp, "--run-dir", tmp_path / "run")
    assert proc.returncode == 0, proc.stdout
    proc = cli_in(other, "next", "--workflow", wfp, "--run-dir", tmp_path / "run")
    out = json.loads(proc.stdout)
    assert proc.returncode == 0 and out["status"] == "done", out
    info = out["state"]["info"]
    assert info["cwd"] == info["env_cwd"] == str(start_dir.resolve())
    assert info["env_run"] == str((tmp_path / "run").resolve())
    assert Path(info["here"]).resolve() == root.resolve()
    status = json.loads((tmp_path / "run" / "status.json").read_text())
    assert status["caller_cwd"] == str(start_dir.resolve())
    assert "caller_cwd" not in json.loads((tmp_path / "run" / "state.json").read_text())


# --------------------------------------------------------------------------
# guard trace records and report
# --------------------------------------------------------------------------

def events_of(ex, name):
    return [e for e in ex.call("trace")[1] if e["event"] == name]


def test_guard_passed_is_traced_for_before_and_after_guards(ex):
    ex.happy()
    passed = {(e["node"], e["phase"]): e for e in events_of(ex, "guard_passed")}
    assert passed[("publish", "before")]["guard"] == "guards/check_publish.py"
    assert passed[("draft_notes", "after")]["guard"] == "guards/no_placeholder.py"
    assert all(isinstance(e["duration_ms"], int) and e["duration_ms"] >= 0 for e in passed.values())
    assert all("duration_ms" in e for e in events_of(ex, "node_completed") if e["node"] in ("gather_commits", "publish"))
    assert "duration_ms" not in events_of(ex, "node_completed")[1]  # llm node: no duration


def test_guard_blocked_records_guard_name_for_rejected_llm_output_and_block(ex):
    ex.start()
    ex.next()
    ex.complete("classify", CLASSIFY_BREAKING)
    ex.next()
    ex.complete("draft_notes", {"title": "t", "body": "Notes with a TODO left inside."})
    trace = ex.call("trace")[1]
    names = [e["event"] for e in trace]
    blocked = trace[names.index("guard_blocked")]
    assert blocked["guard"] == "guards/no_placeholder.py" and blocked["phase"] == "after"
    assert "duration_ms" in blocked and "TODO" in blocked["reason"]
    assert names[names.index("guard_blocked") + 1] == "output_rejected"


def test_guard_blocked_on_before_guard_has_guard_and_duration(ex):
    ex.to_review(version="1.5.0")
    ex.complete("review", {"verdict": "approve", "feedback": "ok"})
    ex.next()
    ex.complete("confirm_publish", {"choice": "approve"})
    ex.next()
    (blocked,) = events_of(ex, "guard_blocked")
    assert blocked["node"] == "publish" and blocked["phase"] == "before"
    assert blocked["guard"] == "guards/check_publish.py" and "duration_ms" in blocked


def report(ex, *args):
    proc = cli("report", "--workflow", ex.wf, "--run-dir", ex.run_dir, *args)
    assert proc.returncode == 0, proc.stdout
    return proc.stdout


def test_report_markdown_on_completed_run(ex):
    ex.happy()
    text = report(ex)
    assert text.startswith("# Run report: release-notes") and "- Status: done" in text
    assert "```mermaid\nflowchart TD" in text
    assert "classDef visited" in text and "class gather_commits" in text and "linkStyle 0 stroke:#2a9d4a" in text
    assert "linkStyle 9 stroke:#bbb" in text  # confirm_publish -> END (reject) never taken
    assert "draft_notes<br/>llm, max 3 visits, guards 0/1<br/>×1 · guard ✔1" in text
    guards = text.split("## Guards")[1].split("## Timeline")[0]
    assert "| publish | before | guards/check_publish.py | passed |" in guards
    assert "| draft_notes | after | guards/no_placeholder.py | passed |" in guards
    timeline = text.split("## Timeline")[1]
    assert "| node_completed | gather_commits |" in timeline and "route=\"approve\" -> publish" in timeline


def test_report_on_blocked_run_marks_the_blocked_node(ex):
    ex.to_review(version="1.5.0")
    ex.complete("review", {"verdict": "approve", "feedback": "ok"})
    ex.next()
    ex.complete("confirm_publish", {"choice": "approve"})
    ex.next()
    text = report(ex)
    assert "- Status: blocked at publish: " in text
    assert "class publish stopped" in text and "guard ✖1" in text
    assert "| publish | before | guards/check_publish.py | blocked |" in text


def test_report_works_mid_run(ex):
    ex.start()
    ex.next()
    text = report(ex)
    assert "- Status: awaiting" in text
    assert "class gather_commits,classify,START visited" in text
    assert "class draft_notes,check_versions,review,confirm_publish,publish,END unvisited" in text
    assert "No guard ran." in text


def test_report_html_is_self_contained_and_escaped(ex, tmp_path):
    ex.start()
    ex.next()
    ex.complete("classify", {"has_breaking": "<b>x</b>", "summary": "s"})  # rejected: the error text carries the value
    out = tmp_path / "report.html"
    proc = cli("report", "--workflow", ex.wf, "--run-dir", ex.run_dir, "--format", "html", "--out", out)
    assert proc.returncode == 0 and json.loads(proc.stdout) == {"report": str(out)}
    text = out.read_text()
    assert text.startswith("<!DOCTYPE html>") and "mermaid.esm.min.mjs" in text and '<pre class="mermaid">' in text
    assert "<b>x</b>" not in text and "got string" in text
    assert "flowchart TD" in text and "--&gt;" in text


# --------------------------------------------------------------------------
# lang (en / ja)
# --------------------------------------------------------------------------

def set_lang(path, lang):
    wf = json.loads(path.read_text())
    wf["lang"] = lang
    path.write_text(json.dumps(wf, ensure_ascii=False))


def test_validate_rejects_unknown_lang():
    wf = base()
    wf["lang"] = "fr"
    errors, _ = check(wf)
    assert has(errors, "'lang' must be one of ['en', 'ja']")
    for lang in ("en", "ja"):
        wf["lang"] = lang
        assert check(wf)[0] == []


def test_scaffold_in_japanese(tmp_path):
    src = tmp_path / "src"
    shutil.copytree(EXAMPLE, src)
    set_lang(src / "workflow.json", "ja")
    out = tmp_path / "gen"
    code, _ = cli_json("scaffold", src / "workflow.json", out)
    assert code == 0
    skill = (out / "SKILL.md").read_text()
    for heading in ("## 概要", "## ワークフロー図", "## 実行手順", "## ルール",
                    "## 関数ノード（自動実行・操作不要）", "## ノード `classify`（llm）", "## ノード `confirm_publish`（human）"):
        assert heading in skill
    assert "| ノード | 目的 | 副作用 | ガード |" in skill and "| あり |" in skill and "| なし |" in skill
    assert "## How to run" not in skill and "Never skip" not in skill
    # commands, JSON keys and status values stay in English
    assert "`python3 scripts/flow.py next`" in skill and "`python3 scripts/flow.py complete <node> --output '<json>'`" in skill
    assert '`{"choice": "<option>", "comment": "<optional>"}`' in skill and "`awaiting`" in skill and "`blocked` / `failed`" in skill
    assert "- ノードを飛ばしたり" in skill and "TODO: トリガーとなる語句" in skill
    fn = (out / "scripts/check_versions.py").read_text()
    assert "関数ノード `check_versions`" in fn and "TODO: 実際の処理を実装し" in fn and "Resolve a user-supplied" not in fn
    guard = (out / "guards/check_publish.py").read_text()
    assert "ノード `publish` が使うガード" in guard and "TODO: ガードを実装する" in guard
    assert "TODO: 有効なペイロード" in (out / "tests/test_check_publish.py").read_text()
    assert "TODO: check_versions の実際の入出力ケース" in (out / "tests/test_check_versions.py").read_text()
    evals = json.loads((out / "evals/evals.json").read_text())
    assert evals["evals"][0]["prompt"].startswith("TODO 正常系。") and "repo_path" in evals["evals"][0]["prompt"]
    compile(fn, "fn", "exec")  # the generated stubs stay valid Python
    compile(guard, "guard", "exec")
    compile((out / "tests/test_check_versions.py").read_text(), "t", "exec")


def test_report_in_japanese(ex):
    set_lang(ex.wf, "ja")
    ex.happy()
    text = report(ex)
    assert text.startswith("# 実行レポート: release-notes") and "- ステータス: done" in text
    assert "- ワークフロー: release-notes" in text and "- ステップ: 7 ノード完了" in text
    assert "## フロー" in text and "## ガード" in text and "## タイムライン" in text
    assert "| 連番 | ノード | フェーズ | ガード | 結果 | 所要時間(ms) | 理由 |" in text
    assert "| publish | before | guards/check_publish.py | passed |" in text
    assert "node_completed" in text
    html_text = report(ex, "--format", "html")
    assert '<html lang="ja">' in html_text and "<h2>タイムライン</h2>" in html_text and "<th>連番</th>" in html_text


def test_report_in_japanese_on_blocked_and_empty_guards(ex):
    set_lang(ex.wf, "ja")
    ex.to_review(version="1.5.0")
    ex.complete("review", {"verdict": "approve", "feedback": "ok"})
    ex.next()
    ex.complete("confirm_publish", {"choice": "approve"})
    ex.next()
    assert "- ステータス: blocked（publish）: " in report(ex)
    ex2 = Example(ex.run_dir.parent / "second")
    set_lang(ex2.wf, "ja")
    ex2.start()
    ex2.next()
    assert "実行されたガードはありません。" in report(ex2) and "<p>実行されたガードはありません。</p>" in report(ex2, "--format", "html")


def test_report_defaults_to_english(ex):
    ex.happy()
    assert '<html lang="en">' in report(ex, "--format", "html")
    assert "## Timeline" in report(ex)


# --------------------------------------------------------------------------
# guards_all (global guards) and before-payload text
# --------------------------------------------------------------------------

def write_guard(root, name, body):
    path = root / "guards" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("import json, sys\nreq = json.load(sys.stdin)\n" + body)
    return ["python3", f"guards/{name}"]


def global_flow(tmp_path, guards_all=None, node_guards=None):
    """Two-node flow: llm `a` then human `h`, so before payloads can be captured. Returns (workflow path, run dir)."""
    root = tmp_path / "gf"
    root.mkdir()
    wf = {"name": "gf", "description": "d",
          "state": {"x": {"initial": True, "schema": {"type": "string"}}, "a": {}, "h": {}},
          "nodes": {
              "a": {"type": "llm", "instruction": "Summarize {x}", "inputs": ["x"], "output_key": "a",
                    "output_schema": {"type": "object", "required": ["ok"], "properties": {"ok": {"type": "boolean"}}}},
              "h": {"type": "human", "prompt": "Approve {a}?", "options": ["yes", "no"], "inputs": ["a"], "output_key": "h"}},
          "edges": [{"from": "START", "to": "a"}, {"from": "a", "to": "h"}, {"from": "h", "to": "END"}]}
    if guards_all is not None:
        wf["guards_all"] = guards_all(root)
    if node_guards is not None:
        wf["nodes"]["a"]["guards"] = node_guards(root)
    path = root / "workflow.json"
    path.write_text(json.dumps(wf))
    return path, tmp_path / "run"


def gcall(path, run_dir, command, *args):
    return cli_json(command, "--workflow", path, "--run-dir", run_dir, *args)


def gtrace(path, run_dir, name):
    return [e for e in gcall(path, run_dir, "trace")[1] if e["event"] == name]


def test_guards_all_before_passes_on_every_node_with_global_scope(tmp_path):
    path, run = global_flow(tmp_path, lambda r: {"before": [write_guard(r, "g.py", "")]})
    gcall(path, run, "start", "--input", "x=hi")
    gcall(path, run, "next")
    gcall(path, run, "complete", "a", "--output", '{"ok": true}')
    gcall(path, run, "next")
    passed = gtrace(path, run, "guard_passed")
    assert [(e["node"], e["phase"], e["scope"]) for e in passed] == [("a", "before", "global"), ("h", "before", "global")]


def test_guards_all_before_blocks_and_stops_run(tmp_path):
    path, run = global_flow(tmp_path, lambda r: {"before": [write_guard(r, "g.py", "sys.stderr.write('nope'); sys.exit(1)")]})
    gcall(path, run, "start", "--input", "x=hi")
    code, out = gcall(path, run, "next")
    assert code == 3 and out["status"] == "blocked" and out["node"] == "a" and out["reason"] == "nope"
    (blocked,) = gtrace(path, run, "guard_blocked")
    assert blocked["scope"] == "global" and blocked["phase"] == "before" and blocked["guard"] == "guards/g.py"


def test_guards_all_after_blocks_llm_output_as_rejection(tmp_path):
    body = "sys.exit(0 if req['output'].get('ok') else (sys.stderr.write('ok must be true') or 1))"
    path, run = global_flow(tmp_path, lambda r: {"after": [write_guard(r, "g.py", body)]})
    gcall(path, run, "start", "--input", "x=hi")
    gcall(path, run, "next")
    code, out = gcall(path, run, "complete", "a", "--output", '{"ok": false}')
    assert code == 2 and "ok must be true" in json.dumps(out)
    (blocked,) = gtrace(path, run, "guard_blocked")
    assert blocked["scope"] == "global" and blocked["phase"] == "after"
    code, out = gcall(path, run, "complete", "a", "--output", '{"ok": true}')
    assert code == 0
    assert [e["scope"] for e in gtrace(path, run, "guard_passed") if e["phase"] == "after"] == ["global"]


def test_global_guards_run_before_node_guards_and_first_failure_stops(tmp_path):
    path, run = global_flow(
        tmp_path,
        lambda r: {"before": [write_guard(r, "g1.py", ""), write_guard(r, "g2.py", "sys.stderr.write('g2'); sys.exit(1)")]},
        lambda r: {"before": [write_guard(r, "n1.py", "")]})
    gcall(path, run, "start", "--input", "x=hi")
    code, out = gcall(path, run, "next")
    assert code == 3 and out["reason"] == "g2"
    events = [e for e in gcall(path, run, "trace")[1] if e["event"].startswith("guard_")]
    assert [(e["event"], e["scope"], e["guard"]) for e in events] == [
        ("guard_passed", "global", "guards/g1.py"), ("guard_blocked", "global", "guards/g2.py")]


def test_global_passes_then_node_guard_runs_with_node_scope(tmp_path):
    path, run = global_flow(
        tmp_path, lambda r: {"before": [write_guard(r, "g1.py", "")]},
        lambda r: {"before": [write_guard(r, "n1.py", "sys.stderr.write('node says no'); sys.exit(1)")]})
    gcall(path, run, "start", "--input", "x=hi")
    code, out = gcall(path, run, "next")
    assert code == 3 and out["reason"] == "node says no"
    scopes = [e["scope"] for e in gcall(path, run, "trace")[1] if e["event"].startswith("guard_")]
    assert scopes == ["global", "node"]


def test_node_guards_without_guards_all_still_get_node_scope(ex):
    ex.happy()
    scopes = {e["scope"] for e in events_of(ex, "guard_passed")}
    assert scopes == {"node"}


@pytest.mark.parametrize("bad", [
    [], "x", {"during": [["a.py"]]}, {"before": "a.py"}, {"before": [[]]}, {"before": ["a.py"]}, {"after": [[1]]}])
def test_validate_rejects_malformed_guards_all(bad):
    wf = base()
    wf["guards_all"] = bad
    errors, _ = check(wf)
    assert has(errors, "guards_all")


def test_validate_accepts_well_formed_guards_all():
    wf = base()
    wf["guards_all"] = {"before": [["python3", "g.py"]], "after": []}
    assert check(wf)[0] == []


def test_guards_all_before_satisfies_side_effect_rule():
    wf = base()
    wf["nodes"]["b"]["side_effect"] = True
    assert has(check(wf)[0], "side_effect node needs a before-guard")
    wf["guards_all"] = {"before": [["python3", "g.py"]]}
    assert check(wf)[0] == []
    wf["guards_all"] = {"after": [["python3", "g.py"]]}
    assert has(check(wf)[0], "side_effect node needs a before-guard")


def test_release_notes_example_still_validates_clean():
    wf = json.loads((EXAMPLE / "workflow.json").read_text())
    errors, warnings = check(wf)
    assert errors == [] and "guards_all" not in wf


def test_before_payload_has_interpolated_instruction_and_prompt(tmp_path):
    dump = ("import os\nwith open(os.path.join(os.environ['FLOW_RUN_DIR'], 'seen-' + req['node'] + '.json'), 'w') as f:\n"
            "    json.dump(req, f)\n")
    path, run = global_flow(tmp_path, lambda r: {"before": [write_guard(r, "dump.py", dump)]})
    gcall(path, run, "start", "--input", "x=hello")
    gcall(path, run, "next")
    gcall(path, run, "complete", "a", "--output", '{"ok": true}')
    gcall(path, run, "next")
    seen_a = json.loads((run.resolve() / "seen-a.json").read_text())
    seen_h = json.loads((run.resolve() / "seen-h.json").read_text())
    assert seen_a["instruction"] == "Summarize hello" and "prompt" not in seen_a
    assert seen_h["prompt"].startswith("Approve ") and "instruction" not in seen_h
    assert {"node", "phase", "inputs", "state", "caller_cwd"} <= set(seen_a) and "output" not in seen_a


def test_before_guard_can_stop_instruction_before_it_reaches_claude(tmp_path):
    body = "sys.exit(1) if 'secret' in req['instruction'] else sys.exit(0)"
    path, run = global_flow(tmp_path, None, lambda r: {"before": [write_guard(r, "scan.py", body)]})
    gcall(path, run, "start", "--input", "x=my secret")
    code, out = gcall(path, run, "next")
    assert code == 3 and out["status"] == "blocked" and out["node"] == "a"


def test_scaffold_creates_global_guard_stubs_and_lists_them(tmp_path):
    path, _ = global_flow(tmp_path, lambda r: {"before": [["python3", "guards/audit.py"]], "after": [["python3", "guards/leak.py"]]})
    out = tmp_path / "gen"
    code, rep = cli_json("scaffold", path, out)
    assert code == 0
    for rel in ("guards/audit.py", "guards/leak.py", "tests/test_audit.py", "tests/test_leak.py"):
        assert (out / rel).is_file(), rel
    stub = (out / "guards/audit.py").read_text()
    assert "guards_all" in stub and "instruction" in stub
    compile(stub, "stub", "exec")
    skill = (out / "SKILL.md").read_text()
    assert "## Global guards" in skill and "- before: `python3 guards/audit.py`" in skill and "- after: `python3 guards/leak.py`" in skill


def test_scaffold_without_guards_all_has_no_global_section(tmp_path):
    out = tmp_path / "gen"
    cli_json("scaffold", EXAMPLE / "workflow.json", out)
    assert "Global guards" not in (out / "SKILL.md").read_text()


def test_report_marks_global_guards_in_en_and_ja(tmp_path):
    path, run = global_flow(tmp_path, lambda r: {"before": [write_guard(r, "g.py", "")]},
                            lambda r: {"before": [write_guard(r, "n.py", "")]})
    gcall(path, run, "start", "--input", "x=hi")
    gcall(path, run, "next")
    text = cli("report", "--workflow", path, "--run-dir", run).stdout
    assert "| a | before | [global] guards/g.py | passed |" in text
    assert "| a | before | guards/n.py | passed |" in text
    assert "before global guard guards/g.py" in text
    assert "<td>[global] guards/g.py</td>" in cli("report", "--workflow", path, "--run-dir", run, "--format", "html").stdout
    set_lang(path, "ja")
    assert "| a | before | [全体] guards/g.py | passed |" in cli("report", "--workflow", path, "--run-dir", run).stdout
