"""Tests for tool_policy: validation, scaffold output and scripts/tool_guard.py."""
import copy
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SKILL_DIR = Path(__file__).resolve().parent.parent
FLOW = SKILL_DIR / "scripts" / "flow.py"
GUARD = SKILL_DIR / "scripts" / "tool_guard.py"
EXAMPLE = SKILL_DIR / "assets" / "examples" / "release-notes"
sys.path.insert(0, str(SKILL_DIR / "scripts"))
import flow  # noqa: E402

POLICY = {
    "disallowed_tools": ["WebFetch"],
    "allowed_tools": ["Read"],
    "hooks": {"matcher": "Write|Edit|Bash|mcp__.*"},
    "rules": [
        {"node": "review", "tools": "Write|Edit", "action": "deny", "reason": "no writes during review"},
        {"node": "*", "tools": "mcp__.*", "action": "deny", "reason": "no MCP"},
        {"node": "*", "tools": "Bash", "path_regex": r"rm\s+-rf", "action": "deny", "reason": "no rm -rf"},
    ],
}


def example_wf():
    return json.loads((EXAMPLE / "workflow.json").read_text(encoding="utf-8"))


def with_policy(policy=None):
    wf = example_wf()
    wf["tool_policy"] = copy.deepcopy(POLICY if policy is None else policy)
    return wf


def errors_of(wf):
    return flow.validate_workflow(wf)[0]


# ---- validate -------------------------------------------------------------

def test_valid_policy_has_no_errors():
    assert errors_of(with_policy()) == []


def test_example_without_policy_still_valid():
    assert errors_of(example_wf()) == []


@pytest.mark.parametrize("policy, fragment", [
    ("nope", "must be an object"),
    ({"bogus": 1}, "unknown key"),
    ({"disallowed_tools": "Write"}, "disallowed_tools"),
    ({"disallowed_tools": [1]}, "disallowed_tools"),
    ({"allowed_tools": [1]}, "allowed_tools"),
    ({"hooks": {"matcher": "("}}, "invalid regex"),
    ({"hooks": {"extra": 1}}, "tool_policy.hooks"),
    ({"rules": {}}, "rules: must be a list"),
    ({"rules": ["x"]}, "must be an object"),
    ({"rules": [{"node": "nope", "tools": "W", "action": "deny", "reason": "r"}]}, "node must be"),
    ({"rules": [{"node": "classify_release", "tools": "W", "action": "deny", "reason": "r"}]}, "node must be"),
    ({"rules": [{"node": "*", "tools": "(", "action": "deny", "reason": "r"}]}, "invalid regex"),
    ({"rules": [{"node": "*", "tools": "W", "action": "allow", "reason": "r"}]}, "action must be"),
    ({"rules": [{"node": "*", "tools": "W", "action": "deny"}]}, "reason"),
    ({"rules": [{"node": "*", "tools": "W", "action": "deny", "reason": "r", "path_regex": "["}]}, "path_regex"),
    ({"rules": [{"node": "*", "tools": "W", "action": "deny", "reason": "r", "zzz": 1}]}, "unknown key"),
])
def test_invalid_policy_is_rejected(policy, fragment):
    wf = example_wf()
    wf["tool_policy"] = policy
    if isinstance(policy, dict) and "rules" in policy and "node" in str(policy) and "classify_release" in str(policy):
        wf["nodes"]["classify_release"] = {"type": "function", "command": ["python3", "x.py"]}
    errs = errors_of(wf)
    assert any(fragment in e for e in errs), errs


# ---- scaffold -------------------------------------------------------------

def scaffold(tmp_path, wf):
    src = tmp_path / "wf" / "workflow.json"
    src.parent.mkdir()
    src.write_text(json.dumps(wf), encoding="utf-8")
    out = tmp_path / "out"
    proc = subprocess.run([sys.executable, str(FLOW), "scaffold", str(src), str(out)],
                          capture_output=True, text=True)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return out


def frontmatter(path):
    text = path.read_text(encoding="utf-8")
    m = re.match(r"---\n(.*?)\n---\n", text, re.S)
    assert m, "no frontmatter"
    return m.group(1)


