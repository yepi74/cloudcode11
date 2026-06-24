# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Overview

Single-script web scraper that downloads high-resolution wheel images from **blackrhinowheels.com**. Uses Playwright (headless Chromium) to bypass WAF and JavaScript-rendered content.

## Commands

```bash
# Install dependencies
pip install playwright requests beautifulsoup4
python -m playwright install chromium

# Run scraper (defaults: output=./black_rhino_images, delay=2s)
python -X utf8 blackrhino_scraper.py

# Custom output and delay
python -X utf8 blackrhino_scraper.py --output ./my_images --delay 3

# Quick Playwright connectivity test
python -c "import asyncio; from playwright.async_api import async_playwright; async def t(): async with async_playwright() as p: b=await p.chromium.launch(headless=True); pg=await b.new_page(); await pg.goto('https://www.blackrhinowheels.com/wheels/all-wheels',timeout=30000); print('OK:', await pg.title()); await b.close(); asyncio.run(t())"
```

## Architecture

### Scraping pipeline (two phases)

1. **Discovery** (`discover_models`) — Navigates `ALL_WHEELS_URL` with Playwright, paginates through all pages, extracts every wheel model URL via `document.querySelectorAll('a[href*="black-rhino-hard-alloys"]')`. Results cached to `_model_list.json`.

2. **Per-model scraping** (`scrape_model`) — For each model detail page:
   - Clicks every color swatch to collect all product images from `media/catalog/product/`
   - Finds the `wheel_name` ID, then visits `/vehicle-gallery?wheel_name=<id>`
   - Paginates the vehicle gallery listing, visits each vehicle detail page, extracts Swiper carousel images (Scene7 CDN URLs are converted to high-res versions)

### Image URL handling

- **Scene7 images** (`s7d9.scene7.com`): Strips size/rendering params, appends `?wid=3000&hei=3000&fmt=png-alpha` for max resolution
- **Media catalog images** (`media/catalog/product/`): Strips query params to get raw resolution

### Progress & resilience

- `_progress.json` tracks completed model URLs and stats — enables resume after interruption
- Progress is saved **every 5 models** (line 749), not after every model
- Browser context is refreshed every 10 models to prevent memory issues
- Image downloads skip existing files (idempotent)

### Brand detection

Regex patterns match URL prefixes: `black-rhino-hard-alloys-` → "Black Rhino", `black-rhino-hard-alloys-utv-` → "Black Rhino UTV"

### Output structure

```
black_rhino_images/
├── _progress.json          # Resume state
├── _model_list.json        # Cached model discovery
├── Black Rhino_ABRAMS/
│   ├── product/            # Product/studio images
│   └── vehicle_gallery/    # On-vehicle photos
├── Black Rhino_ATLAS/
│   └── ...
└── ...
```

## Scheduled tasks

A recurring cron job (`7,22,37,52 * * * *`) checks scraper health every 15 minutes and restarts it if not running. Defined in `.claude/scheduled_tasks.json`.

## Sandbox note

This repo runs inside a Cursor sandbox. Playwright browser binaries are in `%LOCALAPPDATA%\Temp\cursor-sandbox-cache\`. If Playwright is re-installed, run `python -m playwright install chromium` to populate the sandbox cache.
