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
    assert msgs == ["> Is immich safe?\n-# upgrade · ◌ *starting*"] and attach is None
    run = {"status": "done", "result": "Verdict: Easy\n\nFine.", "blocked": {"pypi.org": 3},
           "started_at": "2026-12-05T07:58:00+00:00", "finished_at": "2026-12-05T07:59:10+00:00", "cost_usd": 0.437}
    steps = [{"seq": 0, "kind": "tool", "tool": "Read", "text": "a.py"}]
    msgs, attach = render.run_messages("upgrade", "Is immich safe?", run, steps)
    assert attach is None
    # The answer comes straight after the question; what it did, the time and
    # the cost are a footer.
    assert msgs == ["> Is immich safe?\nVerdict: Easy\n\nFine.\n"
                    "-# upgrade · ✓ Read a file · 1 min · $0.44\n"
                    "-# Refused: pypi.org (3×). Add a site to this agent's egress in agent.yaml to allow it."]


def test_took_says_seconds_under_a_minute_and_skips_what_it_lacks():
    assert render.took({"started_at": "2026-12-05T07:58:00+00:00", "finished_at": "2026-12-05T07:58:42+00:00"}) == "42 s"
    assert render.took({"cost_usd": 1.5}) == "$1.50"
    assert render.took({}) == ""


def test_split_breaks_between_paragraphs_so_a_heading_keeps_its_list():
    text = "intro " * 50 + "\n\n**Before bumping the tag:**\n1. one\n2. two\n3. three"
    parts = render.split(text, 330)
    assert parts[1].startswith("**Before bumping the tag:**\n1. one")
    assert not parts[0].rstrip().endswith(":**")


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


def test_thread_replies_leave_the_question_out():
    msgs, _ = render.run_messages("assistant", "hi", {"status": "running"}, [], quote=False)
    assert msgs == ["-# assistant · ◌ *starting*"]
    msgs, _ = render.run_messages("assistant", "hi", {"status": "done", "result": "Hello."}, [], quote=False)
    assert msgs == ["Hello.\n-# assistant · ✓ Answered without using any tools"]


def test_a_picked_model_shows_in_the_footer():
    msgs, _ = render.run_messages("assistant", "hi", {"status": "done", "result": "Hello.", "model": "opus"}, [],
                                  quote=False)
    assert msgs == ["Hello.\n-# assistant · opus · ✓ Answered without using any tools"]


def test_hold_text_for_each_state():
    waiting = render.hold_text({"host": "pypi.org", "state": "waiting", "until": "2026-12-05T19:00:00+00:00"})
    assert waiting == "⏸ It wants to reach `pypi.org`. Allow it for this conversation, or it's refused <t:1796497200:R>?"
    assert render.hold_text({"host": "x`y", "state": "allowed", "by": "chris"}) == "-# ✓ `xy` allowed by chris"
    assert "denied by chris" in render.hold_text({"host": "a", "state": "blocked", "by": "chris"})
    assert "nobody answered" in render.hold_text({"host": "a", "state": "refused"})


def test_hold_text_for_any_kind_of_permission_request():
    # With a kind and a subject, a site reads as it always did.
    site = {"kind": "site", "subject": "pypi.org", "host": "pypi.org", "state": "waiting", "until": None}
    assert render.hold_text(site) == "⏸ It wants to reach `pypi.org`. Allow it for this conversation?"
    assert render.hold_kind({"host": "pypi.org"}) == ("site", "pypi.org")
    # A kind the bot has no wording for is still asked about, plainly.
    other = {"kind": "link", "subject": "abs to rss:8000", "state": "waiting"}
    assert render.hold_text(other) == ("⏸ It's asking for permission (link): `abs to rss:8000`. "
                                       "Allow it for this conversation?")
    assert render.hold_text({**other, "state": "allowed", "by": "chris"}) == "-# ✓ `abs to rss:8000` allowed by chris"


def test_link_text_says_what_is_asked_in_whose_words_and_what_allowing_does():
    link = {"state": "waiting", "by": None,
            "detail": {"stack": "abs", "target": "youtube-rss", "port": 8000, "reason": "To import a *feed*.",
                       "guarded": True}}
    text = render.link_text(link)
    assert text.startswith("⏸ It wants its proving stack `abs` to reach `youtube-rss:8000` on the server.")
    assert "> To import a \\*feed\\*." in text  # the agent's words, quoted and escaped
    assert "goes around it" in text and "Allow it for this stack?" in text
    plain = render.link_text({**link, "detail": {**link["detail"], "guarded": False, "reason": ""}})
    assert "goes around" not in plain and ">" not in plain
    assert render.link_text({**link, "state": "blocked", "by": "chris"}) == (
        "-# ✗ `abs` may not reach `youtube-rss:8000`, blocked by chris")


def test_action_text():
    act = {"kind": "action", "subject": "#12 keycloak.set_user_enabled", "state": "waiting", "by": None, "id": 12,
           "detail": {"broker": "keycloak", "tool": "set_user_enabled", "summary": "set_user_enabled(username=\"bob\")",
                      "args": '{"username": "bob", "x": "```"}', "sensitive": True, "outcome": ""}}
    text = render.action_text(act)
    assert text.startswith("⏸ It wants to run **Keycloak: set") and "```json\n" in text
    assert text.count("```") == 2  # the arguments can't close the block early
    assert "can reach the internet" in text
    done = render.action_text({**act, "state": "allowed", "by": "chris",
                               "detail": {**act["detail"], "outcome": "ran"}})
    assert done.startswith("-# ✓ Keycloak: ") and done.endswith("allowed by chris (ran)")
    assert render.action_text({**act, "state": "blocked", "by": "sam"}).endswith("kept blocked by sam")


def test_an_action_card_never_cuts_what_it_asks_to_allow():
    act = {"kind": "action", "subject": "#13 keycloak.x", "state": "waiting", "by": None, "id": 13,
           "detail": {"broker": "keycloak", "tool": "x", "summary": "x", "args": '{"pad": "' + "a " * 700 + '"}'}}
    assert not render.action_fits(act)
    text = render.action_text(act)
    assert "too long to show here in full" in text and "```" not in text
    failed = render.action_text({**act, "state": "allowed", "by": "chris",
                                 "detail": {**act["detail"], "outcome": "failed: no user bob@acbc.house"}})
    assert failed.endswith("allowed by chris")  # an old row's failure text isn't posted
