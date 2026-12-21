#!/usr/bin/env python3
"""Download Sri Varsha and JC Creations into separate MinIO folders."""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import tempfile
import time
from collections.abc import Awaitable, Callable
from pathlib import Path

import httpx
from minio import Minio

from download_index import DownloadIndex, load_index, minio_index_key, save_index
from download_pdfs import download_all_category_pdfs
from main import NotDownloadedLog, SiteConfig, StoreClient, process_category
from storage import MinioStore

LOG = logging.getLogger("scrap.sync")

SITES = (
    ("srivarsha", "https://srivarshacreations.in"),
    ("jccreations", "https://jccreations.boutique"),
)

SiteRunner = Callable[[str, str], Awaitable[int]]


def assert_credentials(user: str | None = None, password: str | None = None) -> None:
    """Refuse missing, default, or too-short MinIO root credentials."""
    if user is None:
        user = os.environ.get("MINIO_ROOT_USER", "")
    if password is None:
        password = os.environ.get("MINIO_ROOT_PASSWORD", "")
    if not user.strip() or not password:
        raise SystemExit("MINIO_ROOT_USER and MINIO_ROOT_PASSWORD are required")
    if user.strip().lower() == "minioadmin" or password.strip().lower() == "minioadmin":
        raise SystemExit("Refusing default MinIO credentials")
    if len(password) < 8:
        raise SystemExit("MINIO_ROOT_PASSWORD must be at least 8 characters")


def build_client() -> tuple[Minio, str]:
    user = os.environ.get("MINIO_ROOT_USER", "")
    password = os.environ.get("MINIO_ROOT_PASSWORD", "")
    assert_credentials(user, password)
    endpoint = os.environ.get("MINIO_ENDPOINT", "127.0.0.1:9000").strip()
    secure = os.environ.get("MINIO_SECURE", "false").strip().lower() in {"1", "true", "yes"}
    bucket = os.environ.get("MINIO_BUCKET", "machine-files").strip() or "machine-files"
    client = Minio(endpoint, access_key=user, secret_key=password, secure=secure)
    return client, bucket


def concurrency_from_env() -> int:
    raw = os.environ.get("DOWNLOAD_CONCURRENCY", "5")
    try:
        value = int(raw)
    except ValueError as exc:
        raise SystemExit("DOWNLOAD_CONCURRENCY must be an integer") from exc
    if value < 1:
        raise SystemExit("DOWNLOAD_CONCURRENCY must be at least 1")
    return value


def ensure_bucket(client: Minio, bucket: str) -> None:
    last_error: Exception | None = None
    for attempt in range(1, 6):
        try:
            if client.bucket_exists(bucket):
                LOG.info("Bucket %s is ready", bucket)
                return
            client.make_bucket(bucket)
            LOG.info("Created bucket %s", bucket)
            return
        except Exception as exc:
            last_error = exc
            LOG.warning("MinIO not ready (attempt %s/5): %s", attempt, exc)
            time.sleep(2)
    raise SystemExit(f"Could not prepare bucket {bucket}: {last_error}")


def upload_failure_log(client: Minio, bucket: str, site: str, log_path: Path) -> None:
    if not log_path.is_file() or log_path.stat().st_size <= 0:
        return
    stamp = time.strftime("%Y%m%d-%H%M%S")
    key = f"{site}/logs/{stamp}-not-downloaded.txt"
    client.fput_object(bucket, key, str(log_path), content_type="text/plain; charset=utf-8")
    LOG.info("Uploaded failure log to %s", key)


async def sync_site(
    artifacts: MinioStore,
    base_url: str,
    out_dir: Path,
    concurrency: int,
    index: DownloadIndex,
) -> int:
    """Download one site by category, then its category PDFs. Returns 1 when any file failed."""
    not_downloaded = NotDownloadedLog(out_dir / "not_downloaded.txt")
    config = SiteConfig.from_base_url(base_url)
    LOG.info("Using %s profile at %s", config.profile, config.base_url)

    timeout = httpx.Timeout(30.0, read=300.0)
    limits = httpx.Limits(max_connections=concurrency, max_keepalive_connections=concurrency)
    headers = {"User-Agent": "srivarsha-machine-file-downloader/1.0"}
    semaphore = asyncio.Semaphore(concurrency)
    downloaded = skipped = copied = errors = 0

    async with httpx.AsyncClient(
        timeout=timeout,
        limits=limits,
        headers=headers,
        follow_redirects=True,
    ) as client:
        store = StoreClient(client, semaphore, config, artifacts=artifacts, index=index)
        categories = await store.fetch_categories()
        LOG.info("Processing %s categories for %s", len(categories), config.base_url)
        for category in categories:
            counts = await process_category(
                store,
                category,
                out_dir,
                concurrency,
                not_downloaded,
            )
            downloaded += counts[0]
            skipped += counts[1]
            copied += counts[2]
            errors += counts[3]

        pdf_counts = await download_all_category_pdfs(store, out_dir, not_downloaded)
        downloaded += pdf_counts[0]
        skipped += pdf_counts[1]
        copied += pdf_counts[2]
        errors += pdf_counts[3]

    LOG.info(
        "Done %s. downloaded=%s skipped=%s copied=%s errors=%s",
        config.base_url,
        downloaded,
        skipped,
        copied,
        errors,
    )
    if not_downloaded.path.exists():
        LOG.info("Failures recorded for upload from %s", not_downloaded.path)
    return 1 if errors else 0


async def run_sites(run_site: SiteRunner) -> int:
    """Run every site. A failure in one site does not skip the others."""
    failed = False
    for site, base_url in SITES:
        LOG.info("Syncing %s from %s", site, base_url)
        try:
            code = await run_site(site, base_url)
        except Exception:
            LOG.exception("Site %s failed", site)
            failed = True
            continue
        if code != 0:
            failed = True
    return 1 if failed else 0


async def _sync_one(
    client: Minio,
    bucket: str,
    concurrency: int,
    site: str,
    base_url: str,
) -> int:
    root = Path(tempfile.mkdtemp(prefix=f"sync-{site}-"))
    log_path = root / "not_downloaded.txt"
    code = 1
    upload_failed = False
    index_failed = False
    store: MinioStore | None = None
    index: DownloadIndex | None = None
    index_key = minio_index_key(site)
    try:
        store = MinioStore(client, bucket, site, root)
        known = store.load()
        LOG.info("%s: %s objects already stored", site, known)
        index = load_index(store, index_key)
        LOG.info("%s: %s identities in download index", site, len(index))
        code = await sync_site(store, base_url, root, concurrency, index)
    finally:
        if store is not None and index is not None:
            try:
                save_index(store, index_key, index)
                LOG.info("%s: saved download index with %s identities", site, len(index))
            except Exception:
                LOG.exception("Could not save download index for %s", site)
                index_failed = True
        try:
            upload_failure_log(client, bucket, site, log_path)
        except Exception:
            LOG.exception("Could not upload failure log for %s", site)
            upload_failed = True
        shutil.rmtree(root, ignore_errors=True)
    if upload_failed or index_failed:
        return 1
    return code


async def async_main() -> int:
    client, bucket = build_client()
    ensure_bucket(client, bucket)
    concurrency = concurrency_from_env()

    async def run_site(site: str, base_url: str) -> int:
        return await _sync_one(client, bucket, concurrency, site, base_url)

    return await run_sites(run_site)


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%H:%M:%S",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    assert_credentials()
    try:
        raise SystemExit(asyncio.run(async_main()))
    except KeyboardInterrupt:
        LOG.warning("Interrupted")
        raise SystemExit(130) from None


if __name__ == "__main__":
    main()
