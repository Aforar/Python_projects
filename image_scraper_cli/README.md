# Image Scraper CLI

A Python command-line tool for saving images, GIFs, and videos referenced by web pages. It supports JavaScript-rendered pages, lazy-loaded media, numbered URL ranges, duplicate detection, and converting a range of chapter pages into PDFs.

## Requirements

- Python 3.10 or newer
- Internet access to the pages and media hosts
- Pillow and pypdf for chapter PDF creation and updates
- Playwright and Chromium for browser-rendered pages

## Install

Open PowerShell in this folder and install the project:

```powershell
python -m pip install -e ".[browser]"
python -m playwright install chromium
```

Pillow and pypdf are installed as project dependencies. Browser mode is enabled automatically when you run the interactive CLI.

## Interactive use

Start the CLI:

```powershell
python scrape_images.py
```

Choose a URL mode:

1. **One URL** — enter a page URL or a relative path.
2. **Multiple URLs** — enter a URL, then enter its unique folder name. Repeat for each URL; press Enter at the next URL prompt to finish. Optionally choose a group folder to contain all the named URL folders.
3. **URL number range** — enter the first and last URLs. They must use the same website and URL pattern, with one changing number. Prefixes and suffixes are preserved. For example, `/g/12345/1/` through `/g/12345/20/` or `/chapter-6-view` through `/chapter-10-view` expands every URL, including both endpoints.
4. **Multiple number ranges** — enter start and end URLs for each range, then choose whether to add another pair. All expanded URLs are downloaded into the same folder name you enter.
0. **Exit** — close the interactive program. After a download finishes, review the result and press Enter to return to this URL mode menu.

For a number range, choose **Chapter pages** to save the page images as one PDF per URL, or **Random images** to save media normally. For other modes, choose images, GIFs, videos, or a combination such as `1,3`.

For chapter / manga downloads, choose **Complete** or **On Going**. The selected status is added to the destination folder name, such as `abc (Complete)`.

Every URL mode offers an optional group folder. For manga/chapter downloads, previously created groups for the selected output and category are offered again. For multiple URLs, the group contains each URL's named subfolder; for one URL or a range, it contains the named download folder. Then choose the number of concurrent downloads (default: 30) and select the output location. The default is `Pictures\Output-Scrapping` under your Windows user profile. Enter `B` at the output prompt to open a folder picker.

Interactive mode uses a browser to find JavaScript-rendered and lazy-loaded media. It recognizes image formats supplied in URL query parameters and requests the original size for supported X media URLs when available. Scrolling stops after the page remains idle at the bottom, with a safety limit of 400 scroll steps. Progress updates include an estimated time left for the current page and remaining URLs. Invalid inputs are explained and requested again.

For X profile pages, the scraper first tries to attach to Brave on `127.0.0.1:9222` so it can use your existing X login. If it cannot connect, the CLI explains how to open `brave://inspect/#remote-debugging`, enable **Allow remote debugging for this browser instance**, approve Brave's permission prompt, and check `http://127.0.0.1:9222/json/version`. Remote debugging gives the scraper access to browser data, so approve only trusted local apps. Press Enter to retry Brave; if it is still unavailable, the scraper opens a temporary visible browser. Confirm the profile's Media tab is open, then press Enter to begin scanning. When attached to Brave, the scraper closes only the tab it opened and leaves Brave running.

## Output

Number-range chapter PDFs are saved under:

```text
OUTPUT\Chapter PDFs\<folder-name>
```

Number-range random media is saved under:

```text
OUTPUT\Random Images\<folder-name>
```

Other URL modes save media under the selected folder in the output location. Existing files are preserved, already-downloaded media is skipped, and filename collisions receive a numeric suffix. PDFs retain source image dimensions and use high-quality encoding; source images are removed after successful conversion.

The output location also contains `log.txt`. Each run appends the resolved page URLs, one per line, in selection order; an optional standalone image URL is appended after them. Number ranges are recorded in ascending order, and multiple ranges stay in the order entered. Reused URLs are recorded again for each run.

## Command-line use

Download from one page without interactive prompts:

```powershell
python scrape_images.py --url "https://example.com/gallery" --folder "example-gallery" --output "D:\Pictures"
```

Repeat `--url` to scan several pages:

```powershell
python scrape_images.py --url "https://example.com/first" --url "https://example.com/second" --folder "example-gallery" --output "D:\Pictures" --workers 30
```

For a relative path, supply its website base URL:

```powershell
python scrape_images.py --url "/gallery" --base-url "https://example.com" --folder "example-gallery" --output "D:\Pictures"
```

Useful options:

- `--media images,gifs,videos` — select media types. For example, `--media gifs,videos` downloads GIFs and videos.
- `--workers 30` — set concurrent downloads; valid values are 1–64.
- `--max-images 25` — limit the number of image candidates; `0` means no limit.
- `--timeout 30` — set the request timeout in seconds.
- `--render` — use headless Chromium to find JavaScript-rendered or lazy-loaded media.
- `--no-render` — use basic HTML parsing.
- `--help` — list all options.

Duplicate tracking is stored in the user's application-data directory, outside the output folders.
