import pytest
import pytest_asyncio

import pbs_client
from fake_pbs import FakePbs


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    yield


@pytest.fixture(autouse=True)
def quick_lock_retries(monkeypatch):
    """Waiting for a busy backup group is 5 s steps in real life; the tests do not wait that long."""
    monkeypatch.setattr(pbs_client, "LOCK_RETRY_DELAY", 0.05)


@pytest_asyncio.fixture
async def http(socket_enabled):
    import aiohttp

    session = aiohttp.ClientSession(connector=aiohttp.TCPConnector(resolver=aiohttp.ThreadedResolver()))
    yield session
    await session.close()


@pytest_asyncio.fixture
async def pbs(socket_enabled):
    server = FakePbs()
    await server.start()
    yield server
    await server.stop()
