"""Cross-platform IPC transport between the approval broker and the Cursor hook.

The bridge runs a small request/response server that the
``beforeShellExecution`` / ``beforeMCPExecution`` / ``preToolUse`` hook
(`bridge_approve.py`) connects to for every gated action.

Transport is chosen per platform and is fully described by an *endpoint*
string that the bridge passes to the hook via the ``FEISHU_BRIDGE_SOCK``
environment variable:

  * Unix:    a bare filesystem path, e.g. ``/run/user/1000/feishu_cursor_bridge.sock``
             (an ``AF_UNIX`` stream socket).
  * Windows: ``tcp://127.0.0.1:<port>`` (an ``AF_INET`` loopback socket), because
             ``AF_UNIX`` support on Windows is unreliable across versions and is
             not supported by :class:`socketserver.UnixStreamServer`.

Keeping the transport behind an endpoint string means the hook never needs to
know the platform: it just looks at the scheme. The broker resolves an
ephemeral TCP port at start time and exposes the concrete endpoint via
:attr:`resolved` so the agent runner can hand it to the hook.
"""
from __future__ import annotations

import os
import socket
import socketserver
from typing import Tuple, Type

IS_WINDOWS = os.name == "nt"

TCP_SCHEME = "tcp://"
# Loopback host used for the Windows (and any TCP) transport.
LOOPBACK = "127.0.0.1"


def is_tcp_endpoint(endpoint: str) -> bool:
    return bool(endpoint) and endpoint.startswith(TCP_SCHEME)


def parse_endpoint(endpoint: str):
    """Return ``("tcp", (host, port))`` or ``("unix", path)``."""
    if is_tcp_endpoint(endpoint):
        hostport = endpoint[len(TCP_SCHEME):]
        host, _, port = hostport.rpartition(":")
        return "tcp", (host or LOOPBACK, int(port or "0"))
    return "unix", endpoint


def default_endpoint() -> str:
    """Default endpoint when the user has not set ``BRIDGE_SOCK``.

    On Windows we bind to an ephemeral loopback port (resolved at start time).
    On Unix we use a stable filesystem path under the runtime/temp dir.
    """
    if IS_WINDOWS:
        return f"{TCP_SCHEME}{LOOPBACK}:0"
    base = os.environ.get("XDG_RUNTIME_DIR") or "/tmp"
    return os.path.join(base, "feishu_cursor_bridge.sock")


def make_server(endpoint: str, handler_cls: Type[socketserver.BaseRequestHandler]) -> Tuple[socketserver.BaseServer, str]:
    """Create (but do not start) a stream server for ``endpoint``.

    Returns ``(server, resolved_endpoint)`` where ``resolved_endpoint`` is the
    concrete endpoint string to advertise to the hook (e.g. with the real TCP
    port filled in). The caller is responsible for ``serve_forever``.
    """
    scheme, addr = parse_endpoint(endpoint)
    if scheme == "tcp":
        host, port = addr

        class _TCPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
            daemon_threads = True
            allow_reuse_address = True

        server = _TCPServer((host, port), handler_cls)
        real_host, real_port = server.server_address[:2]
        resolved = f"{TCP_SCHEME}{real_host}:{real_port}"
        return server, resolved

    # Unix domain socket.
    path = addr
    if os.path.exists(path):
        try:
            os.unlink(path)
        except OSError:
            pass
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)

    class _UnixServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
        daemon_threads = True
        allow_reuse_address = True

    server = _UnixServer(path, handler_cls)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return server, path


def cleanup_endpoint(endpoint: str) -> None:
    """Remove any on-disk artifact for ``endpoint`` (Unix socket file)."""
    scheme, addr = parse_endpoint(endpoint)
    if scheme == "unix" and addr and os.path.exists(addr):
        try:
            os.unlink(addr)
        except OSError:
            pass


def connect(endpoint: str, timeout: float) -> socket.socket:
    """Open a client connection to ``endpoint`` (used by the hook).

    Kept dependency-free so it can be inlined into the standalone hook script.
    """
    scheme, addr = parse_endpoint(endpoint)
    if scheme == "tcp":
        host, port = addr
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(timeout)
        s.connect((host, port))
        return s
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)  # type: ignore[attr-defined]
    s.settimeout(timeout)
    s.connect(addr)
    return s
