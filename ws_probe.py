#!/usr/bin/env python3
"""Diagnostic probe for the ~120s Deriv WebSocket closure (code 1006).

Runs several connection configurations against the public Deriv Options
WebSocket endpoint and reports the connection duration and close code for
each one. This is a throwaway diagnostic script, not part of the shipped
application.
"""

import asyncio
import json
import time

import websockets
from websockets.exceptions import ConnectionClosed

API_URL = "wss://api.derivws.com/trading/v1/options/ws/public"
RUN_SECONDS = 170  # long enough to observe a ~2-minute drop


async def run_probe(label, **connect_kwargs):
    """Open a connection, hold it open, and report how/when it dies."""
    print(f"\n=== PROBE: {label} ===")
    print(f"    connect kwargs: {connect_kwargs}")
    started = time.monotonic()
    last_recv = time.monotonic()
    try:
        async with websockets.connect(API_URL, **connect_kwargs) as ws:
            await ws.send(json.dumps({"active_symbols": "brief", "req_id": 99}))
            # Drain the initial response so the socket is not idle.
            try:
                await asyncio.wait_for(ws.recv(), timeout=10)
            except asyncio.TimeoutError:
                pass

            while time.monotonic() - started < RUN_SECONDS:
                try:
                    await asyncio.wait_for(ws.recv(), timeout=5)
                    last_recv = time.monotonic()
                except asyncio.TimeoutError:
                    # No inbound message for 5s. Send an API ping to keep
                    # the application-level session alive.
                    if time.monotonic() - started < RUN_SECONDS:
                        await ws.send(json.dumps({"ping": 1, "req_id": 100}))
                    continue
                except ConnectionClosed as error:
                    duration = time.monotonic() - started
                    print(f"    [CLOSED] duration={duration:.1f}s "
                          f"code={getattr(error, 'code', None)} "
                          f"reason={getattr(error, 'reason', None)!r}")
                    return duration, error

            duration = time.monotonic() - started
            print(f"    [SURVIVED] duration={duration:.1f}s "
                  f"(no closure observed within {RUN_SECONDS}s)")
            return duration, None
    except ConnectionClosed as error:
        duration = time.monotonic() - started
        print(f"    [CLOSED] duration={duration:.1f}s "
              f"code={getattr(error, 'code', None)} "
              f"reason={getattr(error, 'reason', None)!r}")
        return duration, error
    except Exception as error:  # noqa: BLE001
        duration = time.monotonic() - started
        print(f"    [ERROR] duration={duration:.1f}s {type(error).__name__}: {error}")
        return duration, error


async def main():
    # Baseline: mirrors the current d_bridge.py balance monitor.
    await run_probe(
        "baseline (ping_interval=20, ping_timeout=20, app ping 30s)",
        open_timeout=10,
        ping_interval=20,
        ping_timeout=20,
        close_timeout=10,
    )

    # Variant A: rely on the library keepalive only, no application pings.
    await run_probe(
        "variant A (ping_interval=15, ping_timeout=15, no app ping)",
        open_timeout=10,
        ping_interval=15,
        ping_timeout=15,
        close_timeout=10,
    )

    # Variant B: aggressive library keepalive.
    await run_probe(
        "variant B (ping_interval=10, ping_timeout=10, no app ping)",
        open_timeout=10,
        ping_interval=10,
        ping_timeout=10,
        close_timeout=10,
    )

    # Variant C: application-level ping every 10s, no library pings.
    async def variant_c():
        return await run_probe(
            "variant C (ping_interval=None, app ping every 10s)",
            open_timeout=10,
            ping_interval=None,
            ping_timeout=None,
            close_timeout=10,
        )

    await variant_c()


if __name__ == "__main__":
    asyncio.run(main())