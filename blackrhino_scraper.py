#!/usr/bin/env python3
"""
Black Rhino Wheels 高清图片爬虫
=================================
爬取 https://www.blackrhinowheels.com 所有轮毂型号的高清产品图和装车图。
图片按 品牌/型号 分文件夹存放。

依赖: pip install playwright requests beautifulsoup4
首次使用需安装浏览器: python -m playwright install chromium

用法:
    python blackrhino_scraper.py [--output <输出目录>] [--delay <秒>]

默认输出目录: ./black_rhino_images
默认请求间隔: 2 秒
"""

import argparse
import asyncio
import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path
from urllib.parse import urljoin, urlparse, parse_qs, unquote

import aiohttp
import requests
from bs4 import BeautifulSoup
from playwright.async_api import async_playwright, TimeoutError as PlaywrightTimeout

# ── 配置 ───────────────────────────────────────────────────
BASE_URL = "https://www.blackrhinowheels.com"
ALL_WHEELS_URL = f"{BASE_URL}/wheels/all-wheels"
SCENE7_BASE = "https://s7d9.scene7.com/is/image/wheelpros/"
MEDIA_BASE = f"{BASE_URL}/media/catalog/product/"

# 可配置的请求头
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/130.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

# 品牌映射（URL 前缀 → 品牌名）
BRAND_PATTERNS = [
    (re.compile(r"black-rhino-hard-alloys-utv-", re.I), "Black Rhino UTV"),
    (re.compile(r"black-rhino-hard-alloys-", re.I), "Black Rhino"),
]


def detect_brand(url: str) -> str:
    """从 URL 检测品牌名称"""
    for pattern, brand in BRAND_PATTERNS:
        if pattern.search(url):
            return brand
    # 从 URL 路径段提取
    parts = urlparse(url).path.strip("/").split("/")
    for part in parts:
        if "hard-alloys" in part:
            idx = part.index("hard-alloys")
            brand_slug = part[:idx].strip("-")
            if brand_slug:
                return brand_slug.replace("-", " ").title()
    return "Black Rhino"


def extract_model_name(url: str) -> str:
    """从 URL 提取型号名称"""
    path = urlparse(url).path.strip("/")
    # 匹配 ...hard-alloys-{model} 或 ...hard-alloys-utv-{model}
    m = re.search(r"hard-alloys-(?:utv-)?(.+)$", path, re.I)
    if m:
        return m.group(1).replace("-", " ").upper()
    return path.split("-")[-1].upper()


def sanitize_filename(name: str) -> str:
    """清理文件夹/文件名中的非法字符"""
    return re.sub(r'[<>:"/\\|?*]', "_", name).strip()


def get_highres_scene7_url(url: str) -> str:
    """
    Convert Scene7 image URL to high-res version.
    Removes $Nx$ size restriction params and other rendering modifiers.
    """
    # Remove size/rendering params like $500x$, $2200x$, :GLP-card, etc.
    url = re.sub(r"\$\d+x\d*\$\s*", "", url)
    url = re.sub(r":[A-Za-z_-]+(?:-card)?(?=\?|&|$)", "", url)
    # Remove aemtype param (rendering preset) to get raw image
    url = re.sub(r"[&?]aemtype=[^&]+", "", url)
    # Remove trailing ? or & if we cleaned everything
    url = re.sub(r"[?&]$", "", url)
    # Request max resolution
    if "?" in url:
        url += "&wid=3000&hei=3000&fmt=png-alpha"
    else:
        url += "?wid=3000&hei=3000&fmt=png-alpha"
    return url


def get_highres_media_url(url: str) -> str:
    """
    将 media/catalog/product 图片 URL 转换为高清版本。
    移除 quality/fit/height/width 限制。
    """
    parsed = urlparse(url)
    # 去掉所有 query 参数以获取原始分辨率
    # 但保留必要的缓存参数
    clean_url = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
    return clean_url


