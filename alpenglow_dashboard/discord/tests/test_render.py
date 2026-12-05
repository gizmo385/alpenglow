from agents_bot import render


def test_masked_links_show_their_url():
    out = render.clean("See [the docs](https://evil.example/?k=secret) now")
    assert out == "See the docs (<https://evil.example/?k=secret>) now"


def test_tables_become_code_blocks_but_code_is_left_alone():
    text = "Intro\n| a | b |\n|---|---|\n| 1 | 2 |\nAfter\n```\n| not a table |\n```"
    out = render.clean(text)
    assert out.startswith("Intro\n```\n| a | b |\n|---|---|\n| 1 | 2 |\n```\nAfter")
    assert out.endswith("```\n| not a table |\n```")


def test_split_respects_the_limit_and_reopens_fences():
    text = "start\n```yaml\n" + "\n".join(f"line: {i}" for i in range(400)) + "\n```\nend"
    parts = render.split(text, 500)
    assert all(len(p) <= 500 for p in parts) and len(parts) > 3
    assert parts[0].endswith("```") and parts[1].startswith("```yaml")
    assert parts[-1].endswith("end")


def test_run_messages_while_running_and_when_done():
    msgs, attach = render.run_messages("upgrade", "Is immich safe?\nmore", {"status": "running"}, [])
    assert msgs == ["**upgrade** · Is immich safe?\n-# ◌ *starting*"] and attach is None
    run = {"status": "done", "result": "Verdict: Easy\n\nFine.", "blocked": {"pypi.org": 3}}
    msgs, attach = render.run_messages("upgrade", "Is immich safe?", run, [])
    assert len(msgs) == 1 and attach is None
    assert msgs[0].endswith("Verdict: Easy\n\nFine.\n-# Refused: pypi.org (3×). Add a site to this agent's egress "
                            "in agent.yaml to allow it.")


def test_long_answers_split_and_very_long_ones_are_attached():
    mid = "\n\n".join("word " * 60 for _ in range(12))  # ~3,600 characters
    msgs, attach = render.run_messages("security", "q", {"status": "done", "result": mid}, [])
    assert len(msgs) >= 2 and all(len(m) <= 2000 for m in msgs) and attach is None
    huge = "\n\n".join("word " * 60 for _ in range(40))
    msgs, attach = render.run_messages("security", "q", {"status": "done", "result": huge}, [])
    assert attach is not None and len(msgs) == 1 and "answer.md" in msgs[0] and len(msgs[0]) <= 2000


def test_steps_text_fits_one_message():
    steps = [{"seq": i, "at_ms": i * 1500, "kind": "tool", "tool": "Read", "text": f"file{i}.py"} for i in range(300)]
    out = render.steps_text(steps)
    assert out.startswith("```\n") and len(out) <= 2000 and "Read" in out
