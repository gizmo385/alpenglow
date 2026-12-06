"""``python -m agents_bot``: connect to Discord and serve until stopped."""

import logging

from .bot import AgentsBot
from .clients import Applier, Dispatcher, Identities
from .config import Config


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = Config.from_env()
    bot = AgentsBot(cfg, Dispatcher(cfg.dispatcher_url, cfg.dispatcher_token),
                    Identities(cfg.dashboard_url, cfg.identity_token),
                    Applier(cfg.dashboard_url, cfg.apply_token) if cfg.apply_token else None)
    bot.run(cfg.bot_token, log_handler=None)


if __name__ == "__main__":
    main()