def generate_filename(url: str, prefix: str = "") -> str:
    """Generate a clean filename from an image URL"""
    parsed = urlparse(url)
    path = unquote(parsed.path)  # Decode %20 etc.
    basename = os.path.basename(path)

    if basename and "." in basename:
        name, ext = os.path.splitext(basename)
        ext = ext.split("?")[0].split("&")[0]  # Clean extension
    else:
        url_hash = hashlib.md5(url.encode()).hexdigest()[:12]
        name = url_hash
        ext = ".jpg"

    # Clean the name
    name = re.sub(r'[<>:"/\\|?*]', "_", name)
    name = name.strip().strip(".")

    # Validate extension
    valid_exts = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".tif", ".tiff"}
    if ext.lower() not in valid_exts:
        ext = ".jpg"

    if prefix:
        return f"{prefix}_{name}{ext}"
    return f"{name}{ext}"


# ── 辅助判断函数 ──────────────────────────────────────────

SCENE7_DOMAIN = "scene7.com"


def _is_scene7_url(url: str) -> bool:
    """判断是否为 Scene7 CDN 图片 URL"""
    return SCENE7_DOMAIN in url


def _is_valid_product_image(src: str) -> bool:
    """判断是否为有效的产品图片（非占位符）"""
    return "/media/catalog/product/" in src and "placeholder" not in src.lower()


# ── 核心爬虫类 ────────────────────────────────────────────


