"""Tests for on_error routing (function nodes) and the judge-loop example."""
import copy
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SKILL_DIR = Path(__file__).resolve().parent.parent
FLOW = SKILL_DIR / "scripts" / "flow.py"
EXAMPLES = SKILL_DIR / "assets" / "examples"
sys.path.insert(0, str(SKILL_DIR / "scripts"))
import flow  # noqa: E402


def cli(*args):
    proc = subprocess.run([sys.executable, str(FLOW), *map(str, args)], capture_output=True, text=True)
    return proc


def cli_json(*args):
    proc = cli(*args)
    return proc.returncode, json.loads(proc.stdout)


SCRIPTS = {
    "ok.py": "import json,sys; json.dump({'ok': True}, sys.stdout)",
    "boom.py": "import sys; sys.stderr.write('kaput'); sys.exit(3)",
    "badjson.py": "print('not json')",
    "wrong.py": "import json,sys; json.dump({'ok': 'yes'}, sys.stdout)",
    "handler.py": "import json,sys; e=json.load(sys.stdin)['inputs']['last_error']; json.dump({'handled': e['node']}, sys.stdout)",
    "deny.py": "import sys; sys.stderr.write('denied'); sys.exit(1)",
}
OK_SCHEMA = {"type": "object", "required": ["ok"], "properties": {"ok": {"type": "boolean"}}}


def make_wf(fail_script="boom.py", **work_extra):
    work = {"type": "function", "command": ["python3", fail_script], "output_key": "out",
            "output_schema": OK_SCHEMA, "on_error": "cleanup", **work_extra}
    return {
        "name": "oe", "description": "d",
        "state": {"out": {}, "last_error": {}, "cleaned": {}},
        "nodes": {
            "work": work,
            "cleanup": {"type": "function", "command": ["python3", "handler.py"], "inputs": ["last_error"],
                        "output_key": "cleaned", "output_schema": {"type": "object"}},
        },
        "edges": [{"from": "START", "to": "work"}, {"from": "work", "to": "END"}, {"from": "cleanup", "to": "END"}],
    }


@pytest.fixture
def proj(tmp_path):
    d = tmp_path / "proj"
    d.mkdir()
    for name, body in SCRIPTS.items():
        (d / name).write_text(body + "\n")
    return d


def write(proj, wf):
    path = proj / "workflow.json"
    path.write_text(json.dumps(wf))
    return path


def run(proj, wf, *extra):
    path = write(proj, wf)
    rd = proj / "run"
    assert cli_json("start", "--workflow", path, "--run-dir", rd, "--reset", *extra)[0] == 0
    return path, cli_json("next", "--workflow", path, "--run-dir", rd), rd


def errors_of(wf):
    return flow.validate_workflow(wf)[0]


def has(errors, text):
    return any(text in e for e in errors)


# --------------------------------------------------------------------------
# validate
# --------------------------------------------------------------------------

def test_valid_on_error_workflow():
    assert errors_of(make_wf()) == []


def test_on_error_on_llm_node_rejected():
    wf = make_wf()
    wf["nodes"]["thinker"] = {"type": "llm", "instruction": "i", "output_key": "out", "output_schema": {"type": "object"},
                              "on_error": "cleanup"}
    assert has(errors_of(wf), "on_error is only valid on function nodes")


def test_on_error_on_human_node_rejected():
    wf = make_wf()
    wf["nodes"]["ask"] = {"type": "human", "prompt": "p", "options": ["a"], "on_error": "cleanup"}
    assert has(errors_of(wf), "on_error is only valid on function nodes")


def test_on_error_must_be_string():
    wf = make_wf()
    wf["nodes"]["work"]["on_error"] = 5
    assert has(errors_of(wf), "on_error must be a node id")


def test_handler_missing():
    wf = make_wf()
    wf["nodes"]["work"]["on_error"] = "nope"
    assert has(errors_of(wf), "handler 'nope' does not exist")


def test_handler_not_function():
    wf = make_wf()
    wf["nodes"]["cleanup"] = {"type": "human", "prompt": "p", "options": ["a"]}
    assert has(errors_of(wf), "must be a function node")


