"""Short-lived private copies used by local commands and verification."""
import asyncio
from contextlib import asynccontextmanager
import logging
from tempfile import TemporaryDirectory


@asynccontextmanager
async def scratch_directory(prefix):
    directory = TemporaryDirectory(prefix=prefix)
    try:
        yield directory.name
    finally:
        # A Windows process may retain a directory handle briefly after exit.
        # Never rerun the command or replace a publication/conflict result
        # with a sharing violation from deleting its disposable copy.
        for delay in (0, .05, .1, .2, .4, .8, 1.6):
            if delay:
                await asyncio.sleep(delay)
            try:
                await asyncio.to_thread(directory.cleanup)
                break
            except OSError as exc:
                if getattr(exc, "winerror", None) not in {5, 32, 33, 145}:
                    raise
        else:
            logging.getLogger(__name__).warning("Temporary directory still locked: %s", directory.name)
