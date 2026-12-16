"""Native-only Web generations. Keep the database and account monitor outside Uvicorn."""

from __future__ import annotations

import asyncio
import contextlib
import signal
import socket
import ssl
from dataclasses import replace
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from starlette.types import ASGIApp

    from .site_config import Settings

Contexts = tuple[ssl.SSLContext, ssl.SSLContext]


def verify_tls(contexts, url):
    """Exercise the key pair, name and validity window before retiring a working listener."""
    server, probe = contexts
    incoming, outgoing = ssl.MemoryBIO(), ssl.MemoryBIO()
    peers = (
        probe.wrap_bio(incoming, outgoing, server_hostname=urlsplit(url).hostname),
        server.wrap_bio(outgoing, incoming, server_side=True),
    )
    for _ in range(10):
        complete = True
        for peer in peers:
            try:
                peer.do_handshake()
            except ssl.SSLWantReadError:
                complete = False
        if complete:
            return
    raise ValueError("incomplete TLS handshake")


def bind_web(site):
    family = socket.AF_INET6 if ":" in site.bind else socket.AF_INET
    web = socket.socket(family, socket.SOCK_STREAM)
    try:
        web.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if family == socket.AF_INET6:
            web.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        web.bind((site.bind, site.port))
        return web
    except BaseException:
        web.close()
        raise


class WebLoop:
    """One stable stop target across successive Web-only restarts."""

    def __init__(self, control, read_site, make_app):
        self.control = control
        self.read_site = read_site
        self.make_app = make_app
        self.reload_requested = False
        self.should_exit = False
        self.server = None
        self.pending: tuple[Settings, Contexts | None, socket.socket, ASGIApp] | None = None

    @property
    def started(self):
        return self.server is not None and self.server.started and not self.server.should_exit

    def prepare(self, site, web):
        new, contexts = self.read_site()
        if replace(site, bind=new.bind, port=new.port, origin=new.origin, tls=new.tls) != new:
            raise ValueError("only Web settings can be reloaded")
        same = (new.bind, new.port) == (site.bind, site.port)
        candidate = web.dup() if same else bind_web(new)
        try:
            app = self.make_app(listener_origin=new.url, https_origin=new.origin)
            return new, contexts, candidate, app
        except BaseException:
            candidate.close()
            raise

    def run(self, site, contexts, web, app):
        import uvicorn

        async def tick():
            assert self.server is not None
            if self.should_exit:
                self.server.should_exit = True
            elif self.reload_requested:
                self.reload_requested = False
                try:
                    self.pending = await asyncio.to_thread(self.prepare, site, web)
                except Exception:
                    self.control.log.write("Web reload refused; keeping current listener", "error")
                else:
                    self.server.should_exit = True

        def stop(*_):
            self.should_exit = True
            if self.server:
                self.server.should_exit = True

        def reload_web(*_):
            self.reload_requested = True

        # Signal handling spans the drain/start gap. A stop always wins over a reload.
        class Server(uvicorn.Server):
            @contextlib.contextmanager
            def capture_signals(self):
                yield

        with contextlib.ExitStack() as stack:
            for sig, handler in (
                (signal.SIGTERM, stop),
                (signal.SIGINT, stop),
                (signal.SIGHUP, reload_web),
            ):
                previous = signal.signal(sig, handler)
                stack.callback(signal.signal, sig, previous)
            try:
                while not self.should_exit:
                    with web:
                        config = uvicorn.Config(
                            app,
                            access_log=False,
                            log_level="warning",
                            proxy_headers=False,
                            ws="none",
                            timeout_graceful_shutdown=35,
                            callback_notify=tick,
                            timeout_notify=1,
                            ssl_context_factory=(lambda *_, ctx=contexts[0]: ctx)
                            if contexts
                            else None,
                        )
                        self.control.endpoint = site, contexts[1] if contexts else None
                        self.server = Server(config)
                        self.server.run(sockets=[web])
                        if not self.server.started:
                            raise RuntimeError("Web startup failed")
                    if self.pending is None or self.should_exit:
                        break
                    site, contexts, web, app = self.pending
                    self.pending = None
                    self.control.log.write(f"restarting Web only on port {site.port}")
            finally:
                web.close()
                if self.pending is not None:
                    self.pending[2].close()
                self.control.stopping = True
