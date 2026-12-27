"""Persistent Chrome DevTools Protocol (CDP) session manager for fast live browser reuse."""

from __future__ import annotations

import asyncio
import os
import subprocess
from pathlib import Path
from typing import Any

import httpx

from paradox.config import DATA_DIR
from paradox.research.browser import find_chrome_executable

CDP_PROFILE_DIR = DATA_DIR / "chrome_cdp_profile"


class ChromeCDPManager:
    """Attaches to a running Chrome CDP port (9222) or launches a persistent CDP Chrome instance."""

    def __init__(self, *, port: int | None = None, profile_dir: Path = CDP_PROFILE_DIR) -> None:
        self.port = int(port or os.environ.get("PARADOX_CDP_PORT", "9222"))
        self.profile_dir = Path(profile_dir)
        self._pw: Any = None
        self._browser: Any = None
        self._context: Any = None

    @property
    def cdp_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    async def is_cdp_reachable(self) -> bool:
        try:
            async with httpx.AsyncClient(timeout=1.0) as client:
                r = await client.get(f"{self.cdp_url}/json/version")
                return r.status_code == 200
        except Exception:
            return False

    async def ensure_connected(self, *, launch_if_needed: bool = False) -> tuple[bool, str]:
        if self._browser is not None and self._context is not None:
            return True, self.cdp_url

        reachable = await self.is_cdp_reachable()
        if not reachable and launch_if_needed:
            chrome = find_chrome_executable()
            if not chrome:
                return False, "Google Chrome executable not found."
            self.profile_dir.mkdir(parents=True, exist_ok=True)
            subprocess.Popen(
                [
                    chrome,
                    f"--remote-debugging-port={self.port}",
                    f"--user-data-dir={self.profile_dir}",
                    "--no-first-run",
                    "--no-default-browser-check",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            for _ in range(15):
                await asyncio.sleep(0.3)
                if await self.is_cdp_reachable():
                    reachable = True
                    break

        if not reachable:
            return False, f"Chrome CDP not listening on {self.cdp_url}."

        from playwright.async_api import async_playwright

        self._pw = await async_playwright().start()
        self._browser = await self._pw.chromium.connect_over_cdp(self.cdp_url)
        contexts = self._browser.contexts
        self._context = contexts[0] if contexts else await self._browser.new_context()
        return True, self.cdp_url

    async def get_page(self) -> Any:
        ok, err = await self.ensure_connected(launch_if_needed=False)
        if not ok or self._context is None:
            raise RuntimeError(err)
        return await self._context.new_page()

    async def close(self) -> None:
        self._context = None
        if self._browser is not None:
            try:
                await self._browser.close()
            except Exception:
                pass
            self._browser = None
        if self._pw is not None:
            try:
                await self._pw.stop()
            except Exception:
                pass
            self._pw = None
