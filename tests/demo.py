"""Run only the bundled fictional example with a local HTTP transport."""
import asyncio

from dmwork.__main__ import ROOT, execute
from tests.fake_api import FakeAPI
from tests.test_pipeline import arguments


async def demo():
    args = arguments(ROOT / "output" / "offline-example")
    async with FakeAPI().client() as client:
        await execute(args, client=client, fixture=True)


if __name__ == "__main__":
    asyncio.run(demo())
