"""The link relay: the main daemon's end of every link (links.py).

    python -m dispatcher.proving.relay

For each link in its list it listens on a unix socket in that stack's folder
and passes every connection to the link's target, a container it shares the
caddy network with. It has no other way in: nothing here listens on the
network, and the list comes from a file only the brokers can write.

It reads the list again whenever the file changes. A link that leaves the
list loses its socket and its open connections at once. With no list (or one
it can't read) it keeps what it had, so a half-written file closes nothing
and opens nothing.

Environment: ``PROVING_LINKS_FILE`` (the list), ``PROVING_LINKS_SOCKETS``
(where the stacks' folders go).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import shutil
import signal
from pathlib import Path

from .links import Link, read_list

log = logging.getLogger("proving.relay")

POLL_SECONDS = 1.0
CONNECT_SECONDS = 5.0
MAX_CONNECTIONS = 32  # per link, at once
CHUNK = 64 * 1024


class Relay:
    def __init__(self, sockets: Path, connect=asyncio.open_connection):
        self.sockets = sockets
        self.connect = connect
        self.servers: dict[Link, asyncio.AbstractServer] = {}
        self.open: dict[Link, set[asyncio.Task]] = {}

    def path(self, link: Link) -> Path:
        return self.sockets / link.stack / link.socket_name

    def clear(self) -> None:
        """Start from nothing: sockets a previous run left can't be answered."""
        self.sockets.mkdir(parents=True, exist_ok=True)
        for entry in self.sockets.iterdir():
            if entry.is_dir() and not entry.is_symlink():
                shutil.rmtree(entry, ignore_errors=True)

    async def apply(self, links: list[Link]) -> None:
        """Make the sockets match the list."""
        wanted = set(links)
        for link in [ln for ln in self.servers if ln not in wanted]:
            await self.close(link)
        for link in sorted(wanted - set(self.servers), key=lambda ln: ln.subject):
            try:
                await self.listen(link)
            except OSError as err:
                log.error("can't listen for %s: %s", link.subject, err)

    async def listen(self, link: Link) -> None:
        path = self.path(link)
        # The proving user's group may come in and connect; nobody else.
        path.parent.mkdir(mode=0o750, exist_ok=True)
        path.parent.chmod(0o750)
        with contextlib.suppress(FileNotFoundError):
            path.unlink()
        old = os.umask(0o007)
        try:
            server = await asyncio.start_unix_server(lambda r, w: self.serve(link, r, w), path=str(path))
        finally:
            os.umask(old)
        self.servers[link] = server
        self.open[link] = set()
        log.info("linked %s", link.subject)

    async def close(self, link: Link) -> None:
        server = self.servers.pop(link, None)
        if server is not None:
            server.close()
        for task in self.open.pop(link, ()):
            task.cancel()
        path = self.path(link)
        with contextlib.suppress(OSError):
            path.unlink()
        with contextlib.suppress(OSError):
            path.parent.rmdir()  # once its last socket is gone
        log.info("unlinked %s", link.subject)

    async def serve(self, link: Link, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        tasks = self.open.get(link)
        task = asyncio.current_task()
        if tasks is None or len(tasks) >= MAX_CONNECTIONS:
            if tasks is not None:
                log.warning("%s: more than %d connections at once; refusing one", link.subject, MAX_CONNECTIONS)
            writer.close()
            return
        tasks.add(task)
        out = None
        try:
            try:
                target_reader, out = await asyncio.wait_for(self.connect(link.target, link.port), CONNECT_SECONDS)
            except (OSError, TimeoutError) as err:
                log.warning("%s: can't reach the target: %s", link.subject, err or type(err).__name__)
                return
            sent, received = await asyncio.gather(_pump(reader, out), _pump(target_reader, writer))
            log.info("%s: closed after %d bytes out, %d back", link.subject, sent, received)
        except asyncio.CancelledError:
            pass  # the link was closed under it
        finally:
            tasks.discard(task)
            for w in (writer, out):
                if w is not None:
                    w.close()

    async def run(self, list_file: Path, stop: asyncio.Event) -> None:
        self.clear()
        seen = None
        while not stop.is_set():
            try:
                stat = list_file.stat()
                stamp = (stat.st_mtime_ns, stat.st_size, stat.st_ino)
                if stamp != seen:
                    await self.apply(read_list(list_file))
                    seen = stamp
            except FileNotFoundError:
                pass  # no list yet: keep what there is (nothing, at first)
            except (OSError, ValueError) as err:
                log.error("can't read %s (keeping the links as they are): %s", list_file, err)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), POLL_SECONDS)
        for link in list(self.servers):
            await self.close(link)


async def _pump(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> int:
    """Copy one direction until it ends, then end the other side's input."""
    total = 0
    try:
        while data := await reader.read(CHUNK):
            writer.write(data)
            await writer.drain()
            total += len(data)
    except (ConnectionError, OSError):
        pass
    finally:
        with contextlib.suppress(Exception):
            if writer.can_write_eof():
                writer.write_eof()
    return total


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    list_file = Path(os.environ.get("PROVING_LINKS_FILE", "/conf/links.json"))
    sockets = Path(os.environ.get("PROVING_LINKS_SOCKETS", "/sock"))
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    log.info("relaying links from %s, sockets in %s", list_file, sockets)
    await Relay(sockets).run(list_file, stop)


if __name__ == "__main__":
    asyncio.run(main())
