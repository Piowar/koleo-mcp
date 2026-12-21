"""Jednorazowe logowanie do KOLEO w widocznym oknie: python login_cli.py"""
import asyncio

from browser import SESSION


async def main() -> None:
    print(await SESSION.login_start())
    while SESSION.login_status()["state"] == "waiting":
        await asyncio.sleep(2)
    await asyncio.sleep(1)
    print(SESSION.login_status())


if __name__ == "__main__":
    asyncio.run(main())
