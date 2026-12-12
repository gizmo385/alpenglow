"""Score router models against labelled questions, on the server's Ollama.

    sudo docker compose exec dispatcher /app/.venv/bin/python -m dispatcher.router_eval \\
        --chat qwen3:4b,gemma3:4b,phi4-mini,qwen2.5:1.5b --embed nomic-embed-text

Each model routes every question in ``agents/routing-eval.yaml`` (``--cases``)
against the agents' ``routing`` blocks, as a mention would. It prints, per
model:

- right: the agent it picked (or ``none``) was the labelled one.
- confident right / confident wrong: of the picks it would start without
  asking. Confident wrong is the number that matters most: those start the
  wrong agent. The rest would show buttons, which costs a tap, not a run.
- in buttons: unsure, but the right agent was among the buttons offered.
- median and slowest time per question (the first call includes loading the
  model, so it's left out of the median).

Then the questions it got wrong. It doesn't count against ROUTER_PER_DAY.
Chat models that think (qwen3) are run with thinking off unless
``--think`` is given.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import statistics
import sys
from pathlib import Path

import yaml

from . import config
from .router import Router, RouterError, default_think


async def score(router: Router, cfg: config.Config, cases: list[dict]) -> None:
    right = confident_right = confident_wrong = in_buttons = 0
    times: list[int] = []
    wrong: list[str] = []
    for i, case in enumerate(cases):
        want = case["agent"]
        want = None if want == "none" else want
        try:
            d = await router.route(cfg, case["q"])
        except RouterError as err:
            print(f"  {router.backend}: {err}", file=sys.stderr)
            return
        if i:
            times.append(d.ms)
        ok = d.agent == want
        right += ok
        if d.confident:
            confident_right += ok
            confident_wrong += not ok
            if not ok:
                wrong.append(f"    STARTS {d.agent or 'nothing'} (want {want or 'none'}): {case['q']}")
        else:
            hit = want is None or want in d.candidates
            in_buttons += hit
            if not ok:
                offered = ", ".join(d.candidates) or "nothing"
                wrong.append(f"    asks [{offered}]{'' if hit else ' MISSING ' + str(want)}: {case['q']}  ({d.reason})")
    n = len(cases)
    median = statistics.median(times) if times else 0
    print(f"{router.backend}: right {right}/{n}, confident right {confident_right}, confident wrong "
          f"{confident_wrong}, in buttons {in_buttons}, median {median:.0f} ms, slowest {max(times, default=0)} ms")
    for line in wrong:
        print(line)


async def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--url", default=os.environ.get("ROUTER_OLLAMA_URL") or "http://ollama:11434")
    ap.add_argument("--agents", type=Path, default=Path(os.environ.get("AGENTS_PATH", "/config/agents")))
    ap.add_argument("--cases", type=Path, help="default: routing-eval.yaml in --agents")
    ap.add_argument("--chat", default="", help="chat models, comma-separated")
    ap.add_argument("--embed", default="", help="embedding models, comma-separated")
    ap.add_argument("--think", action="store_true", help="leave thinking on for models that have it")
    args = ap.parse_args(argv)
    cfg = config.load(args.agents)
    cases = yaml.safe_load((args.cases or args.agents / "routing-eval.yaml").read_text())["cases"]
    for model in filter(None, (m.strip() for m in args.chat.split(","))):
        think = True if args.think else default_think(model)
        await score(Router(args.url, mode="chat", model=model, think=think, per_day=10**6, timeout=300), cfg, cases)
    for model in filter(None, (m.strip() for m in args.embed.split(","))):
        await score(Router(args.url, mode="embed", embed_model=model, per_day=10**6, timeout=300), cfg, cases)


if __name__ == "__main__":
    asyncio.run(main())