def test_scaffold_emits_frontmatter_keys(tmp_path):
    out = scaffold(tmp_path, with_policy())
    fm = frontmatter(out / "SKILL.md")
    assert fm.startswith("name: ") and "\ndescription: " in fm
    assert '\nallowed-tools:\n  - "Read"' in fm
    assert '\ndisallowed-tools:\n  - "WebFetch"' in fm
    assert "  PreToolUse:" in fm
    assert '- matcher: "Write|Edit|MultiEdit|NotebookEdit|Bash|(?:Write|Edit|Bash|mcp__.*)"' in fm
    assert 'command: "python3 \\"${CLAUDE_PLUGIN_ROOT}/hooks/tool_guard.py\\""' in fm
    assert "timeout: 10" in fm and "onFailure: block" in fm


def test_scaffold_frontmatter_is_valid_yaml_when_pyyaml_available(tmp_path):
    yaml = pytest.importorskip("yaml")
    data = yaml.safe_load(frontmatter(scaffold(tmp_path, with_policy()) / "SKILL.md"))
    hook = data["hooks"]["PreToolUse"][0]
    assert data["allowed-tools"] == ["Read"] and data["disallowed-tools"] == ["WebFetch"]
    assert hook["matcher"] == "Write|Edit|MultiEdit|NotebookEdit|Bash|(?:Write|Edit|Bash|mcp__.*)"
    assert hook["hooks"][0] == {"type": "command", "command": 'python3 "${CLAUDE_PLUGIN_ROOT}/hooks/tool_guard.py"',
                                "timeout": 10, "onFailure": "block"}


def test_scaffold_default_matcher_and_no_hooks_without_rules(tmp_path):
    wf = with_policy({"rules": [{"node": "*", "tools": "Write", "action": "deny", "reason": "r"}]})
    assert '- matcher: "Write|Edit|MultiEdit|NotebookEdit|Bash"' in frontmatter(scaffold(tmp_path, wf) / "SKILL.md")
    tmp2 = tmp_path / "b"
    tmp2.mkdir()
    out2 = scaffold(tmp2, with_policy({"disallowed_tools": ["Write"]}))
    fm = frontmatter(out2 / "SKILL.md")
    assert "disallowed-tools" in fm and "hooks:" not in fm
    assert not (out2 / "hooks").exists()


def test_scaffold_copies_guard_and_tests(tmp_path):
    out = scaffold(tmp_path, with_policy())
    guard = out / "hooks" / "tool_guard.py"
    assert guard.read_bytes() == GUARD.read_bytes() and os.access(guard, os.X_OK)
    assert (out / "tests" / "test_tool_guard.py").exists()


def test_scaffold_has_tool_policy_section_en_and_ja(tmp_path):
    out = scaffold(tmp_path, with_policy())
    text = (out / "SKILL.md").read_text(encoding="utf-8")
    assert "## Tool policy" in text and "subagents" in text and "whole session" in text
    tmp2 = tmp_path / "ja"
    tmp2.mkdir()
    wf = with_policy()
    wf["lang"] = "ja"
    ja = (scaffold(tmp2, wf) / "SKILL.md").read_text(encoding="utf-8")
    assert "## ツールポリシー" in ja and "サブエージェント" in ja


def test_scaffold_without_policy_is_unchanged(tmp_path):
    out = scaffold(tmp_path, example_wf())
    text = (out / "SKILL.md").read_text(encoding="utf-8")
    assert re.match(r"---\nname: [^\n]+\ndescription: [^\n]+\n---\n", text)
    assert "Tool policy" not in text and "allowed-tools" not in text
    assert not (out / "hooks").exists() and not (out / "tests" / "test_tool_guard.py").exists()
    assert text == flow.render_skill_md(example_wf())


def test_generated_tool_guard_tests_pass(tmp_path):
    out = scaffold(tmp_path, with_policy())
    proc = subprocess.run([sys.executable, "-m", "pytest", "-q", str(out / "tests" / "test_tool_guard.py")],
                          capture_output=True, text=True, cwd=out)
    assert proc.returncode == 0, proc.stdout + proc.stderr


# ---- tool_guard behaviour -------------------------------------------------