def test_handler_is_self():
    wf = make_wf()
    wf["nodes"]["work"]["on_error"] = "work"
    assert has(errors_of(wf), "cannot be the node itself")


def test_handler_with_own_on_error_is_chained():
    wf = make_wf()
    wf["nodes"]["last"] = {"type": "function", "command": ["python3", "ok.py"]}
    wf["nodes"]["cleanup"]["on_error"] = "last"
    wf["edges"] += [{"from": "last", "to": "END"}]
    assert has(errors_of(wf), "chained on_error")


def test_node_that_is_handler_cannot_have_on_error_target_other():
    # b is the handler of a, and b has on_error -> chained, reported once from either side
    wf = make_wf()
    wf["nodes"]["work"]["on_error"] = "cleanup"
    wf["nodes"]["cleanup"]["on_error"] = "work"
    assert has(errors_of(wf), "chained on_error")


def test_handler_with_join_rejected():
    wf = make_wf()
    wf["nodes"]["cleanup"]["join"] = True
    wf["nodes"]["extra"] = {"type": "function", "command": ["python3", "ok.py"]}
    wf["edges"] += [{"from": "START", "to": "extra"}, {"from": "extra", "to": "cleanup"}]
    assert has(errors_of(wf), "must not have join")


def test_last_error_must_be_declared():
    wf = make_wf()
    del wf["state"]["last_error"]
    assert has(errors_of(wf), "'last_error' must be declared in state")


def test_handler_reachable_only_via_on_error_is_ok():
    wf = make_wf()
    assert not has(errors_of(wf), "not reachable")


def test_handler_without_end_path_flagged():
    wf = make_wf()
    wf["edges"] = [e for e in wf["edges"] if e["from"] != "cleanup"]
    assert has(errors_of(wf), "END is not reachable from node 'cleanup'")


def test_cycle_through_on_error_needs_max_visits():
    wf = make_wf()
    wf["edges"] = [{"from": "START", "to": "work"}, {"from": "work", "to": "END"}, {"from": "cleanup", "to": "work"}]
    errs = errors_of(wf)
    assert has(errs, "unbounded")
    wf["nodes"]["work"]["max_visits"] = 2
    wf["nodes"]["cleanup"]["max_visits"] = 2
    assert errors_of(wf) == []


def test_handler_reads_last_error_input_ok():
    # last_error counts as written before the handler via the on_error edge
    assert not has(errors_of(make_wf()), "never written")


# --------------------------------------------------------------------------
# runtime
# --------------------------------------------------------------------------

@pytest.mark.parametrize("script,needle", [("boom.py", "kaput"), ("badjson.py", ""), ("wrong.py", "output_schema")])
def test_function_failure_routes_to_handler(proj, script, needle):
    path, (code, out), rd = run(proj, make_wf(script))
    assert code == 0 and out["status"] == "done"
    err = out["state"]["last_error"]
    assert err["node"] == "work" and needle in err["reason"] and err["reason"]
    assert out["state"]["cleaned"] == {"handled": "work"}
    assert "out" not in out["state"]  # output_key of the failed node is not written
    _, events = cli_json("trace", "--workflow", path, "--run-dir", rd)
    routed = [e for e in events if e["event"] == "error_routed"]
    assert len(routed) == 1 and routed[0]["handler"] == "cleanup" and routed[0]["node"] == "work"
    assert not any(e["event"] == "failed" for e in events)
    assert [e["node"] for e in events if e["event"] == "node_issued"] == ["work", "cleanup"]


def test_normal_edges_not_activated_on_error(proj):
    wf = make_wf()
    wf["nodes"]["after"] = {"type": "function", "command": ["python3", "ok.py"]}
    wf["edges"] = [{"from": "START", "to": "work"}, {"from": "work", "to": "after"},
                   {"from": "after", "to": "END"}, {"from": "cleanup", "to": "END"}]
    path, (code, out), rd = run(proj, wf)
    _, events = cli_json("trace", "--workflow", path, "--run-dir", rd)
    assert "after" not in [e["node"] for e in events if e["event"] == "node_issued"]


