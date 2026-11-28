"""Interactive TikTok Favorites browser sessions for the web and desktop UI."""

import asyncio
import json
import os
import queue
import sys
import tempfile
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from tikpull.config import DEFAULT_CONFIG_PATH, get_output_dir, load_config
from tikpull.downloader import download_video
from tikpull.models import DownloadRequest

from .database import record_download

_SESSION_WAIT_SECONDS = 15 * 60
_BROWSER_START_TIMEOUT_SECONDS = 45
_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="tikpull-favorites")
_session_lock = threading.Lock()


class FavoritesSessionBusy(RuntimeError):
    """Raised when another TikTok Favorites browser session is active."""


class FavoritesBrowserError(RuntimeError):
    """Raised when TikTok's browser session cannot be started or used."""


@dataclass
class _BrowserSession:
    ready: threading.Event = field(default_factory=threading.Event)
    proceed: threading.Event = field(default_factory=threading.Event)
    cancel: threading.Event = field(default_factory=threading.Event)
    events: queue.Queue[dict] = field(default_factory=queue.Queue)
    future: Future[None] | None = None


_active_session: _BrowserSession | None = None


def _configure_bundled_browser() -> None:
    if not getattr(sys, "frozen", False):
        return

    executable = Path(sys.executable).resolve()
    if sys.platform == "darwin":
        browser_dir = executable.parent.parent / "Resources" / "playwright-browsers"
    else:
        browser_dir = executable.parent / "playwright-browsers"
    if not browser_dir.is_dir():
        raise FavoritesBrowserError("The bundled Chromium browser files are missing.")
    os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(browser_dir)


def _run_browser_session(session: _BrowserSession) -> None:
    context = None
    try:
        from playwright.sync_api import sync_playwright

        from tikpull.favorites import _collect_video_urls, _write_cookie_file

        _configure_bundled_browser()
        profile_dir = DEFAULT_CONFIG_PATH.parent / "tiktok-browser-profile"
        profile_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(profile_dir, 0o700)

        with sync_playwright() as playwright:
            context = playwright.chromium.launch_persistent_context(
                str(profile_dir),
                headless=False,
            )
            page = context.pages[0] if context.pages else context.new_page()
            page.goto("https://www.tiktok.com/", wait_until="domcontentloaded", timeout=30_000)
            session.ready.set()

            deadline = time.monotonic() + _SESSION_WAIT_SECONDS
            while not session.proceed.wait(0.5):
                if session.cancel.is_set():
                    session.events.put({"type": "cancelled"})
                    return
                if time.monotonic() >= deadline:
                    session.events.put(
                        {
                            "type": "error",
                            "message": "TikTok session timed out. Start again to reconnect.",
                        }
                    )
                    return

            urls = _collect_video_urls(page)
            if not urls:
                session.events.put(
                    {
                        "type": "error",
                        "message": (
                            "No video links found. Open your TikTok Favorites page and retry."
                        ),
                    }
                )
                return

            config = load_config()
            output_dir = get_output_dir(config)
            with tempfile.TemporaryDirectory(prefix="tikpull-tiktok-") as temp_dir:
                cookies_file = Path(temp_dir) / "cookies.txt"
                _write_cookie_file(cookies_file, context.cookies())
                context.close()
                context = None

                session.events.put({"type": "start", "total": len(urls)})
                for idx, url in enumerate(urls, start=1):
                    if session.cancel.is_set():
                        session.events.put({"type": "cancelled"})
                        return

                    session.events.put({"type": "progress", "idx": idx, "url": url})
                    result = download_video(
                        DownloadRequest(
                            url=url,
                            output_dir=output_dir,
                            cookies_file=cookies_file,
                        )
                    )
                    session.events.put(
                        {
                            "type": "result",
                            "idx": idx,
                            "url": result.url,
                            "success": result.success,
                            "output_path": str(result.output_path) if result.output_path else None,
                            "error": result.error,
                            "already_downloaded": False,
                        }
                    )

            session.events.put({"type": "done"})
    finally:
        if context is not None:
            context.close()


def _clear_session(session: _BrowserSession) -> None:
    global _active_session
    with _session_lock:
        if _active_session is session:
            _active_session = None


def _signal_failed_startup(session: _BrowserSession, future: Future[None]) -> None:
    if future.exception() is not None:
        session.ready.set()


def _format_browser_error(exc: BaseException) -> str:
    if isinstance(exc, ModuleNotFoundError) and exc.name == "playwright":
        return (
            "Browser support is not installed. Install tikpull with the browser extra "
            '(`pip install "tikpull[browser]"`) and Chromium.'
        )
    if "Executable doesn't exist" in str(exc):
        return "Chromium is not installed. Run `python -m playwright install chromium`."
    return f"Could not open TikTok: {exc}"


async def start_browser_session() -> None:
    global _active_session
    with _session_lock:
        if _active_session and _active_session.future and not _active_session.future.done():
            raise FavoritesSessionBusy("A TikTok Favorites session is already active.")

        session = _BrowserSession()
        session.future = _executor.submit(_run_browser_session, session)
        session.future.add_done_callback(lambda future: _signal_failed_startup(session, future))
        _active_session = session

    ready = await asyncio.to_thread(session.ready.wait, _BROWSER_START_TIMEOUT_SECONDS)
    if not ready:
        session.cancel.set()
        if session.future.done():
            error = session.future.exception()
            _clear_session(session)
            if error is not None:
                raise FavoritesBrowserError(_format_browser_error(error)) from error
        raise FavoritesBrowserError("Timed out while opening the TikTok browser.")

    if session.future.done():
        error = session.future.exception()
        if error is not None:
            _clear_session(session)
            raise FavoritesBrowserError(_format_browser_error(error)) from error


def begin_download() -> _BrowserSession:
    global _active_session
    with _session_lock:
        session = _active_session
        if session is None:
            raise FavoritesSessionBusy("Connect to TikTok before downloading Favorites.")
        if session.future and session.future.done():
            error = session.future.exception()
            if error is not None:
                if _active_session is session:
                    _active_session = None
                raise FavoritesBrowserError(_format_browser_error(error)) from error
            raise FavoritesSessionBusy("The TikTok browser session has ended. Connect again.")
        if session.proceed.is_set():
            raise FavoritesSessionBusy("TikTok Favorites are already being downloaded.")
        session.proceed.set()
        return session


def cancel_session() -> None:
    with _session_lock:
        session = _active_session
        if session is None or (session.future and session.future.done()):
            raise FavoritesSessionBusy("There is no active TikTok Favorites session.")
        session.cancel.set()
        session.proceed.set()


async def stream_session(session: _BrowserSession):
    try:
        while True:
            try:
                event = await asyncio.to_thread(session.events.get, True, 0.5)
            except queue.Empty:
                if session.future and session.future.done():
                    error = session.future.exception()
                    if error is not None:
                        event = {"type": "error", "message": _format_browser_error(error)}
                    else:
                        break
                else:
                    continue

            if event["type"] == "result":
                await record_download(
                    event["url"],
                    status="success" if event["success"] else "error",
                    output_path=event["output_path"],
                    error=event["error"],
                )

            yield f"data: {json.dumps(event)}\n\n"
            if event["type"] in {"done", "cancelled"}:
                if session.future:
                    await asyncio.wrap_future(session.future)
                break
            if event["type"] == "error":
                break
    finally:
        if session.future and not session.future.done():
            session.cancel.set()
        else:
            _clear_session(session)
