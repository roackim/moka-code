"""A role's ``[bash.rules]``: glob patterns that make a ``bash`` call ask, or
deny it. They only escalate (deny > ask > the role's value); there is no
allow list (2026-11-30)."""

import pytest

from moka_code.harness import roles as roles_module
from moka_code.harness.permissions import PermissionGate, matching_rule
from moka_code.harness.roles import Role


@pytest.mark.parametrize("pattern, command, hit", [
    ("git push", "git push", True),
    ("git push", "git push origin main", True),
    ("git push", "cd app && git push origin", True),          # anywhere in the string
    ("git push", 'bash -c "git push"', True),                 # no splitting: wrappers are caught
    ("git push", "sudo git push", True),
    ("git push", "echo $(git push)", True),
    ("git push", 'git  "push"', True),                        # quotes and spaces normalized
    ("git push", "git pushover", False),                      # end boundary
    ("git push", "git-push", False),
    ("rm -rf", "farm -rf x", False),                          # start boundary
    ("rm -rf", "/usr/bin/rm -rf x", True),
    ("rm -rf /", "rm -rf /tmp/x", False),
    ("rm -rf /", "rm -rf /", True),
    ("git push *--force*", "git push origin main --force", True),
    ("git push *--force*", "git push --force-with-lease", True),
    ("git push *--force*", "git push origin", False),
    ("*push", "git-push", True),                              # a * at the edge lifts the boundary
    ("git ?ush", "git push", True),
    ("git [pf]ush", "git fush", True),
    ("git [!p]ush", "git push", False),
])
def test_a_pattern_matches_anywhere_at_word_boundaries(pattern, command, hit):
    assert bool(matching_rule(command, [pattern])) is hit


def _gate(bash, ask=(), deny=()):
    return PermissionGate(Role(name="r", tools={"bash": bash, "read": "yes"},
                               bash_ask=tuple(ask), bash_deny=tuple(deny)))


def test_rules_only_escalate_deny_over_ask_over_the_role():
    gate = _gate("yes", ask=["git push"], deny=["git push *--force*"])
    assert gate.decide("bash", {"command": "ls"}) == ("allow", "")
    assert gate.decide("bash", {"command": "git push origin"}) == ("ask", "git push")
    assert gate.decide("bash", {"command": "git push -f --force"}) == ("deny", "git push *--force*")
    assert gate.decide("read", {"path": "git push"}) == ("allow", "")     # bash only

    asking = _gate("ask", ask=["git push"], deny=["rm -rf /"])
    assert asking.decide("bash", {"command": "git push"}) == ("ask", "")   # the role asks anyway
    assert asking.decide("bash", {"command": "rm -rf /"}) == ("deny", "rm -rf /")
    assert _gate("no", deny=["rm"]).decide("bash", {"command": "rm x"}) == ("deny", "")


def test_the_role_file_takes_ask_and_deny_lists():
    role = roles_module._role_from_dict("r", {
        "tools": {"bash": "yes"},
        "bash": {"rules": {"ask": ["git push"], "deny": [" rm -rf / "]}}})
    assert role.bash_ask == ("git push",) and role.bash_deny == ("rm -rf /",)

    for bad, error in (({"rules": {"allow": ["ls"]}}, "takes ask and deny"),
                       ({"rules": {"deny": "rm"}}, "list of non-empty strings"),
                       ({"rules": {"deny": [""]}}, "list of non-empty strings"),
                       ({"filter": {}}, r"only a \[bash.rules\]")):
        with pytest.raises(ValueError, match=error):
            roles_module._role_from_dict("r", {"tools": {"bash": "yes"}, "bash": bad})


def test_rules_on_a_disabled_bash_are_reported(tmp_path, monkeypatch):
    monkeypatch.setattr(roles_module, "_ROLES_DIR", tmp_path)
    (tmp_path / "r.toml").write_text(
        '[tools]\nbash = "no"\n\n[bash.rules]\ndeny = ["rm -rf /"]\n')
    assert roles_module.validate_roles() == [
        'roles/r.toml: [bash.rules] has no effect while bash = "no"']


