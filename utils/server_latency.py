"""Shared TCP latency probe for the game endpoint shown on status cards."""
import asyncio
import socket
import time


PING_TIMEOUT = 1.2


async def tcp_latency(host: str, port: int, *, timeout: float = PING_TIMEOUT) -> float | None:
    """Measure TCP connection time in milliseconds, excluding DNS resolution."""
    if not host or host == "self" or not 1 <= port <= 65535:
        return None

    async def connect():
        infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
        if not infos:
            return None
        started = time.perf_counter()
        _, writer = await asyncio.open_connection(infos[0][4][0], port)
        try:
            return (time.perf_counter() - started) * 1000
        finally:
            writer.close()

    try:
        return await asyncio.wait_for(connect(), timeout)
    except (OSError, ValueError, asyncio.TimeoutError):
        return None
