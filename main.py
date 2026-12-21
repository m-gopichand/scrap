#!/usr/bin/env python3
"""Download embroidery machine files grouped by category, product, and machine type."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import re
import shutil
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, unquote, urlparse

import httpx

from download_index import (
    DownloadIndex,
    load_index,
    local_index_key,
    machine_identity,
    machine_key_for,
    photo_filename_from_url,
    preview_identity,
    raw_source_filename,
    save_index,
)
from storage import ArtifactStore, LocalStore

DEFAULT_BASE_URL = "https://srivarshacreations.in"
UNSAFE_CHARS = re.compile(r'[/\\:*?"<>|]+')
WHITESPACE = re.compile(r"\s+")
LOG = logging.getLogger("scrap")


@dataclass(frozen=True)
class SiteConfig:
    base_url: str
    profile: str  # "production" or "uat"

    @classmethod
    def from_base_url(cls, base_url: str) -> SiteConfig:
        normalized = base_url.rstrip("/")
        host = urlparse(normalized).netloc.lower()
        if "jccreations.boutique" in host or "jc-creations" in host:
            profile = "uat"
        else:
            profile = "production"
        return cls(base_url=normalized, profile=profile)

    @property
    def machine_files_prefix(self) -> str:
        if self.profile == "uat":
            return f"{self.base_url}/Files/"
        return f"{self.base_url}/uploads/machine_files/"


class NotDownloadedLog:
    def __init__(self, path: Path) -> None:
        self._path = path
        self._lock = asyncio.Lock()

    @property
    def path(self) -> Path:
        return self._path

    async def record(self, *, label: str, url: str, reason: str) -> None:
        line = f"{label}\t{url}\t{reason}\n"
        async with self._lock:
            with self._path.open("a", encoding="utf-8") as handle:
                handle.write(line)

    async def record_many(self, *, label: str, urls: list[str], reason: str) -> None:
        for url in urls:
            await self.record(label=label, url=url, reason=reason)


def sanitize(name: str | None, *, max_len: int = 120, fallback: str = "unnamed") -> str:
    cleaned = UNSAFE_CHARS.sub("-", name or "")
    cleaned = WHITESPACE.sub(" ", cleaned).strip(" .")
    if not cleaned:
        cleaned = fallback
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip(" .") or fallback
    return cleaned


def sanitize_filename(name: str | None, fallback: str = "file.bin") -> str:
    raw = (name or "").strip()
    stem, ext = os.path.splitext(raw)
    if not ext and "." in fallback:
        ext = os.path.splitext(fallback)[1]
    cleaned = sanitize(stem or fallback, max_len=100, fallback="file")
    ext = re.sub(r"[^A-Za-z0-9.]+", "", ext)[:12]
    return f"{cleaned}{ext}" if ext else cleaned


def uat_download_urls(variant_path: str, product_name: str, config: SiteConfig) -> list[str]:
    candidates: list[str] = []
    seen: set[str] = set()

    def add(name: str) -> None:
        cleaned = name.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            candidates.append(cleaned)

    add(variant_path)
    if "-" in variant_path:
        add(f"{product_name}-{variant_path.split('-', 1)[1]}")
    stem = variant_path[:-4] if variant_path.endswith(".zip") else variant_path
    add(stem.replace("DSTBROTHERV3SE", "DSTBROTHERV3V3SE") + ".zip")
    add(stem.replace("DSTBROTHERV3V3SE", "DSTBROTHERV3SE") + ".zip")
    add(re.sub(r"12x8$", "", stem).strip() + ".zip")

    urls: list[str] = []
    url_seen: set[str] = set()
    for name in candidates:
        for url in (
            f"{config.base_url}/api/order/download?filename={quote(name)}",
            f"{config.base_url}/Files/{quote(name)}",
        ):
            if url not in url_seen:
                url_seen.add(url)
                urls.append(url)
    return urls


def resolve_file_url(machine_file: dict, config: SiteConfig) -> str:
    if config.profile == "uat":
        variant_path = (machine_file.get("variantPath") or machine_file.get("file_path") or "").strip()
        if not variant_path:
            return ""
        return uat_download_urls(variant_path, "", config)[0]

    file_path = (machine_file.get("file_path") or "").strip().lstrip("/")
    if file_path:
        return f"{config.machine_files_prefix}{quote(Path(file_path).name)}"
    file_url = (machine_file.get("fileUrl") or "").strip()
    if not file_url:
        return ""
    if "/uploads/machine_files/" in file_url:
        return file_url
    if "/uploads/" in file_url:
        return file_url.replace("/uploads/", "/uploads/machine_files/", 1)
    return file_url


def filename_from_machine_file(machine_file: dict) -> str:
    original = machine_file.get("original_name")
    if original:
        return sanitize_filename(original)
    variant_path = machine_file.get("variantPath")
    if variant_path:
        return sanitize_filename(variant_path)
    file_url = machine_file.get("fileUrl") or ""
    path_name = unquote(Path(urlparse(file_url).path).name)
    if path_name:
        return sanitize_filename(path_name)
    file_path = machine_file.get("file_path")
    if file_path:
        return sanitize_filename(Path(file_path).name)
    return "file.bin"


def machine_folder_name(machine_file: dict, config: SiteConfig) -> str:
    if config.profile == "uat":
        return sanitize(
            machine_file.get("variantName") or machine_file.get("machine_name"),
            fallback="variant",
        )
    machine_id = machine_file.get("machineId", "unknown")
    machine_name = sanitize(
        machine_file.get("machine_name"),
        fallback="machine",
    )
    return f"{machine_id}_{machine_name}"


def normalize_uat_product(payload: dict) -> dict:
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    machine_files = []
    for variant in data.get("productvariants") or []:
        variant_path = (variant.get("variantPath") or "").strip()
        if not variant_path:
            continue
        machine_files.append(
            {
                "variantPath": variant_path,
                "variantName": variant.get("variantName"),
                "machine_name": variant.get("variantName"),
                "original_name": variant_path,
                "file_path": variant_path,
            }
        )
    return {
        **data,
        "productName": data.get("name") or data.get("productName"),
        "machineFiles": machine_files,
        "categoryId": data.get("categoryId"),
    }


def _count_result(result: str, stats: list[int]) -> None:
    if result == "downloaded":
        stats[0] += 1
    elif result == "skipped":
        stats[1] += 1
    elif result == "copied":
        stats[2] += 1
    else:
        stats[3] += 1


class StoreClient:
    def __init__(
        self,
        client: httpx.AsyncClient,
        semaphore: asyncio.Semaphore,
        config: SiteConfig,
        artifacts: ArtifactStore | None = None,
        index: DownloadIndex | None = None,
    ) -> None:
        self._client = client
        self._semaphore = semaphore
        self._config = config
        self._artifacts: ArtifactStore = artifacts if artifacts is not None else LocalStore()
        self._index = index
        self._product_cache: dict[int, dict] = {}
        self._file_cache: dict[str, Path] = {}
        self._url_locks: dict[str, asyncio.Lock] = {}
        self._url_locks_guard = asyncio.Lock()
        self._category_map: dict[int, str] = {}

    @property
    def config(self) -> SiteConfig:
        return self._config

    def location(self, dest: Path) -> str:
        return self._artifacts.location(dest)

    def _remember(self, identity: str | None, dest: Path, url: str) -> None:
        if not identity or self._index is None:
            return
        size = self._artifacts.size(dest)
        if size <= 0:
            return
        self._index.record(
            identity,
            key=self._artifacts.location(dest),
            size=size,
            url=url,
        )

    async def _copy_from_index(self, identity: str | None, dest: Path, url: str) -> bool:
        if not identity or self._index is None:
            return False
        entry = self._index.lookup(identity)
        if entry is None:
            return False
        src_key = str(entry.get("key") or "")
        if not src_key or not self._artifacts.exists_key(src_key):
            return False
        if src_key == self._artifacts.location(dest):
            return False
        await asyncio.to_thread(self._artifacts.copy_key, src_key, dest)
        self._file_cache.setdefault(url, dest)
        self._remember(identity, dest, url)
        return True

    async def _lock_for(self, url: str) -> asyncio.Lock:
        async with self._url_locks_guard:
            lock = self._url_locks.get(url)
            if lock is None:
                lock = asyncio.Lock()
                self._url_locks[url] = lock
            return lock

    async def _request(
        self,
        method: str,
        url: str,
        *,
        retries: int = 3,
        stream: bool = False,
        json_body: dict | None = None,
    ) -> httpx.Response:
        last_error: Exception | None = None
        for attempt in range(1, retries + 1):
            response: httpx.Response | None = None
            try:
                async with self._semaphore:
                    if stream:
                        request = self._client.build_request(method, url, json=json_body)
                        response = await self._client.send(request, stream=True)
                    else:
                        response = await self._client.request(method, url, json=json_body)
            except httpx.HTTPError as exc:
                last_error = exc
            else:
                assert response is not None
                if response.status_code in {429, 500, 502, 503, 504}:
                    last_error = httpx.HTTPStatusError(
                        f"Retryable status {response.status_code}",
                        request=response.request,
                        response=response,
                    )
                    await response.aclose()
                elif response.is_error:
                    try:
                        response.raise_for_status()
                    finally:
                        await response.aclose()
                else:
                    return response

            if attempt == retries:
                break
            delay = 2 ** (attempt - 1)
            LOG.warning("Retry %s/%s for %s after %ss: %s", attempt, retries, url, delay, last_error)
            await asyncio.sleep(delay)
        assert last_error is not None
        raise last_error

    async def get_json(self, path: str) -> dict | list:
        response = await self._request("GET", f"{self._config.base_url}{path}")
        try:
            payload = response.json()
        finally:
            await response.aclose()
        if isinstance(payload, dict) and not payload.get("success", True):
            raise RuntimeError(f"API returned success=false for {path}: {payload}")
        return payload

    async def _ensure_category_map(self) -> None:
        if self._category_map:
            return
        categories = await self.fetch_categories()
        self._category_map = {
            int(category["id"]): category["category_name"]
            for category in categories
            if category.get("id") is not None and category.get("category_name")
        }

    def category_name_for(self, category_id: int | None) -> str | None:
        if category_id is None:
            return None
        return self._category_map.get(int(category_id))

    async def fetch_categories(self) -> list[dict]:
        if self._config.profile == "uat":
            payload = await self.get_json("/api/category/getAllCategory")
            rows = payload.get("data") if isinstance(payload, dict) else payload
            if not isinstance(rows, list):
                return []
            return [
                {
                    "id": row.get("id"),
                    "category_name": row.get("name"),
                }
                for row in rows
            ]

        payload = await self.get_json("/api/categories")
        if isinstance(payload, list):
            return payload
        return payload.get("data") or []

    async def fetch_all_products(self) -> list[dict]:
        if self._config.profile == "uat":
            payload = await self.get_json("/api/product/products")
            rows = payload.get("products") if isinstance(payload, dict) else payload
            if not isinstance(rows, list):
                return []
            return [
                {
                    "id": row.get("id"),
                    "productName": row.get("name") or row.get("productName"),
                }
                for row in rows
            ]

        payload = await self.get_json("/api/products")
        if isinstance(payload, list):
            return payload
        return payload.get("data") or payload.get("products") or []

    async def fetch_category_products(self, category_id: int) -> list[dict]:
        if self._config.profile == "uat":
            payload = await self.get_json(f"/api/product/getProductByCategory?categoryId={category_id}")
            rows = payload.get("products") if isinstance(payload, dict) else payload
            if rows is None and isinstance(payload, dict):
                rows = payload.get("data")
            if not isinstance(rows, list):
                return []
            return [
                {
                    "id": row.get("id"),
                    "productName": row.get("name") or row.get("productName"),
                }
                for row in rows
            ]

        payload = await self.get_json(f"/api/categories/{category_id}/products")
        if isinstance(payload, list):
            return payload
        return payload.get("products") or []

    async def fetch_product(self, product_id: int) -> dict:
        cached = self._product_cache.get(product_id)
        if cached is not None:
            return cached

        if self._config.profile == "uat":
            payload = await self.get_json(f"/api/product/getWebProductById?id={product_id}")
            if not isinstance(payload, dict):
                raise RuntimeError(f"Unexpected product payload for {product_id}")
            normalized = normalize_uat_product(payload)
            self._product_cache[product_id] = normalized
            return normalized

        payload = await self.get_json(f"/api/products/{product_id}")
        if not isinstance(payload, dict):
            raise RuntimeError(f"Unexpected product payload for {product_id}")
        self._product_cache[product_id] = payload
        return payload

    async def download_file(
        self,
        url: str,
        dest: Path,
        *,
        fallback_urls: list[str] | None = None,
        identity: str | None = None,
    ) -> tuple[str, list[str]]:
        urls = [url] if url else []
        if fallback_urls:
            urls.extend(fallback_urls)
        if not urls:
            return "missing-url", []

        for index, candidate in enumerate(urls):
            try:
                result = await self._download_once(candidate, dest, identity=identity)
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code == 404 and index < len(urls) - 1:
                    LOG.debug("404 for %s; trying fallback", candidate)
                    continue
                if exc.response.status_code == 404:
                    return "not-found", urls
                raise
            if result == "empty" and index < len(urls) - 1:
                LOG.debug("Empty body for %s; trying fallback", candidate)
                continue
            if result != "missing-url":
                return result, urls
        return "missing-url", urls

    async def _write_stream(self, response: httpx.Response, dest: Path) -> str:
        """Save a finished response. Empty bodies are not stored."""
        tmp_dir = Path(tempfile.mkdtemp(prefix="scrap-"))
        tmp = tmp_dir / "body.part"
        try:
            try:
                with tmp.open("wb") as handle:
                    async for chunk in response.aiter_bytes():
                        handle.write(chunk)
            finally:
                await response.aclose()

            if not tmp.is_file() or tmp.stat().st_size <= 0:
                return "empty"
            await asyncio.to_thread(self._artifacts.put, dest, tmp)
            return "downloaded"
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    async def _download_once(self, url: str, dest: Path, identity: str | None = None) -> str:
        lock = await self._lock_for(url)
        async with lock:
            if self._artifacts.exists(dest):
                self._file_cache.setdefault(url, dest)
                self._remember(identity, dest, url)
                return "skipped"

            if await self._copy_from_index(identity, dest, url):
                return "copied"

            cached = self._file_cache.get(url)
            if cached is not None and cached != dest and self._artifacts.exists(cached):
                await asyncio.to_thread(self._artifacts.copy, cached, dest)
                self._remember(identity, dest, url)
                return "copied"

            response = await self._request("GET", url, stream=True)
            result = await self._write_stream(response, dest)
            if result == "downloaded":
                self._file_cache[url] = dest
                self._remember(identity, dest, url)
            return result

    async def download_category_pdf(
        self,
        category_name: str,
        dest: Path,
        *,
        identity: str | None = None,
    ) -> tuple[str, list[str]]:
        url = f"{self._config.base_url}/api/product/downloadCategoryPDF"
        if self._artifacts.exists(dest):
            self._remember(identity, dest, url)
            return "skipped", []

        if await self._copy_from_index(identity, dest, url):
            return "copied", []

        try:
            response = await self._request(
                "POST",
                url,
                stream=True,
                json_body={"categoryName": category_name},
            )
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                return "not-found", [url]
            raise

        result = await self._write_stream(response, dest)
        if result == "downloaded":
            self._remember(identity, dest, url)
        return result, [url]


def product_dest_root(out_dir: Path, product_name: str, category_name: str | None) -> Path:
    if category_name:
        return out_dir / category_name / product_name
    return out_dir / product_name


async def download_uat_preview_photo(
    store: StoreClient,
    *,
    detail: dict,
    product_id: int,
    product_name: str,
    category_name: str | None,
    out_dir: Path,
    not_downloaded: NotDownloadedLog,
) -> tuple[int, int, int, int]:
    photo_url = (detail.get("photo") or "").strip()
    if not photo_url:
        return 0, 0, 0, 0

    dest = (
        product_dest_root(out_dir, product_name, category_name)
        / "preview"
        / sanitize_filename(unquote(Path(urlparse(photo_url).path).name), fallback="preview.jpg")
    )
    identity = preview_identity(product_id, photo_filename_from_url(photo_url))
    label = " / ".join(part for part in (category_name, product_name, "preview") if part)
    result, urls = await store.download_file(photo_url, dest, identity=identity)
    shown = store.location(dest)
    if result == "downloaded":
        LOG.info("Downloaded %s -> %s", label, shown)
    elif result == "skipped":
        LOG.info("Skipped existing %s", shown)
    elif result == "copied":
        LOG.info("Copied stored file to %s", shown)
    elif result == "empty":
        LOG.warning("Empty file for %s", label)
        await not_downloaded.record_many(label=label, urls=urls or [photo_url], reason="empty")
    elif result in {"not-found", "missing-url"}:
        LOG.warning("Failed preview photo for %s", label)
        await not_downloaded.record_many(label=label, urls=urls or [photo_url], reason=result)

    stats = [0, 0, 0, 0]
    _count_result(result, stats)
    return stats[0], stats[1], stats[2], stats[3]


async def process_product(
    store: StoreClient,
    *,
    product: dict,
    out_dir: Path,
    not_downloaded: NotDownloadedLog,
    category_name: str | None = None,
) -> tuple[int, int, int, int]:
    downloaded = skipped = copied = errors = 0
    product_id = product.get("id")
    product_name = sanitize(product.get("productName"), fallback=f"product-{product_id}")
    scope = category_name or "all-products"
    if product_id is None:
        LOG.error("[%s] product missing id: %s", scope, product)
        return 0, 0, 0, 1

    try:
        detail = await store.fetch_product(int(product_id))
    except Exception:
        LOG.exception("[%s] failed to fetch product %s (%s)", scope, product_name, product_id)
        return 0, 0, 0, 1

    if category_name is None and store.config.profile == "uat":
        await store._ensure_category_map()
        resolved = store.category_name_for(detail.get("categoryId"))
        if resolved:
            category_name = sanitize(resolved)

    if store.config.profile == "uat":
        d, s, c, e = await download_uat_preview_photo(
            store,
            detail=detail,
            product_id=int(product_id),
            product_name=product_name,
            category_name=category_name,
            out_dir=out_dir,
            not_downloaded=not_downloaded,
        )
        downloaded += d
        skipped += s
        copied += c
        errors += e

    # Single-variant products (len == 1) are downloaded like any other variant set.
    machine_files = detail.get("machineFiles") or []
    if not machine_files:
        if store.config.profile == "uat" and detail.get("photo"):
            LOG.info("[%s] %s has no machine files; downloaded preview only", scope, product_name)
        else:
            LOG.info("[%s] %s has no machine files; skipping", scope, product_name)
        return downloaded, skipped, copied, errors

    async def save_machine_file(machine_file: dict) -> str:
        variant_path = (machine_file.get("variantPath") or machine_file.get("file_path") or "").strip()
        if store.config.profile == "uat" and variant_path:
            download_urls = uat_download_urls(variant_path, product_name, store.config)
            file_url = download_urls[0]
            fallback_urls = download_urls[1:]
        else:
            file_url = resolve_file_url(machine_file, store.config)
            fallback_urls = None
        dest = (
            product_dest_root(out_dir, product_name, category_name)
            / machine_folder_name(machine_file, store.config)
            / filename_from_machine_file(machine_file)
        )
        identity = machine_identity(
            int(product_id),
            machine_key_for(machine_file, uat=store.config.profile == "uat"),
            raw_source_filename(machine_file),
        )
        label = " / ".join(
            part for part in (category_name, product_name, machine_folder_name(machine_file, store.config)) if part
        )
        result, urls = await store.download_file(
            file_url,
            dest,
            fallback_urls=fallback_urls,
            identity=identity,
        )
        shown = store.location(dest)
        if result == "downloaded":
            LOG.info("Downloaded %s -> %s", label, shown)
        elif result == "skipped":
            LOG.info("Skipped existing %s", shown)
        elif result == "copied":
            LOG.info("Copied stored file to %s", shown)
        elif result == "not-found":
            LOG.warning("Not found: %s", label)
            await not_downloaded.record_many(label=label, urls=urls, reason="404")
        elif result == "empty":
            LOG.warning("Empty file for %s", label)
            await not_downloaded.record_many(label=label, urls=urls, reason="empty")
        else:
            LOG.warning("No file URL for %s", label)
            if urls:
                await not_downloaded.record_many(label=label, urls=urls, reason=result)
        return result

    results = await asyncio.gather(
        *(save_machine_file(machine_file) for machine_file in machine_files),
        return_exceptions=True,
    )
    for result in results:
        if isinstance(result, Exception):
            LOG.error("Failed machine file for %s / %s", scope, product_name, exc_info=result)
            errors += 1
        elif result == "downloaded":
            downloaded += 1
        elif result == "skipped":
            skipped += 1
        elif result == "copied":
            copied += 1
        else:
            errors += 1
    return downloaded, skipped, copied, errors


async def process_product_list(
    store: StoreClient,
    products: list[dict],
    out_dir: Path,
    concurrency: int,
    not_downloaded: NotDownloadedLog,
    *,
    category_name: str | None = None,
) -> tuple[int, int, int, int]:
    totals = [0, 0, 0, 0]
    product_sema = asyncio.Semaphore(concurrency)

    async def run(product: dict) -> tuple[int, int, int, int]:
        async with product_sema:
            return await process_product(
                store,
                product=product,
                out_dir=out_dir,
                not_downloaded=not_downloaded,
                category_name=category_name,
            )

    results = await asyncio.gather(*(run(product) for product in products), return_exceptions=True)
    scope = category_name or "all-products"
    for result in results:
        if isinstance(result, Exception):
            LOG.error("Product task failed in %s", scope, exc_info=result)
            totals[3] += 1
            continue
        for index, value in enumerate(result):
            totals[index] += value
    return totals[0], totals[1], totals[2], totals[3]


async def process_category(
    store: StoreClient,
    category: dict,
    out_dir: Path,
    concurrency: int,
    not_downloaded: NotDownloadedLog,
) -> tuple[int, int, int, int]:
    category_id = category.get("id")
    category_name = sanitize(category.get("category_name"), fallback=f"category-{category_id}")
    if category_id is None:
        LOG.error("Category missing id: %s", category)
        return 0, 0, 0, 1

    downloaded = skipped = copied = errors = 0
    try:
        products = await store.fetch_category_products(int(category_id))
    except Exception:
        LOG.exception("Failed to list products for %s", category_name)
        return downloaded, skipped, copied, errors + 1

    if not products:
        LOG.info("[%s] no products; skipping", category_name)
        return downloaded, skipped, copied, errors

    LOG.info("[%s] %s products", category_name, len(products))
    d, s, c, e = await process_product_list(
        store,
        products,
        out_dir,
        concurrency,
        not_downloaded,
        category_name=category_name,
    )
    return downloaded + d, skipped + s, copied + c, errors + e


async def async_main(args: argparse.Namespace) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%H:%M:%S",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    out_dir = args.out.expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    not_downloaded = NotDownloadedLog(out_dir / "not_downloaded.txt")
    artifacts = LocalStore()
    index_key = local_index_key(out_dir)
    index = load_index(artifacts, index_key)

    config = SiteConfig.from_base_url(args.base_url)
    LOG.info("Using %s profile at %s", config.profile, config.base_url)

    timeout = httpx.Timeout(30.0, read=300.0)
    limits = httpx.Limits(max_connections=args.concurrency, max_keepalive_connections=args.concurrency)
    headers = {"User-Agent": "srivarsha-machine-file-downloader/1.0"}
    semaphore = asyncio.Semaphore(args.concurrency)
    downloaded = skipped = copied = errors = 0
    missing_category = False

    try:
        async with httpx.AsyncClient(timeout=timeout, limits=limits, headers=headers, follow_redirects=True) as client:
            store = StoreClient(client, semaphore, config, artifacts=artifacts, index=index)

            if args.by_category or args.category_id is not None:
                categories = await store.fetch_categories()
                if args.category_id is not None:
                    categories = [c for c in categories if c.get("id") == args.category_id]
                    if not categories:
                        LOG.error("No category found with id %s", args.category_id)
                        missing_category = True
                        categories = []
                LOG.info("Processing %s categories into %s", len(categories), out_dir)
                for category in categories:
                    d, s, c, e = await process_category(
                        store,
                        category,
                        out_dir,
                        args.concurrency,
                        not_downloaded,
                    )
                    downloaded += d
                    skipped += s
                    copied += c
                    errors += e
            else:
                products = await store.fetch_all_products()
                if args.product_id is not None:
                    products = [p for p in products if p.get("id") == args.product_id]
                    if not products:
                        products = [{"id": args.product_id, "productName": f"product-{args.product_id}"}]
                LOG.info("Processing %s products into %s", len(products), out_dir)
                downloaded, skipped, copied, errors = await process_product_list(
                    store,
                    products,
                    out_dir,
                    args.concurrency,
                    not_downloaded,
                )
    finally:
        save_index(artifacts, index_key, index)

    if missing_category:
        return 1

    LOG.info(
        "Done. downloaded=%s skipped=%s copied=%s errors=%s",
        downloaded,
        skipped,
        copied,
        errors,
    )
    if not_downloaded.path.exists():
        LOG.info("Failures logged to %s", not_downloaded.path)
    return 1 if errors else 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Download machine files for every product (default) or by category"
    )
    parser.add_argument(
        "--base-url",
        default=DEFAULT_BASE_URL,
        help=f"Store API base URL (default: {DEFAULT_BASE_URL}; UAT: https://jccreations.boutique)",
    )
    parser.add_argument("--out", type=Path, default=Path("downloads"), help="Output directory")
    parser.add_argument("--concurrency", type=int, default=5, help="Max concurrent HTTP requests")
    parser.add_argument(
        "--by-category",
        action="store_true",
        help="Walk categories instead of the full product catalog",
    )
    parser.add_argument("--category-id", type=int, default=None, help="Download a single category by id")
    parser.add_argument("--product-id", type=int, default=None, help="Download a single product by id")
    return parser.parse_args(argv)


def main() -> None:
    args = parse_args()
    if args.concurrency < 1:
        print("--concurrency must be at least 1", file=sys.stderr)
        sys.exit(2)
    try:
        raise SystemExit(asyncio.run(async_main(args)))
    except KeyboardInterrupt:
        LOG.warning("Interrupted")
        raise SystemExit(130) from None


if __name__ == "__main__":
    main()