def test_startup_shows_the_rules_in_existing_role_files_once(tmp_path, monkeypatch):
    """An existing role file gets the commented ``[bash.rules]`` example on
    startup; one that has rules (set or commented) is left as it is."""
    monkeypatch.setattr(roles_module, "_ROLES_DIR", tmp_path)
    old = tmp_path / "old.toml"
    old.write_text('description = "mine"\n\n[tools]\nbash = "yes"\n\n'
                   "## ── MCP servers ──\n\n## help\n[mcps]\n")
    ruled = tmp_path / "ruled.toml"
    ruled.write_text('[tools]\nbash = "yes"\n\n[mcps]\n\n[bash.rules]\ndeny = ["rm -rf /"]\n')

    roles_module._migrate_role_file(old)
    roles_module._migrate_role_file(ruled)
    text = old.read_text()
    assert '# [bash.rules]\n# ask  = ["git push"]\n' in text
    assert text.startswith('description = "mine"\n')
    # Below the tools, above the MCP section (its heading and help kept together).
    assert (text.index('bash = "yes"') < text.index("## ── Bash rules")
            < text.index("## ── MCP servers ──\n\n## help\n[mcps]"))
    assert roles_module.load_role("old").bash_deny == ()            # still loads, nothing set
    assert "## ── Bash rules" not in ruled.read_text()
    assert roles_module.load_role("ruled").bash_deny == ("rm -rf /",)

    roles_module._migrate_role_file(old)                             # a second start: unchanged
    assert old.read_text() == text


def test_the_tool_line_shows_the_rule_and_the_message():
    from moka_code.ui.chat_message import Message
    from moka_code.ui.tui.layout_utils import strip_ansi
    from moka_code.ui.tui.msg_types import ToolCallMsg

    msg = Message("", msg_type=ToolCallMsg(), max_width=80)
    msg.tool_name, msg.tool_args = "bash", '{"command": "git push --force"}'
    msg.tool_rule = "git push *--force*"
    msg.set_tool_status("denied")
    msg.rebuild_tool_display()
    assert strip_ansi(msg.base_text).splitlines()[0].endswith("denied · rule git push *--force*")

    msg.tool_rule, msg.tool_message = "", "not on main\nuse a branch"
    msg.box.compact = False                            # unfolded
    msg.rebuild_tool_display()
    assert strip_ansi(msg.base_text).splitlines()[-2:] == ["✎ not on main", "  use a branch"]


def test_the_model_is_told_which_rule_denied_the_call(tmp_path):
    import asyncio
    from unittest.mock import patch

    from moka_code.harness import events
    from moka_code.harness.harness import Harness
    from moka_code.harness.providers import LlamaCpp

    with patch("moka_code.harness.harness.get_active_endpoint",
               return_value=LlamaCpp(name="t")):
        harness = Harness(workspace_path=str(tmp_path))
    harness.set_role(Role(name="r", tools={"bash": "yes"}, bash_ask=("git push",),
                          bash_deny=("git push *--force*",)))
    calls = [{"id": "c1", "function": {"name": "bash",
                                       "arguments": '{"command": "git push --force"}'}},
             {"id": "c2", "function": {"name": "bash",
                                       "arguments": '{"command": "git push origin"}'}}]
    harness.set_user_response(False)

    async def run():
        return [e async for e in harness._execute_tool_calls(calls)]

    seen = asyncio.run(run())
    requests = [e for e in seen if isinstance(e, events.PermissionRequest)]
    assert [(r.auto, r.rule) for r in requests] == [(True, "git push *--force*"),
                                                    (False, "git push")]
    results = [m for m in harness.history if m.get("role") == "tool"]
    assert results[0]["content"] == '[TOOL DENIED] Blocked by user rule DENY "git push *--force*".'
    assert results[0]["rule"] == "git push *--force*"
    assert results[1]["content"] == "[TOOL DENIED] Denied by the user."
    assert "rule" not in results[1]                    # the user denied it, not the rule
