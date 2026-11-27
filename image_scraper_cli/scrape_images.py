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
    "diamond",
    "logofull",
    "logomobile",
    "logoshort",
)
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
    return any(term in normalized for term in EXCLUDED_ASSET_TERMS)


def _validated_http_url(value: str) -> str:
    parsed = urlparse(value.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("URL must start with http:// or https://")
    return value.strip()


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


def _fetch(url: str, timeout: float, referer: str | None = None) -> tuple[bytes, str, str | None]:
    headers = {
        "User-Agent": USER_AGENT,
        # Prefer JPEG/PNG when a server supports content negotiation. Advertising
        # WebP here can make some sites return WebP even for a generic image URL.
        "Accept": "image/jpeg,image/png,image/gif,image/svg+xml,*/*;q=0.5",
    }
    if referer:
        headers["Referer"] = referer
    request = Request(url, headers=headers)
    with urlopen(request, timeout=timeout) as response:
        data = response.read()
        content_type = response.headers.get_content_type().lower()
        disposition = response.headers.get("Content-Disposition")
    return data, content_type, disposition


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
        chapter_match = re.fullmatch(r"chapter-(\d+)", chapter_name, re.IGNORECASE)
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
        next_version = versions[-1][0] + 1 if versions else 1
        output_name = f"{pdf_stem}{f'_{next_version}' if next_version > 1 else ''}.pdf"
        output_pdf = output_folder / output_name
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
                pending_pdf.unlink()
                print(f"Created PDF: {output_pdf.name} (includes previous pages and {len(pages)} new page(s))")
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
    if converted:
        print(f"Created or updated {converted} chapter PDF(s) in {output_folder}.")
    else:
        print(f"Chapter PDFs are saved in {output_folder}.")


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
                if not is_media:
                    skipped_non_media += 1
                    skip_messages.append(
                        f"Skipped non-media page response: {image_url} (the URL opens a page, not a direct media file)"
                    )
                else:
                    filename = _filename_for(image_url, content_type, disposition)
                    digest = hashlib.sha256(data).hexdigest()
                    duplicate_path = known_digests[destination].get(digest)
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
                            if _file_digest(target) == digest:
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
    if value not in {"0", "1", "2", "3", "4"}:
        raise ValueError("Choose 0, 1, 2, 3, or 4")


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


def _prompt_output_location(default: str | None = None) -> str:
    default_path = Path(default).expanduser() if default else Path.home() / "Pictures" / "Output-Scrapping"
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
) -> tuple[list[str], set[str], str, Path, int, int, bool, str | None, str | None, list[str] | None, str | None]:
    interactive = args.url is None
    is_range_mode = False
    url_folder_names = None
    url_group_name = None
    if args.url:
        raw_urls = args.url
    else:
        print("\nURL modes:")
        print("  1) One URL")
        print("  2) Multiple URLs")
        print("  3) URL number range")
        print("  4) Multiple number ranges")
        print("  0) Exit")
        mode = _prompt_validated(
            "Choose URL mode",
            _validate_url_mode,
            "Enter 0, 1, 2, 3, or 4.",
            "1",
        )
        if mode == "0":
            raise SystemExit(0)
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

        (
            page_urls, selected_media, folder_name, output_root, max_scrolls, workers,
            interactive, manga_category, range_category, url_folder_names,
            url_group_name,
        ) = _resolve_inputs(
            args, preview_scan if args.url is None else None
        )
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