def test_success_does_not_route(proj):
    path, (code, out), rd = run(proj, make_wf("ok.py"))
    assert out["status"] == "done" and "last_error" not in out["state"]
    _, events = cli_json("trace", "--workflow", path, "--run-dir", rd)
    assert not any(e["event"] == "error_routed" for e in events)


def test_before_guard_block_is_not_routed(proj):
    wf = make_wf("ok.py", guards={"before": [["python3", "deny.py"]]})
    path, (code, out), rd = run(proj, wf)
    assert code == 3 and out["status"] == "blocked" and out["node"] == "work"
    _, events = cli_json("trace", "--workflow", path, "--run-dir", rd)
    assert not any(e["event"] == "error_routed" for e in events)


def test_after_guard_block_is_not_routed(proj):
    wf = make_wf("ok.py", guards={"after": [["python3", "deny.py"]]})
    path, (code, out), rd = run(proj, wf)
    assert code == 3 and out["status"] == "blocked"


def test_handler_failure_ends_failed(proj):
    wf = make_wf("boom.py")
    wf["nodes"]["cleanup"]["command"] = ["python3", "boom.py"]
    path, (code, out), rd = run(proj, wf)
    assert code == 4 and out["status"] == "failed" and out["node"] == "cleanup"
    _, events = cli_json("trace", "--workflow", path, "--run-dir", rd)
    assert sum(e["event"] == "error_routed" for e in events) == 1


def test_failure_without_on_error_still_fails(proj):
    wf = make_wf("boom.py")
    del wf["nodes"]["work"]["on_error"]
    wf["edges"] = [{"from": "START", "to": "work"}, {"from": "work", "to": "cleanup"}, {"from": "cleanup", "to": "END"}]
    wf["nodes"]["cleanup"]["inputs"] = []
    wf["nodes"]["cleanup"]["command"] = ["python3", "ok.py"]
    path, (code, out), rd = run(proj, wf)
    assert code == 4 and out["node"] == "work"


def test_check_trace_exact_failed_node_not_completed(proj):
    path, _, rd = run(proj, make_wf())
    exp = proj / "expected.json"
    exp.write_text(json.dumps({"trajectory": ["cleanup"], "match": "EXACT", "final_status": "done"}))
    code, out = cli_json("check-trace", "--workflow", path, "--run-dir", rd, "--expected", exp)
    assert code == 0 and out["pass"] is True


# --------------------------------------------------------------------------
# mermaid / report / scaffold
# --------------------------------------------------------------------------

def test_mermaid_has_dashed_on_error_edge():
    text = flow.render_mermaid(make_wf())
    assert 'work -.->|"on_error"| cleanup' in text


def test_report_timeline_and_overlay_show_error_routed(proj):
    path, _, rd = run(proj, make_wf())
    proc = cli("report", "--workflow", path, "--run-dir", rd)
    assert proc.returncode == 0
    assert "error_routed" in proc.stdout and "-> cleanup" in proc.stdout
    assert 'on_error ×1' in proc.stdout


def test_scaffold_skill_md_mentions_on_error(proj, tmp_path):
    path = write(proj, make_wf())
    out = tmp_path / "scaf"
    code, _ = cli_json("scaffold", path, out)
    assert code == 0
    md = (out / "SKILL.md").read_text()
    assert "On error: `work` routes its failure to `cleanup`" in md and "last_error" in md
    assert "on_error" in md  # diagram edge


def test_scaffold_ja_mentions_on_error(proj, tmp_path):
    wf = make_wf()
    wf["lang"] = "ja"
    out = tmp_path / "scaf"
    code, _ = cli_json("scaffold", write(proj, wf), out)
    assert code == 0 and "エラー時: `work`" in (out / "SKILL.md").read_text()


# --------------------------------------------------------------------------
# judge-loop example
# --------------------------------------------------------------------------

@pytest.fixture
def judge(tmp_path):
    d = tmp_path / "judge-loop"
    shutil.copytree(EXAMPLES / "judge-loop", d)
    work = tmp_path / "cwd"
    work.mkdir()
    return d / "workflow.json", tmp_path / "run", work


