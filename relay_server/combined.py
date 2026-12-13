"""Compose entry point. Both listeners share one event loop and one lifespan."""

import socket
from contextlib import ExitStack

import uvicorn

from backend import main as server
from backend.settings import settings
from relay_server import main as relay


def combined_app(relay_port):
    if not settings.relay_secret.strip():
        raise RuntimeError("Set RELAY_SECRET before starting the relay")
    server.app.state.relay = relay

    async def dispatch(scope, receive, send):
        # Select by the bound socket, never by a client-supplied Host header.
        if scope["type"] != "lifespan" and scope["server"][1] == relay_port:
            return await relay.app(scope, receive, send)
        return await server.app(scope, receive, send)

    return dispatch


def run():
    with ExitStack() as stack:
        listeners = [stack.enter_context(socket.create_server(("0.0.0.0", port)))
                     for port in (8000, 8787)]
        config = uvicorn.Config(combined_app(8787), lifespan="on", timeout_graceful_shutdown=5)
        uvicorn.Server(config).run(sockets=listeners)


if __name__ == "__main__":
    run()
