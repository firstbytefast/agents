"""HTTP/3 WebTransport on the SDK's native lsquic transport.

The first client bidirectional stream carries control messages. QUIC datagrams
carry audio. All I/O runs on the native lsquic event loop via
``clutchcall.webtransport`` (no aioquic).
"""

from __future__ import annotations

import asyncio
import contextlib
from typing import AsyncIterator

from . import wire
from .connection import MediaConnection
from .transport import WebTransportConfig


class SessionRejected(Exception):
    """The engine understood the CONNECT and refused it."""

    def __init__(self, status: str, reason: str, endpoint: str) -> None:
        self.status = status
        self.reason = reason
        self.endpoint = endpoint
        detail = f" ({reason})" if reason else ""
        super().__init__(
            f"engine refused the media session: HTTP {status}{detail} at {endpoint}. "
            "Check app_key against the console registry. Not retrying."
        )


@contextlib.asynccontextmanager
async def media_connection(
    cfg: WebTransportConfig,
    *,
    host: str,
    port: int = 443,
    verify: bool = True,
    ca_file: str | None = None,
) -> AsyncIterator[MediaConnection]:
    """Open and authenticate a native lsquic WebTransport session to /media/<app_key>."""
    try:
        from clutchcall.webtransport import ConnectRejected, WebTransport
    except ImportError as exc:
        raise RuntimeError(
            "Install clutchcall-sdk with its native lsquic library "
            "(clutchcall.webtransport) to use the QUIC media transport."
        ) from exc

    control = None
    control_buffer = b""

    def receive_stream(stream: int, data: bytes) -> None:
        nonlocal control_buffer
        if stream != control:
            return
        control_buffer += data
        if len(control_buffer) > 1024 * 1024:
            raise ValueError("The media control buffer exceeds 1 MiB")
        messages, control_buffer = wire.decode_ctrl_stream(control_buffer)
        for message in messages:
            mc.on_control(message)

    def stream_closed(stream: int) -> None:
        if stream == control:
            client.close()

    def send_control(data: bytes) -> None:
        nonlocal control
        if control is None:
            control = client.open_bidi()
        client.send_stream(control, data)

    path = f"/media/{cfg.app_key}"
    client = WebTransport(
        host,
        port,
        path,
        verify=verify,
        ca_file=ca_file,
        on_stream=receive_stream,
        on_datagram=lambda data: mc.on_datagram(data),
        on_stream_closed=stream_closed,
    )
    mc = MediaConnection(
        cfg, send_datagram=client.send_datagram, send_stream=send_control
    )
    mc.closed_event = client.closed  # type: ignore[attr-defined]
    keepalive = None
    auth_task = None
    closed_task = None
    try:
        try:
            await client.wait_ready()
        except ConnectRejected as exc:
            raise SessionRejected(
                str(exc.status), exc.reason, f"{host}:{port}{path}"
            ) from exc
        auth_task = asyncio.create_task(mc.authenticate())
        closed_task = asyncio.create_task(client.closed.wait())
        done, _ = await asyncio.wait(
            (auth_task, closed_task), return_when=asyncio.FIRST_COMPLETED
        )
        if auth_task in done:
            await auth_task
        else:
            raise ConnectionError("WebTransport closed during authentication") from client.error
        if client.closed.is_set():
            raise ConnectionError("WebTransport closed after authentication") from client.error

        async def ping() -> None:
            while not client.closed.is_set():
                await asyncio.sleep(20)
                try:
                    mc.ping()
                except Exception:
                    client.close()
                    return

        keepalive = asyncio.create_task(ping())
        yield mc
    finally:
        tasks = [t for t in (keepalive, auth_task, closed_task) if t is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        client.close()
