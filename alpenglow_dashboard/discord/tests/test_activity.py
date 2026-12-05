from agents_bot import activity


def step(kind, tool=None, text="", seq=0):
    return {"seq": seq, "kind": kind, "tool": tool, "text": text, "at_ms": seq * 1000}


def test_matches_the_dashboard_screenshot():
    steps = [step("start", text="Started"), step("tool", "ToolSearch", "select:x")]
    steps += [step("tool", "Grep", f"pattern{i}") for i in range(8)]
    steps += [step("tool", "Read", f"file{i}.py") for i in range(5)]
    steps += [step("tool", "Read", "file0.py")]  # a re-read doesn't count twice
    steps += [step("tool_error", "Grep", "no matches") for _ in range(4)]
    steps += [step("end", text="Finished")]
    assert activity.line(steps, "done") == (
        "-# ✓ Searched for tools, Ran 8 code searches, Read 5 files, *Failed 4 code searches*"
    )


def test_running_shows_the_current_step():
    steps = [step("tool", "WebSearch", "immich 2.4"), step("tool", "Read", "immich/compose.yaml")]
    assert activity.line(steps, "running") == "-# ◌ Searched the web, Read a file · *reading immich/compose.yaml*"
    assert activity.line([], "queued") == "-# ◌ *waiting for a slot*"
    assert activity.line([step("think", text="hmm")], "running") == "-# ◌ *thinking*"


def test_failures_without_a_tool_and_unknown_tools():
    steps = [step("tool", "mcp__signoz__logs", "immich"), step("tool", "Frobnicate", "x"), step("tool_error", None, "?")]
    assert activity.line(steps, "failed") == "-# ✗ Queried SigNoz, Used Frobnicate, *Failed a tool call*"
    assert activity.line([], "done") == "-# ✓ Answered without using any tools"


def test_agent_text_is_escaped():
    steps = [step("tool", "Bash", "echo **bold** `x` <@everyone>")]
    out = activity.line(steps, "running")
    assert "\\*\\*bold\\*\\*" in out and "\\`x\\`" in out and "\\<@everyone" in out
