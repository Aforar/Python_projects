"""Download images referenced by a web page using only the Python standard library."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import json
import math
import mimetypes
import os
import re
import shutil
import sys
import time
from email.message import Message
from html.parser import HTMLParser
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, unquote, urldefrag, urlencode, urljoin, urlparse, urlunparse
from urllib.request import Request, urlopen

_PROGRAM_DIR = Path(__file__).resolve().parent / "Program"
sys.pycache_prefix = str(_PROGRAM_DIR)
_LEGACY_PYCACHE = Path(__file__).resolve().parent / "__pycache__"
if _LEGACY_PYCACHE.is_dir():
    shutil.rmtree(_LEGACY_PYCACHE, ignore_errors=True)

USER_AGENT = "ImageScraperCLI/1.0 (+https://www.python.org/)"
IMAGE_EXTENSIONS = {
    ".avif", ".bmp", ".gif", ".ico", ".jpeg", ".jpg", ".png", ".svg",
    ".tif", ".tiff", ".webp",
}
IMAGE_CONTENT_TYPES = {
    "image/avif", "image/bmp", "image/gif", "image/jpeg", "image/png",
    "image/svg+xml", "image/tiff", "image/vnd.microsoft.icon", "image/webp",
}
VIDEO_EXTENSIONS = {".3gp", ".avi", ".m4v", ".mkv", ".mov", ".mp4", ".mpeg", ".mpg", ".ogv", ".webm"}
VIDEO_CONTENT_TYPES = {
    "video/3gpp", "video/mp2t", "video/mp4", "video/mpeg", "video/ogg",
    "video/quicktime", "video/webm", "video/x-msvideo", "video/x-matroska",
}
EXCLUDED_ASSET_TERMS = (
    ".image_scraper_manifest",
    ".avif",
    "diamond",
    "logofull",
    "logomobile",
    "logoshort",
    "hentailogoshort",
    "hentailogomobile",
    "hentailogofull",
    "dblogo",
    "db-logo",
    "db_logo",
    "purple-logo",
    "logo-db",
    "og-createhentai-en-us",
)
EXCLUDED_FILENAMES = {
    "hentailogoshort.webp",
    "hentailogomobile.webp",
    "hentailogofull.webp",
    "og-createhentai-en-us.webp",
}
CSS_URL_RE = re.compile(r"url\(\s*(['\"]?)(.*?)\1\s*\)", re.IGNORECASE)


class ImageLinkParser(HTMLParser):
    """Collect image URLs from common HTML image and lazy-loading attributes."""

    IMAGE_ATTRIBUTES = (
        "src", "data-src", "data-original", "data-lazy-src", "data-image",
        "data-url", "content",
    )

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.urls: list[str] = []
        self.video_urls: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._handle_tag(tag, attrs)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._handle_tag(tag, attrs)

    def _handle_tag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {key.lower(): value for key, value in attrs if value is not None}

        tag = tag.lower()
        if tag == "img":
            for attr in self.IMAGE_ATTRIBUTES:
                value = values.get(attr)
                if value:
                    self.urls.append(value.strip())
            for attr in ("srcset", "data-srcset"):
                value = values.get(attr)
                if value:
                    self.urls.extend(_parse_srcset(value))

        elif tag == "source":
            source_values = [values.get("src"), values.get("data-src")]
            source_values += _parse_srcset(values.get("srcset", ""))
            media_type = values.get("type", "").lower()
            if media_type.startswith("video/") or any(_looks_like_video(value or "") for value in source_values):
                self.video_urls.extend(value.strip() for value in source_values if value)
            else:
                self.urls.extend(value.strip() for value in source_values if value)

        elif tag == "video":
            for attr in ("src", "data-src"):
                value = values.get(attr)
                if value:
                    self.video_urls.append(value.strip())

        # Some galleries link directly to full-size images or video files.
        if tag == "a":
            href = values.get("href")
            if href and _looks_like_image(href):
                self.urls.append(href.strip())
            elif href and _looks_like_video(href):
                self.video_urls.append(href.strip())

        style = values.get("style", "")
        self.urls.extend(match.group(2).strip() for match in CSS_URL_RE.finditer(style))


def _parse_srcset(value: str) -> list[str]:
    candidates: list[str] = []
    for item in value.split(","):
        parts = item.strip().split()
        if parts:
            candidates.append(parts[0])
    return candidates


def _looks_like_image(value: str) -> bool:
    parsed = urlparse(value)
    path_extension = Path(parsed.path.lower()).suffix
    query_format = next(
        (item.lower() for key, item in parse_qsl(parsed.query) if key.lower() == "format"),
        "",
    )
    if query_format and not query_format.startswith("."):
        query_format = f".{query_format}"
    return path_extension in IMAGE_EXTENSIONS or query_format in IMAGE_EXTENSIONS


def _looks_like_gif(value: str) -> bool:
    parsed = urlparse(value)
    query_format = next(
        (item.lower() for key, item in parse_qsl(parsed.query) if key.lower() == "format"),
        "",
    )
    return Path(parsed.path.lower()).suffix == ".gif" or query_format == "gif"


def _looks_like_video(value: str) -> bool:
    return Path(urlparse(value).path.lower()).suffix in VIDEO_EXTENSIONS


def _is_excluded_asset(value: str) -> bool:
    normalized = unquote(value).lower()
    path = urlparse(normalized).path
    if Path(path).suffix == ".avif" or Path(path).name in EXCLUDED_FILENAMES:
        return True
    return any(term in normalized for term in EXCLUDED_ASSET_TERMS)


def _is_purple_db_logo(data: bytes, url: str) -> bool:
    """Detect small purple DB logo/watermark images so they are never saved."""
    lowered = unquote(url).lower()
    if any(token in lowered for token in ("dblogo", "db-logo", "db_logo", "hentailogo")):
        return True
    try:
        from io import BytesIO
        from PIL import Image
    except ImportError:
        return False
    try:
        with Image.open(BytesIO(data)) as img:
            width, height = img.size
            if width > 320 or height > 320:
                return False
            rgba = img.convert("RGBA")
            rgba.thumbnail((64, 64))
            pixels = list(rgba.get_flattened_data() if hasattr(rgba, "get_flattened_data") else rgba.getdata())
    except Exception:
        return False
    visible = [p for p in pixels if p[3] > 32]
    if not visible:
        return False
    purple = sum(
        1 for r, g, b, _ in visible
        if r > 60 and b > 90 and g < min(r, b) * 0.72 and abs(r - b) < 110
    )
    is_purple_dominant = (purple / len(visible)) >= 0.45
    if is_purple_dominant and ("logo" in lowered or "db" in Path(urlparse(lowered).path).stem):
        return True
    return False


def _cleanup_excluded_files(root: Path) -> int:
    """Remove unwanted .avif and known logo files recursively under root."""
    if not root.exists():
        return 0
    removed = 0
    for path in list(root.rglob("*")):
        if not path.is_file():
            continue
        if path.suffix.lower() == ".avif" or path.name.lower() in EXCLUDED_FILENAMES:
            try:
                path.unlink()
                removed += 1
            except OSError:
                pass
    return removed


def _validated_http_url(value: str) -> str:
    cleaned = re.sub(r"[\x00-\x1f\x7f]+", "", value).strip()
    parsed = urlparse(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("URL must start with http:// or https://")
    return cleaned


def _resolve_page_url(value: str, base_url: str | None = None) -> str:
    if value.startswith(("/", "?", "#")):
        if not base_url:
            raise ValueError("A base URL is required for a relative URL")
        return urljoin(_validated_http_url(base_url), value)
    return _validated_http_url(value)


def _expand_url_range(start_url: str, end_url: str) -> list[str]:
    start = urlparse(start_url)
    end = urlparse(end_url)
    if (start.scheme, start.netloc) != (end.scheme, end.netloc):
        raise ValueError("Range URLs must use the same scheme and website")

    start_tail = urlunparse(("", "", start.path, start.params, start.query, start.fragment))
    end_tail = urlunparse(("", "", end.path, end.params, end.query, end.fragment))
    start_matches = list(re.finditer(r"\d+", start_tail))
    end_matches = list(re.finditer(r"\d+", end_tail))
    matching_slots = []
    for start_match in start_matches:
        start_prefix = start_tail[:start_match.start()]
        start_suffix = start_tail[start_match.end():]
        for end_match in end_matches:
            if start_prefix == end_tail[:end_match.start()] and start_suffix == end_tail[end_match.end():]:
                matching_slots.append((start_match, end_match, start_prefix, start_suffix))
    changing_slots = [slot for slot in matching_slots if slot[0].group() != slot[1].group()]
    if len(changing_slots) == 1:
        start_match, end_match, start_prefix, start_suffix = changing_slots[0]
    elif not changing_slots and matching_slots:
        start_match, end_match, start_prefix, start_suffix = matching_slots[-1]
    elif not matching_slots:
        raise ValueError("Range URLs must share a pattern with one changing number; suffixes are allowed")
    else:
        raise ValueError("Range URLs contain more than one possible changing number")

    first = int(start_match.group())
    last = int(end_match.group())
    if last < first:
        raise ValueError("The ending number must be greater than or equal to the starting number")
    if last - first > 9999:
        raise ValueError("A URL range cannot contain more than 10,000 pages")

    start_digits = start_match.group()
    end_digits = end_match.group()
    width = len(start_digits) if len(start_digits) == len(end_digits) and start_digits.startswith("0") else 0
    urls = []
    for number in range(first, last + 1):
        expanded_tail = urlparse(f"{start_prefix}{str(number).zfill(width)}{start_suffix}")
        urls.append(start._replace(
            path=expanded_tail.path,
            params=expanded_tail.params,
            query=expanded_tail.query,
            fragment=expanded_tail.fragment,
        ).geturl())
    return urls


def _fetch(
    url: str,
    timeout: float,
    referer: str | None = None,
    retries: int = 3,
) -> tuple[bytes, str, str | None]:
    import http.client

    headers = {
        "User-Agent": USER_AGENT,
        # Prefer JPEG/PNG when a server supports content negotiation. Advertising
        # WebP here can make some sites return WebP even for a generic image URL.
        "Accept": "image/jpeg,image/png,image/gif,image/svg+xml,*/*;q=0.5",
    }
    if referer:
        headers["Referer"] = referer
    last_error: Exception | None = None
    for attempt in range(retries + 1):
        request = Request(url, headers=headers)
        try:
            with urlopen(request, timeout=timeout) as response:
                data = response.read()
                content_type = response.headers.get_content_type().lower()
                disposition = response.headers.get("Content-Disposition")
            return data, content_type, disposition
        except HTTPError as error:
            last_error = error
            if error.code not in {429, 500, 502, 503, 504} or attempt >= retries:
                raise
        except (URLError, TimeoutError, OSError, http.client.HTTPException) as error:
            last_error = error
            if attempt >= retries:
                raise
        time.sleep(min(8.0, 1.0 * (2 ** attempt)))
    assert last_error is not None
    raise last_error


def _filename_for(url: str, content_type: str, disposition: str | None) -> str:
    name = ""
    url_path = unquote(urlparse(url).path)
    # Many image hosts use Mongo-style ObjectIds as the stable image filename.
    # Keep that identifier even when Content-Disposition suggests a generic name.
    image_id = re.search(r"(?<![a-fA-F0-9])[a-fA-F0-9]{24}(?![a-fA-F0-9])", url_path)
    if image_id:
        name = image_id.group(0)
    if disposition:
        message = Message()
        message["content-disposition"] = disposition
        name = name or message.get_filename() or ""
    if not name:
        name = Path(url_path).name
    name = re.sub(r"[<>:\"/\\|?*\x00-\x1f]", "_", name).strip(" .")
    if not name:
        name = "image"

    extension = Path(name).suffix.lower()
    if extension not in IMAGE_EXTENSIONS:
        query_format = next(
            (item.lower() for key, item in parse_qsl(urlparse(url).query) if key.lower() == "format"),
            "",
        )
        guessed = (
            f".{query_format.lstrip('.')}"
            if f".{query_format.lstrip('.')}" in IMAGE_EXTENSIONS
            else mimetypes.guess_extension(content_type) or ".img"
        )
        if guessed == ".jpe":
            guessed = ".jpg"
        name = f"{Path(name).stem or 'image'}{guessed}"
    return name


def _rendered_page_assets(page_url: str, timeout: float, max_scrolls: int) -> tuple[list[str], list[str]]:
    """Read image and video URLs from the JavaScript-rendered page using Playwright."""
    try:
        from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
        from playwright.sync_api import sync_playwright
    except ImportError as error:
        raise RuntimeError(
            "Browser mode requires Playwright. Install it with:\n"
            "  python -m pip install -e \".[browser]\"\n"
            "  python -m playwright install chromium"
        ) from error

    timeout_ms = int(timeout * 1000)
    host = (urlparse(page_url).hostname or "").lower()
    is_x_page = host in {"x.com", "www.x.com", "twitter.com", "www.twitter.com"}
    with sync_playwright() as playwright:
        attached_to_brave = False
        if is_x_page:
            try:
                browser = playwright.chromium.connect_over_cdp("http://127.0.0.1:9222")
                if not browser.contexts:
                    raise RuntimeError("Brave's remote debugging endpoint has no browser context")
                context = browser.contexts[0]
                page = context.new_page()
                attached_to_brave = True
                print("Using your open Brave session for X.")
            except Exception:
                print(
                    "\nTo use your signed-in Brave session, open brave://inspect/#remote-debugging, "
                    "turn on 'Allow remote debugging for this browser instance', and approve "
                    "Brave's permission prompt. Only allow trusted local apps. Then check that "
                    "http://127.0.0.1:9222/json/version displays JSON."
                )
                try:
                    input("If you enabled Brave, press Enter to retry; otherwise press Enter to continue with a temporary browser: ")
                except EOFError:
                    pass
                try:
                    browser = playwright.chromium.connect_over_cdp("http://127.0.0.1:9222")
                    if not browser.contexts:
                        raise RuntimeError("Brave's remote debugging endpoint has no browser context")
                    context = browser.contexts[0]
                    page = context.new_page()
                    attached_to_brave = True
                    print("Using your open Brave session for X.")
                except Exception:
                    browser = playwright.chromium.launch(headless=False)
                    page = browser.new_page(viewport={"width": 1600, "height": 1200}, device_scale_factor=1)
                    print("Brave was not available on port 9222; using a temporary browser.")
        else:
            browser = playwright.chromium.launch(headless=True)
            page = browser.new_page(viewport={"width": 1600, "height": 1200}, device_scale_factor=1)
        page.set_default_timeout(timeout_ms)
        try:
            page.goto(page_url, wait_until="domcontentloaded", timeout=timeout_ms)
            try:
                page.wait_for_load_state("networkidle", timeout=min(timeout_ms, 8000))
            except PlaywrightTimeoutError:
                pass

            if is_x_page:
                print(
                    "\nThe X page is open in the browser. Sign in if needed, and make sure "
                    "the profile's Media tab is visible."
                )
                try:
                    input("Press Enter here when the Media tab is ready: ")
                except EOFError:
                    print("No terminal input is available; continuing without signing in.")
                if page.url.rstrip("/") != page_url.rstrip("/"):
                    page.goto(page_url, wait_until="domcontentloaded", timeout=timeout_ms)
                else:
                    page.reload(wait_until="domcontentloaded", timeout=timeout_ms)
                page.wait_for_timeout(1500)
                try:
                    page.wait_for_load_state("networkidle", timeout=min(timeout_ms, 5000))
                except PlaywrightTimeoutError:
                    pass

            # Walk through the whole feed and collect links at every position.
            # Some galleries append items gradually or virtualize older cards,
            # so collecting only once at the end misses many images.
            found: list[str] = []
            seen: set[str] = set()
            found_videos: list[str] = []
            seen_videos: set[str] = set()
            idle_at_bottom = 0
            scan_started = time.monotonic()
            for step in range(max_scrolls):
                current = page.evaluate("""() => {
              const found = [];
              const videos = [];
              const add = value => {
                if (typeof value === 'string' && value.trim()) found.push(value.trim());
              };
              const addVideo = value => {
                if (typeof value === 'string' && value.trim()) videos.push(value.trim());
              };
              const addSrcset = value => {
                if (!value) return;
                for (const item of value.split(',')) {
                  const candidate = item.trim().split(/\\s+/)[0];
                  add(candidate);
                }
              };
              for (const img of document.querySelectorAll('img')) {
                add(img.currentSrc);
                add(img.src);
                for (const attr of ['data-src', 'data-original', 'data-lazy-src', 'data-image', 'data-url'])
                  add(img.getAttribute(attr));
                for (const attr of img.attributes) {
                  if (attr.name.startsWith('data-') && /(src|url|image|file|original|full)/i.test(attr.name))
                    add(attr.value);
                }
                addSrcset(img.getAttribute('srcset'));
                addSrcset(img.getAttribute('data-srcset'));
                const link = img.closest('a');
                if (link && /\\.(avif|bmp|gif|ico|jpe?g|png|svg|tiff?|webp)(?:$|[?#])/i.test(link.href))
                  add(link.href);
              }
              for (const source of document.querySelectorAll('picture source, source[src], source[srcset]')) {
                add(source.src);
                add(source.getAttribute('src'));
                addSrcset(source.getAttribute('srcset'));
                addSrcset(source.getAttribute('data-srcset'));
              }
              for (const link of document.querySelectorAll('a[href]')) {
                if (link.querySelector('img') && /\\.(avif|bmp|gif|ico|jpe?g|png|svg|tiff?|webp)(?:$|[?#])/i.test(link.href))
                  add(link.href);
                if (/\\.(3gp|avi|m4v|mkv|mov|mp4|mpeg|mpg|ogv|webm)(?:$|[?#])/i.test(link.href))
                  addVideo(link.href);
              }
              for (const video of document.querySelectorAll('video')) {
                addVideo(video.currentSrc);
                addVideo(video.src);
                addVideo(video.getAttribute('data-src'));
                for (const source of video.querySelectorAll('source')) {
                  addVideo(source.src);
                  addVideo(source.getAttribute('src'));
                  addVideo(source.getAttribute('data-src'));
                }
              }
              for (const source of document.querySelectorAll('source[type^="video/"]')) {
                addVideo(source.src);
                addVideo(source.getAttribute('src'));
              }
              for (const element of document.querySelectorAll('*')) {
                const css = getComputedStyle(element).backgroundImage;
                for (const match of css.matchAll(/url\\([\\"']?(.*?)[\\"']?\\)/g)) add(match[1]);
              }
              return {urls: [...new Set(found)], videos: [...new Set(videos)], y: window.scrollY,
                height: document.documentElement.scrollHeight, viewport: window.innerHeight};
            }""")
                added = 0
                for value in current["urls"]:
                    if value not in seen:
                        seen.add(value)
                        found.append(value)
                        added += 1
                for value in current["videos"]:
                    if value not in seen_videos:
                        seen_videos.add(value)
                        found_videos.append(value)
                        added += 1

                at_bottom = current["y"] + current["viewport"] >= current["height"] - 4
                idle_at_bottom = idle_at_bottom + 1 if at_bottom and added == 0 else 0
                if idle_at_bottom >= 10:
                    break

                page.evaluate("window.scrollBy(0, Math.max(window.innerHeight * 0.8, 700))")
                page.wait_for_timeout(600)
                if (step + 1) % 20 == 0:
                    elapsed = time.monotonic() - scan_started
                    scroll_distance = max(current["viewport"] * 0.8, 700)
                    remaining_pixels = max(
                        0, current["height"] - (current["y"] + current["viewport"])
                    )
                    content_steps = math.ceil(remaining_pixels / scroll_distance)
                    idle_steps = max(0, 10 - idle_at_bottom)
                    remaining_steps = min(
                        max_scrolls - (step + 1), content_steps + idle_steps
                    )
                    eta = elapsed / (step + 1) * remaining_steps
                    print(
                        f"  Scanned {step + 1} scroll steps; found {len(found)} candidate URL(s); "
                        f"estimated page time left: {_format_duration(eta)}."
                    )

            # Capture the final viewport after the last scroll/load event.
            final_urls = page.evaluate("""() => Array.from(document.querySelectorAll('img'))
              .flatMap(img => [img.currentSrc, img.src, img.getAttribute('data-src'), img.getAttribute('data-original')])
              .filter(Boolean)""")
            for value in final_urls:
                if value not in seen:
                    seen.add(value)
                    found.append(value)
            final_videos = page.evaluate("""() => Array.from(document.querySelectorAll('video, video source, source[type^="video/"]'))
              .flatMap(node => [node.currentSrc, node.src, node.getAttribute('src'), node.getAttribute('data-src')])
              .filter(Boolean)""")
            for value in final_videos:
                if value not in seen_videos:
                    seen_videos.add(value)
                    found_videos.append(value)
            print(
                f"  Finished scanning after at most {min(step + 1, max_scrolls)} scroll steps; "
                f"page time left: {_format_duration(0)}."
            )
            return found, found_videos
        finally:
            if attached_to_brave:
                page.close()
            else:
                browser.close()


def _absolute_urls(page_url: str, raw_urls: list[str]) -> list[str]:
    unique_urls: list[str] = []
    seen: set[str] = set()
    for raw_url in raw_urls:
        if (
            not raw_url
            or raw_url.startswith(("data:", "blob:", "javascript:"))
            or _is_excluded_asset(raw_url)
        ):
            continue
        absolute = urldefrag(urljoin(page_url, raw_url.strip()))[0]
        parsed = urlparse(absolute)
        if parsed.scheme not in {"http", "https"} or absolute in seen:
            continue
        if (
            parsed.hostname
            and parsed.hostname.lower() == "pbs.twimg.com"
            and parsed.path.startswith("/media/")
        ):
            query_items = parse_qsl(parsed.query, keep_blank_values=True)
            query_items = [
                (key, "orig" if key.lower() == "name" and value.lower() in {"small", "medium", "large", "medium_large"} else value)
                for key, value in query_items
            ]
            absolute = urlunparse(parsed._replace(query=urlencode(query_items)))
        seen.add(absolute)
        unique_urls.append(absolute)
    return unique_urls


def _discover_assets(
    page_url: str,
    timeout: float,
    render: bool,
    max_scrolls: int,
) -> tuple[list[str], list[str]]:
    if render:
        print("Loading page in a browser so JavaScript and lazy media can appear...")
        raw_urls, raw_video_urls = _rendered_page_assets(page_url, timeout, max_scrolls)
    else:
        print(f"Fetching page: {page_url}")
        page_data, _, _ = _fetch(page_url, timeout)
        parser = ImageLinkParser()
        parser.feed(page_data.decode("utf-8", errors="replace"))
        raw_urls = parser.urls
        raw_video_urls = parser.video_urls

    return _absolute_urls(page_url, raw_urls), _absolute_urls(page_url, raw_video_urls)


def _page_output_folder(page_url: str, index: int) -> str:
    match = re.search(r"/chapter-(\d+)/?$", urlparse(page_url).path, re.IGNORECASE)
    return f"chapter-{match.group(1)}" if match else str(index)


def _discover_urls(page_url: str, timeout: float, render: bool, max_scrolls: int) -> list[str]:
    """Compatibility wrapper returning only image URLs."""
    return _discover_assets(page_url, timeout, render, max_scrolls)[0]


def _format_duration(seconds: float) -> str:
    seconds = max(0, int(seconds))
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


def _download_one(image_url: str, page_url: str, timeout: float):
    return _fetch(image_url, timeout, referer=page_url)


def _convert_chapters_to_pdfs(chapter_folders: list[Path], output_folder: Path) -> None:
    try:
        from PIL import Image
    except ImportError as error:
        raise RuntimeError(
            "Manga PDF conversion requires Pillow. Install it with: python -m pip install Pillow"
        ) from error

    def natural_key(path: Path):
        return tuple(
            (0, int(part)) if part.isdigit() else (1, part.casefold())
            for part in re.split(r"(\d+)", path.name)
        )

    def set_manifest_pdf_reference(chapter_folder: Path, old_names: set[str], new_reference: str) -> None:
        manifest = _read_manifest(chapter_folder)
        for image_url, record in list(manifest["urls"].items()):
            filename = record if isinstance(record, str) else record.get("filename") if isinstance(record, dict) else None
            if filename in old_names:
                updated = dict(record) if isinstance(record, dict) else {}
                updated["filename"] = new_reference
                manifest["urls"][image_url] = updated
        _write_manifest(chapter_folder, manifest)

    def pdf_versions(stem: str) -> list[tuple[int, Path]]:
        pattern = re.compile(rf"^{re.escape(stem)}(?:_(\d+))?\.pdf$", re.IGNORECASE)
        versions = []
        for path in output_folder.iterdir() if output_folder.is_dir() else ():
            match = pattern.fullmatch(path.name)
            if path.is_file() and match:
                versions.append((int(match.group(1) or 1), path))
        return sorted(versions, key=lambda item: item[0])

    converted = 0
    for chapter_folder in chapter_folders:
        chapter_name = chapter_folder.name
        chapter_match = re.fullmatch(r"chapter-(\d+(?:\.\d+)?(?:-[a-z0-9-]+)?)", chapter_name, re.IGNORECASE)
        chapter_number = chapter_match.group(1) if chapter_match else chapter_name
        pdf_stem = f"{output_folder.name}-{chapter_number}"
        pdf_path = output_folder / f"{pdf_stem}.pdf"
        nested_pdf = chapter_folder / f"{chapter_name}.pdf"
        if nested_pdf.is_file() and not pdf_versions(pdf_stem):
            output_folder.mkdir(parents=True, exist_ok=True)
            os.replace(nested_pdf, pdf_path)
            reference = os.path.relpath(pdf_path, chapter_folder).replace("\\", "/")
            set_manifest_pdf_reference(chapter_folder, {nested_pdf.name}, reference)

        old_named_pdf = output_folder / f"{chapter_name}.pdf"
        if old_named_pdf.is_file() and old_named_pdf != pdf_path and not pdf_versions(pdf_stem):
            os.replace(old_named_pdf, pdf_path)
            reference = os.path.relpath(pdf_path, chapter_folder).replace("\\", "/")
            set_manifest_pdf_reference(chapter_folder, {old_named_pdf.name, f"../{old_named_pdf.name}"}, reference)

        image_paths = sorted(
            (path for path in chapter_folder.iterdir() if path.is_file() and path.suffix.lower() in IMAGE_EXTENSIONS),
            key=natural_key,
        ) if chapter_folder.is_dir() else []
        if not image_paths:
            versions = pdf_versions(pdf_stem)
            if versions:
                print(f"Chapter PDF is already complete: {versions[-1][1].name}")
            else:
                print(f"No chapter images to convert in {chapter_name}.")
            try:
                chapter_folder.rmdir()
            except OSError:
                pass
            continue

        pages = []
        unreadable_images = []
        for image_path in image_paths:
            try:
                with Image.open(image_path) as source:
                    pages.append(source.convert("RGB"))
            except Exception as error:
                unreadable_images.append(f"{image_path.name}: {error}")
        if not pages or unreadable_images:
            for page in pages:
                page.close()
            print(
                f"Could not create a complete PDF for {chapter_name}; "
                "source images were kept. "
                + "; ".join(unreadable_images)
            )
            continue

        output_folder.mkdir(parents=True, exist_ok=True)
        versions = pdf_versions(pdf_stem)
        previous_pdf = versions[-1][1] if versions else None
        output_pdf = output_folder / f"{pdf_stem}.pdf"
        pending_pdf = chapter_folder / f".{pdf_stem}.pending.pdf"
        try:
            pages[0].save(
                pending_pdf,
                "PDF",
                save_all=True,
                append_images=pages[1:],
                quality=100,
                resolution=300,
            )
            if previous_pdf:
                try:
                    from pypdf import PdfWriter
                except ImportError as error:
                    raise RuntimeError(
                        "Updating a chapter PDF requires pypdf. Install it with: python -m pip install pypdf"
                    ) from error
                merged_pdf = chapter_folder / f".{pdf_stem}.merged.pdf"
                writer = PdfWriter()
                try:
                    writer.append(str(previous_pdf))
                    writer.append(str(pending_pdf))
                    with merged_pdf.open("wb") as output_stream:
                        writer.write(output_stream)
                finally:
                    writer.close()
                os.replace(merged_pdf, output_pdf)
                for _, old_ver_pdf in versions:
                    if old_ver_pdf != output_pdf and old_ver_pdf.exists():
                        try:
                            old_ver_pdf.unlink()
                        except OSError:
                            pass
                pending_pdf.unlink()
                print(f"Updated PDF: {output_pdf.name} (includes previous pages and {len(pages)} new page(s))")
            else:
                os.replace(pending_pdf, output_pdf)
                print(f"Created PDF: {output_pdf.name} ({len(pages)} page(s))")

            image_names = {path.name for path in image_paths}
            pdf_reference = os.path.relpath(output_pdf, chapter_folder).replace("\\", "/")
            set_manifest_pdf_reference(chapter_folder, image_names, pdf_reference)
            for image_path in image_paths:
                image_path.unlink()
            try:
                chapter_folder.rmdir()
            except OSError:
                pass
            converted += 1
        finally:
            if pending_pdf.exists():
                pending_pdf.unlink()
            for page in pages:
                page.close()
    deduped = _dedupe_uncensored_vs_standard_pdfs(output_folder)
    if deduped:
        print(f"Removed {deduped} standard chapter PDF(s) superseded by uncensored versions.")
    if converted:
        print(f"Created or updated {converted} chapter PDF(s) in {output_folder}.")
    else:
        print(f"Chapter PDFs are saved in {output_folder}.")


def _dedupe_uncensored_vs_standard_pdfs(root: Path) -> int:
    """Remove standard <name>-N.pdf files when <name>-N-uncensored.pdf exists in the same folder."""
    if not root.is_dir():
        return 0
    unc_pattern = re.compile(r"^(.+)-(\d+(?:\.\d+)?)-uncensored(?:_\d+)?\.pdf$", re.IGNORECASE)
    removed = 0
    for unc_pdf in list(root.rglob("*.pdf")):
        if not unc_pdf.is_file():
            continue
        match = unc_pattern.fullmatch(unc_pdf.name)
        if not match:
            continue
        prefix, ch_num = match.group(1), match.group(2)
        std_pattern = re.compile(
            rf"^{re.escape(prefix)}-{re.escape(ch_num)}(?:_\d+)?\.pdf$",
            re.IGNORECASE,
        )
        parent = unc_pdf.parent
        for candidate in list(parent.iterdir()):
            if candidate.is_file() and std_pattern.fullmatch(candidate.name):
                try:
                    candidate.unlink()
                    removed += 1
                except OSError:
                    pass
        std_ch_dir = parent / f"chapter-{ch_num}"
        if std_ch_dir.is_dir():
            shutil.rmtree(std_ch_dir, ignore_errors=True)
    return removed


def _file_digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _manifest_path(destination: Path) -> Path:
    if os.name == "nt":
        state_root = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    else:
        state_root = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
    destination_key = hashlib.sha256(os.path.normcase(str(destination.resolve())).encode("utf-8")).hexdigest()
    return state_root / "ImageScraper" / "manifests" / f"{destination_key}.json"


def _manga_group_registry_path() -> Path:
    if os.name == "nt":
        state_root = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    else:
        state_root = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
    return state_root / "ImageScraper" / "manga_groups.json"


def _manga_group_names(group_parent: Path) -> list[str]:
    parent_key = os.path.normcase(str(group_parent.resolve()))
    registry_path = _manga_group_registry_path()
    names: list[str] = []
    try:
        registry = json.loads(registry_path.read_text(encoding="utf-8"))
        for item in registry.get("groups", []):
            if not isinstance(item, dict):
                continue
            name = item.get("name")
            if (
                item.get("parent") == parent_key
                and isinstance(name, str)
                and (group_parent / name).is_dir()
                and name not in names
            ):
                names.append(name)
    except (OSError, json.JSONDecodeError, AttributeError, TypeError):
        pass

    try:
        for candidate in sorted(group_parent.iterdir(), key=lambda path: path.name.casefold()):
            if candidate.is_dir() and any(child.is_dir() for child in candidate.iterdir()):
                if candidate.name not in names:
                    names.append(candidate.name)
    except OSError:
        pass
    return names


def _remember_manga_group(group_parent: Path, name: str) -> None:
    registry_path = _manga_group_registry_path()
    parent_key = os.path.normcase(str(group_parent.resolve()))
    try:
        registry_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            registry = json.loads(registry_path.read_text(encoding="utf-8"))
            groups = registry.get("groups", [])
            if not isinstance(groups, list):
                groups = []
        except (OSError, json.JSONDecodeError, AttributeError, TypeError):
            groups = []
        if not any(item.get("parent") == parent_key and item.get("name") == name
                   for item in groups if isinstance(item, dict)):
            groups.append({"parent": parent_key, "name": name})
        registry_path.write_text(json.dumps({"groups": groups}, indent=2), encoding="utf-8")
    except OSError as error:
        print(f"Could not remember this group for next time: {error}")


def _select_manga_group(group_parent: Path) -> str | None:
    existing = _manga_group_names(group_parent)
    print(f"\nManga / manhua group folders under {group_parent}:")
    for index, name in enumerate(existing, start=1):
        print(f"  {index}) {name}")
    create_option = len(existing) + 1
    no_group_option = create_option + 1
    print(f"  {create_option}) Create a new group folder")
    print(f"  {no_group_option}) No group folder")

    def validate_choice(value: str) -> None:
        if not value.isdigit() or not 1 <= int(value) <= no_group_option:
            raise ValueError(f"Choose a number from 1 to {no_group_option}")

    choice = int(_prompt_validated(
        "Choose a group folder",
        validate_choice,
        f"Enter a number from 1 to {no_group_option}.",
        str(no_group_option),
    ))
    if choice <= len(existing):
        name = existing[choice - 1]
        _remember_manga_group(group_parent, name)
        return name
    if choice == create_option:
        while True:
            name = _prompt_validated(
                "New group folder name",
                _validate_folder_name,
                "Enter one valid folder name without Windows-invalid characters.",
            )
            if name.casefold() in {item.casefold() for item in existing}:
                print("That group already exists. Choose it from the list or enter a different name.")
                continue
            try:
                (group_parent / name).mkdir(parents=True, exist_ok=True)
            except OSError as error:
                print(f"Cannot create that group folder ({error}). Try again.")
                continue
            _remember_manga_group(group_parent, name)
            return name
    return None


def _load_manifest(manifest_path: Path) -> dict | None:
    try:
        content = json.loads(manifest_path.read_text(encoding="utf-8"))
        if isinstance(content, dict) and isinstance(content.get("urls"), dict):
            return content
    except (OSError, json.JSONDecodeError):
        pass
    return None


def _read_manifest(destination: Path) -> dict:
    manifest_path = _manifest_path(destination)
    manifest = _load_manifest(manifest_path)
    if manifest is not None:
        legacy_path = destination / ".image_scraper_manifest.json"
        if legacy_path.is_file() and _load_manifest(legacy_path) is not None:
            try:
                legacy_path.unlink()
            except OSError:
                pass
        return manifest

    # Migrate the manifest created by older versions out of the media folder.
    legacy_path = destination / ".image_scraper_manifest.json"
    manifest = _load_manifest(legacy_path)
    if manifest is None:
        return {"urls": {}}
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    legacy_path.unlink()
    return manifest


def _write_manifest(destination: Path, manifest: dict) -> None:
    manifest_path = _manifest_path(destination)
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")


def _existing_download(destination: Path, image_url: str, manifest: dict) -> Path | None:
    record = manifest["urls"].get(image_url)
    if isinstance(record, str):
        record = {"filename": record}
    if isinstance(record, dict) and record.get("filename"):
        saved_path = destination / record["filename"]
        if saved_path.is_file():
            return saved_path

    url_path = unquote(urlparse(image_url).path)
    image_id = re.search(r"(?<![a-fA-F0-9])[a-fA-F0-9]{24}(?![a-fA-F0-9])", url_path)
    if image_id:
        for saved_path in destination.iterdir() if destination.exists() else ():
            if saved_path.is_file() and saved_path.stem.lower() == image_id.group(0).lower():
                return saved_path
    return None


def download_images(
    jobs: list[tuple[str, str, Path]],
    timeout: float,
    workers: int,
    deduplicate_content: bool = True,
) -> tuple[int, int, int]:
    """Download media jobs concurrently and report progress with an ETA."""
    if not jobs:
        print("No media URLs selected for download.")
        return 0, 0, 0

    for _, _, destination in jobs:
        destination.mkdir(parents=True, exist_ok=True)

    manifests: dict[Path, dict] = {}
    known_digests: dict[Path, dict[str, Path]] = {}
    pending_jobs: list[tuple[str, str, Path]] = []
    skipped_existing = 0
    seen_job_keys: set[tuple[Path, str]] = set()
    for image_url, page_url, destination in jobs:
        manifest = manifests.setdefault(destination, _read_manifest(destination))
        key = (destination.resolve(), image_url)
        if key in seen_job_keys:
            skipped_existing += 1
            print(f"Already queued in this folder; skipped duplicate URL: {image_url}")
            continue
        seen_job_keys.add(key)
        existing_path = _existing_download(destination, image_url, manifest)
        if existing_path:
            skipped_existing += 1
            print(f"Already downloaded; skipped: {existing_path.name}")
            continue
        pending_jobs.append((image_url, page_url, destination))

    for destination, manifest in manifests.items():
        digests: dict[str, Path] = {}
        for record in manifest["urls"].values():
            if isinstance(record, dict) and record.get("sha256") and record.get("filename"):
                saved_path = destination / record["filename"]
                if saved_path.is_file():
                    digests[record["sha256"]] = saved_path
        known_digests[destination] = digests

    total = len(pending_jobs)
    if skipped_existing:
        print(f"Skipped {skipped_existing} file(s) already present in the output folder.")
    if not total:
        return 0, skipped_existing, 0

    completed = 0
    saved = 0
    failed = 0
    skipped_duplicates = 0
    skipped_non_media = 0
    errors: list[str] = []
    skip_messages: list[str] = []
    duplicate_messages: list[str] = []
    started = time.monotonic()
    print(f"\nDownloading {total} media file(s) with {workers} concurrent connection(s)...")

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {
            pool.submit(_download_one, image_url, page_url, timeout): (image_url, page_url, destination)
            for image_url, page_url, destination in pending_jobs
        }

        for future in as_completed(futures):
            image_url, _, destination = futures[future]
            try:
                data, content_type, disposition = future.result()
                is_media = (
                    content_type in IMAGE_CONTENT_TYPES
                    or content_type in VIDEO_CONTENT_TYPES
                    or _looks_like_image(image_url)
                    or _looks_like_video(image_url)
                )
                if not is_media or content_type == "image/avif" or _is_excluded_asset(image_url) or _is_purple_db_logo(data, image_url):
                    skipped_non_media += 1
                    skip_messages.append(
                        f"Skipped non-media or excluded asset: {image_url}"
                    )
                else:
                    filename = _filename_for(image_url, content_type, disposition)
                    digest = hashlib.sha256(data).hexdigest()
                    duplicate_path = known_digests[destination].get(digest) if deduplicate_content else None
                    if duplicate_path:
                        manifests[destination]["urls"][image_url] = {
                            "filename": duplicate_path.name,
                            "sha256": digest,
                        }
                        skipped_duplicates += 1
                        duplicate_messages.append(
                            f"Identical media already exists; skipped saving: {image_url} -> {duplicate_path.name}"
                        )
                    else:
                        target = destination / filename
                        suffix = 2
                        while target.exists():
                            if deduplicate_content and _file_digest(target) == digest:
                                skipped_duplicates += 1
                                manifests[destination]["urls"][image_url] = {
                                    "filename": target.name,
                                    "sha256": digest,
                                }
                                known_digests[destination][digest] = target
                                duplicate_messages.append(
                                    f"Identical media already exists; skipped saving: {image_url} -> {target.name}"
                                )
                                break
                            target = destination / f"{Path(filename).stem}_{suffix}{Path(filename).suffix}"
                            suffix += 1
                        else:
                            target.write_bytes(data)
                            manifests[destination]["urls"][image_url] = {
                                "filename": target.name,
                                "sha256": digest,
                            }
                            known_digests[destination][digest] = target
                            saved += 1
            except Exception as error:
                failed += 1
                errors.append(f"Could not download {image_url}: {error}")

            completed += 1
            elapsed = time.monotonic() - started
            rate = elapsed / completed if completed else 0
            eta = rate * (total - completed)
            print(
                f"\rProgress: {completed}/{total} | saved: {saved} | skipped: {skipped_duplicates + skipped_existing + skipped_non_media} | failed: {failed} "
                f"| elapsed: {_format_duration(elapsed)} | time left: {_format_duration(eta)}",
                end="",
                flush=True,
            )

    elapsed = time.monotonic() - started
    print(f"\nFinished downloads in {_format_duration(elapsed)}.")
    for destination, manifest in manifests.items():
        _cleanup_excluded_files(destination)
        _write_manifest(destination, manifest)
    for error in errors:
        print(f"  {error}")
    for message in skip_messages:
        print(f"  {message}")
    for message in duplicate_messages:
        print(f"  {message}")
    return saved, skipped_existing + skipped_duplicates + skipped_non_media, failed


def _prompt(label: str, default: str | None = None) -> str:
    prompt = f"{label}"
    if default:
        prompt += f" [{default}]"
    prompt += ": "
    value = input(prompt).strip()
    return value or (default or "")


def _clear_terminal() -> None:
    if sys.stdout.isatty():
        os.system("cls" if os.name == "nt" else "clear")


def _show_banner() -> None:
    title = "IMAGE SCRAPER CLI"
    terminal_width = shutil.get_terminal_size(fallback=(80, 24)).columns
    banner_width = max(len(title), min(54, terminal_width - 2))
    border = "=" * banner_width
    print(border.center(terminal_width))
    print(title.center(banner_width).center(terminal_width))
    print(border.center(terminal_width))


def _refresh_interactive_screen(*context_lines: str) -> None:
    _clear_terminal()
    _show_banner()
    for line in context_lines:
        print(line)
    if context_lines:
        print()


def _prompt_validated(
    label: str,
    validate,
    error_message: str,
    default: str | None = None,
) -> str:
    while True:
        value = _prompt(label, default)
        try:
            validate(value)
            return value
        except ValueError:
            print(f"{error_message} Try again.")


def _validate_page_input(value: str) -> None:
    if value.startswith(("/", "?", "#")):
        return
    _validated_http_url(value)


def _validate_folder_name(value: str) -> None:
    if (
        not value
        or Path(value).name != value
        or value in {".", ".."}
        or any(char in value for char in '<>:"/\\|?*')
        or value.endswith((".", " "))
    ):
        raise ValueError("Invalid folder name")


def _validate_positive_integer(value: str) -> None:
    try:
        parsed = int(value)
    except ValueError as error:
        raise ValueError("Expected a whole number") from error
    if parsed < 1:
        raise ValueError("Expected a positive number")


def _validate_worker_count(value: str) -> None:
    _validate_positive_integer(value)
    if int(value) > 64:
        raise ValueError("Maximum worker count is 64")


def _validate_url_mode(value: str) -> None:
    if value not in {"0", "1", "2", "3", "4", "5", "6", "7", "8", "9"}:
        raise ValueError("Choose 0, 1, 2, 3, 4, 5, 6, 7, 8, or 9")


def _validate_range_content(value: str) -> None:
    if value not in {"1", "2"}:
        raise ValueError("Choose 1 or 2")


def _validate_manga_status(value: str) -> None:
    if value not in {"1", "2"}:
        raise ValueError("Choose 1 or 2")


def _prompt_numbered_url_range(
    base_url: str | None,
    mode_label: str = "Number range",
) -> tuple[list[str], str | None]:
    range_error = None
    while True:
        context = [f"URL mode: {mode_label}"]
        if range_error:
            context.append(range_error)
            range_error = None
        _refresh_interactive_screen(*context)
        start_raw = _prompt_validated(
            "First URL (must contain the range number)",
            _validate_page_input,
            "Enter a full URL or relative path containing a number, such as /gallery/1/ or /chapter-6-view.",
        )
        _refresh_interactive_screen(f"URL mode: {mode_label}", f"First URL: {start_raw}")
        end_raw = _prompt_validated(
            "Last URL (same pattern, with the ending number)",
            _validate_page_input,
            "Enter a matching URL with one number changed; keep any prefix or suffix the same.",
        )
        selected_base = base_url
        if not selected_base and (
            start_raw.startswith(("/", "?", "#")) or end_raw.startswith(("/", "?", "#"))
        ):
            selected_base = _prompt_validated(
                "Website base URL",
                _validated_http_url,
                "Enter a full http:// or https:// website URL.",
            )
        try:
            start_url = _resolve_page_url(start_raw, selected_base)
            end_url = _resolve_page_url(end_raw, selected_base)
            return _expand_url_range(start_url, end_url), selected_base
        except ValueError as error:
            range_error = f"Invalid URL range: {error} Try entering the range again."


def _validate_extra_media_choice(value: str) -> None:
    _media_selection(value)


def _media_selection(value: str) -> set[str]:
    normalized = value.strip().lower()
    if normalized == "4":
        return {"images", "gifs", "videos"}
    choices = {part.strip().lower() for part in normalized.split(",")}
    mapping = {
        "1": "images", "image": "images", "images": "images",
        "2": "gifs", "gif": "gifs", "gifs": "gifs",
        "3": "videos", "video": "videos", "videos": "videos",
    }
    if not choices or not choices.issubset(mapping):
        raise ValueError("Unknown media type")
    return {mapping[choice] for choice in choices}


def _browse_output_location(initial_dir: Path) -> str:
    root = None
    try:
        import tkinter as tk
        from tkinter import filedialog

        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        selected = filedialog.askdirectory(
            title="Choose image scraper output folder",
            initialdir=str(initial_dir),
            mustexist=True,
        )
        return selected
    except Exception as error:
        raise RuntimeError(f"Could not open the folder picker: {error}") from error
    finally:
        if root is not None:
            root.destroy()


def _settings_path() -> Path:
    if os.name == "nt":
        state_root = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    else:
        state_root = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
    return state_root / "ImageScraper" / "settings.json"


def _get_default_output_root() -> Path:
    fallback = Path.home() / "Pictures" / "Output-Scrapping"
    settings_file = _settings_path()
    try:
        data = json.loads(settings_file.read_text(encoding="utf-8"))
        saved = data.get("default_output")
        if isinstance(saved, str) and saved.strip():
            return Path(saved).expanduser()
    except (OSError, json.JSONDecodeError, AttributeError, TypeError):
        pass
    return fallback


def _save_default_output_root(path: Path) -> None:
    settings_file = _settings_path()
    settings_file.parent.mkdir(parents=True, exist_ok=True)
    try:
        data = json.loads(settings_file.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            data = {}
    except (OSError, json.JSONDecodeError):
        data = {}
    data["default_output"] = str(path.expanduser().resolve())
    settings_file.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _rewrite_processed_paths(old_root: Path, new_root: Path) -> None:
    processed_file = new_root / "processed.txt"
    if not processed_file.is_file():
        return
    old_prefix = str(old_root.resolve())
    new_prefix = str(new_root.resolve())
    updated_lines: list[str] = []
    for line in processed_file.read_text(encoding="utf-8", errors="replace").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if "\t" in stripped:
            url_part, dir_part = stripped.split("\t", 1)
            dir_str = dir_part.strip()
            if os.path.normcase(dir_str).startswith(os.path.normcase(old_prefix)):
                dir_str = new_prefix + dir_str[len(old_prefix):]
            updated_lines.append(f"{url_part.strip()}\t{dir_str}")
        else:
            updated_lines.append(stripped)
    processed_file.write_text("\n".join(updated_lines) + ("\n" if updated_lines else ""), encoding="utf-8")


def _ensure_output_scrapping_path(path: Path) -> Path:
    resolved = path.expanduser().resolve()
    if resolved.name.casefold() != "output-scrapping":
        resolved = resolved / "Output-Scrapping"
    return resolved


def _check_output_scrapping_on_startup() -> str:
    root = _get_default_output_root().expanduser()
    if not root.is_dir():
        return f"Output-Scrapping: {root} (not created yet)"
    deduped = _dedupe_uncensored_vs_standard_pdfs(root)
    cleaned = _cleanup_excluded_files(root)
    has_content = any(root.iterdir())
    notes: list[str] = []
    if has_content:
        notes.append("content found")
    else:
        notes.append("empty")
    if deduped:
        notes.append(f"removed {deduped} superseded standard PDF(s)")
    if cleaned:
        notes.append(f"removed {cleaned} excluded file(s)")
    return f"Output-Scrapping: {root} ({'; '.join(notes)})"


def _run_create_compiler_mode() -> None:
    import importlib.util
    import py_compile
    import subprocess

    script_path = Path(__file__).resolve()
    program_dir = script_path.parent / "Program"
    program_dir.mkdir(parents=True, exist_ok=True)
    legacy_pycache = script_path.parent / "__pycache__"
    if legacy_pycache.is_dir():
        shutil.rmtree(legacy_pycache, ignore_errors=True)

    has_pyinstaller = importlib.util.find_spec("PyInstaller") is not None
    pyi_status = "Installed" if has_pyinstaller else "Not installed (python -m pip install pyinstaller)"
    _refresh_interactive_screen(
        "Mode: Create Compiler",
        f"Target folder: {program_dir}",
        f"PyInstaller: {pyi_status}",
    )
    print("Compiler options (output inside Program/):")
    print("  1) Compile Python bytecode -> Program/SCRAP_MANHWA.pyc")
    print("  2) Build standalone executable -> Program/SCRAP_MANHWA.exe (PyInstaller)")
    print("  3) Back")
    choice = _prompt_validated(
        "Choose an option",
        lambda v: (_ for _ in ()).throw(ValueError()) if v not in {"1", "2", "3"} else None,
        "Enter 1, 2, or 3.",
        "1",
    )
    if choice == "3":
        return
    if choice == "1":
        target_pyc = program_dir / "SCRAP_MANHWA.pyc"
        py_compile.compile(str(script_path), cfile=str(target_pyc), doraise=True)
        print(f"\nCreated compiled bytecode: {target_pyc}")
        return

    if not has_pyinstaller:
        print("\nPyInstaller is not installed. Command needed:")
        print("  python -m pip install pyinstaller")
        print("\nWould you like me to install PyInstaller for you now?")
        print("  1) Yes, install PyInstaller now")
        print("  2) No, compile bytecode (Program/SCRAP_MANHWA.pyc) instead")
        print("  3) Cancel")
        inst_choice = _prompt_validated(
            "Choose an option",
            lambda v: (_ for _ in ()).throw(ValueError()) if v not in {"1", "2", "3"} else None,
            "Enter 1, 2, or 3.",
            "1",
        )
        if inst_choice == "3":
            return
        if inst_choice == "2":
            target_pyc = program_dir / "SCRAP_MANHWA.pyc"
            py_compile.compile(str(script_path), cfile=str(target_pyc), doraise=True)
            print(f"\nCreated compiled bytecode: {target_pyc}")
            return
        print("\nRunning: python -m pip install pyinstaller ...")
        pip_result = subprocess.run([sys.executable, "-m", "pip", "install", "pyinstaller"], check=False)
        if pip_result.returncode != 0 or importlib.util.find_spec("PyInstaller") is None:
            print("\nCould not install PyInstaller automatically.")
            print("Please run manually: python -m pip install pyinstaller")
            return
        print("PyInstaller installed successfully!")

    print("\nBuilding standalone executable with PyInstaller...")
    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--onefile",
        "--name", "SCRAP_MANHWA",
        "--distpath", str(program_dir),
        "--workpath", str(program_dir / "build"),
        "--specpath", str(program_dir),
        str(script_path),
    ]
    result = subprocess.run(cmd, check=False)
    if result.returncode == 0:
        print(f"\nCreated standalone executable in: {program_dir / 'SCRAP_MANHWA.exe'}")
    else:
        print("\nPyInstaller build failed. Falling back to bytecode compilation...")
        target_pyc = program_dir / "SCRAP_MANHWA.pyc"
        py_compile.compile(str(script_path), cfile=str(target_pyc), doraise=True)
        print(f"Created compiled bytecode: {target_pyc}")


def _run_settings_mode() -> None:
    while True:
        current = _get_default_output_root()
        _refresh_interactive_screen("Mode: Settings (Output-Scrapping only)", f"Current Output-Scrapping: {current}")
        print("Settings options (applies only to Output-Scrapping or inside it):")
        print("  1) Change default Output-Scrapping folder")
        print("  2) Move Output-Scrapping folder to another location")
        print("  3) Copy Output-Scrapping folder to another location")
        print("  4) Back")
        choice = _prompt_validated(
            "Choose an option",
            lambda v: (_ for _ in ()).throw(ValueError()) if v not in {"1", "2", "3", "4"} else None,
            "Enter 1, 2, 3, or 4.",
            "4",
        )
        if choice == "4":
            return
        if choice == "1":
            new_path_str = _prompt_output_location(str(current))
            new_path = _ensure_output_scrapping_path(Path(new_path_str))
            new_path.mkdir(parents=True, exist_ok=True)
            _save_default_output_root(new_path)
            print(f"Default Output-Scrapping folder updated to: {new_path}")
        elif choice in {"2", "3"}:
            src = current.expanduser().resolve()
            if not src.exists() or src.name.casefold() != "output-scrapping":
                print(f"Source Output-Scrapping folder not found: {src}")
                continue
            action = "Move" if choice == "2" else "Copy"
            print(f"\nSelect destination parent (or Output-Scrapping folder) for {action}:")
            dest_str = _prompt_output_location(str(src))
            dest = _ensure_output_scrapping_path(Path(dest_str))
            if os.path.normcase(str(dest)) == os.path.normcase(str(src)):
                print("Destination is the same as the current Output-Scrapping folder.")
                continue
            try:
                if dest.is_relative_to(src):
                    print("Destination cannot be inside the source Output-Scrapping folder.")
                    continue
            except AttributeError:
                pass
            try:
                print(f"{action}ing Output-Scrapping from {src} to {dest}...")
                shutil.copytree(src, dest, dirs_exist_ok=True)
                _rewrite_processed_paths(src, dest)
                if choice == "2":
                    shutil.rmtree(src)
                    _save_default_output_root(dest)
                    print(f"Moved Output-Scrapping and updated default to: {dest}")
                else:
                    print(f"Copied Output-Scrapping to: {dest}")
                    print("Set copied Output-Scrapping as the new default?\n  1) Yes\n  2) No")
                    sw = _prompt_validated("Choose an option", _validate_range_content, "Enter 1 or 2.", "2")
                    if sw == "1":
                        _save_default_output_root(dest)
                        print(f"Default Output-Scrapping folder updated to: {dest}")
            except Exception as error:
                print(f"{action} failed: {error}")


def _prompt_output_location(default: str | None = None) -> str:
    default_path = Path(default).expanduser() if default else _get_default_output_root()
    default_text = str(default_path)
    while True:
        raw_value = input(f"OUTPUT [{default_text}] (type B to browse): ").strip()
        if raw_value.lower() == "b":
            try:
                value = _browse_output_location(default_path.parent if default_path.parent.exists() else Path.home())
            except RuntimeError as error:
                print(f"{error} You can enter a folder path instead.")
                continue
            if not value:
                print("No folder selected. Enter a path, choose Browse again, or press Enter for the default.")
                continue
        else:
            value = raw_value or default_text
        try:
            output_root = Path(value).expanduser().resolve()
            output_root.mkdir(parents=True, exist_ok=True)
            return value
        except (OSError, RuntimeError) as error:
            print(f"Cannot use that output location ({error}). Try again.")


def _append_url_log(output_root: Path, page_urls: list[str]) -> Path:
    output_root.mkdir(parents=True, exist_ok=True)
    log_path = output_root / "log.txt"
    with log_path.open("a", encoding="utf-8", newline="\n") as log_file:
        for page_url in page_urls:
            log_file.write(page_url + "\n")
    return log_path


def _resolve_inputs(
    args: argparse.Namespace,
    on_page_ready=None,
) -> tuple[list[str], set[str], str, Path, int, int, bool, str | None, str | None, list[str] | None, str | None] | None:
    interactive = args.url is None
    is_range_mode = False
    url_folder_names = None
    url_group_name = None
    if args.url:
        raw_urls = args.url
    else:
        startup_status = _check_output_scrapping_on_startup()
        _refresh_interactive_screen(startup_status)
        print("URL modes:")
        print("  1) One URL")
        print("  2) Multiple URLs")
        print("  3) URL number range")
        print("  4) Multiple number ranges")
        print("  5) URL List Manhwa - Manga")
        print("  6) URL List IMAGES")
        print("  7) Check & repair PDFs")
        print("  8) Settings")
        print("  9) Create compiler (Program/SCRAP_MANHWA)")
        print("  0) Exit")
        mode = _prompt_validated(
            "Choose URL mode",
            _validate_url_mode,
            "Enter 0, 1, 2, 3, 4, 5, 6, 7, 8, or 9.",
            "1",
        )
        if mode == "0":
            raise SystemExit(0)
        if mode == "5":
            _run_update_file_mode(args, list_kind="manhwa")
            return None
        if mode == "6":
            _run_update_file_mode(args, list_kind="images")
            return None
        if mode == "7":
            _run_check_mode(args)
            return None
        if mode == "8":
            _run_settings_mode()
            return None
        if mode == "9":
            _run_create_compiler_mode()
            return None
        if mode == "1":
            raw_urls = [_prompt_validated(
                "URL",
                _validate_page_input,
                "Enter a full http:// or https:// URL, or a relative path such as /gallery.",
            )]
        elif mode == "2":
            raw_urls = []
            url_folder_names = []
            used_names: set[str] = set()
            while True:
                if raw_urls:
                    value = input(
                        f"URL {len(raw_urls) + 1} (press Enter to finish): "
                    ).strip()
                    if not value:
                        break
                    try:
                        _validate_page_input(value)
                    except ValueError:
                        print(
                            "Enter a full http:// or https:// URL, or a relative path "
                            "such as /gallery. Try again."
                        )
                        continue
                else:
                    value = _prompt_validated(
                        "URL 1",
                        _validate_page_input,
                        "Enter a full http:// or https:// URL, or a relative path such as /gallery.",
                    )
                raw_urls.append(value)
                url_index = len(raw_urls)
                while True:
                    name = _prompt_validated(
                        f"Folder name for URL {url_index} ({value})",
                        _validate_folder_name,
                        "Enter one valid folder name without Windows-invalid characters.",
                    )
                    if name.casefold() in used_names:
                        print("Each URL needs a different folder name. Try again.")
                        continue
                    used_names.add(name.casefold())
                    url_folder_names.append(name)
                    break
        elif mode == "3":
            is_range_mode = True
            raw_urls, _ = _prompt_numbered_url_range(args.base_url)
        else:
            is_range_mode = True
            raw_urls = []
            selected_base = args.base_url
            range_count = 0
            while True:
                range_count += 1
                range_urls, selected_base = _prompt_numbered_url_range(
                    selected_base,
                    f"Multiple number ranges - range {range_count}",
                )
                raw_urls.extend(range_urls)
                print(f"Range {range_count}: added {len(range_urls)} URL(s).")
                print("\nAdd another range?")
                print("  1) Yes")
                print("  2) No, continue")
                add_another = _prompt_validated(
                    "Choose an option",
                    _validate_range_content,
                    "Enter 1 to add another range or 2 to continue.",
                    "2",
                )
                if add_another == "2":
                    break
            raw_urls = list(dict.fromkeys(raw_urls))

    manga_category = None
    range_category = None
    folder_name = None
    if url_folder_names:
        folder_name = url_folder_names[0] if url_folder_names else None
    if interactive and is_range_mode:
        _refresh_interactive_screen(
            "URL mode: Multiple number ranges" if mode == "4" else "URL mode: Number range",
            f"Combined ranges: {len(raw_urls)} URL(s)" if mode == "4" else f"First URL: {raw_urls[0]}",
            *([] if mode == "4" else [f"Last URL: {raw_urls[-1]}"]),
        )
        print("\nWhat are these URLs for?")
        print("  1) Chapter pages (convert each URL to PDF)")
        print("  2) Random images")
        range_content = _prompt_validated(
            "Choose content type",
            _validate_range_content,
            "Enter 1 for chapter pages or 2 for random images.",
        )
        if range_content == "1":
            manga_category = "Chapter PDFs"
            range_category = "Chapter PDFs"
            _refresh_interactive_screen(
                "URL mode: Multiple number ranges" if mode == "4" else "URL mode: Number range",
                f"Chapter range: {len(raw_urls)} URL(s)",
                "Content type: Chapter pages",
                "Folder name:",
            )
            folder_name = args.folder or _prompt_validated(
                "Folder name inside Chapter PDFs",
                _validate_folder_name,
                "Use one folder name without path separators or characters \\: * ? \" < > |.",
            )
            _refresh_interactive_screen(
                "URL mode: Multiple number ranges" if mode == "4" else "URL mode: Number range",
                f"Chapter range: {len(raw_urls)} URL(s)",
                "Content type: Chapter pages",
                f"Folder: Chapter PDFs\\{folder_name}",
            )
        else:
            range_category = "Random Images"
            _refresh_interactive_screen(
                "URL mode: Number range",
                f"Range: {len(raw_urls)} URL(s)",
                "Content type: Random images",
            )
            folder_name = args.folder or _prompt_validated(
                "Folder name inside Random Images",
                _validate_folder_name,
                "Use one folder name without path separators or characters \\: * ? \" < > |.",
            )
            _refresh_interactive_screen(
                "URL mode: Number range",
                f"Range: {len(raw_urls)} URL(s)",
                "Content type: Random images",
                f"Folder: Random Images\\{folder_name}",
            )

    if manga_category:
        selected_media = {"images"}
    elif args.media:
        selected_media = _media_selection(args.media)
    elif interactive:
        print("\nMedia types:")
        print("  1) Images")
        print("  2) GIFs")
        print("  3) Videos")
        print("  4) All media")
        print("     You can combine 1, 2, and 3 with commas, for example: 1,3")
        media_choice = _prompt_validated(
            "Choose media types",
            _validate_extra_media_choice,
            "Enter 1, 2, 3, a comma-separated combination, or 4 for all.",
            "1",
        )
        selected_media = _media_selection(media_choice)
    else:
        selected_media = {"images"}

    base_url = args.base_url
    page_urls: list[str] = []
    for raw_url in raw_urls:
        if raw_url.startswith(("/", "?", "#")) and not base_url:
            base_url = _prompt_validated(
                "Website base URL",
                _validated_http_url,
                "Enter a full http:// or https:// website URL.",
            )
        page_urls.append(_resolve_page_url(raw_url, base_url))

    if folder_name is None:
        folder_name = args.folder or _prompt_validated(
            "Folder name",
            _validate_folder_name,
            "Use one folder name without path separators or characters \\: * ? \" < > |.",
        )

    if interactive and manga_category:
        print("\nManga / manhua status:")
        print("  1) Complete")
        print("  2) On Going")
        status_choice = _prompt_validated(
            "Choose status",
            _validate_manga_status,
            "Enter 1 for Complete or 2 for On Going.",
        )
        status_suffix = "Complete" if status_choice == "1" else "On Going"
        folder_name = f"{folder_name} ({status_suffix})"

    # Scanning stops automatically after the page stays idle at the bottom;
    # keep a high safety ceiling without asking the user to set it.
    max_scrolls = 400

    if args.workers is not None:
        workers = args.workers
    elif interactive:
        workers = int(_prompt_validated(
            "Concurrent downloads (1-64)",
            _validate_worker_count,
            "Enter a whole number from 1 to 64.",
            "30",
        ))
    else:
        workers = 30

    output_text = args.output or _prompt_output_location()
    output_root = Path(output_text).expanduser().resolve()
    deduped_existing = _dedupe_uncensored_vs_standard_pdfs(output_root)
    if deduped_existing:
        print(f"\nCleaned up {deduped_existing} existing standard PDF(s) that already had uncensored versions.")
    if interactive and mode in {"1", "2", "3", "4"}:
        if manga_category:
            group_parent = output_root / (range_category or "")
            url_group_name = _select_manga_group(group_parent)
        else:
            print("\nGroup this download?")
            print("  1) Yes, put it inside a group folder")
            print("  2) No")
            group_choice = _prompt_validated(
                "Choose an option",
                _validate_range_content,
                "Enter 1 to create a group folder or 2 to skip grouping.",
                "2",
            )
            if group_choice == "1":
                url_group_name = _prompt_validated(
                    "Group folder name",
                    _validate_folder_name,
                    "Enter one valid folder name without Windows-invalid characters.",
                )
    if on_page_ready:
        on_page_ready(page_urls)
    return (
        page_urls, selected_media, folder_name, output_root, max_scrolls, workers,
        interactive, manga_category, range_category, url_folder_names,
        url_group_name,
    )


def _best_srcset_url(srcset: str) -> str | None:
    """Return the highest-resolution URL from an HTML srcset attribute."""
    best_url = None
    best_score = -1.0
    for item in srcset.split(","):
        parts = item.strip().split()
        if not parts:
            continue
        url = parts[0]
        score = 0.0
        if len(parts) > 1:
            descriptor = parts[1].lower()
            if descriptor.endswith("w") and descriptor[:-1].isdigit():
                score = float(descriptor[:-1])
            elif descriptor.endswith("x"):
                try:
                    score = float(descriptor[:-1]) * 1000.0
                except ValueError:
                    pass
        if best_url is None or score >= best_score:
            best_url = url
            best_score = score
    return best_url


def _sanitize_filename(value: str, fallback: str = "item") -> str:
    cleaned = re.sub(r"[<>:\"/\\|?*\x00-\x1f]", "_", value).strip(" .")
    return cleaned or fallback


def _series_name_from_url(url: str) -> str:
    segments = [seg for seg in urlparse(url).path.split("/") if seg]
    slug = unquote(segments[-1]) if segments else "series"
    pretty = re.sub(r"[-_]+", " ", slug).strip()
    if pretty and pretty.islower():
        pretty = pretty.title()
    return _sanitize_filename(pretty, "Series")


def _chapter_sort_key(label: str) -> tuple[int, float, str]:
    match = re.match(r"^(\d+(?:\.\d+)?)", label)
    if match:
        return (0, float(match.group(1)), label.casefold())
    return (1, 0.0, label.casefold())


class SeriesPageParser(HTMLParser):
    """Extract title, cover, synopsis, cast-strip characters, and chapter links from a series page."""

    CHAPTER_HREF_RE = re.compile(
        r"(?:^|/)(?:chapter|ch)-(\d+(?:\.\d+)?(?:-uncensored)?)(?:/|$|\?|#)",
        re.IGNORECASE,
    )

    def __init__(self, page_url: str) -> None:
        super().__init__(convert_charrefs=True)
        self.page_url = page_url
        self.series_title: str | None = None
        self.og_image: str | None = None
        self.meta_description: str | None = None
        self.cover_url: str | None = None
        self.synopsis_parts: list[str] = []
        self.characters: list[tuple[str, str]] = []
        self.chapters: dict[str, str] = {}
        self.edition_urls: dict[str, str] = {}
        self.chapter_page_urls: list[str] = []
        self._stack: list[tuple[str, set[str]]] = []
        self._active: dict[str, int] = {
            "ignored": 0,
            "title": 0,
            "synopsis": 0,
            "synopsis_skip": 0,
            "cast": 0,
            "cover": 0,
            "char_h3": 0,
        }
        self._seen_char_urls: set[str] = set()
        self._current_char_url: str | None = None
        self._current_char_name_parts: list[str] = []
        self._current_li_number: str | None = None

    def _classes_and_id(self, attrs: dict[str, str]) -> tuple[set[str], str]:
        classes = {c.lower() for c in attrs.get("class", "").split() if c}
        elem_id = attrs.get("id", "").lower()
        return classes, elem_id

    def _pick_img_url(self, attrs: dict[str, str]) -> str | None:
        for attr in ("srcset", "data-srcset"):
            if attrs.get(attr):
                best = _best_srcset_url(attrs[attr])
                if best:
                    return best
        for attr in ("data-original", "data-src", "data-lazy-src", "src"):
            val = (attrs.get(attr) or "").strip()
            if val:
                return val
        return None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        values = {k.lower(): v for k, v in attrs if v is not None}
        is_void = tag in {"meta", "img", "br", "hr", "input", "link", "source"}
        classes, elem_id = self._classes_and_id(values)

        if tag == "meta":
            prop = (values.get("property") or values.get("name") or "").lower()
            content = (values.get("content") or "").strip()
            if prop == "og:image" and content and not self.og_image:
                self.og_image = content
            elif prop in {"description", "og:description"} and content and not self.meta_description:
                self.meta_description = content
            return

        entered: set[str] = set()
        if not is_void:
            if (
                tag in {"header", "footer", "dialog"}
                or bool(classes & {"shelf", "scene-timeline", "series-backdrop", "reviews", "age-gate"})
            ):
                entered.add("ignored")

            if self._active["ignored"] == 0 and "ignored" not in entered:
                if tag == "h1" and (elem_id == "series-title" or not self.series_title):
                    entered.add("title")
                if bool(classes & {"synopsis", "description", "summary", "story", "plot"}) or any(
                    tok in elem_id for tok in ("synopsis", "description", "summary", "story")
                ):
                    entered.add("synopsis")
                if self._active["synopsis"] > 0 and tag == "button":
                    entered.add("synopsis_skip")
                if "cast-strip" in classes or elem_id == "cast-list":
                    entered.add("cast")
                if self._active["cast"] > 0 and tag == "li":
                    entered.add("char_tile")
                if self._active["cast"] > 0 and tag == "h3":
                    entered.add("char_h3")
                if "series-cover" in classes or (
                    bool(classes & {"cover", "poster", "series-thumb"}) and "cover-art" not in classes
                ):
                    entered.add("cover")

            for flag in entered:
                if flag in self._active:
                    self._active[flag] += 1
            self._stack.append((tag, entered))

        if self._active["ignored"] > 0:
            return

        if tag == "li" and values.get("data-number"):
            self._current_li_number = values["data-number"].strip()

        if tag == "img":
            raw_url = self._pick_img_url(values)
            if not raw_url or raw_url.startswith(("data:", "blob:", "javascript:")):
                return
            abs_url = urldefrag(urljoin(self.page_url, raw_url))[0]
            if _is_excluded_asset(abs_url):
                return
            if self._active["cast"] > 0:
                self._current_char_url = abs_url
                alt_name = (values.get("alt") or values.get("title") or "").strip()
                if alt_name and not self._current_char_name_parts:
                    self._current_char_name_parts.append(alt_name)
            elif not self.cover_url and (
                self._active["cover"] > 0
                or "cover" in (values.get("class", "") + values.get("alt", "") + elem_id).lower()
            ):
                self.cover_url = abs_url

        if tag == "a" and values.get("href"):
            abs_href = urldefrag(urljoin(self.page_url, values["href"].strip()))[0]
            parsed_href = urlparse(abs_href)
            if parsed_href.netloc == urlparse(self.page_url).netloc:
                query_params = dict((k.lower(), v.lower()) for k, v in parse_qsl(parsed_href.query))
                edition = query_params.get("edition", "")
                page_num = query_params.get("page", "")
                if (
                    page_num.isdigit()
                    and parsed_href.path.rstrip("/") == urlparse(self.page_url).path.rstrip("/")
                    and not self.CHAPTER_HREF_RE.search(parsed_href.path)
                ):
                    if abs_href not in self.chapter_page_urls:
                        self.chapter_page_urls.append(abs_href)
                    return
                if edition in {"standard", "uncensored"} and not self.CHAPTER_HREF_RE.search(parsed_href.path):
                    self.edition_urls.setdefault(edition, abs_href)
                    return
                match = self.CHAPTER_HREF_RE.search(parsed_href.path)
                if match:
                    label = match.group(1)
                    self.chapters.setdefault(label, abs_href)
                elif self._current_li_number and self._active["cast"] == 0:
                    self.chapters.setdefault(self._current_li_number, abs_href)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in {"meta", "img", "br", "hr", "input", "link", "source"}:
            return
        while self._stack:
            popped_tag, entered = self._stack.pop()
            if "char_tile" in entered:
                if self._current_char_url and self._current_char_url not in self._seen_char_urls:
                    self._seen_char_urls.add(self._current_char_url)
                    char_name = " ".join(self._current_char_name_parts).strip()
                    self.characters.append((self._current_char_url, char_name))
                self._current_char_url = None
                self._current_char_name_parts = []
            if popped_tag == "li":
                self._current_li_number = None
            for flag in entered:
                if flag in self._active:
                    self._active[flag] = max(0, self._active[flag] - 1)
            if popped_tag == tag:
                break

    def handle_data(self, data: str) -> None:
        if self._active["ignored"] > 0:
            return
        text = data.strip()
        if not text:
            return
        if self._active["title"] > 0 and not self.series_title:
            self.series_title = text
        elif self._active["synopsis"] > 0 and self._active["synopsis_skip"] == 0:
            self.synopsis_parts.append(text)
        elif self._active["char_h3"] > 0:
            self._current_char_name_parts.append(text)


def _collect_paginated_chapters(
    browser: "_Mode5Browser",
    start_url: str,
    initial_parser: SeriesPageParser,
) -> dict[str, str]:
    """Collect chapters across ?page=2, ?page=3, ... pagination links on a series page."""
    chapters = dict(initial_parser.chapters)
    visited: set[str] = {start_url}
    queue: list[str] = list(initial_parser.chapter_page_urls)
    while queue:
        next_url = queue.pop(0)
        if next_url in visited:
            continue
        visited.add(next_url)
        try:
            next_html, _ = browser.fetch_html(next_url, scroll=False)
        except Exception:
            continue
        next_parser = SeriesPageParser(next_url)
        next_parser.feed(next_html)
        for label, ch_url in next_parser.chapters.items():
            chapters.setdefault(label, ch_url)
        for page_url in next_parser.chapter_page_urls:
            if page_url not in visited and page_url not in queue:
                queue.append(page_url)
    return chapters


def _head_url_exists(url: str, timeout: float) -> bool:
    import http.client

    headers = {"User-Agent": USER_AGENT, "Cookie": "reader-adult=1"}
    for method in ("HEAD", "GET"):
        req_headers = dict(headers)
        if method == "GET":
            req_headers["Range"] = "bytes=0-0"
        try:
            request = Request(url, headers=req_headers, method=method)
            with urlopen(request, timeout=timeout) as resp:
                return 200 <= resp.status < 400
        except HTTPError as error:
            if method == "HEAD" and error.code == 405:
                continue
            return False
        except (URLError, TimeoutError, OSError, http.client.HTTPException, ValueError):
            return False
    return False


def _head_probe_chapters(series_url: str, timeout: float) -> list[tuple[str, str]]:
    """Fallback chapter discovery via parallel HEAD probes across common URL patterns."""
    base = series_url.rstrip("/")
    patterns = (
        ("/chapter-{n}/", "{n}"),
        ("/chapter-{n}-uncensored/", "{n}-uncensored"),
        ("/chapter-{n}.0/", "{n}.0"),
        ("/chapter-{n}.5/", "{n}.5"),
        ("/ch-{n}/", "{n}"),
        ("/ch-{n}-uncensored/", "{n}-uncensored"),
        ("/{n}/", "{n}"),
    )
    found: dict[str, str] = {}
    consecutive_misses = 0
    batch_size = 5
    start_n = 1
    with ThreadPoolExecutor(max_workers=14) as pool:
        while consecutive_misses < 5 and start_n <= 500:
            futures = {}
            for n in range(start_n, start_n + batch_size):
                for path_tpl, label_tpl in patterns:
                    candidate_url = f"{base}{path_tpl.format(n=n)}"
                    label = label_tpl.format(n=n)
                    futures[pool.submit(_head_url_exists, candidate_url, timeout)] = (n, label, candidate_url)
            hits_by_n: dict[int, list[tuple[str, str]]] = {}
            for future in as_completed(futures):
                n, label, candidate_url = futures[future]
                if future.result():
                    hits_by_n.setdefault(n, []).append((label, candidate_url))
            for n in range(start_n, start_n + batch_size):
                if hits_by_n.get(n):
                    consecutive_misses = 0
                    has_plain = any(label == str(n) for label, _ in hits_by_n[n])
                    for label, candidate_url in hits_by_n[n]:
                        if has_plain and label == f"{n}.0":
                            continue
                        found.setdefault(label, candidate_url)
                else:
                    consecutive_misses += 1
            start_n += batch_size
    return sorted(found.items(), key=lambda item: _chapter_sort_key(item[0]))


def _extract_chapter_script_urls(html: str, page_url: str) -> list[str]:
    """Extract chapter page image URLs embedded in Next.js __next_f or inline script payloads."""
    unescaped = html.replace("\\/", "/").replace("\\u0026", "&")
    candidates = re.findall(
        r"https?://[^\s\"'<>\\]+?\.(?:webp|png|jpe?g|gif)(?:\?[^\s\"'<>\\]*)?",
        unescaped,
        flags=re.IGNORECASE,
    )
    filtered: list[str] = []
    seen: set[str] = set()
    skip_substrings = ("/covers/", "/characters/", "/icons/", "/_next/", "opengraph-image", "favicon")
    for raw in candidates:
        clean = urldefrag(raw.strip())[0]
        lowered = clean.lower()
        if clean in seen or _is_excluded_asset(clean) or any(tok in lowered for tok in skip_substrings):
            continue
        seen.add(clean)
        filtered.append(clean)
    page_urls = [u for u in filtered if "/pages/" in urlparse(u).path.lower()]
    if page_urls:
        non_lead = [u for u in page_urls if not re.search(r"/\d+-lead-", urlparse(u).path, re.IGNORECASE)]
        target_urls = non_lead or page_urls
        # Group by the /pages/<chapter-uuid>/ directory so preloaded next/prev chapter pages are excluded.
        groups: dict[str, list[str]] = {}
        for u in target_urls:
            parts = [p for p in urlparse(u).path.split("/") if p]
            try:
                pages_idx = [p.lower() for p in parts].index("pages")
                group_key = parts[pages_idx + 1] if pages_idx + 1 < len(parts) else ""
            except ValueError:
                group_key = ""
            groups.setdefault(group_key, []).append(u)
        best_group = max(groups.values(), key=len)

        def page_num_key(u: str) -> tuple[int, int, str]:
            name = Path(urlparse(u).path).name
            m = re.match(r"^(\d+)", name)
            return (0, int(m.group(1)), name) if m else (1, 0, name)

        return sorted(best_group, key=page_num_key)
    return filtered


class _Mode5Browser:
    """Shared headless Playwright session for Mode 5 so pages aren't relaunched per chapter."""

    _DOM_IMG_JS = """() => {
      const out = [];
      const push = v => { if (typeof v === 'string' && v.trim()) out.push(v.trim()); };
      const ignored = 'header, footer, nav, dialog, .site-header, .site-footer, .avatar, .scene-cast, .shelf, .series-backdrop, .age-gate';
      for (const img of document.querySelectorAll('img')) {
        if (img.closest(ignored)) continue;
        push(img.currentSrc);
        push(img.src);
        for (const a of ['data-src', 'data-original', 'data-lazy-src', 'data-image', 'data-url'])
          push(img.getAttribute(a));
        const srcset = img.getAttribute('srcset') || img.getAttribute('data-srcset');
        if (srcset) {
          const parts = srcset.split(',').map(s => s.trim().split(/\\s+/)[0]).filter(Boolean);
          if (parts.length) push(parts[parts.length - 1]);
        }
      }
      for (const source of document.querySelectorAll('picture source')) {
        if (source.closest(ignored)) continue;
        const srcset = source.getAttribute('srcset') || source.getAttribute('data-srcset');
        if (srcset) {
          const parts = srcset.split(',').map(s => s.trim().split(/\\s+/)[0]).filter(Boolean);
          if (parts.length) push(parts[parts.length - 1]);
        }
      }
      return [...new Set(out)];
    }"""

    def __init__(self, timeout: float, use_browser: bool = True) -> None:
        self.timeout_ms = int(timeout * 1000)
        self.use_browser = use_browser
        self._pw = None
        self._browser = None
        self._context = None
        self._page = None
        self._seeded_origins: set[str] = set()

    def __enter__(self) -> "_Mode5Browser":
        if not self.use_browser:
            return self
        try:
            from playwright.sync_api import sync_playwright
            self._pw = sync_playwright().start()
            self._browser = self._pw.chromium.launch(headless=True)
            self._context = self._browser.new_context(viewport={"width": 1600, "height": 1200}, device_scale_factor=1)
            self._context.add_init_script("""() => {
              try {
                const raw = localStorage.getItem('reader-settings-v1');
                const cfg = raw ? JSON.parse(raw) : {};
                if (!cfg.mode) cfg.mode = 'longstrip';
                if (!cfg.layout) cfg.layout = 'vertical';
                localStorage.setItem('reader-settings-v1', JSON.stringify(cfg));
              } catch (e) {}
            }""")
            self._page = self._context.new_page()
            self._page.set_default_timeout(self.timeout_ms)
        except Exception:
            self._cleanup()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self._cleanup()

    def _cleanup(self) -> None:
        if self._context is not None:
            try:
                self._context.close()
            except Exception:
                pass
            self._context = None
        if self._browser is not None:
            try:
                self._browser.close()
            except Exception:
                pass
            self._browser = None
        if self._pw is not None:
            try:
                self._pw.stop()
            except Exception:
                pass
            self._pw = None
        self._page = None

    def _ensure_adult_cookie(self, url: str) -> None:
        if self._context is None:
            return
        parsed = urlparse(url)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        if origin in self._seeded_origins or not parsed.netloc:
            return
        self._seeded_origins.add(origin)
        try:
            self._context.add_cookies([{"name": "reader-adult", "value": "1", "url": origin}])
        except Exception:
            pass

    def fetch_html(self, url: str, scroll: bool = False) -> tuple[str, list[str]]:
        static_html = ""
        static_urls: list[str] = []
        try:
            data, _, _ = _fetch(url, self.timeout_ms / 1000.0)
            static_html = data.decode("utf-8", errors="replace")
            if scroll:
                script_urls = _extract_chapter_script_urls(static_html, url)
                if len([u for u in script_urls if "/pages/" in urlparse(u).path.lower()]) >= 2:
                    return static_html, _absolute_urls(url, script_urls)
                parser = ImageLinkParser()
                parser.feed(static_html)
                static_urls = _absolute_urls(url, script_urls + parser.urls)
                if len(static_urls) >= 3:
                    return static_html, static_urls
            else:
                series_probe = SeriesPageParser(url)
                series_probe.feed(static_html)
                if series_probe.chapters:
                    parser = ImageLinkParser()
                    parser.feed(static_html)
                    return static_html, _absolute_urls(url, parser.urls)
        except Exception:
            pass

        if self._page is None:
            if static_html:
                return static_html, static_urls
            data, _, _ = _fetch(url, self.timeout_ms / 1000.0)
            html = data.decode("utf-8", errors="replace")
            parser = ImageLinkParser()
            parser.feed(html)
            script_urls = _extract_chapter_script_urls(html, url) if scroll else []
            return html, _absolute_urls(url, script_urls + parser.urls)

        self._ensure_adult_cookie(url)
        self._page.goto(url, wait_until="domcontentloaded", timeout=self.timeout_ms)
        try:
            self._page.wait_for_load_state("networkidle", timeout=min(self.timeout_ms, 5000))
        except Exception:
            pass

        collected: list[str] = []
        seen_dom: set[str] = set()

        def collect_step() -> int:
            added = 0
            for item in self._page.evaluate(self._DOM_IMG_JS):
                if item not in seen_dom:
                    seen_dom.add(item)
                    collected.append(item)
                    added += 1
            return added

        collect_step()
        if scroll:
            last_height = -1
            idle_ticks = 0
            for _ in range(80):
                height = self._page.evaluate("document.documentElement.scrollHeight")
                self._page.evaluate("window.scrollBy(0, Math.max(window.innerHeight * 0.85, 800))")
                self._page.wait_for_timeout(350)
                added = collect_step()
                at_bottom = self._page.evaluate(
                    "window.scrollY + window.innerHeight >= document.documentElement.scrollHeight - 4"
                )
                if at_bottom and height == last_height and added == 0:
                    idle_ticks += 1
                    if idle_ticks >= 3:
                        break
                else:
                    idle_ticks = 0
                last_height = height
            collect_step()

        html = self._page.content()
        if scroll:
            script_urls = _extract_chapter_script_urls(html, url)
            dom_abs = _absolute_urls(url, collected)
            if script_urls and len(script_urls) >= len(dom_abs):
                return html, _absolute_urls(url, script_urls + dom_abs)
            return html, _absolute_urls(url, dom_abs + script_urls)

        parser = ImageLinkParser()
        parser.feed(html)
        combined = _absolute_urls(url, collected + parser.urls)
        return html, combined


def _save_bytes_as_webp(data: bytes, dest_path: Path, source_url: str) -> bool:
    if _is_excluded_asset(source_url) or _is_purple_db_logo(data, source_url):
        return False
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    if Path(urlparse(source_url).path).suffix.lower() == ".webp":
        dest_path.write_bytes(data)
        return True
    try:
        from io import BytesIO
        from PIL import Image

        with Image.open(BytesIO(data)) as img:
            mode = "RGBA" if img.mode in ("RGBA", "LA", "P") else "RGB"
            img.convert(mode).save(dest_path, "WEBP", quality=92)
        return True
    except Exception:
        return False


def _series_folder_has_content(folder: Path) -> bool:
    if not folder.is_dir():
        return False
    return any(item.is_file() for item in folder.rglob("*"))


def _normalize_alnum(value: str) -> str:
    stripped = re.sub(r"\s*\((?:Complete|On Going)\)\s*$", "", value, flags=re.IGNORECASE)
    return re.sub(r"[^a-z0-9]+", "", stripped.casefold())


def _find_existing_series_folder(output_root: Path, url: str) -> Path | None:
    if not output_root.is_dir():
        return None
    expected_key = _normalize_alnum(_series_name_from_url(url))
    if not expected_key:
        return None
    skip_names = {"characters", "images", "manga-manhwa", "chapter pdfs", "random images"}
    for candidate in output_root.rglob("*"):
        if not candidate.is_dir():
            continue
        if candidate.name.casefold() in skip_names:
            continue
        if re.fullmatch(r"chapter-\d+(?:\.\d+)?(?:-uncensored)?", candidate.name, re.IGNORECASE):
            continue
        if _normalize_alnum(candidate.name) == expected_key and _series_folder_has_content(candidate):
            return candidate
    return None


def _is_inside_root(folder: Path, output_root: Path) -> bool:
    try:
        return folder.expanduser().resolve().is_relative_to(output_root.expanduser().resolve())
    except (OSError, ValueError):
        return False


def _load_processed_map(output_root: Path) -> dict[str, Path | None]:
    processed: dict[str, Path | None] = {}
    proc_file = output_root / "processed.txt"
    if not proc_file.is_file():
        return processed
    for line in proc_file.read_text(encoding="utf-8", errors="replace").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if "\t" in stripped:
            url_part, dir_part = stripped.split("\t", 1)
            norm_url = url_part.strip().rstrip("/")
            folder = Path(dir_part.strip())
            if norm_url:
                if _is_inside_root(folder, output_root) and _series_folder_has_content(folder):
                    processed[norm_url] = folder
                else:
                    existing = _find_existing_series_folder(output_root, norm_url)
                    if existing is not None:
                        processed[norm_url] = existing
        else:
            norm_url = stripped.rstrip("/")
            if norm_url:
                existing = _find_existing_series_folder(output_root, norm_url)
                if existing is not None:
                    processed[norm_url] = existing
    return processed


def _load_processed_urls(output_root: Path) -> set[str]:
    return set(_load_processed_map(output_root).keys())


def _remove_standard_chapter_artifacts(series_dir: Path, chapter_label: str) -> int:
    """Remove previously downloaded standard PDFs/folders for chapter_label before replacing with uncensored."""
    removed = 0
    pdf_pattern = re.compile(
        rf"^{re.escape(series_dir.name)}-{re.escape(chapter_label)}(?:_\d+)?\.pdf$",
        re.IGNORECASE,
    )
    if series_dir.is_dir():
        for item in list(series_dir.iterdir()):
            if item.is_file() and pdf_pattern.fullmatch(item.name):
                try:
                    item.unlink()
                    removed += 1
                except OSError:
                    pass
    ch_dir = series_dir / f"chapter-{chapter_label}"
    if ch_dir.is_dir():
        shutil.rmtree(ch_dir, ignore_errors=True)
        removed += 1
    manifest_file = _manifest_path(ch_dir)
    if manifest_file.is_file():
        try:
            manifest_file.unlink()
        except OSError:
            pass
    return removed


def _append_processed_url(output_root: Path, url: str, series_dir: Path | None = None) -> None:
    path = output_root / "processed.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    norm_url = url.strip().rstrip("/")
    kept_lines: list[str] = []
    if path.is_file():
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            existing_url = stripped.split("\t", 1)[0].strip().rstrip("/")
            if existing_url != norm_url:
                kept_lines.append(stripped)
    entry = f"{url.strip()}\t{series_dir}" if series_dir else url.strip()
    kept_lines.append(entry)
    path.write_text("\n".join(kept_lines) + "\n", encoding="utf-8")


def _append_timestamped_log(output_root: Path, urls: list[str]) -> None:
    output_root.mkdir(parents=True, exist_ok=True)
    log_path = output_root / "log.txt"
    timestamp = time.strftime("%Y-%m-%d %H:%M:%S")
    with log_path.open("a", encoding="utf-8", newline="\n") as log_file:
        for url in urls:
            log_file.write(f"[{timestamp}] {url}\n")


def _select_update_group(group_parent: Path) -> str:
    group_parent.mkdir(parents=True, exist_ok=True)
    existing = sorted(
        (p.name for p in group_parent.iterdir() if p.is_dir()),
        key=str.casefold,
    )
    print(f"\nGroup folders under {group_parent}:")
    for idx, name in enumerate(existing, start=1):
        print(f"  {idx}) {name}")
    create_opt = len(existing) + 1
    print(f"  {create_opt}) Create a new group folder")

    def validate_choice(val: str) -> None:
        if not val.isdigit() or not 1 <= int(val) <= create_opt:
            raise ValueError(f"Choose 1 to {create_opt}")

    choice = int(_prompt_validated("Choose a group folder", validate_choice, f"Enter 1 to {create_opt}."))
    if choice <= len(existing):
        return existing[choice - 1]
    while True:
        name = _prompt_validated(
            "New group folder name",
            _validate_folder_name,
            "Enter one valid folder name without Windows-invalid characters.",
        )
        if name.casefold() in {item.casefold() for item in existing}:
            print("That group already exists. Choose it from the list or enter another name.")
            continue
        (group_parent / name).mkdir(parents=True, exist_ok=True)
        return name


def _pdf_page_count(pdf_path: Path) -> int | None:
    try:
        from pypdf import PdfReader
        return len(PdfReader(str(pdf_path)).pages)
    except Exception:
        return None


def _find_chapter_pdf(series_dir: Path, chapter_label: str) -> Path | None:
    if not series_dir.is_dir():
        return None
    base_label = re.sub(r"-uncensored$", "", chapter_label, flags=re.IGNORECASE)
    pattern = re.compile(
        rf"^{re.escape(series_dir.name)}-{re.escape(base_label)}(-uncensored)?(?:_(\d+))?\.pdf$",
        re.IGNORECASE,
    )
    matches: list[tuple[int, int, Path]] = []
    for path in series_dir.iterdir():
        if path.is_file():
            m = pattern.fullmatch(path.name)
            if m:
                is_unc_rank = 1 if m.group(1) else 0
                matches.append((is_unc_rank, int(m.group(2) or 1), path))
    if not matches:
        return None
    return max(matches, key=lambda item: (item[0], item[1]))[2]


def _browse_txt_file(initial_dir: Path) -> str:
    root = None
    try:
        import tkinter as tk
        from tkinter import filedialog

        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        selected = filedialog.askopenfilename(
            title="Choose URL list (.txt) file",
            initialdir=str(initial_dir),
            filetypes=[("Text files", "*.txt"), ("All files", "*.*")],
        )
        return selected
    except Exception as error:
        raise RuntimeError(f"Could not open the file picker: {error}") from error
    finally:
        if root is not None:
            root.destroy()


def _read_text_clean(path: Path) -> str:
    raw = path.read_bytes()
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        text = raw.decode("utf-16", errors="replace")
    else:
        text = raw.decode("utf-8", errors="replace")
    return text.replace("\x00", "")


def _append_unique_urls_to_list_file(update_file: Path, urls: list[str]) -> int:
    seen: set[str] = set()
    cleaned_existing: list[str] = []
    had_existing_dupes = False
    if update_file.is_file():
        raw_text = update_file.read_bytes()
        if b"\x00" in raw_text:
            had_existing_dupes = True
        for raw in _read_text_clean(update_file).splitlines():
            line = re.sub(r"[\x00-\x1f\x7f]+", "", raw).strip()
            if not line:
                continue
            if line.startswith("#"):
                cleaned_existing.append(line)
                continue
            key = line.rstrip("/")
            if key in seen:
                had_existing_dupes = True
                continue
            seen.add(key)
            cleaned_existing.append(line)

    new_to_save: list[str] = []
    for u in urls:
        key = u.strip().rstrip("/")
        if key and key not in seen:
            seen.add(key)
            new_to_save.append(u.strip())

    if new_to_save or had_existing_dupes:
        update_file.parent.mkdir(parents=True, exist_ok=True)
        all_lines = cleaned_existing + new_to_save
        update_file.write_text("\n".join(all_lines) + ("\n" if all_lines else ""), encoding="utf-8")
    return len(new_to_save)


def _prompt_or_load_url_list_file(update_file: Path, item_label: str) -> list[str]:
    print(f"\nURL list file: {update_file}")
    print(f"  1) Input URL(s) and save to {update_file.name}")
    print(f"  2) Import from {update_file.name}")
    print("  3) Import from another .txt file")
    source_choice = _prompt_validated(
        "Choose an option",
        lambda v: (_ for _ in ()).throw(ValueError()) if v not in {"1", "2", "3"} else None,
        "Enter 1, 2, or 3.",
        "2" if update_file.is_file() else "1",
    )

    source_file = update_file
    if source_choice == "1":
        entered_urls: list[str] = []
        entered_keys: set[str] = set()
        while True:
            if entered_urls:
                raw_url = input(f"{item_label} URL {len(entered_urls) + 1} (press Enter to finish): ").strip()
                if not raw_url:
                    break
                try:
                    valid = _validated_http_url(raw_url)
                except ValueError:
                    print("Enter a full http:// or https:// URL. Try again.")
                    continue
            else:
                valid = _prompt_validated(
                    f"{item_label} URL 1",
                    _validated_http_url,
                    "Enter a full http:// or https:// URL.",
                )
            key = valid.rstrip("/")
            if key in entered_keys:
                print("Duplicate URL skipped.")
            else:
                entered_keys.add(key)
                entered_urls.append(valid)
        added = _append_unique_urls_to_list_file(update_file, entered_urls)
        if added:
            print(f"Saved {added} URL(s) to {update_file}.")
        else:
            print(f"URL(s) already present in {update_file}.")
    elif source_choice == "3":
        while True:
            raw_path = input("Path to .txt file (type B to browse): ").strip()
            if raw_path.lower() == "b":
                try:
                    picked = _browse_txt_file(update_file.parent if update_file.parent.exists() else Path.cwd())
                except RuntimeError as error:
                    print(f"{error} Enter a file path instead.")
                    continue
                if not picked:
                    print("No file selected. Try again.")
                    continue
                raw_path = picked
            candidate = Path(raw_path.strip('"')).expanduser()
            if candidate.is_file():
                source_file = candidate
                break
            print(f"File not found: {candidate}. Try again.")
    elif not update_file.is_file():
        print(f"\nNo file found at {update_file}.")
        return []

    raw_lines = [
        re.sub(r"[\x00-\x1f\x7f]+", "", line).strip()
        for line in _read_text_clean(source_file).splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    urls: list[str] = []
    seen_urls: set[str] = set()
    for line in raw_lines:
        try:
            valid = _validated_http_url(line)
        except ValueError:
            print(f"Skipping invalid URL in {source_file.name}: {line}")
            continue
        key = valid.rstrip("/")
        if key not in seen_urls:
            seen_urls.add(key)
            urls.append(valid)

    if source_choice == "3" and urls:
        added = _append_unique_urls_to_list_file(update_file, urls)
        if added:
            print(f"Imported and saved {added} new URL(s) into {update_file.name}.")
    elif source_choice == "2" and update_file.is_file():
        _append_unique_urls_to_list_file(update_file, [])
    return urls


def _run_update_images_list(args: argparse.Namespace, output_root: Path, update_file: Path) -> None:
    page_urls = _prompt_or_load_url_list_file(update_file, "Image Page")
    if not page_urls:
        print(f"\n{update_file.name} contains no valid URLs.")
        return

    processed_map = _load_processed_map(output_root)
    pending_urls = [u for u in page_urls if u.rstrip("/") not in processed_map]
    if not pending_urls:
        print(f"\nAll URLs in {update_file.name} have already been processed (see processed.txt).")
        return

    print(f"\nFound {len(pending_urls)} new image URL(s) to configure (skipped {len(page_urls) - len(pending_urls)} already processed).")
    configs: list[dict] = []
    for idx, url in enumerate(pending_urls, start=1):
        print(f"\n--- Image URL {idx}/{len(pending_urls)}: {url} ---")
        print("Content rating:\n  1) SFW\n  2) NSFW")
        rating_choice = _prompt_validated("Choose content rating", _validate_range_content, "Enter 1 or 2.")
        rating = "SFW" if rating_choice == "1" else "NSFW"

        group_parent = output_root / "images" / rating
        group_name = _select_update_group(group_parent)
        default_folder = _series_name_from_url(url)
        folder_name = _prompt_validated(
            "Folder name",
            _validate_folder_name,
            "Enter one valid folder name without Windows-invalid characters.",
            default_folder,
        )

        print("\nMedia types:\n  1) Images\n  2) GIFs\n  3) Videos\n  4) All media")
        media_choice = _prompt_validated(
            "Choose media types",
            _validate_extra_media_choice,
            "Enter 1, 2, 3, a comma-separated combination, or 4 for all.",
            "1",
        )
        selected_media = _media_selection(media_choice)
        dest_dir = group_parent / group_name / folder_name
        configs.append({
            "url": url,
            "rating": rating,
            "group": group_name,
            "folder": folder_name,
            "media": selected_media,
            "dest_dir": dest_dir,
        })

    print("\n=== Summary ===")
    for idx, cfg in enumerate(configs, start=1):
        print(f"  {idx}) {cfg['url']}")
        print(f"     [{cfg['rating']}] Media: {', '.join(sorted(cfg['media']))} | Group: {cfg['group']}")
        print(f"     -> {cfg['dest_dir']}")

    print("\nReady to download all?\n  1) Yes\n  2) Cancel")
    confirm = _prompt_validated("Confirm", _validate_range_content, "Enter 1 for Yes or 2 to Cancel.", "1")
    if confirm != "1":
        print("Cancelled.")
        return

    workers = args.workers if args.workers is not None else 12
    use_browser = args.render if args.render is not None else True
    with _Mode5Browser(args.timeout, use_browser=use_browser) as browser:
        for idx, cfg in enumerate(configs, start=1):
            page_url = cfg["url"]
            dest_dir: Path = cfg["dest_dir"]
            dest_dir.mkdir(parents=True, exist_ok=True)
            print(f"\n[{idx}/{len(configs)}] Scanning {page_url}")
            try:
                _, raw_found = browser.fetch_html(page_url, scroll=True)
            except Exception as error:
                print(f"  Failed to scan {page_url}: {error}")
                continue
            found_urls = [u for u in raw_found if not _looks_like_video(u) and not _is_excluded_asset(u)]
            video_urls = [u for u in raw_found if _looks_like_video(u) and not _is_excluded_asset(u)]
            gif_urls = [u for u in found_urls if _looks_like_gif(u)]
            image_urls = [u for u in found_urls if not _looks_like_gif(u)]

            jobs: list[tuple[str, str, Path]] = []
            if "images" in cfg["media"]:
                jobs.extend((u, page_url, dest_dir) for u in image_urls)
            if "gifs" in cfg["media"]:
                jobs.extend((u, page_url, dest_dir) for u in gif_urls)
            if "videos" in cfg["media"]:
                jobs.extend((u, page_url, dest_dir) for u in video_urls)
            print(f"  Found {len(image_urls)} image(s), {len(gif_urls)} GIF(s), {len(video_urls)} video(s).")
            saved, skipped, failed = download_images(jobs, args.timeout, workers)
            _cleanup_excluded_files(dest_dir)
            if failed == 0:
                _append_processed_url(output_root, page_url, dest_dir)
            _append_timestamped_log(output_root, [page_url])
            print(f"  Done: saved {saved}, skipped {skipped}, failed {failed} -> {dest_dir}")


def _select_pending_url_range(pending_urls: list[str], skipped_count: int, root_name: str) -> list[str]:
    total = len(pending_urls)
    print(f"\nURLs not downloaded yet: {total} (already inside {root_name}: {skipped_count})")
    if total <= 1:
        return pending_urls

    for idx, url in enumerate(pending_urls, start=1):
        print(f"  {idx}) {url}")

    print(f"\nDownload scope ({total} URL(s) pending):")
    print(f"  1) Download all {total} URL(s)")
    print("  2) Choose a range ID (e.g. 1-10 or single ID like 5)")
    scope = _prompt_validated("Choose an option", _validate_range_content, "Enter 1 or 2.", "1")
    if scope == "1":
        return pending_urls

    while True:
        raw = input(f"Enter range ID (1-{total}, e.g. 1-5 or 3): ").strip()
        m = re.fullmatch(r"(\d+)(?:\s*[-:]\s*(\d+))?", raw)
        if not m:
            print(f"Enter a number or range between 1 and {total} (for example: 1-10). Try again.")
            continue
        start_id = int(m.group(1))
        end_id = int(m.group(2) or start_id)
        if not (1 <= start_id <= end_id <= total):
            print(f"Range must be within 1 to {total} with start <= end. Try again.")
            continue
        selected = pending_urls[start_id - 1 : end_id]
        print(f"Selected {len(selected)} URL(s) (IDs {start_id} to {end_id}).")
        return selected


def _run_update_file_mode(args: argparse.Namespace, list_kind: str = "manhwa") -> None:
    mode_title = "Mode: URL List IMAGES" if list_kind == "images" else "Mode: URL List Manhwa - Manga"
    _refresh_interactive_screen(mode_title)
    output_text = args.output or _prompt_output_location()
    output_root = Path(output_text).expanduser().resolve()
    output_root.mkdir(parents=True, exist_ok=True)

    if list_kind == "images":
        img_file = output_root / "URL List IMAGES.txt"
        if not img_file.is_file() and (output_root / "URL List IMAGES").is_file():
            img_file = output_root / "URL List IMAGES"
        _run_update_images_list(args, output_root, img_file)
        return

    update_file = output_root / "URL List Manhwa - Manga.txt"
    if not update_file.is_file() and (output_root / "URL List Manhwa - Manga").is_file():
        update_file = output_root / "URL List Manhwa - Manga"

    series_urls = _prompt_or_load_url_list_file(update_file, "Series")
    if not series_urls:
        print(f"\n{update_file.name} contains no valid URLs.")
        return
    deduped_existing = _dedupe_uncensored_vs_standard_pdfs(output_root)
    if deduped_existing:
        print(f"\nCleaned up {deduped_existing} existing standard PDF(s) that already had uncensored versions.")
    processed_map = _load_processed_map(output_root)
    for u in series_urls:
        norm_u = u.rstrip("/")
        if norm_u not in processed_map:
            existing_inside = _find_existing_series_folder(output_root, u)
            if existing_inside is not None:
                processed_map[norm_u] = existing_inside
                _append_processed_url(output_root, u, existing_inside)
    pending_urls = [u for u in series_urls if u.rstrip("/") not in processed_map]
    already_processed_urls = [u for u in series_urls if u.rstrip("/") in processed_map]

    if not pending_urls:
        print(
            f"\nURLs not downloaded yet: 0 (already inside {output_root}: {len(already_processed_urls)}). "
            "(Use Mode 7 to check & repair PDFs.)"
        )
        return

    pending_urls = _select_pending_url_range(pending_urls, len(already_processed_urls), output_root.name)
    configs: list[dict] = []
    for idx, url in enumerate(pending_urls, start=1):
        print(f"\n--- Series {idx}/{len(pending_urls)}: {url} ---")
        print("Content rating:\n  1) SFW\n  2) NSFW")
        rating_choice = _prompt_validated("Choose content rating", _validate_range_content, "Enter 1 or 2.")
        rating = "SFW" if rating_choice == "1" else "NSFW"

        print("Content type:\n  1) images\n  2) manga-manhwa")
        type_choice = _prompt_validated("Choose content type", _validate_range_content, "Enter 1 or 2.")
        content_type = "images" if type_choice == "1" else "manga-manhwa"

        manga_type = None
        if content_type == "manga-manhwa":
            print("Manga type:\n  1) Manga\n  2) Manhwa")
            mt_choice = _prompt_validated("Choose manga type", _validate_range_content, "Enter 1 or 2.")
            manga_type = "Manga" if mt_choice == "1" else "Manhwa"

        print("Series status:\n  1) Complete\n  2) On Going")
        status_choice = _prompt_validated("Choose series status", _validate_manga_status, "Enter 1 or 2.")
        status = "Complete" if status_choice == "1" else "On Going"
        edition_mode = "both"

        if content_type == "images":
            group_parent = output_root / "images" / rating
        else:
            group_parent = output_root / "manga-manhwa" / rating / (manga_type or "Manga")
        group_name = _select_update_group(group_parent)
        series_title = _series_name_from_url(url)
        series_dir = group_parent / group_name / f"{series_title} ({status})"

        configs.append({
            "url": url,
            "rating": rating,
            "content_type": content_type,
            "manga_type": manga_type,
            "status": status,
            "edition": edition_mode,
            "group": group_name,
            "series_dir": series_dir,
        })

    print("\n=== Summary ===")
    for idx, cfg in enumerate(configs, start=1):
        kind = f"{cfg['content_type']} / {cfg['manga_type']}" if cfg["manga_type"] else cfg["content_type"]
        print(f"  {idx}) {cfg['url']}")
        print(f"     [{cfg['rating']}] {kind} | {cfg['status']} | Edition: {cfg['edition']} | Group: {cfg['group']}")
        print(f"     -> {cfg['series_dir']}")

    print("\nReady to download all?\n  1) Yes\n  2) Cancel")
    confirm = _prompt_validated("Confirm", _validate_range_content, "Enter 1 for Yes or 2 to Cancel.", "1")
    if confirm != "1":
        print("Cancelled.")
        return

    workers = args.workers if args.workers is not None else 30
    use_browser = args.render if args.render is not None else True

    with _Mode5Browser(args.timeout, use_browser=use_browser) as browser:
        for idx, cfg in enumerate(configs, start=1):
            series_url = cfg["url"]
            series_dir: Path = cfg["series_dir"]
            series_dir.mkdir(parents=True, exist_ok=True)
            print(f"\n[{idx}/{len(configs)}] Processing {series_url}")

            try:
                html, _ = browser.fetch_html(series_url, scroll=False)
            except Exception as error:
                print(f"  Failed to load series page: {error}")
                continue

            parser = SeriesPageParser(series_url)
            parser.feed(html)

            # 1. Cover image -> cover.webp
            cover_src = parser.cover_url or (
                urldefrag(urljoin(series_url, parser.og_image))[0] if parser.og_image else None
            )
            if cover_src:
                try:
                    c_data, _, _ = _fetch(cover_src, args.timeout, referer=series_url)
                    if _save_bytes_as_webp(c_data, series_dir / "cover.webp", cover_src):
                        print("  Saved cover.webp")
                except Exception as error:
                    print(f"  Could not download cover: {error}")

            # 2. Synopsis -> story.txt
            synopsis = "\n".join(parser.synopsis_parts).strip() or (parser.meta_description or "").strip()
            if synopsis:
                (series_dir / "story.txt").write_text(synopsis + "\n", encoding="utf-8")
                print("  Saved story.txt")

            # 3. Characters -> Characters/*.webp
            if parser.characters:
                chars_dir = series_dir / "Characters"
                chars_dir.mkdir(parents=True, exist_ok=True)
                saved_chars = 0
                for c_idx, (char_url, char_name) in enumerate(parser.characters, start=1):
                    try:
                        ch_data, _, _ = _fetch(char_url, args.timeout, referer=series_url)
                        base_name = _sanitize_filename(char_name or Path(urlparse(char_url).path).stem, f"character_{c_idx}")
                        if _save_bytes_as_webp(ch_data, chars_dir / f"{base_name}.webp", char_url):
                            saved_chars += 1
                    except Exception:
                        pass
                print(f"  Saved {saved_chars} character image(s) in Characters/")

            # 4. Chapter discovery based on chosen edition mode
            edition_mode = cfg.get("edition", "both")
            standard_chapters = _collect_paginated_chapters(browser, series_url, parser)
            uncensored_chapters: dict[str, str] = {}
            current_edition = next(
                (val.lower() for key, val in parse_qsl(urlparse(series_url).query) if key.lower() == "edition"),
                "standard",
            )
            if current_edition == "uncensored":
                uncensored_chapters = standard_chapters
                standard_chapters = {}
                if edition_mode in {"both", "standard"} and parser.edition_urls.get("standard"):
                    std_url = parser.edition_urls["standard"]
                    try:
                        std_html, _ = browser.fetch_html(std_url, scroll=False)
                        std_parser = SeriesPageParser(std_url)
                        std_parser.feed(std_html)
                        standard_chapters = _collect_paginated_chapters(browser, std_url, std_parser)
                    except Exception as error:
                        print(f"  Could not load standard edition continuation: {error}")
            elif edition_mode in {"both", "uncensored"} and parser.edition_urls.get("uncensored"):
                unc_url = parser.edition_urls["uncensored"]
                try:
                    unc_html, _ = browser.fetch_html(unc_url, scroll=False)
                    unc_parser = SeriesPageParser(unc_url)
                    unc_parser.feed(unc_html)
                    uncensored_chapters = _collect_paginated_chapters(browser, unc_url, unc_parser)
                except Exception as error:
                    print(f"  Could not load uncensored edition: {error}")

            unc_norms: set[str] = set()
            if edition_mode == "standard":
                chapters = sorted(standard_chapters.items(), key=lambda item: _chapter_sort_key(item[0]))
            elif edition_mode == "uncensored":
                for label, ch_url in uncensored_chapters.items():
                    unc_norms.add(re.sub(r"-uncensored$", "", label, flags=re.IGNORECASE))
                chapters = sorted(
                    {re.sub(r"-uncensored$", "", k, flags=re.IGNORECASE): v for k, v in uncensored_chapters.items()}.items(),
                    key=lambda item: _chapter_sort_key(item[0]),
                )
            elif uncensored_chapters:
                merged_chapters: dict[str, str] = {}
                for label, ch_url in standard_chapters.items():
                    norm = re.sub(r"-uncensored$", "", label, flags=re.IGNORECASE)
                    merged_chapters[norm] = ch_url
                for label, ch_url in uncensored_chapters.items():
                    norm = re.sub(r"-uncensored$", "", label, flags=re.IGNORECASE)
                    merged_chapters[norm] = ch_url
                    unc_norms.add(norm)
                chapters = sorted(merged_chapters.items(), key=lambda item: _chapter_sort_key(item[0]))
                std_cont = sum(1 for norm, _ in chapters if norm not in unc_norms)
                print(f"  Using {len(unc_norms)} uncensored chapter(s) + {std_cont} standard continuation chapter(s).")
            else:
                chapters = sorted(standard_chapters.items(), key=lambda item: _chapter_sort_key(item[0]))

            if not chapters:
                print("  No chapter links in HTML; probing chapter URLs via parallel HEAD requests...")
                chapters = _head_probe_chapters(series_url, args.timeout)

            print(f"  Discovered {len(chapters)} chapter(s).")
            excluded_urls = {u for u in (cover_src,) if u} | {u for u, _ in parser.characters}
            chapter_folders: list[Path] = []
            logged_urls = [series_url]

            series_manifest = _read_manifest(series_dir)
            done_uncensored = set(series_manifest.get("uncensored_chapters", []))
            verify_pages = bool(cfg.get("verify_pages"))
            has_incomplete_chapters = False

            for ch_label, ch_url in chapters:
                is_unc = ch_label in unc_norms
                existing_pdf = _find_chapter_pdf(series_dir, ch_label)
                if not verify_pages and is_unc and ch_label in done_uncensored and existing_pdf is not None:
                    continue

                logged_urls.append(ch_url)
                tag = " [uncensored]" if is_unc else ""
                print(f"  Scanning chapter-{ch_label}{tag}: {ch_url}")
                try:
                    _, ch_images = browser.fetch_html(ch_url, scroll=True)
                except Exception as error:
                    print(f"    Failed to scan chapter-{ch_label}: {error}")
                    has_incomplete_chapters = True
                    continue
                ch_images = [
                    u for u in ch_images
                    if u not in excluded_urls and not _looks_like_video(u) and not _is_excluded_asset(u)
                ]

                if existing_pdf is not None and not (is_unc and ch_label not in done_uncensored):
                    actual_pages = _pdf_page_count(existing_pdf)
                    expected_pages = len(ch_images)
                    if actual_pages is not None and actual_pages >= expected_pages and expected_pages > 0:
                        print(f"    chapter-{ch_label}: OK ({actual_pages}/{expected_pages} pages)")
                        continue
                    print(
                        f"    chapter-{ch_label}: incomplete PDF ({actual_pages}/{expected_pages} pages); "
                        "re-downloading all pages..."
                    )
                    _remove_standard_chapter_artifacts(series_dir, ch_label)
                elif is_unc:
                    removed_old = _remove_standard_chapter_artifacts(series_dir, ch_label)
                    if removed_old:
                        print(f"  Removed standard chapter-{ch_label} to replace with uncensored.")

                ch_dir = series_dir / (f"chapter-{ch_label}-uncensored" if is_unc else f"chapter-{ch_label}")
                jobs = [(img_url, ch_url, ch_dir) for img_url in ch_images]
                _, _, failed = download_images(jobs, args.timeout, min(workers, 12), deduplicate_content=False)
                if failed > 0:
                    print(f"  Retrying {failed} failed page(s) in chapter-{ch_label} with lower concurrency...")
                    _, _, failed = download_images(jobs, args.timeout * 1.5, min(workers, 4), deduplicate_content=False)
                if failed > 0:
                    print(
                        f"  WARNING: chapter-{ch_label} still has {failed} missing page(s); "
                        "skipping PDF conversion so no incomplete PDF is created."
                    )
                    has_incomplete_chapters = True
                else:
                    chapter_folders.append(ch_dir)
                    if is_unc:
                        done_uncensored.add(ch_label)

            if chapter_folders:
                _convert_chapters_to_pdfs(chapter_folders, series_dir)
                series_manifest["uncensored_chapters"] = sorted(done_uncensored, key=_chapter_sort_key)
                _write_manifest(series_dir, series_manifest)

            removed = _cleanup_excluded_files(series_dir)
            if removed:
                print(f"  Cleaned up {removed} excluded file(s) (.avif / logo).")

            if not has_incomplete_chapters:
                _append_processed_url(output_root, series_url, series_dir)
                print(f"  Completed: {series_dir}")
            else:
                print(f"  Partially downloaded (some chapters had missing pages): {series_dir}")
            _append_timestamped_log(output_root, logged_urls)


def _discover_groups_and_series(output_root: Path) -> dict[Path, list[Path]]:
    """Group downloaded series folders by their parent group directory."""
    groups: dict[Path, list[Path]] = {}
    if not output_root.is_dir():
        return groups
    seen_series: set[Path] = set()
    for path in sorted(output_root.rglob("*"), key=lambda p: str(p).casefold()):
        if not path.is_dir():
            continue
        if path.name.casefold() in {"characters", "images", "manga-manhwa", "chapter pdfs", "random images"}:
            continue
        if re.fullmatch(r"chapter-\d+(?:\.\d+)?(?:-uncensored)?", path.name, re.IGNORECASE):
            continue
        has_pdfs_or_meta = any(
            child.is_file() and (child.suffix.lower() == ".pdf" or child.name.lower() in {"cover.webp", "story.txt"})
            for child in path.iterdir()
        )
        if has_pdfs_or_meta and path not in seen_series:
            seen_series.add(path)
            groups.setdefault(path.parent, []).append(path)
    return groups


def _find_url_for_series_dir(output_root: Path, series_dir: Path, processed_map: dict[str, Path | None]) -> str | None:
    resolved_target = os.path.normcase(str(series_dir.resolve()))
    for url, mapped_dir in processed_map.items():
        if mapped_dir is not None and os.path.normcase(str(mapped_dir.resolve())) == resolved_target:
            return url
    expected_prefix = re.sub(r"\s*\((?:Complete|On Going)\)\s*$", "", series_dir.name, flags=re.IGNORECASE).strip().casefold()
    for url in processed_map:
        if _series_name_from_url(url).casefold() == expected_prefix:
            return url
    log_path = output_root / "log.txt"
    if log_path.is_file():
        for line in reversed(log_path.read_text(encoding="utf-8", errors="replace").splitlines()):
            m = re.search(r"https?://\S+", line)
            if m:
                candidate = m.group(0).rstrip("/")
                if "/chapter-" not in candidate.lower() and _series_name_from_url(candidate).casefold() == expected_prefix:
                    return candidate
    return None


def _fast_scan_chapter_images(
    ch_url: str,
    timeout: float,
    excluded_urls: set[str],
) -> list[str] | None:
    """Fast SSR scan for chapter page URLs; returns None if browser fallback is needed."""
    try:
        data, _, _ = _fetch(ch_url, timeout, retries=2)
        html = data.decode("utf-8", errors="replace")
        script_urls = _extract_chapter_script_urls(html, ch_url)
        if len([u for u in script_urls if "/pages/" in urlparse(u).path.lower()]) >= 2:
            abs_urls = _absolute_urls(ch_url, script_urls)
            return [
                u for u in abs_urls
                if u not in excluded_urls and not _looks_like_video(u) and not _is_excluded_asset(u)
            ]
    except Exception:
        pass
    return None


def _run_check_mode(args: argparse.Namespace) -> None:
    _refresh_interactive_screen("Mode: Check & repair PDFs")
    output_text = args.output or _prompt_output_location()
    output_root = Path(output_text).expanduser().resolve()
    deduped = _dedupe_uncensored_vs_standard_pdfs(output_root)
    if deduped:
        print(f"\nCleaned up {deduped} standard PDF(s) superseded by uncensored versions.")

    groups = _discover_groups_and_series(output_root)
    if not groups:
        print(f"\nNo downloaded series folders found under {output_root}.")
        return

    group_list = sorted(groups.keys(), key=lambda p: str(p).casefold())
    print("\nSelect a group folder to check:")
    for idx, grp in enumerate(group_list, start=1):
        try:
            rel = grp.relative_to(output_root)
        except ValueError:
            rel = grp
        print(f"  {idx}) {rel} ({len(groups[grp])} series)")
    all_groups_opt = len(group_list) + 1
    print(f"  {all_groups_opt}) All groups")

    def validate_grp(val: str) -> None:
        if not val.isdigit() or not 1 <= int(val) <= all_groups_opt:
            raise ValueError(f"Choose 1 to {all_groups_opt}")

    grp_choice = int(_prompt_validated("Choose group", validate_grp, f"Enter 1 to {all_groups_opt}."))
    if grp_choice == all_groups_opt:
        selected_series = [s_dir for grp in group_list for s_dir in groups[grp]]
    else:
        chosen_grp = group_list[grp_choice - 1]
        series_in_grp = sorted(groups[chosen_grp], key=lambda p: p.name.casefold())
        print(f"\nManhwa / series in {chosen_grp.name}:")
        for idx, s_dir in enumerate(series_in_grp, start=1):
            print(f"  {idx}) {s_dir.name}")
        all_series_opt = len(series_in_grp) + 1
        print(f"  {all_series_opt}) All series in this group")

        def validate_series(val: str) -> None:
            if not val.isdigit() or not 1 <= int(val) <= all_series_opt:
                raise ValueError(f"Choose 1 to {all_series_opt}")

        s_choice = int(_prompt_validated("Choose series", validate_series, f"Enter 1 to {all_series_opt}."))
        selected_series = series_in_grp if s_choice == all_series_opt else [series_in_grp[s_choice - 1]]

    processed_map = _load_processed_map(output_root)
    workers = args.workers if args.workers is not None else 12
    use_browser = args.render if args.render is not None else True

    good_groups: set[Path] = set()
    bad_groups: set[Path] = set()
    good_folders = 0
    bad_folders = 0
    good_chapters = 0
    bad_chapters = 0
    # Each repair entry: (group_dir, series_dir, series_url, broken_chapters, unc_norms)
    # broken_chapters item: (ch_label, ch_url, ch_images, reason)
    repair_plan: list[tuple[Path, Path, str | None, list[tuple[str, str, list[str], str]], set[str]]] = []

    print(f"\nScanning {len(selected_series)} folder(s) across {len({s.parent for s in selected_series})} group(s)...")

    with _Mode5Browser(args.timeout, use_browser=use_browser) as browser:
        for idx, series_dir in enumerate(selected_series, start=1):
            group_dir = series_dir.parent
            series_url = _find_url_for_series_dir(output_root, series_dir, processed_map)
            print(f"\n[{idx}/{len(selected_series)}] Checking {group_dir.name} / {series_dir.name}")

            # 1. Local PDF damage check
            damaged_local: list[Path] = []
            local_pdfs = sorted(
                (p for p in series_dir.iterdir() if p.is_file() and p.suffix.lower() == ".pdf"),
                key=lambda p: p.name.casefold(),
            )
            for pdf_file in local_pdfs:
                pg = _pdf_page_count(pdf_file)
                if pg is None or pg <= 0:
                    damaged_local.append(pdf_file)

            if not series_url:
                if damaged_local:
                    bad_folders += 1
                    bad_groups.add(group_dir)
                    bad_chapters += len(damaged_local)
                    issues = [(p.stem, "", [], "DAMAGED PDF (no URL saved)") for p in damaged_local]
                    repair_plan.append((group_dir, series_dir, None, issues, set()))
                    print(f"  Found {len(damaged_local)} damaged PDF(s), no saved URL.")
                else:
                    good_folders += 1
                    good_groups.add(group_dir)
                    good_chapters += len(local_pdfs)
                    print(f"  Local check OK: {len(local_pdfs)} PDF(s) readable (no saved URL for online page count).")
                continue

            try:
                html, _ = browser.fetch_html(series_url, scroll=False)
            except Exception as error:
                bad_folders += 1
                bad_groups.add(group_dir)
                repair_plan.append((group_dir, series_dir, series_url, [("series", series_url, [], f"SCAN ERROR: {error}")], set()))
                print(f"  Failed to load series page: {error}")
                continue

            parser = SeriesPageParser(series_url)
            parser.feed(html)
            standard_chapters = _collect_paginated_chapters(browser, series_url, parser)
            uncensored_chapters: dict[str, str] = {}
            current_edition = next(
                (val.lower() for key, val in parse_qsl(urlparse(series_url).query) if key.lower() == "edition"),
                "standard",
            )
            if current_edition == "uncensored":
                uncensored_chapters = standard_chapters
                standard_chapters = {}
                if parser.edition_urls.get("standard"):
                    try:
                        std_html, _ = browser.fetch_html(parser.edition_urls["standard"], scroll=False)
                        std_parser = SeriesPageParser(parser.edition_urls["standard"])
                        std_parser.feed(std_html)
                        standard_chapters = _collect_paginated_chapters(browser, parser.edition_urls["standard"], std_parser)
                    except Exception:
                        pass
            elif parser.edition_urls.get("uncensored"):
                try:
                    unc_html, _ = browser.fetch_html(parser.edition_urls["uncensored"], scroll=False)
                    unc_parser = SeriesPageParser(parser.edition_urls["uncensored"])
                    unc_parser.feed(unc_html)
                    uncensored_chapters = _collect_paginated_chapters(browser, parser.edition_urls["uncensored"], unc_parser)
                except Exception:
                    pass

            unc_norms: set[str] = set()
            merged: dict[str, str] = {}
            for label, ch_url in standard_chapters.items():
                merged[re.sub(r"-uncensored$", "", label, flags=re.IGNORECASE)] = ch_url
            for label, ch_url in uncensored_chapters.items():
                norm = re.sub(r"-uncensored$", "", label, flags=re.IGNORECASE)
                merged[norm] = ch_url
                unc_norms.add(norm)
            chapters = sorted(merged.items(), key=lambda item: _chapter_sort_key(item[0]))
            if not chapters:
                chapters = _head_probe_chapters(series_url, args.timeout)

            cover_src = parser.cover_url or (
                urldefrag(urljoin(series_url, parser.og_image))[0] if parser.og_image else None
            )
            excluded_urls = {u for u in (cover_src,) if u} | {u for u, _ in parser.characters}

            # Fast parallel SSR scan of all chapters
            chapter_images_map: dict[str, list[str]] = {}
            with ThreadPoolExecutor(max_workers=min(workers, 12)) as pool:
                future_map = {
                    pool.submit(_fast_scan_chapter_images, ch_url, args.timeout, excluded_urls): (ch_label, ch_url)
                    for ch_label, ch_url in chapters
                }
                for future in as_completed(future_map):
                    ch_label, _ = future_map[future]
                    res = future.result()
                    if res is not None:
                        chapter_images_map[ch_label] = res

            folder_broken: list[tuple[str, str, list[str], str]] = []
            folder_ok = 0
            for ch_label, ch_url in chapters:
                is_unc = ch_label in unc_norms
                ch_images = chapter_images_map.get(ch_label)
                if ch_images is None:
                    try:
                        _, raw_imgs = browser.fetch_html(ch_url, scroll=True)
                        ch_images = [
                            u for u in raw_imgs
                            if u not in excluded_urls and not _looks_like_video(u) and not _is_excluded_asset(u)
                        ]
                    except Exception as error:
                        folder_broken.append((ch_label, ch_url, [], f"SCAN ERROR ({error})"))
                        continue

                existing_pdf = _find_chapter_pdf(series_dir, ch_label)
                actual = _pdf_page_count(existing_pdf) if existing_pdf else None
                expected = len(ch_images)
                needs_unc_upgrade = is_unc and existing_pdf is not None and "-uncensored" not in existing_pdf.name.lower()

                if existing_pdf is None:
                    folder_broken.append((ch_label, ch_url, ch_images, f"MISSING (0/{expected})"))
                elif actual is None or actual <= 0:
                    folder_broken.append((ch_label, ch_url, ch_images, f"DAMAGED PDF (expected {expected})"))
                elif actual < expected:
                    folder_broken.append((ch_label, ch_url, ch_images, f"INCOMPLETE ({actual}/{expected})"))
                elif needs_unc_upgrade:
                    folder_broken.append((ch_label, ch_url, ch_images, f"STANDARD ({actual}/{expected}) -> Uncensored available"))
                else:
                    folder_ok += 1

            good_chapters += folder_ok
            if folder_broken:
                bad_folders += 1
                bad_groups.add(group_dir)
                bad_chapters += len(folder_broken)
                repair_plan.append((group_dir, series_dir, series_url, folder_broken, unc_norms))
                print(f"  Result: {folder_ok} healthy, {len(folder_broken)} broken/missing")
            else:
                good_folders += 1
                good_groups.add(group_dir)
                print(f"  Result: all {folder_ok} chapter(s) healthy!")

    healthy_only_groups = len(good_groups - bad_groups)
    print("\n" + "=" * 54)
    print("CHECK SUMMARY")
    print("=" * 54)
    print(f"  Groups:   {healthy_only_groups} good | {len(bad_groups)} bad")
    print(f"  Folders:  {good_folders} good | {bad_folders} bad")
    print(f"  Chapters: {good_chapters} good | {bad_chapters} bad")

    if not repair_plan:
        print("\nAll checked groups, folders, and chapters are healthy!")
        return

    print("\nIssues found:")
    for group_dir, series_dir, _, issues, unc_norms in repair_plan:
        print(f"  Group: {group_dir.name} | Folder: {series_dir.name}")
        for ch_label, _, _, reason in issues:
            ed_tag = "[Uncensored]" if ch_label in unc_norms else "[Standard]"
            print(f"    - chapter-{ch_label} {ed_tag}: {reason}")

    repairable_count = sum(
        1 for _, _, s_url, issues, _ in repair_plan for _, _, imgs, _ in issues if s_url and imgs
    )
    if repairable_count == 0:
        print("\nNo downloadable repairs available for the listed issues.")
        return

    print(f"\nRepair ONLY the {repairable_count} broken/missing chapter(s) listed above?")
    print("  1) Yes, repair broken/missing chapters only")
    print("  2) No, exit without changes")
    confirm = _prompt_validated("Choose an option", _validate_range_content, "Enter 1 or 2.", "1")
    if confirm != "1":
        print("Skipped repairs. No files were changed.")
        return

    with _Mode5Browser(args.timeout, use_browser=use_browser) as browser:
        for group_dir, series_dir, series_url, issues, unc_norms in repair_plan:
            if not series_url:
                continue
            downloadable = [(lbl, u, imgs) for lbl, u, imgs, _ in issues if imgs]
            if not downloadable:
                continue
            print(f"\nRepairing {len(downloadable)} chapter(s) in {group_dir.name} / {series_dir.name}...")
            chapter_folders: list[Path] = []
            has_incomplete = False
            for ch_label, ch_url, ch_images in downloadable:
                is_unc = ch_label in unc_norms
                _remove_standard_chapter_artifacts(series_dir, ch_label)
                ch_dir = series_dir / (f"chapter-{ch_label}-uncensored" if is_unc else f"chapter-{ch_label}")
                jobs = [(img_url, ch_url, ch_dir) for img_url in ch_images]
                _, _, failed = download_images(jobs, args.timeout, min(workers, 12), deduplicate_content=False)
                if failed > 0:
                    print(f"  Retrying {failed} failed page(s) in chapter-{ch_label}...")
                    _, _, failed = download_images(jobs, args.timeout * 1.5, min(workers, 4), deduplicate_content=False)
                if failed > 0:
                    print(f"  WARNING: chapter-{ch_label} still missing {failed} page(s); PDF not built.")
                    has_incomplete = True
                else:
                    chapter_folders.append(ch_dir)

            if chapter_folders:
                _convert_chapters_to_pdfs(chapter_folders, series_dir)
            _cleanup_excluded_files(series_dir)
            if not has_incomplete:
                _append_processed_url(output_root, series_url, series_dir)
                print(f"  Repaired: {series_dir}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Download images referenced by a web page into a local folder."
    )
    parser.add_argument("--url", action="append", help="Page URL or sub-URL to scan; repeat for multiple pages")
    parser.add_argument("--base-url", help="Website base URL when --url is relative")
    parser.add_argument("--folder", help="Name of the folder to create")
    parser.add_argument("--output", help="Parent output location (interactive default: Pictures/Output-Scrapping)")
    parser.add_argument("--timeout", type=float, default=20, help="Per-request timeout in seconds (default: 20)")
    parser.add_argument("--max-images", type=int, default=0, help="Maximum images to download; 0 means no limit")
    parser.add_argument(
        "--media", help="Comma-separated types to download: images,gifs,videos (default: images)"
    )
    parser.add_argument(
        "--workers", type=int, default=None,
        help="Number of simultaneous image downloads (1-64; default: 30)",
    )
    render_group = parser.add_mutually_exclusive_group()
    render_group.add_argument(
        "--render", dest="render", action="store_true",
        help="Use headless Chromium to find JavaScript-rendered and lazy-loaded images",
    )
    render_group.add_argument(
        "--no-render", dest="render", action="store_false",
        help="Use basic HTML mode instead of a browser",
    )
    parser.set_defaults(render=None)
    return parser


def _run_main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    if args.url is None:
        _clear_terminal()
        _show_banner()
    if args.timeout <= 0:
        parser.error("--timeout must be greater than zero")
    if args.max_images < 0:
        parser.error("--max-images cannot be negative")
    if args.workers is not None and not 1 <= args.workers <= 64:
        parser.error("--workers must be between 1 and 64")
    if args.media:
        try:
            _media_selection(args.media)
        except (KeyError, ValueError):
            parser.error("--media must contain images, gifs, videos, or 4 for all")

    try:
        preview: dict[int, tuple[list[str], list[str]]] = {}

        def preview_scan(page_urls: list[str]) -> None:
            preview_render = args.render if args.render is not None else True
            if len(page_urls) > 3:
                print(
                    f"URL range contains {len(page_urls)} pages. "
                    "To avoid scanning the same pages twice, page counts will be gathered after the settings below."
                )
                return
            for index, page_url in enumerate(page_urls, start=1):
                preview[index] = _discover_assets(page_url, args.timeout, preview_render, 400)
                images, videos = preview[index]
                images = [url for url in images if not _looks_like_video(url)]
                gif_count = sum(_looks_like_gif(url) for url in images)
                print(
                    f"URL {index}: pre-scan found {len(images)} image URL(s), "
                    f"including {gif_count} GIF(s), and {len(videos)} video URL(s)."
                )
            print()

        resolved = _resolve_inputs(
            args, preview_scan if args.url is None else None
        )
        if resolved is None:
            return 0
        (
            page_urls, selected_media, folder_name, output_root, max_scrolls, workers,
            interactive, manga_category, range_category, url_folder_names,
            url_group_name,
        ) = resolved
        render = args.render if args.render is not None else interactive
        if url_folder_names:
            main_folder = output_root / url_group_name if url_group_name else output_root
            while url_group_name and main_folder.exists() and interactive:
                _refresh_interactive_screen(
                    "The selected group folder already exists:",
                    str(main_folder),
                    "Updating preserves existing files and adds the URL folders inside it.",
                )
                print("  1) Update this group")
                print("  2) Choose a different group name")
                group_existing_choice = _prompt_validated(
                    "Choose an option",
                    _validate_range_content,
                    "Enter 1 to update this group or 2 to choose another group name.",
                )
                if group_existing_choice == "1":
                    break
                url_group_name = _prompt_validated(
                    "New group folder name",
                    _validate_folder_name,
                    "Enter one valid folder name without Windows-invalid characters.",
                )
                main_folder = output_root / url_group_name
        else:
            folder_parent = output_root / range_category if range_category else output_root
            main_folder = (
                folder_parent / url_group_name / folder_name
                if url_group_name
                else folder_parent / folder_name
            )
        try:
            log_path = _append_url_log(output_root, page_urls)
            print(f"URL log updated: {log_path}")
        except OSError as error:
            print(f"Could not update URL log: {error}")
        image_jobs: list[tuple[str, str, Path]] = []
        chapter_folders: list[Path] = []
        scan_started = time.monotonic()
        for index, page_url in enumerate(page_urls, start=1):
            if index in preview and (max_scrolls == 400 or not render):
                found_urls, video_urls = preview[index]
            else:
                found_urls, video_urls = _discover_assets(page_url, args.timeout, render, max_scrolls)
            if args.max_images > 0:
                found_urls = found_urls[:args.max_images]
            video_url_set = set(video_urls)
            found_urls = [url for url in found_urls if url not in video_url_set and not _looks_like_video(url)]
            if url_folder_names:
                destination = main_folder / url_folder_names[index - 1]
            elif manga_category:
                destination = main_folder / _page_output_folder(page_url, index)
                chapter_folders.append(destination)
            elif len(page_urls) > 1:
                destination = main_folder / _page_output_folder(page_url, index)
            else:
                destination = main_folder
            gif_urls = [url for url in found_urls if _looks_like_gif(url)]
            image_urls = [url for url in found_urls if not _looks_like_gif(url)]
            if "images" in selected_media:
                image_jobs.extend((image_url, page_url, destination) for image_url in image_urls)
            if "gifs" in selected_media:
                image_jobs.extend((gif_url, page_url, destination) for gif_url in gif_urls)
            if "videos" in selected_media:
                image_jobs.extend((video_url, page_url, destination) for video_url in video_urls)
            print(
                f"URL {index}: found {len(image_urls)} image(s), {len(gif_urls)} GIF(s), "
                f"and {len(video_urls)} video(s). "
                f"Estimated time left for other URLs: "
                f"{_format_duration((time.monotonic() - scan_started) / index * (len(page_urls) - index))}."
            )

        print(
            f"\nFinished scanning all {len(page_urls)} URL(s); "
            f"scan time left: {_format_duration(0)}."
        )
        print(f"\nSelected media: {', '.join(sorted(selected_media))}")
        if url_folder_names:
            if url_group_name:
                print(f"Group folder: {url_group_name}")
            for index, name in enumerate(url_folder_names, start=1):
                print(f"URL {index} folder: {name}")
        elif range_category == "Chapter PDFs":
            suffix = f"\\{url_group_name}" if url_group_name else ""
            print(f"Folder name: Chapter PDFs{suffix}\\{folder_name}")
        elif range_category:
            suffix = f"\\{url_group_name}" if url_group_name else ""
            print(f"Folder name: {range_category}{suffix}\\{folder_name}")
        else:
            prefix = f"{url_group_name}\\" if url_group_name else ""
            print(f"Folder name: {prefix}{folder_name}")
        print(f"Output path: {main_folder}\n")
        saved, skipped, failed = download_images(image_jobs, args.timeout, workers)
        if manga_category:
            _convert_chapters_to_pdfs(chapter_folders, main_folder)
    except (ValueError, HTTPError, URLError, TimeoutError, OSError, RuntimeError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1

    print(f"\nFinished. Downloaded {saved} file(s); skipped {skipped} duplicate/existing file(s); failed {failed}.")
    if url_folder_names:
        print("Folders:")
        for name in url_folder_names:
            print(f"  {main_folder / name}")
    else:
        print(f"Folder: {main_folder}")
    return 0


def main() -> int:
    interactive_run = not any(
        argument == "--url" or argument.startswith("--url=")
        for argument in sys.argv[1:]
    )
    try:
        while True:
            result = _run_main()
            if result != 0 or not interactive_run:
                return result
            input("\nPress Enter to return to URL mode: ")
    except KeyboardInterrupt:
        print("\nCancelled by user. The scraper stopped without an error.")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
