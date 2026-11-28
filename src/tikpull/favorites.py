"""Download videos linked from the signed-in user's TikTok favorites page."""

import argparse
import os
import re
import sys
import tempfile
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlunsplit

from rich.console import Console
from rich.progress import Progress, SpinnerColumn, TextColumn
from rich.table import Table

from .config import DEFAULT_CONFIG_PATH, get_output_dir, load_config
from .downloader import download_video
from .models import DownloadRequest, DownloadResult

console = Console()
_VIDEO_PATH = re.compile(r"/@[^/]+/video/\d+/?$")
_MAX_SCROLLS = 200
_IDLE_SCROLLS = 4


def _normalize_video_url(href: str, page_url: str) -> str | None:
    """Return a canonical TikTok video URL, or None for unrelated links."""
    parsed = urlsplit(urljoin(page_url, href))
    host = (parsed.hostname or "").lower()
    if not (host == "tiktok.com" or host.endswith(".tiktok.com")):
        return None
    if not _VIDEO_PATH.fullmatch(parsed.path):
        return None
    return urlunsplit(("https", "www.tiktok.com", parsed.path.rstrip("/"), "", ""))


def _collect_video_urls(page, *, idle_scrolls: int = _IDLE_SCROLLS) -> list[str]:
    """Collect video links while scrolling to load more entries on the page."""
    urls: dict[str, None] = {}
    idle_count = 0

    for _ in range(_MAX_SCROLLS):
        hrefs = page.locator('a[href*="/video/"]').evaluate_all(
            "(links) => links.map((link) => link.href)"
        )
        previous_count = len(urls)
        for href in hrefs:
            url = _normalize_video_url(href, page.url)
            if url:
                urls.setdefault(url, None)

        idle_count = idle_count + 1 if len(urls) == previous_count else 0
        if idle_count >= idle_scrolls:
            break

        page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        page.wait_for_timeout(800)

    return list(urls)


def _netscape_cookie_text(cookies: list[dict]) -> str:
    """Serialize TikTok cookies in the Netscape format used by yt-dlp."""
    lines = ["# Netscape HTTP Cookie File"]
    for cookie in cookies:
        raw_domain = str(cookie.get("domain", ""))
        domain = raw_domain.lstrip(".").lower()
        if domain != "tiktok.com" and not domain.endswith(".tiktok.com"):
            continue

        cookie_domain = f"#HttpOnly_{raw_domain}" if cookie.get("httpOnly") else raw_domain
        expires = cookie.get("expires", 0)
        expiry = int(expires) if isinstance(expires, (int, float)) and expires > 0 else 0
        lines.append(
            "\t".join(
                (
                    cookie_domain,
                    "TRUE" if raw_domain.startswith(".") else "FALSE",
                    str(cookie.get("path", "/")),
                    "TRUE" if cookie.get("secure") else "FALSE",
                    str(expiry),
                    str(cookie.get("name", "")),
                    str(cookie.get("value", "")),
                )
            )
        )
    return "\n".join(lines) + "\n"


def _write_cookie_file(path: Path, cookies: list[dict]) -> None:
    """Write only TikTok cookies to a private, temporary Netscape cookie file."""
    text = _netscape_cookie_text(cookies)
    if text.count("\n") == 1:
        raise RuntimeError("No TikTok login cookies found. Sign in before opening Favorites.")
    path.write_text(text, encoding="utf-8")
    os.chmod(path, 0o600)


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="tikpull-favorites",
        description="Download videos from your TikTok Favorites page.",
    )
    parser.add_argument(
        "-o",
        "--output",
        default=None,
        metavar="DIR",
        help="Output directory (overrides the tikpull config file)",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = _parse_args(argv)
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise SystemExit(
            'This command requires the browser extra. Install it with '
            '`pip install "tikpull[browser]"` and run `playwright install chromium`.'
        ) from exc

    config = load_config()
    output_dir = get_output_dir(config, cli_override=args.output)
    profile_dir = DEFAULT_CONFIG_PATH.parent / "tiktok-browser-profile"
    profile_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(profile_dir, 0o700)

    with tempfile.TemporaryDirectory(prefix="tikpull-tiktok-") as temp_dir:
        cookies_file = Path(temp_dir) / "cookies.txt"
        with sync_playwright() as playwright:
            context = playwright.chromium.launch_persistent_context(
                str(profile_dir),
                headless=False,
            )
            try:
                page = context.pages[0] if context.pages else context.new_page()
                page.goto("https://www.tiktok.com/", wait_until="domcontentloaded")
                input(
                    "Connecte-toi à ton compte TikTok, ouvre ta page Favoris, "
                    "puis appuie sur Entrée ici..."
                )
                urls = _collect_video_urls(page)
                _write_cookie_file(cookies_file, context.cookies())
            finally:
                context.close()

        if not urls:
            console.print(
                "[yellow]Aucune vidéo trouvée. Vérifie que tu es bien sur ta page "
                "Favoris et réessaie.[/yellow]"
            )
            sys.exit(1)

        console.print(f"[dim]{len(urls)} vidéo(s) trouvée(s).[/dim]")
        console.print(f"[dim]Dossier de sortie : {output_dir}[/dim]")
        results: list[DownloadResult] = []
        with Progress(
            SpinnerColumn(),
            TextColumn("{task.description}"),
            console=console,
        ) as progress:
            for url in urls:
                task = progress.add_task(f"Téléchargement de {url[:60]}…", total=None)
                result = download_video(
                    DownloadRequest(
                        url=url,
                        output_dir=output_dir,
                        cookies_file=cookies_file,
                    )
                )
                results.append(result)
                progress.remove_task(task)

        table = Table(title="Résultats", show_lines=True)
        table.add_column("URL", style="cyan", max_width=50)
        table.add_column("Statut", justify="center")
        table.add_column("Fichier / erreur")
        for result in results:
            if result.success:
                table.add_row(result.url, "[green]✓[/green]", str(result.output_path))
            else:
                table.add_row(result.url, "[red]✗[/red]", result.error or "Erreur inconnue")
        console.print(table)
        sys.exit(1 if any(not result.success for result in results) else 0)
