import pytest
import pytest_asyncio

from fake_pbs import FakePbs


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    yield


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
