"""``python -m agent_state.migrate``: brings the database of ``AGENT_STATE_URL`` up to date."""

from __future__ import annotations

import asyncio
import os

from agent_state.store import make_engine, upgrade


async def main() -> None:
    engine = make_engine(os.environ["AGENT_STATE_URL"])
    try:
        await upgrade(engine)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
