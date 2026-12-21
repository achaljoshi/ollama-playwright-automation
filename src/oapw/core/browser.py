"""Async Playwright browser wrapper with context management and tracing support."""

from __future__ import annotations

import hashlib
import os
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from playwright.async_api import (
    Browser,
    BrowserContext,
    Page,
    Playwright,
    async_playwright,
)

from oapw.core.config import get_config


class BrowserManager:
    """Owns the Playwright process and browser instance for the test session."""

    def __init__(self) -> None:
        self._playwright: Playwright | None = None
        self._browser: Browser | None = None

    async def start(self, headless: bool | None = None) -> None:
        cfg = get_config()
        self._playwright = await async_playwright().start()
        try:
            launcher = getattr(self._playwright, cfg.browser_type)
            launch_args: list[str] = []
            if os.environ.get("OAPW_FAKE_MEDIA") == "1" and cfg.browser_type == "chromium":
                # Synthetic camera/mic so flows that require a photo capture can
                # run headless (worker onboarding photo + ID image steps).
                launch_args += [
                    "--use-fake-device-for-media-stream",
                    "--use-fake-ui-for-media-stream",
                ]
                _vf = os.environ.get("OAPW_FAKE_VIDEO_FILE")
                if _vf:
                    # Feed a real face image as the fake camera so client-side
                    # face-detection checks (MediaPipe) can pass headless.
                    launch_args.append(f"--use-file-for-fake-video-capture={_vf}")
            self._browser = await launcher.launch(
                headless=cfg.browser_headless if headless is None else headless,
                slow_mo=cfg.browser_slow_mo,
                args=launch_args or None,
            )
        except Exception:
            # Launch failed: do not leak the Playwright driver process (#13).
            try:
                await self._playwright.stop()
            except Exception:
                pass
            self._playwright = None
            raise

    async def stop(self) -> None:
        # A failing close() must not strand the driver process (issue #13).
        try:
            if self._browser:
                await self._browser.close()
        except Exception:
            pass
        try:
            if self._playwright:
                await self._playwright.stop()
        except Exception:
            pass
        self._browser = None
        self._playwright = None

    @property
    def browser(self) -> Browser:
        if not self._browser:
            raise RuntimeError("BrowserManager not started — call await manager.start() first")
        return self._browser

    @asynccontextmanager
    async def new_context(
        self,
        trace: bool = False,
        trace_name: str = "trace",
        **options,
    ) -> AsyncGenerator[BrowserContext, None]:
        cfg = get_config()
        # Chromium does not read proxy env vars; behind an egress proxy every
        # navigation dies with ERR_TUNNEL_CONNECTION_FAILED unless the proxy
        # is passed explicitly. Mirror HTTPS_PROXY/HTTP_PROXY into the context.
        if "proxy" not in options:
            server = os.environ.get("OAPW_BROWSER_PROXY") or os.environ.get("HTTPS_PROXY") \
                or os.environ.get("HTTP_PROXY") or os.environ.get("https_proxy") \
                or os.environ.get("http_proxy")
            if server:
                options["proxy"] = {"server": server, "bypass": "127.0.0.1,localhost"}
        # Behind a TLS-intercepting egress proxy (SSL_CERT_FILE set for the
        # proxy CA), Chromium rejects the intercepted certificates; the test
        # browser must not fail navigation on the proxy's own CA.
        if "ignore_https_errors" not in options and os.environ.get("SSL_CERT_FILE"):
            options["ignore_https_errors"] = True
        # Issue #18: service workers bypass context routing — block them by
        # default in every context this manager creates.
        options.setdefault("service_workers", "block")
        context = await self.browser.new_context(
            viewport={"width": cfg.browser_viewport_width, "height": cfg.browser_viewport_height},
            **options,
        )
        if trace:
            await context.tracing.start(screenshots=True, snapshots=True, sources=True)
        try:
            yield context
        finally:
            if trace:
                cfg.ensure_dirs()
                trace_path = cfg.traces_dir / f"{trace_name}.zip"
                await context.tracing.stop(path=str(trace_path))
            await context.close()

    @asynccontextmanager
    async def new_page(
        self,
        trace: bool = False,
        trace_name: str = "trace",
    ) -> AsyncGenerator[Page, None]:
        async with self.new_context(trace=trace, trace_name=trace_name) as context:
            page = await context.new_page()
            yield page


@asynccontextmanager
async def managed_browser(headless: bool | None = None) -> AsyncGenerator[BrowserManager, None]:
    """Convenience context manager — starts and stops the browser automatically."""
    manager = BrowserManager()
    await manager.start(headless=headless)
    try:
        yield manager
    finally:
        await manager.stop()


def page_signature(html: str) -> str:
    """Stable hash of the structural skeleton of a page (tags + ids/roles, no text)."""
    import re

    skeleton = re.sub(r">[^<]+<", "><", html)
    skeleton = re.sub(r'\s+', " ", skeleton)
    return hashlib.blake2b(skeleton.encode(), digest_size=16).hexdigest()


async def get_page_signature(page: Page) -> str:
    html = await page.content()
    return page_signature(html)