class BlackRhinoScraper:
    """Black Rhino Wheels 图片爬虫"""

    def __init__(self, output_dir: str = "./black_rhino_images", delay: float = 2.0):
        self.output_dir = Path(output_dir)
        self.delay = delay
        self.session = requests.Session()
        self.session.headers.update(HEADERS)
        self.stats = {"product_images": 0, "vehicle_images": 0, "errors": 0}
        self.progress_file = self.output_dir / "_progress.json"
        self.completed_models: set = set()
        self._http_session: aiohttp.ClientSession | None = None
        self._dl_sem = asyncio.Semaphore(10)  # Max concurrent image downloads
        self._page_sem = asyncio.Semaphore(4)  # Max concurrent vehicle pages
        self.max_vehicles = 15
        self.browser_refresh_interval = 10
        self.progress_save_interval = 5

    def _load_progress(self):
        """加载上次进度（断点续传）"""
        if self.progress_file.exists():
            try:
                data = json.loads(self.progress_file.read_text(encoding="utf-8"))
                self.completed_models = set(data.get("completed", []))
                loaded_stats = data.get("stats", {})
                if loaded_stats:
                    self.stats.update(loaded_stats)
                print(f"[*] Loaded progress: {len(self.completed_models)} models already done")
            except Exception:
                print("[!] Warning: corrupt progress file, starting fresh")

    def _save_progress(self):
        """保存当前进度"""
        data = {
            "completed": list(self.completed_models),
            "stats": self.stats,
        }
        self.progress_file.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    async def _press_escape(self, page):
        """按 Escape 关闭可能的弹窗"""
        try:
            await page.keyboard.press("Escape")
            await asyncio.sleep(0.5)
        except Exception:
            pass

    async def _dismiss_overlays(self, page):
        """关闭 JustUno 等弹窗（完整版：Escape + CSS 选择器）"""
        await self._press_escape(page)
        try:
            close_selectors = [
                ".ju_Con .ju_Close", "#ju_Con .ju_Close",
                "[class*='popup'] [class*='close']",
                "[class*='modal'] [class*='close']",
                "button[aria-label='Close']", "[data-action='close']",
                ".ju_Close", "#ju_Close",
            ]
            for sel in close_selectors:
                el = await page.query_selector(sel)
                if el:
                    await el.click(timeout=2000)
                    await asyncio.sleep(0.5)
        except Exception:
            pass

    async def discover_models(self) -> list[dict]:
        """使用 Playwright 发现所有轮毂型号（绕过 WAF）"""
        print("\n[*] Discovering all wheel models...")
        all_models = {}

        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            context = await browser.new_context(
                user_agent=HEADERS["User-Agent"],
                viewport={"width": 1920, "height": 1080},
            )
            page = await context.new_page()

            # 访问主页 (retry on timeout)
            for attempt in range(3):
                try:
                    await page.goto(ALL_WHEELS_URL, wait_until="domcontentloaded", timeout=90000)
                    await asyncio.sleep(3)
                    break
                except PlaywrightTimeout:
                    if attempt == 2:
                        raise
                    print(f"  Retry {attempt + 1}/3 for main page...")
                    await asyncio.sleep(5)

            # 尝试设置每页 48 个（减少翻页次数）
            try:
                limiter = await page.query_selector("#limiter")
                if limiter:
                    await limiter.select_option("48")
                    await page.wait_for_load_state("networkidle", timeout=30000)
                    await asyncio.sleep(3)
                    print("  [v] Set 48 items per page")
            except Exception:
                pass

            async def extract_page():
                """从当前页面提取轮毂链接"""
                return await page.evaluate("""() => {
                    const links = document.querySelectorAll('a[href*="black-rhino-hard-alloys"]');
                    const seen = new Set();
                    const result = [];
                    links.forEach(a => {
                        const href = a.href;
                        const text = a.textContent.trim();
                        if (text && !href.includes('#') && !seen.has(href)) {
                            seen.add(href);
                            result.push({url: href, name: text.toUpperCase()});
                        }
                    });
                    return result;
                }""")

            # 收集所有页面
            for page_num in range(1, 20):
                await page.wait_for_load_state("networkidle", timeout=30000)
                await asyncio.sleep(2)

                # 关闭弹窗（JustUno email signup 等）
                await self._dismiss_overlays(page)

                products = await extract_page()
                for p in products:
                    if p["url"] not in all_models:
                        all_models[p["url"]] = p["name"]

                if page_num == 1 and len(products) < 48:
                    # 可能所有产品都在一页
                    pass

                # 尝试翻页
                next_el = await page.query_selector("a.m-pagination__next")
                if not next_el:
                    break

                href = await next_el.get_attribute("href")
                if not href or href == "#":
                    break

                print(f"  Navigating to page {page_num + 1}...")
                # 使用 JavaScript 点击绕过覆盖层
                try:
                    await next_el.evaluate("el => el.click()")
                except Exception:
                    await next_el.click()
                await asyncio.sleep(2)

            print(f"  [v] Collected {len(all_models)} models ({page_num} pages)")

            await browser.close()

        # 构建模型列表
        models = []
        for url, name in sorted(all_models.items()):
            brand = detect_brand(url)
            model_name = extract_model_name(url)
            models.append({
                "url": url,
                "name": model_name,
                "brand": brand,
                "folder": sanitize_filename(f"{brand}_{model_name}"),
            })

        print(f"\n[OK] Discovered {len(models)} wheel models total")
        return models

    async def scrape_model(self, model: dict, browser_context) -> dict:
        """Scrape a single wheel model: product images + vehicle gallery"""
        url = model["url"]
        folder = self.output_dir / model["folder"]
        product_dir = folder / "product"
        vehicle_dir = folder / "vehicle_gallery"

        product_dir.mkdir(parents=True, exist_ok=True)
        vehicle_dir.mkdir(parents=True, exist_ok=True)

        result = {
            "model": model["name"],
            "brand": model["brand"],
            "url": url,
            "product_images": [],
            "vehicle_images": [],
            "wheel_name_id": None,
        }

        page = await browser_context.new_page()

        try:
            # 1. Navigate to model detail page
            try:
                await page.goto(url, wait_until="networkidle", timeout=60000)
            except PlaywrightTimeout:
                # Fallback: domcontentloaded is faster and works when analytics hang
                await page.goto(url, wait_until="domcontentloaded", timeout=30000)
            await asyncio.sleep(self.delay)

            # Dismiss popups
            await self._press_escape(page)

            # 2. Extract product images by clicking through all color swatches
            product_img_urls = set()

            # Helper: collect current gallery images
            async def collect_gallery_images():
                return await page.evaluate("""() => {
                    const imgs = document.querySelectorAll(
                        '.gallery-images-container img.gallery-image'
                    );
                    return Array.from(imgs).map(i => i.src);
                }""")

            # Collect initial gallery images
            initial_imgs = await collect_gallery_images()
            for src in initial_imgs:
                if _is_valid_product_image(src):
                    product_img_urls.add(src)

            # Only click Finish (color) swatches — diameter/bolt-pattern/options don't change images
            finish_swatches = await page.evaluate("""() => {
                // Find the swatch group whose label is "Finish"
                const groups = document.querySelectorAll('.swatch-attribute, [class*="swatch-opt"]');
                for (const g of groups) {
                    const label = (g.querySelector('.swatch-attribute-label, label, .label')?.textContent || '').trim();
                    if (label.toLowerCase() === 'finish') {
                        const opts = g.querySelectorAll('.swatch-option');
                        return Array.from(opts).map(o => o.classList.contains('selected'));
                    }
                }
                // Fallback: try any group with few options (likely Finish)
                for (const g of groups) {
                    const opts = g.querySelectorAll('.swatch-option');
                    if (opts.length > 0 && opts.length <= 10) {
                        return Array.from(opts).map(o => o.classList.contains('selected'));
                    }
                }
                return [];
            }""")
            swatches = await page.query_selector_all(
                ".swatch-attribute .swatch-option, "
                "[class*='swatch-opt'] .swatch-option"
            )
            # Filter to only Finish-relevant swatches (max 10, to skip dimension groups)
            total_swatch_count = len(swatches)
            if len(swatches) > 10 and finish_swatches:
                finish_count = len(finish_swatches)
                swatches = swatches[:finish_count]
                print(f"      Finish swatches only: {finish_count} (filtered from {total_swatch_count})", flush=True)
            elif swatches:
                print(f"      Clicking {len(swatches)} swatches...", flush=True)

            if swatches:
                for idx, swatch in enumerate(swatches):
                    try:
                        # Check if this swatch is already selected
                        is_selected = await swatch.evaluate(
                            "el => el.classList.contains('selected')"
                        )
                        if is_selected:
                            continue

                        # Click the swatch
                        await swatch.evaluate("el => el.click()")
                        await asyncio.sleep(0.5)  # Wait for gallery update (reduced from 1.5s)

                        # Collect new images
                        new_imgs = await collect_gallery_images()
                        for src in new_imgs:
                            if _is_valid_product_image(src):
                                product_img_urls.add(src)
                    except Exception:
                        continue
                print(f"      Swatches done: {len(product_img_urls)} product images found", flush=True)
            else:
                # No swatches found - fall back to scraping from HTML
                # Also check script JSON data for all variant images
                html = await page.content()
                soup = BeautifulSoup(html, "html.parser")
                for img in soup.select("img.gallery-image"):
                    src = img.get("src") or img.get("data-src") or ""
                    if _is_valid_product_image(src):
                        if not src.startswith("http"):
                            src = urljoin(BASE_URL, src)
                        product_img_urls.add(src)

                for script in soup.find_all("script"):
                    text = script.get_text(strip=True)
                    found = re.findall(
                        r'(?:src|full|img|thumb|image|main)\s*:\s*["\\\']([^"\\\']*media/catalog/product/[^"\\\']+)["\\\']',
                        text,
                    )
                    for img_url in found:
                        img_url = img_url.replace("\\/", "/")
                        if not img_url.startswith("http"):
                            img_url = urljoin(BASE_URL, img_url)
                        if "placeholder" not in img_url.lower():
                            product_img_urls.add(img_url)

            # Download product images concurrently
            product_tasks = []
            for img_url in sorted(product_img_urls):
                highres_url = get_highres_media_url(img_url)
                filename = generate_filename(highres_url, "product")
                filepath = product_dir / filename
                product_tasks.append((highres_url, filepath))
            success = await self._download_images_batch(product_tasks)
            for _, filepath in product_tasks:
                if filepath.exists():
                    result["product_images"].append(
                        str(filepath.relative_to(self.output_dir))
                    )
                    self.stats["product_images"] += 1

            # 3. Find wheel_name ID for vehicle gallery (evaluate in-browser to avoid full HTML round-trip)
            wheel_name_id = await page.evaluate("""() => {
                const link = document.querySelector('a[href*="/vehicle-gallery?wheel_name="]');
                if (link) {
                    const m = link.href.match(/wheel_name=(\\d+)/);
                    if (m) return m[1];
                }
                const scripts = document.querySelectorAll('script');
                for (const s of scripts) {
                    const m = s.textContent.match(/"wheel_name"\\s*:\\s*"?(\\d+)"?/);
                    if (m) return m[1];
                }
                return null;
            }""")

            result["wheel_name_id"] = wheel_name_id

            # 4. Scrape vehicle gallery images
            if wheel_name_id:
                await self._scrape_vehicle_gallery(
                    page, wheel_name_id, vehicle_dir, result
                )
            else:
                # Fallback: search main gallery by model slug
                print(f"      [!] No wheel_name_id, searching main gallery...", flush=True)
                model_slug_for_search = url.rstrip("/").split("/")[-1].replace(
                    "black-rhino-hard-alloys-", ""
                )
                await self._scrape_vehicle_gallery_by_search(
                    page, model_slug_for_search, vehicle_dir, result
                )

            await page.close()
            return result

        except PlaywrightTimeout:
            print(f"    [!] Timeout: {model['name']}")
            self.stats["errors"] += 1
            await page.close()
            return result
        except Exception as e:
            print(f"    [!] Error: {model['name']} - {e}")
            self.stats["errors"] += 1
            await page.close()
            return result

    async def _scrape_vehicle_detail_page(
        self, context, detail_url: str, v_idx: int, output_dir: Path, result: dict
    ):
        """Scrape a single vehicle detail page (shared by both gallery methods)"""
        async with self._page_sem:
            v_page = await context.new_page()
            try:
                await v_page.goto(detail_url, wait_until="domcontentloaded", timeout=60000)
                await asyncio.sleep(self.delay * 0.5)

                try:
                    await v_page.wait_for_selector("img.swiper-slide__image", timeout=15000)
                except PlaywrightTimeout:
                    pass

                swiper_imgs = await v_page.evaluate("""() => {
                    const imgs = document.querySelectorAll('img.swiper-slide__image');
                    return Array.from(imgs).map(i =>
                        i.getAttribute('data-src-fancybox') || i.src
                    );
                }""")

                v_tasks = []
                for img_idx, img_url in enumerate(swiper_imgs):
                    if not img_url:
                        continue
                    if _is_scene7_url(img_url):
                        highres_url = get_highres_scene7_url(img_url)
                    else:
                        highres_url = img_url
                    filename = generate_filename(
                        highres_url, f"vg_{v_idx:03d}_{img_idx:02d}"
                    )
                    filepath = output_dir / filename
                    v_tasks.append((highres_url, filepath))

                await self._download_images_batch(v_tasks)
                for _, filepath in v_tasks:
                    if filepath.exists():
                        result["vehicle_images"].append(
                            str(filepath.relative_to(self.output_dir))
                        )
                        self.stats["vehicle_images"] += 1
            except Exception:
                pass
            finally:
                await v_page.close()

    async def _scrape_vehicle_gallery(
        self, page, wheel_name_id: str, output_dir: Path, result: dict
    ):
        """Scrape vehicle gallery: collect detail page URLs, then visit each for all images"""
        gallery_url = f"{BASE_URL}/vehicle-gallery?wheel_name={wheel_name_id}"

        try:
            await page.goto(gallery_url, wait_until="networkidle", timeout=60000)
            await asyncio.sleep(self.delay)
            await self._press_escape(page)
        except PlaywrightTimeout:
            print(f"      [!] Vehicle gallery timeout")
            return

        # Collect all vehicle detail page URLs from the gallery listing
        vehicle_detail_urls = []

        _VEHICLE_LINK_JS = """() => {
            const links = document.querySelectorAll(
                'a.m-media-card__image-link, a.m-media-card__title'
            );
            const seen = new Set();
            const result = [];
            links.forEach(a => {
                const href = a.href;
                if (href && href.includes('/black-rhino-hard-alloys-') &&
                    href.match(/\\d{4}-/) && !seen.has(href)) {
                    seen.add(href);
                    result.push(href);
                }
            });
            return result;
        }"""

        for list_page_num in range(1, 50):
            try:
                await page.wait_for_load_state("domcontentloaded", timeout=30000)
                await asyncio.sleep(self.delay)
            except PlaywrightTimeout:
                break

            # Extract all vehicle detail page links
            try:
                detail_links = await page.evaluate(_VEHICLE_LINK_JS)
                vehicle_detail_urls.extend(detail_links)
            except Exception:
                # Retry once after waiting
                await asyncio.sleep(2)
                try:
                    detail_links = await page.evaluate(_VEHICLE_LINK_JS)
                    vehicle_detail_urls.extend(detail_links)
                except Exception:
                    pass

            if list_page_num == 1 and len(vehicle_detail_urls) == 0:
                break

            # Pagination on the gallery list page
            try:
                next_el = await page.query_selector(
                    "a.m-pagination__next, a.action.next, "
                    "[class*='pagination'] [class*='next'] a"
                )
                if not next_el:
                    break
                href = await next_el.get_attribute("href")
                if not href or href == "#":
                    break
                await next_el.evaluate("el => el.click()")
                await asyncio.sleep(self.delay)
            except Exception:
                break

        total_vehicles = len(vehicle_detail_urls)
        # Cap vehicle entries to prevent runaway time on popular models
        if len(vehicle_detail_urls) > self.max_vehicles:
            print(f"      Found {total_vehicles} vehicle entries, limiting to {self.max_vehicles}...", flush=True)
            vehicle_detail_urls = vehicle_detail_urls[:self.max_vehicles]
        else:
            print(f"      Found {total_vehicles} vehicle entries, scraping each...", flush=True)

        # Visit vehicle detail pages concurrently (4 at a time)
        print(f"        Scraping {len(vehicle_detail_urls)} vehicles in parallel...", flush=True)
        context = page.context

        await asyncio.gather(
            *(self._scrape_vehicle_detail_page(context, url, i, output_dir, result)
              for i, url in enumerate(vehicle_detail_urls)),
            return_exceptions=True,
        )
        if total_vehicles > 0:
            print(f"      Vehicles done: {self.stats['vehicle_images']} images downloaded", flush=True)

    async def _scrape_vehicle_gallery_by_search(
        self, page, model_slug: str, output_dir: Path, result: dict
    ):
        """Fallback: search main vehicle gallery for models without wheel_name_id"""
        context = page.context
        gallery_url = f"{BASE_URL}/vehicle-gallery?q={model_slug}"
        vehicle_detail_urls = []

        try:
            await page.goto(gallery_url, wait_until="domcontentloaded", timeout=60000)
            await asyncio.sleep(self.delay)
        except PlaywrightTimeout:
            print(f"      [!] Gallery search timeout for {model_slug}")
            return

        # Scroll to load more cards (stop when no more content loads)
        prev_height = 0
        for _ in range(5):
            await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            await asyncio.sleep(1.5)
            new_height = await page.evaluate("document.body.scrollHeight")
            if new_height == prev_height:
                break
            prev_height = new_height

        # Collect vehicle detail URLs matching this model
        vehicle_detail_urls = await page.evaluate(f"""(modelSlug) => {{
            const links = document.querySelectorAll(
                'a.m-media-card__image-link, a.m-media-card__title'
            );
            const seen = new Set();
            const result = [];
            links.forEach(a => {{
                const href = a.href;
                if (href && href.includes('/black-rhino-hard-alloys-' + modelSlug)) {{
                    if (!seen.has(href)) {{
                        seen.add(href);
                        result.push(href);
                    }}
                }}
            }});
            return result;
        }}""", model_slug)

        if not vehicle_detail_urls:
            print(f"      [!] No vehicles found in gallery for {model_slug}")
            return

        # Cap to max_vehicles
        total = len(vehicle_detail_urls)
        if total > self.max_vehicles:
            vehicle_detail_urls = vehicle_detail_urls[:self.max_vehicles]
            print(f"      Gallery search: {total} vehicles, limiting to {self.max_vehicles}", flush=True)
        else:
            print(f"      Gallery search: {total} vehicles", flush=True)

        # Scrape each vehicle page concurrently
        context = page.context
        await asyncio.gather(
            *(self._scrape_vehicle_detail_page(context, url, i, output_dir, result)
              for i, url in enumerate(vehicle_detail_urls)),
            return_exceptions=True,
        )
        print(f"      Search vehicles done: {self.stats['vehicle_images']} images total", flush=True)

    async def _ensure_http_session(self):
        """Lazy-init aiohttp session (for Scene7 downloads)"""
        if self._http_session is None:
            self._http_session = aiohttp.ClientSession(
                headers=HEADERS,
                timeout=aiohttp.ClientTimeout(total=30),
            )

    async def _download_image(self, url: str, filepath: Path) -> bool:
        """异步下载单张图片。同域用 requests（绕过 Magento 405），Scene7 用 aiohttp"""
        if filepath.exists():
            return True

        # Init aiohttp session outside semaphore to avoid holding it during setup
        if _is_scene7_url(url):
            await self._ensure_http_session()

        async with self._dl_sem:
            try:
                if _is_scene7_url(url):
                    async with self._http_session.get(url) as resp:
                        if resp.status == 200:
                            data = await resp.read()
                            with open(filepath, "wb") as f:
                                f.write(data)
                            return True
                        elif "?" in url:
                            clean_url = url.split("?")[0]
                            async with self._http_session.get(clean_url) as resp2:
                                if resp2.status == 200:
                                    data = await resp2.read()
                                    with open(filepath, "wb") as f:
                                        f.write(data)
                                    return True
                else:
                    loop = asyncio.get_running_loop()
                    resp = await loop.run_in_executor(
                        None, lambda: self.session.get(url, timeout=30, stream=True)
                    )
                    if resp.status_code == 200:
                        with open(filepath, "wb") as f:
                            for chunk in resp.iter_content(chunk_size=8192):
                                f.write(chunk)
                        return True
                    elif "?" in url:
                        clean_url = url.split("?")[0]
                        resp2 = await loop.run_in_executor(
                            None, lambda: self.session.get(clean_url, timeout=30, stream=True)
                        )
                        if resp2.status_code == 200:
                            with open(filepath, "wb") as f:
                                for chunk in resp2.iter_content(chunk_size=8192):
                                    f.write(chunk)
                            return True
            except Exception:
                pass
            return False

    async def _download_images_batch(self, tasks: list[tuple[str, Path]]) -> int:
        """并发下载一批图片，返回成功数"""
        if not tasks:
            return 0
        results = await asyncio.gather(
            *(self._download_image(url, path) for url, path in tasks),
            return_exceptions=True,
        )
        return sum(1 for r in results if r is True)

    async def run(self):
        """Main entry point"""
        print("=" * 60)
        print("  Black Rhino Wheels HD Image Scraper")
        print("=" * 60)

        self._load_progress()
        self.output_dir.mkdir(parents=True, exist_ok=True)

        # Phase 1: Discover or load cached model list
        model_cache_file = self.output_dir / "_model_list.json"
        if model_cache_file.exists():
            try:
                models = json.loads(model_cache_file.read_text(encoding="utf-8"))
                print(f"\n[*] Loaded cached model list: {len(models)} models")
            except Exception:
                models = await self.discover_models()
        else:
            models = await self.discover_models()

        # Cache model list if freshly discovered
        if not model_cache_file.exists():
            model_cache_file.write_text(
                json.dumps(models, ensure_ascii=False, indent=2), encoding="utf-8"
            )

        # Filter out completed models
        pending_models = [m for m in models if m["url"] not in self.completed_models]
        print(f"\n[*] Total: {len(models)} models, Pending: {len(pending_models)}")

        if not pending_models:
            print("[OK] All models already processed!")
            return

        # Phase 2: Scrape each model
        print(f"\n[*] Starting scrape (delay {self.delay}s)...\n")

        async with async_playwright() as p:
            browser = None
            context = None

            async def _create_browser_context():
                """Create a fresh browser + context pair"""
                b = await p.chromium.launch(headless=True)
                ctx = await b.new_context(
                    user_agent=HEADERS["User-Agent"],
                    viewport={"width": 1920, "height": 1080},
                )
                return b, ctx

            async def ensure_browser(force: bool = False):
                nonlocal browser, context
                if force and browser is not None:
                    try:
                        await context.close()
                        await browser.close()
                    except Exception:
                        pass
                    browser, context = None, None
                if browser is None or context is None:
                    browser, context = await _create_browser_context()

            await ensure_browser()

            for i, model in enumerate(pending_models):
                model_num = i + 1

                # Refresh browser context periodically to prevent memory issues
                if model_num > 1 and model_num % self.browser_refresh_interval == 0:
                    print("  [*] Refreshing browser context...")
                    await ensure_browser(force=True)

                print(
                    f"[{model_num}/{len(pending_models)}] "
                    f"{model['brand']} - {model['name']}",
                    flush=True
                )

                result = await self.scrape_model(model, context)
                self.completed_models.add(model["url"])

                # Save progress periodically
                if model_num % self.progress_save_interval == 0:
                    self._save_progress()
                    print(f"      [progress saved: {len(self.completed_models)} models]")

                # Delay between requests
                if model_num < len(pending_models):
                    await asyncio.sleep(self.delay)

            try:
                await context.close()
                await browser.close()
            except Exception:
                pass

        # Clean up aiohttp session
        if self._http_session:
            await self._http_session.close()

        self._save_progress()

        # Summary
        print("\n" + "=" * 60)
        print("  [OK] Scrape completed!")
        print(f"  Models:          {len(self.completed_models)}")
        print(f"  Product images:  {self.stats['product_images']}")
        print(f"  Vehicle images:  {self.stats['vehicle_images']}")
        print(f"  Errors:          {self.stats['errors']}")
        print(f"  Output dir:      {self.output_dir.absolute()}")
        print("=" * 60)


# ── 入口 ───────────────────────────────────────────────────


def main():
    parser = argparse.ArgumentParser(
        description="Black Rhino Wheels 高清图片爬虫",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
示例:
  python blackrhino_scraper.py
  python blackrhino_scraper.py --output ./my_images --delay 3
  python blackrhino_scraper.py --output D:/wheels --delay 1.5
        """,
    )
    parser.add_argument(
        "--output", "-o",
        default="./black_rhino_images",
        help="输出目录 (默认: ./black_rhino_images)",
    )
    parser.add_argument(
        "--delay", "-d",
        type=float,
        default=2.0,
        help="请求间隔秒数 (默认: 2.0)",
    )
    args = parser.parse_args()

    scraper = BlackRhinoScraper(output_dir=args.output, delay=args.delay)
    asyncio.run(scraper.run())


if __name__ == "__main__":
    main()
