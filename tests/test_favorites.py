from pathlib import Path

import pytest

from tikpull.favorites import (
    _collect_video_urls,
    _netscape_cookie_text,
    _normalize_video_url,
    _write_cookie_file,
)


def test_normalize_video_url_filters_unrelated_links():
    assert (
        _normalize_video_url(
            "/@creator/video/123?lang=en",
            "https://www.tiktok.com/@me/favorites",
        )
        == "https://www.tiktok.com/@creator/video/123"
    )
    assert (
        _normalize_video_url(
            "https://example.com/@creator/video/123",
            "https://www.tiktok.com/@me/favorites",
        )
        is None
    )
    assert (
        _normalize_video_url(
            "https://www.tiktok.com/@creator/photo/123",
            "https://www.tiktok.com/@me/favorites",
        )
        is None
    )


def test_collect_video_urls_scrolls_and_deduplicates():
    class Locator:
        def __init__(self, page):
            self.page = page

        def evaluate_all(self, _script):
            return self.page.batches[min(self.page.reads, len(self.page.batches) - 1)]

    class Page:
        url = "https://www.tiktok.com/@me/favorites"

        def __init__(self):
            self.batches = [
                [],
                ["https://www.tiktok.com/@creator/video/1"],
                [
                    "https://www.tiktok.com/@creator/video/1",
                    "https://www.tiktok.com/@creator/video/2",
                ],
                [
                    "https://www.tiktok.com/@creator/video/1",
                    "https://www.tiktok.com/@creator/video/2",
                ],
            ]
            self.reads = 0

        def locator(self, _selector):
            self.reads += 1
            return Locator(self)

        def evaluate(self, _script):
            pass

        def wait_for_timeout(self, _milliseconds):
            pass

    assert _collect_video_urls(Page(), idle_scrolls=2) == [
        "https://www.tiktok.com/@creator/video/1",
        "https://www.tiktok.com/@creator/video/2",
    ]


def test_netscape_cookie_text_keeps_only_tiktok_cookies():
    text = _netscape_cookie_text(
        [
            {
                "domain": ".tiktok.com",
                "path": "/",
                "secure": True,
                "httpOnly": True,
                "expires": 2_000_000_000,
                "name": "session",
                "value": "secret",
            },
            {
                "domain": ".example.com",
                "name": "other",
                "value": "ignored",
            },
        ]
    )

    assert "#HttpOnly_.tiktok.com\tTRUE\t/\tTRUE\t2000000000\tsession\tsecret" in text
    assert "example.com" not in text


def test_write_cookie_file_requires_tiktok_session(tmp_path: Path):
    with pytest.raises(RuntimeError, match="No TikTok login cookies"):
        _write_cookie_file(tmp_path / "cookies.txt", [])
