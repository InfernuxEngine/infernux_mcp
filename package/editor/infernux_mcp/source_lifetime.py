"""Watch the service's current Python source and its editor owner, when present."""

import asyncio
from concurrent.futures import Future
import os
from pathlib import Path
import sys
from threading import Thread

from watchfiles import awatch


def source_roots():
    import infernux_automation
    return tuple(dict.fromkeys((Path(__file__).resolve().parent,
                                Path(infernux_automation.__file__).resolve().parent)))


async def _source_change(stopping):
    try:
        async for changes in awatch(*source_roots(), watch_filter=lambda _event, path: Path(path).suffix.casefold() == ".py",
                                   debounce=50, step=10, rust_timeout=250, force_polling=False):
            stopping.set()
            paths = ", ".join(sorted(path for _event, path in changes))
            print(f"Infernux MCP source changed: {paths}. Service stopped; restart to load current code.",
                  file=sys.stderr, flush=True)
            return
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        stopping.set()
        print(f"Infernux MCP source monitoring failed: {exc}. Service stopped; restart is required.",
              file=sys.stderr, flush=True)
        raise


def _watch_owner(fd):
    closed = Future()
    closed.set_running_or_notify_cancel()

    def wait_for_eof():
        try:
            os.read(fd, 1)
        except OSError as exc:
            closed.set_exception(exc)
        else:
            closed.set_result(None)

    # A source change can stop the service while the editor still owns the pipe.
    # Use an unbuffered read outside asyncio's executor so shutdown can finish.
    Thread(target=wait_for_eof, name="InfernuxMCPOwner", daemon=True).start()
    return asyncio.wrap_future(closed)


async def run_guarded(run, stopping, *, stop=None, owner_fd=None):
    """Route source changes and editor exit through transport shutdown."""
    watch = asyncio.create_task(_source_change(stopping))
    owner = _watch_owner(owner_fd) if owner_fd is not None else None
    # awatch installs its native filesystem listener before its first await.
    # Register it before the transport can accept a client or publish readiness.
    await asyncio.sleep(0)
    service = asyncio.create_task(run())
    tasks = (watch, service) if owner is None else (watch, service, owner)
    try:
        done, _pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        if watch in done or owner in done:
            stopping.set()
            if stop is None:
                service.cancel()
            else:
                stop()
            await asyncio.gather(service, return_exceptions=True)
            if watch in done:
                await watch
                return 1
            await owner
            return 0
        await service
        return 0
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