class Guard:
    def __init__(self, tmp_path, wf=None):
        self.root = tmp_path / "skill"
        (self.root / "hooks").mkdir(parents=True)
        shutil.copy(GUARD, self.root / "hooks" / "tool_guard.py")
        self.wf = wf or with_policy()
        (self.root / "workflow.json").write_text(json.dumps(self.wf), encoding="utf-8")
        self.project = tmp_path / "project"
        self.project.mkdir()
        self.run_dir = self.project / ".flow-run" / self.wf["name"]

    def set_status(self, status, awaiting=(), raw=None):
        self.run_dir.mkdir(parents=True, exist_ok=True)
        text = raw if raw is not None else json.dumps({"status": status, "awaiting": list(awaiting)})
        (self.run_dir / "status.json").write_text(text, encoding="utf-8")

    def call(self, tool, tool_input=None, env_extra=None, stdin=None):
        env = {k: v for k, v in os.environ.items() if k not in ("FLOW_RUN_DIR", "CLAUDE_PROJECT_DIR")}
        env.update(env_extra or {})
        payload = stdin if stdin is not None else json.dumps(
            {"tool_name": tool, "tool_input": tool_input or {}, "cwd": str(self.project)})
        return subprocess.run([sys.executable, str(self.root / "hooks" / "tool_guard.py")], input=payload,
                              capture_output=True, text=True, env=env, cwd=self.project)


def test_guard_passes_without_run(tmp_path):
    proc = Guard(tmp_path).call("Write", {"file_path": "a"})
    assert proc.returncode == 0 and proc.stdout == ""


@pytest.mark.parametrize("status", ["done", "blocked", "failed"])
def test_guard_passes_when_run_not_active(tmp_path, status):
    g = Guard(tmp_path)
    g.set_status(status, ["review"])
    assert g.call("mcp__x__y").returncode == 0


def test_guard_denies_global_rule_in_active_run(tmp_path):
    g = Guard(tmp_path)
    g.set_status("running")
    proc = g.call("mcp__github__create_issue")
    assert proc.returncode == 2 and "no MCP" in proc.stderr and proc.stdout == ""


def test_guard_node_rule_only_when_node_awaiting(tmp_path):
    g = Guard(tmp_path)
    g.set_status("awaiting", ["review"])
    assert g.call("Write", {"file_path": "a"}).returncode == 2
    g.set_status("awaiting", ["classify"])
    assert g.call("Write", {"file_path": "a"}).returncode == 0


def test_guard_allows_unlisted_tool(tmp_path):
    g = Guard(tmp_path)
    g.set_status("awaiting", ["review"])
    assert g.call("Read", {"file_path": "a"}).returncode == 0


def test_guard_tools_uses_fullmatch(tmp_path):
    g = Guard(tmp_path)
    g.set_status("awaiting", ["review"])
    assert g.call("WriteSomething").returncode == 0


def test_guard_path_regex(tmp_path):
    g = Guard(tmp_path)
    g.set_status("running")
    assert g.call("Bash", {"command": "ls /tmp"}).returncode == 0
    assert g.call("Bash", {"command": "rm -rf /tmp/x"}).returncode == 2


def test_guard_corrupt_status_fails_closed(tmp_path):
    g = Guard(tmp_path)
    g.set_status(None, raw="{not json")
    assert g.call("Read").returncode == 2


def test_guard_unreadable_workflow_fails_closed_when_run_active(tmp_path):
    g = Guard(tmp_path)
    g.set_status("running")
    (g.root / "workflow.json").write_text("{broken", encoding="utf-8")
    assert g.call("Read").returncode == 2


def test_guard_unreadable_workflow_passes_without_run(tmp_path):
    g = Guard(tmp_path)
    (g.root / "workflow.json").write_text("{broken", encoding="utf-8")
    assert g.call("Read").returncode == 0


def test_guard_bad_stdin_fails_closed_when_run_active(tmp_path):
    g = Guard(tmp_path)
    g.set_status("running")
    assert g.call("x", stdin="not json").returncode == 2


def test_guard_flow_run_dir_override(tmp_path):
    g = Guard(tmp_path)
    other = tmp_path / "elsewhere"
    other.mkdir()
    (other / "status.json").write_text(json.dumps({"status": "running", "awaiting": []}), encoding="utf-8")
    assert g.call("mcp__a__b", env_extra={"FLOW_RUN_DIR": str(other)}).returncode == 2
    assert g.call("mcp__a__b").returncode == 0  # default dir has no run


def test_guard_claude_project_dir(tmp_path):
    g = Guard(tmp_path)
    g.set_status("running")
    payload = json.dumps({"tool_name": "mcp__a__b", "tool_input": {}, "cwd": str(tmp_path)})
    proc = g.call("x", env_extra={"CLAUDE_PROJECT_DIR": str(g.project)}, stdin=payload)
    assert proc.returncode == 2


