"""Guards on the wt.exe command construction shared by every launch path."""

from src.core.process_launcher import (
    _SESSION_MARKERS, build_wt_command, escape_prompt,
)


def test_semicolons_are_escaped_for_wt():
    # wt.exe splits on ";" even inside quoted args and runs the tail as a
    # separate subcommand (0x80070002). This is the bug LaunchWorker shipped
    # with while the git panel's own spawner had already fixed it.
    cmd = build_wt_command("Claude-x", r"C:\repo", 'claude "do a; then b"')
    assert cmd[-1].endswith('claude "do a\\; then b"')
    assert ";" not in cmd[-1].replace("\\;", "")


def test_command_shape():
    cmd = build_wt_command("Claude-x", r"C:\repo", "claude")
    assert cmd[:3] == ["wt.exe", "--window", "new"]
    assert cmd[3:5] == ["--title", "Claude-x"]
    assert cmd[5:7] == ["-d", r"C:\repo"]
    assert cmd[7:9] == ["cmd.exe", "/k"]


def test_local_env_prefix_routes_everything_to_ollama():
    from src.core.process_launcher import local_env_prefix
    p = local_env_prefix("qwen3.8:27b")
    assert "set ANTHROPIC_BASE_URL=http://127.0.0.1:11434&& " in p
    assert "set ANTHROPIC_AUTH_TOKEN=ollama&& " in p
    assert "set ANTHROPIC_API_KEY=&& " in p  # cleared, not left as a space
    for alias in ("MODEL", "DEFAULT_OPUS_MODEL", "DEFAULT_SONNET_MODEL",
                  "DEFAULT_HAIKU_MODEL"):
        assert f"set ANTHROPIC_{alias}=qwen3.8:27b&& " in p
    assert " &&" not in p  # cmd's set would keep the trailing space


def test_escape_prompt_flattens_newlines():
    # cmd.exe /k treats an embedded newline as a command terminator, which
    # would truncate the prompt mid-sentence.
    assert escape_prompt("line one\nline two\n\tindented") == \
        "line one line two indented"


def test_escape_prompt_escapes_quotes():
    assert escape_prompt('say "hi"') == 'say \\"hi\\"'


def test_escape_prompt_survives_round_trip_into_wt():
    prompt = 'Review; commit "everything"\nthen stop'
    cmd = build_wt_command("t", "c:\\r", f'claude "{escape_prompt(prompt)}"')
    assert cmd[-1].endswith(
        'claude "Review\\; commit \\"everything\\" then stop"'
    )


# --- Inherited-session scrubbing -------------------------------------------


def test_every_session_marker_is_cleared():
    """A launched instance must not inherit the parent session's identity.

    Without this, an app started from inside a Claude Code session passes
    CLAUDE_CODE_CHILD_SESSION down and every instance it opens silently stops
    saving its transcript.
    """
    cmd = build_wt_command("t", r"C:\repo", "claude")
    for marker in _SESSION_MARKERS:
        assert f"set {marker}=&&" in cmd[-1], marker


def test_scrub_runs_before_the_command():
    cmd = build_wt_command("t", r"C:\repo", "claude --model opus")
    for marker in _SESSION_MARKERS:
        assert cmd[-1].index(f"set {marker}=") < cmd[-1].index("claude")


def test_scrub_leaves_no_space_before_the_separator():
    """`set FOO= && x` defines FOO as a space; `set FOO=&& x` removes it."""
    cmd = build_wt_command("t", r"C:\repo", "claude")
    for marker in _SESSION_MARKERS:
        assert f"set {marker}= &&" not in cmd[-1], marker


def test_installation_level_vars_are_left_alone():
    """These describe the install, not a session — clearing them would break
    the child's ability to find its own executable."""
    cmd = build_wt_command("t", r"C:\repo", "claude")
    assert "set CLAUDE_CODE_EXECPATH=" not in cmd[-1]
    assert "set CLAUDE_CODE_ENTRYPOINT=" not in cmd[-1]


def test_scrub_does_not_disturb_an_existing_env_prefix():
    """The agent-teams gate is set the same way; both must survive together."""
    inner = 'set CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS=1&& claude "go"'
    cmd = build_wt_command("t", r"C:\repo", inner)
    assert cmd[-1].endswith(inner)
    assert "set CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS=1&&" in cmd[-1]
    assert "set CLAUDE_CODE_CHILD_SESSION=&&" in cmd[-1]


def test_session_gets_its_workspace_token_without_it_in_the_argv():
    """Agents pushing from the right account shouldn't need gh auth switch."""
    cmd = build_wt_command("t", r"C:\repo", "claude", gh_user="user577")
    line = cmd[-1]
    assert "'gh auth token --user user577'" in line
    assert "do @set GH_TOKEN=%t)& " in line
    # Cleared first, so a stale inherited token can't leak through.
    assert line.index("set GH_TOKEN=&&") < line.index("gh auth token")
    assert "gho_" not in line
    assert line.endswith("claude")


def test_unsafe_username_is_never_spliced_into_the_command():
    cmd = build_wt_command("t", r"C:\repo", "claude",
                           gh_user="x' & calc & '")
    assert "gh auth token" not in cmd[-1]


def test_no_pinned_identity_means_no_token_prefix():
    cmd = build_wt_command("t", r"C:\repo", "claude")
    assert "GH_TOKEN" not in cmd[-1]
