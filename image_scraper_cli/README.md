# Aforar Scraping CLI

A Python command-line utility for collecting images and videos from web pages. It supports one URL, multiple URLs, numbered URL ranges, browser-rendered pages, duplicate detection, and optional chapter-to-PDF conversion.

## Requirements

- Python 3.10 or newer
- Pillow and pypdf for PDF creation and updates
- Internet access to the pages and media hosts

Install the project and its dependencies:

```powershell
python -m pip install -e .
```

Install browser support when a site loads its media with JavaScript:

```powershell
python -m pip install -e ".[browser]"
python -m playwright install chromium
```

## Interactive use

Run:

```powershell
python scrape_images.py
```

Choose one URL, multiple URLs, or a numbered range. Range mode offers **Chapter pages** (one PDF per URL) or **Random images**. Chapter PDFs are saved in a named folder under `OUTPUT\Chapter PDFs`; random-image ranges use a named folder under `OUTPUT\Random Images`.

For other URL modes, choose which media types to download. The CLI then asks for a folder name, concurrent download count, and output location. The default output folder is `Pictures\Output-Scrapping` in the current user's profile. Type `B` at the output prompt to open the folder picker.

Invalid input is explained and prompted again. Browser scrolling is automatic and stops after the page remains idle at the bottom, with a safety ceiling of 400 steps. Interactive mode uses browser rendering automatically.

## Command-line use

```powershell
python scrape_images.py --url "https://example.com/gallery" --folder "example-gallery" --output "D:\Pictures"
```

Repeat `--url` for multiple pages. For a relative path, add `--base-url`:

```powershell
python scrape_images.py --url "/gallery" --base-url "https://example.com" --folder "example-gallery" --output "D:\Pictures"
```

Useful options:

- `--workers 30` downloads concurrently; the default is 30 and the allowed range is 1–64.
- `--media images,gifs,videos` selects media types.
- `--max-images 25` limits the number of candidate images processed.
- `--timeout 30` sets each request timeout in seconds.
- `--render` enables headless Chromium for JavaScript-rendered or lazy-loaded media.
- `--no-render` uses basic HTML parsing.
- `--help` lists all options.

Downloads are deduplicated, existing files are preserved, and filename collisions receive a numeric suffix. Duplicate-tracking data is stored in the user's application-data directory, outside download folders. PDF pages retain their original pixel dimensions and use high-quality encoding; temporary source images are removed after successful conversion.