@pytest.mark.parametrize("key", ["allowed_tools", "disallowed_tools"])
def test_empty_tool_lists_are_valid_and_emit_nothing(tmp_path, key):
    out = scaffold(tmp_path, with_policy({key: []}))
    fm = frontmatter(out / "SKILL.md")
    assert "allowed-tools" not in fm and "hooks:" not in fm
    assert not (out / "hooks").exists()


@pytest.mark.parametrize("lang, marker", [("en", "TODO: add trigger phrases"), ("ja", "TODO: トリガー")])
def test_description_is_workflow_description_plus_todo_and_valid_yaml(tmp_path, lang, marker):
    yaml = pytest.importorskip("yaml")
    wf = with_policy()
    wf["lang"] = lang
    wf["description"] = 'Release: sends "notes" to #ch\nand it\'s {tricky} - ok'
    data = yaml.safe_load(frontmatter(scaffold(tmp_path, wf) / "SKILL.md"))
    assert data["description"].startswith('Release: sends "notes" to #ch and it\'s {tricky} - ok ')
    assert data["description"].endswith("。") or data["description"].endswith(".")
    assert marker in data["description"]


# ---- matcher derivation and coverage ---------------------------------------

def test_hook_matcher_semantics_exact_vs_regex():
    m = flow.hook_matcher_matches
    assert m("Write|Edit", "Write") and not m("Write|Edit", "WriteX")        # exact alternatives
    assert m("Write, Edit", "Edit") and m("", "Anything") and m("*", "Bash")
    assert not m("Edit", "NotebookEdit")                                     # exact: no substring match
    assert m("mcp__.*", "mcp__a__b") and m("Edit.*", "EditFoo")              # regex search
    assert m("(?:Edit)", "NotebookEdit")                                     # unanchored search


def test_default_matcher_is_union_of_rules_with_bash():
    policy = {"rules": [{"node": "*", "tools": "Bash", "action": "deny", "reason": "r"},
                        {"node": "*", "tools": "Write|Task", "action": "deny", "reason": "r"},
                        {"node": "*", "tools": "mcp__.*", "action": "deny", "reason": "r"},
                        {"node": "*", "tools": "mcp__.*", "action": "deny", "reason": "r2"}]}
    matcher = flow.build_hook_matcher(policy)
    assert matcher == "Write|Edit|MultiEdit|NotebookEdit|Bash|Task|(?:mcp__.*)"
    re.compile(matcher)
    for tool in ("Bash", "NotebookEdit", "Task", "mcp__x__y"):
        assert flow.hook_matcher_matches(matcher, tool)


BUILTINS = ("Write", "Edit", "MultiEdit", "NotebookEdit", "Bash")


def test_narrow_explicit_matcher_is_widened_with_builtins():
    m = flow.build_hook_matcher({"hooks": {"matcher": "mcp__.*"}, "rules": []})
    assert m == "Write|Edit|MultiEdit|NotebookEdit|Bash|(?:mcp__.*)"
    re.compile(m)
    for tool in (*BUILTINS, "mcp__srv__tool"):
        assert flow.hook_matcher_matches(m, tool)


def test_explicit_exact_alternatives_are_flattened_and_deduped():
    m = flow.build_hook_matcher({"hooks": {"matcher": "Foo, Bash|Foo|Task"}, "rules": []})
    assert m == "Write|Edit|MultiEdit|NotebookEdit|Bash|Foo|Task"
    for tool in (*BUILTINS, "Foo", "Task"):
        assert flow.hook_matcher_matches(m, tool)
    assert not flow.hook_matcher_matches(m, "Read")


def test_explicit_regex_is_wrapped_and_wildcard_stays_wildcard():
    assert flow.build_hook_matcher({"hooks": {"matcher": "^(Foo|Bar)$"}}) == \
        "Write|Edit|MultiEdit|NotebookEdit|Bash|(?:^(Foo|Bar)$)"
    assert flow.build_hook_matcher({"hooks": {"matcher": "*"}}) == "*"


