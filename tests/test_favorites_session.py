import asyncio
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import httpx

import tikpull.favorites as favorites_cli
from tikpull.favorites import _write_cookie_file
from tikpull.models import DownloadResult
from tikpull.web import favorites_session


def test_browser_session_downloads_links_with_temporary_cookies(tmp_path, monkeypatch):
    url = "https://www.tiktok.com/@creator/video/123"
    output_path = tmp_path / "creator_123.mp4"
    context = FakeBrowserContext()
    cookies_paths = []

    class FakeChromium:
        def launch_persistent_context(self, *_args, **_kwargs):
            return context

    class FakePlaywrightManager:
        def __enter__(self):
            return SimpleNamespace(chromium=FakeChromium())

        def __exit__(self, *_args):
            return None

    playwright_module = ModuleType("playwright")
    sync_api_module = ModuleType("playwright.sync_api")
    sync_api_module.sync_playwright = FakePlaywrightManager
    monkeypatch.setitem(sys.modules, "playwright", playwright_module)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", sync_api_module)
    monkeypatch.setattr(favorites_session, "_configure_bundled_browser", lambda: None)
    monkeypatch.setattr(
        favorites_session,
        "DEFAULT_CONFIG_PATH",
        tmp_path / "config" / "config.toml",
    )
    monkeypatch.setattr(favorites_cli, "_collect_video_urls", lambda _page: [url])
    monkeypatch.setattr(favorites_session, "load_config", lambda: {})
    monkeypatch.setattr(favorites_session, "get_output_dir", lambda _config: tmp_path)

    def write_cookies(path: Path, cookies: list[dict]) -> None:
        cookies_paths.append(path)
        _write_cookie_file(path, cookies)

    def download(request):
        assert request.cookies_file is not None
        assert request.cookies_file.is_file()
        return DownloadResult(url=url, success=True, output_path=output_path)

    monkeypatch.setattr(favorites_cli, "_write_cookie_file", write_cookies)
    monkeypatch.setattr(favorites_session, "download_video", download)

    session = favorites_session._BrowserSession()
    session.proceed.set()
    favorites_session._run_browser_session(session)

    events = [session.events.get_nowait() for _ in range(4)]
    assert [event["type"] for event in events] == ["start", "progress", "result", "done"]
    assert events[2]["success"] is True
    assert events[2]["output_path"] == str(output_path)
    assert session.ready.is_set()
    assert context.closed is True
    assert len(cookies_paths) == 1
    assert not cookies_paths[0].exists()


def test_configure_bundled_browser_uses_packaged_browser_directory(tmp_path, monkeypatch):
    executable = tmp_path / "tikpull.app" / "Contents" / "MacOS" / "tikpull"
    browser_dir = tmp_path / "tikpull.app" / "Contents" / "Resources" / "playwright-browsers"
    browser_dir.mkdir(parents=True)
    monkeypatch.setattr(favorites_session.sys, "frozen", True, raising=False)
    monkeypatch.setattr(favorites_session.sys, "platform", "darwin")
    monkeypatch.setattr(favorites_session.sys, "executable", str(executable))
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", "")

    favorites_session._configure_bundled_browser()

    assert favorites_session.os.environ["PLAYWRIGHT_BROWSERS_PATH"] == str(browser_dir)


def test_favorites_routes_start_download_and_cancel(monkeypatch):
    from fastapi import FastAPI

    from tikpull.web import routes

    session = object()
    calls = []

    async def start():
        calls.append("start")

    def begin():
        calls.append("download")
        return session

    def cancel():
        calls.append("cancel")

    async def stream(active_session):
        assert active_session is session
        yield 'data: {"type":"done"}\n\n'

    monkeypatch.setattr(routes, "start_browser_session", start)
    monkeypatch.setattr(routes, "begin_download", begin)
    monkeypatch.setattr(routes, "cancel_session", cancel)
    monkeypatch.setattr(routes, "stream_session", stream)
    app = FastAPI()
    app.include_router(routes.router, prefix="/api")

    async def exercise_routes():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            start_response = await client.post("/api/favorites/start")
            download_response = await client.post("/api/favorites/download")
            cancel_response = await client.post("/api/favorites/cancel")

        assert start_response.json() == {"status": "ready"}
        assert download_response.text == 'data: {"type":"done"}\n\n'
        assert cancel_response.json() == {"status": "cancelling"}

    asyncio.run(exercise_routes())

    assert calls == ["start", "download", "cancel"]


class FakePage:
    url = "https://www.tiktok.com/"

    def goto(self, *_args, **_kwargs):
        pass


class FakeBrowserContext:
    def __init__(self):
        self.pages = [FakePage()]
        self.closed = False

    def cookies(self):
        return [{"domain": ".tiktok.com", "name": "sessionid", "value": "local"}]

    def close(self):
        self.closed = True
