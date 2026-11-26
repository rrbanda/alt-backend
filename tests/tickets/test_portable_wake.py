import asyncio
import errno
import socket
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from ops.portable import wake


async def test_wake_only_and_restart():
    with TemporaryDirectory(dir="/tmp") as d:
        path = Path(d) / "wake.sock"
        for _ in range(2):
            with wake.receiver(path) as listener:
                with pytest.raises(BlockingIOError), wake.receiver(path):
                    pytest.fail("second receiver started")
                with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sender:
                    for msg in (
                        b"",
                        b"WAKE",
                        b"WAKE\nx",
                        b"WAKE\n" + b"x" * 4096,
                        b'{"id":"fixture"}',
                    ):
                        try:
                            sender.sendto(msg, str(path))
                        except OSError as exc:
                            # Some Unix kernels reject large datagrams at send.
                            if exc.errno != errno.EMSGSIZE:
                                raise
                        with pytest.raises(asyncio.TimeoutError):
                            await asyncio.wait_for(wake.wait(listener), 0.025)
                wake.pulse(path)
                await asyncio.wait_for(wake.wait(listener), 1)
            assert not path.exists()