def test_scaffold_custom_narrow_matcher_still_covers_builtins(tmp_path):
    wf = with_policy({"hooks": {"matcher": "mcp__.*"},
                      "rules": [{"node": "*", "tools": "mcp__.*", "action": "deny", "reason": "r"}]})
    assert flow.validate_workflow(wf)[0] == []
    fm = frontmatter(scaffold(tmp_path, wf) / "SKILL.md")
    assert '- matcher: "Write|Edit|MultiEdit|NotebookEdit|Bash|(?:mcp__.*)"' in fm


def test_custom_matcher_without_builtins_is_not_an_error():
    wf = with_policy({"hooks": {"matcher": "Task"}, "rules": []})
    assert errors_of(wf) == []


def test_rule_coverage_uses_combined_matcher():
    # Bash is not in the custom matcher but the built-ins cover it -> no error
    ok = with_policy({"hooks": {"matcher": "Task"},
                      "rules": [{"node": "*", "tools": "Bash|MultiEdit", "action": "deny", "reason": "r"}]})
    assert errors_of(ok) == []
    bad = with_policy({"hooks": {"matcher": "Task"},
                       "rules": [{"node": "*", "tools": "Grep", "action": "deny", "reason": "r"}]})
    assert any("Grep" in e and "never reach the hook" in e for e in errors_of(bad))


def test_custom_matcher_not_covering_literal_rule_is_error():
    wf = with_policy({"hooks": {"matcher": "Write|Edit"},
                      "rules": [{"node": "*", "tools": "Grep|Glob", "action": "deny", "reason": "r"}]})
    errs = errors_of(wf)
    assert any("Grep, Glob" in e and "never reach the hook" in e for e in errs), errs


def test_custom_matcher_covering_literal_rule_is_ok():
    wf = with_policy({"hooks": {"matcher": "Write|Bash"},
                      "rules": [{"node": "*", "tools": "Bash", "action": "deny", "reason": "r"}]})
    assert errors_of(wf) == []


def test_custom_matcher_with_regex_rule_warns_not_errors():
    wf = with_policy({"hooks": {"matcher": "Write"},
                      "rules": [{"node": "*", "tools": "mcp__.*", "action": "deny", "reason": "r"}]})
    errs, warns = flow.validate_workflow(wf)
    assert errs == [] and any("cannot prove" in w for w in warns), warns
    ok = with_policy({"hooks": {"matcher": "Write|mcp__.*"},
                      "rules": [{"node": "*", "tools": "mcp__.*", "action": "deny", "reason": "r"}]})
    assert flow.validate_workflow(ok)[1] == [] or not any("cannot prove" in w for w in flow.validate_workflow(ok)[1])


def test_scaffold_matcher_for_bash_notebook_rules_without_custom_matcher(tmp_path):
    wf = with_policy({"rules": [{"node": "*", "tools": "NotebookEdit|Bash", "action": "deny", "reason": "r"}]})
    fm = frontmatter(scaffold(tmp_path, wf) / "SKILL.md")
    assert '- matcher: "Write|Edit|MultiEdit|NotebookEdit|Bash"' in fm


# ---- built-in .flow-run protection ------------------------------------------

def test_builtin_denies_write_into_flow_run(tmp_path):
    g = Guard(tmp_path)
    g.set_status("done")
    for tool, key in (("Write", "file_path"), ("Edit", "file_path"), ("NotebookEdit", "notebook_path")):
        proc = g.call(tool, {key: str(g.run_dir / "status.json")})
        assert proc.returncode == 2 and "built-in" in proc.stderr, tool
    assert g.call("Write", {"file_path": ".flow-run/" + g.wf["name"] + "/state.json"}).returncode == 2
    assert g.call("Write", {"file_path": "a/../.flow-run/" + g.wf["name"] + "/x"}).returncode == 2
    assert g.call("Write", {"file_path": str(g.project / "notes.md")}).returncode == 0


def test_builtin_denies_marker_write(tmp_path):
    g = Guard(tmp_path)
    g.set_status("running")
    path = g.project / ".flow-run" / (".flow-active-" + g.wf["name"])
    assert g.call("Write", {"file_path": str(path)}).returncode == 2


def test_builtin_bash_mentioning_flow_run(tmp_path):
    g = Guard(tmp_path)
    g.set_status("done")
    assert g.call("Bash", {"command": "rm -rf .flow-run"}).returncode == 2
    assert g.call("Bash", {"command": "echo {} > .flow-run/x/status.json"}).returncode == 2
    assert g.call("Bash", {"command": "python3 scripts/flow.py status --run-dir .flow-run/x"}).returncode == 0
    assert g.call("Bash", {"command": "ls /tmp"}).returncode == 0
    assert g.call("Bash", {"command": "python3 scripts/flow.py next; rm -rf .flow-run"}).returncode == 2