def jcall(judge, command, *args):
    wf, rd, work = judge
    proc = subprocess.run([sys.executable, str(FLOW), command, "--workflow", str(wf), "--run-dir", str(rd), *args],
                          capture_output=True, text=True, cwd=work)
    return proc.returncode, json.loads(proc.stdout)


def test_judge_loop_validates_clean():
    code, out = cli_json("validate", EXAMPLES / "judge-loop" / "workflow.json")
    assert code == 0 and out == {"ok": True, "errors": [], "warnings": []}


def test_judge_loop_full_run_with_one_revision(judge, tmp_path):
    assert jcall(judge, "start", "--input", "product=a note app")[0] == 0
    code, out = jcall(judge, "next")
    assert [t["node"] for t in out["tasks"]] == ["draft"]
    jcall(judge, "complete", "draft", "--output", json.dumps({"tagline": "Notes."}))
    code, out = jcall(judge, "next")
    assert [t["node"] for t in out["tasks"]] == ["judge"]
    jcall(judge, "complete", "judge", "--output", json.dumps({"verdict": "fail", "reasons": "too vague"}))
    code, out = jcall(judge, "next")
    assert [t["node"] for t in out["tasks"]] == ["draft"]
    jcall(judge, "complete", "draft", "--output", json.dumps({"tagline": "Notes that find themselves."}))
    jcall(judge, "next")
    jcall(judge, "complete", "judge", "--output", json.dumps({"verdict": "pass", "reasons": "specific"}))
    code, out = jcall(judge, "next")
    assert code == 0 and out["status"] == "done"
    assert (judge[2] / "tagline.txt").read_text() == "Notes that find themselves.\n"
    exp = tmp_path / "expected.json"
    exp.write_text(json.dumps({"trajectory": ["draft", "judge", "draft", "judge", "write_result"], "match": "EXACT",
                               "final_status": "done",
                               "final_state": {"result": {"path": "tagline.txt"}}}))
    code, out = jcall(judge, "check-trace", "--expected", str(exp))
    assert code == 0 and out["pass"] is True


def test_judge_loop_bounded_by_max_visits(judge):
    jcall(judge, "start", "--input", "product=x")
    for _ in range(3):
        jcall(judge, "next")
        jcall(judge, "complete", "draft", "--output", json.dumps({"tagline": "meh"}))
        jcall(judge, "next")
        code, out = jcall(judge, "complete", "judge", "--output", json.dumps({"verdict": "fail", "reasons": "no"}))
    assert out["status"] == "failed" and "max_visits" in out["reason"]


def test_judge_verdict_must_be_enum(judge):
    jcall(judge, "start", "--input", "product=x")
    jcall(judge, "next")
    jcall(judge, "complete", "draft", "--output", json.dumps({"tagline": "ok"}))
    jcall(judge, "next")
    code, out = jcall(judge, "complete", "judge", "--output", json.dumps({"verdict": "maybe", "reasons": "?"}))
    assert code == 2


def test_on_error_with_parallel_branch_continues(proj):
    wf = make_wf()
    wf["state"]["thought"] = {}
    wf["nodes"]["think"] = {"type": "llm", "instruction": "i", "output_key": "thought",
                            "output_schema": {"type": "object"}}
    wf["edges"] += [{"from": "START", "to": "think"}, {"from": "think", "to": "END"}]
    path, (code, out), rd = run(proj, wf)
    # work failed and was routed to cleanup; the llm branch is still waiting
    assert code == 0 and out["status"] == "awaiting" and [t["node"] for t in out["tasks"]] == ["think"]
    code, out = cli_json("complete", "think", "--output", '{"a": 1}', "--workflow", path, "--run-dir", rd)
    assert code == 0
    code, out = cli_json("next", "--workflow", path, "--run-dir", rd)
    assert out["status"] == "done"
    assert out["state"]["thought"] == {"a": 1} and out["state"]["cleaned"] == {"handled": "work"}