def test_builtin_inactive_without_flow_run_dir(tmp_path):
    g = Guard(tmp_path)  # no .flow-run directory at all
    assert g.call("Bash", {"command": "rm -rf .flow-run"}).returncode == 0
    assert g.call("Write", {"file_path": ".flow-run/x/status.json"}).returncode == 0


def test_marker_active_but_status_missing_fails_closed(tmp_path):
    g = Guard(tmp_path)
    g.set_status("running")
    (g.run_dir / "status.json").unlink()
    (g.run_dir.parent / (".flow-active-" + g.wf["name"])).write_text("{}", encoding="utf-8")
    proc = g.call("Read", {"file_path": "x"})
    assert proc.returncode == 2 and "fail closed" in proc.stderr


def test_no_marker_and_status_missing_passes(tmp_path):
    g = Guard(tmp_path)
    g.run_dir.parent.mkdir(parents=True)
    assert g.call("Read", {"file_path": "x"}).returncode == 0


def run_flow(*args, cwd):
    return subprocess.run([sys.executable, str(FLOW), *args], capture_output=True, text=True, cwd=cwd)


def test_flow_py_maintains_marker(tmp_path):
    wf = example_wf()
    (tmp_path / "wf").mkdir()
    (tmp_path / "wf" / "workflow.json").write_text(json.dumps(wf), encoding="utf-8")
    proc = run_flow("start", "--workflow", "wf/workflow.json", "--input", "repo_path=.", "--input", "version=1.0.0", cwd=tmp_path)
    marker = tmp_path / ".flow-run" / (".flow-active-" + wf["name"])
    assert proc.returncode in (0, 3), proc.stdout + proc.stderr
    run = flow.Run(wf, tmp_path, tmp_path / ".flow-run" / wf["name"]).load()
    assert marker.exists() == (run.st["status"] in ("running", "awaiting"))
    run.st["status"] = "done"
    run.save()
    assert not marker.exists()


def test_run_save_toggles_marker(tmp_path):
    wf = example_wf()
    run = flow.Run(wf, tmp_path, tmp_path / ".flow-run" / wf["name"])
    run.dir.mkdir(parents=True)
    run.state, run.st = {}, {"status": "awaiting"}
    run.save()
    marker = run.dir.parent / (".flow-active-" + wf["name"])
    assert marker.exists()
    run.st["status"] = "failed"
    run.save()
    assert not marker.exists()


# ---- candidate extraction -----------------------------------------------------

def test_path_regex_checks_notebook_path_and_url(tmp_path):
    wf = with_policy({"rules": [{"node": "*", "tools": "NotebookEdit|WebFetch", "path_regex": "secret",
                                 "action": "deny", "reason": "no secrets"}]})
    g = Guard(tmp_path, wf)
    g.set_status("running")
    assert g.call("NotebookEdit", {"notebook_path": "/a/secret.ipynb", "new_source": "x"}).returncode == 2
    assert g.call("WebFetch", {"url": "http://x/secret", "prompt": "p"}).returncode == 2
    assert g.call("WebFetch", {"url": "http://x/ok", "prompt": "p"}).returncode == 0


def test_path_regex_matches_any_candidate_including_unknown_fields(tmp_path):
    g = Guard(tmp_path)
    g.set_status("running")
    assert g.call("Bash", {"file_path": "harmless", "command": "ls", "extra": "rm -rf /"}).returncode == 2
    assert g.call("Bash", {"file_path": "harmless", "command": "ls"}).returncode == 0


@pytest.mark.parametrize("tool_input", [{}, {"n": 1}, "str", ["rm -rf"], None])
def test_path_regex_without_string_candidates_fails_closed(tmp_path, tool_input):
    g = Guard(tmp_path)
    g.set_status("running")
    proc = g.call("Bash", tool_input)
    assert proc.returncode == 2 and "fail closed" in proc.stderr


def test_rule_without_path_regex_unaffected_by_missing_candidates(tmp_path):
    g = Guard(tmp_path)
    g.set_status("awaiting", ["review"])
    assert g.call("Read", {}).returncode == 0
