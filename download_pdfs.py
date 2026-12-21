#!/usr/bin/env python3
"""Download every category PDF catalog into a single pdfs/ folder."""

from __future__ import annotations

import argparse
import asyncio
import logging
import shutil
import sys
from pathlib import Path

import httpx

from download_index import load_index, local_index_key, pdf_identity, save_index
from main import (
    DEFAULT_BASE_URL,
    NotDownloadedLog,
    SiteConfig,
    StoreClient,
    _count_result,
    sanitize,
)
from storage import LocalStore

LOG = logging.getLogger("scrap.pdfs")


def pdfs_dir(out_dir: Path) -> Path:
    return out_dir / "pdfs"


def catalog_pdf_path(out_dir: Path, category_name: str) -> Path:
    return pdfs_dir(out_dir) / f"{category_name}.pdf"


def consolidate_existing_pdfs(out_dir: Path) -> tuple[int, int]:
    """Move leftover {category}/{category}.pdf files into pdfs/."""
    dest_dir = pdfs_dir(out_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    moved = skipped = 0
    for pdf in sorted(out_dir.glob("*/*.pdf")):
        if pdf.parent.resolve() == dest_dir.resolve():
            continue
        if pdf.stem != pdf.parent.name:
            continue
        dest = dest_dir / pdf.name
        if dest.exists() and dest.stat().st_size > 0:
            LOG.info("Already in pdfs/, leaving %s", pdf)
            skipped += 1
            continue
        dest.unlink(missing_ok=True)
        shutil.move(str(pdf), dest)
        LOG.info("Moved %s -> %s", pdf, dest)
        moved += 1
    return moved, skipped


async def download_category_pdf(
    store: StoreClient,
    *,
    category_name: str,
    category_id: int | None,
    out_dir: Path,
    not_downloaded: NotDownloadedLog,
) -> tuple[int, int, int, int]:
    dest = catalog_pdf_path(out_dir, category_name)
    identity = pdf_identity(int(category_id)) if category_id is not None else None
    label = f"{category_name} / catalog-pdf"
    result, urls = await store.download_category_pdf(category_name, dest, identity=identity)
    shown = store.location(dest)
    if result == "downloaded":
        LOG.info("Downloaded %s -> %s", label, shown)
    elif result == "skipped":
        LOG.info("Skipped existing %s", shown)
    elif result == "copied":
        LOG.info("Copied stored file to %s", shown)
    elif result in {"not-found", "missing-url", "empty"}:
        LOG.warning("Failed category PDF for %s (%s)", label, result)
        await not_downloaded.record_many(label=label, urls=urls, reason=result)

    stats = [0, 0, 0, 0]
    _count_result(result, stats)
    return stats[0], stats[1], stats[2], stats[3]


async def download_all_category_pdfs(
    store: StoreClient,
    out_dir: Path,
    not_downloaded: NotDownloadedLog,
) -> tuple[int, int, int, int]:
    downloaded = skipped = copied = errors = 0
    categories = await store.fetch_categories()
    LOG.info("Downloading %s category PDFs into %s", len(categories), store.location(pdfs_dir(out_dir)))
    for category in categories:
        category_name = sanitize(category.get("category_name"))
        if not category_name:
            continue
        category_id = category.get("id")
        try:
            d, s, c, e = await download_category_pdf(
                store,
                category_name=category_name,
                category_id=int(category_id) if category_id is not None else None,
                out_dir=out_dir,
                not_downloaded=not_downloaded,
            )
        except Exception:
            LOG.exception("Failed category PDF for %s", category_name)
            errors += 1
            continue
        downloaded += d
        skipped += s
        copied += c
        errors += e
    return downloaded, skipped, copied, errors


async def async_main(args: argparse.Namespace) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%H:%M:%S",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)

    out_dir = args.out.expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    dest_dir = pdfs_dir(out_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    not_downloaded = NotDownloadedLog(out_dir / "not_downloaded.txt")

    moved, already = consolidate_existing_pdfs(out_dir)
    LOG.info("Consolidated leftover catalogs: moved=%s already-present=%s", moved, already)

    if args.consolidate_only:
        LOG.info("Done. catalogs in %s", dest_dir)
        return 0

    config = SiteConfig.from_base_url(args.base_url)
    LOG.info("Using %s profile at %s", config.profile, config.base_url)

    timeout = httpx.Timeout(30.0, read=300.0)
    limits = httpx.Limits(max_connections=args.concurrency, max_keepalive_connections=args.concurrency)
    headers = {"User-Agent": "srivarsha-machine-file-downloader/1.0"}
    semaphore = asyncio.Semaphore(args.concurrency)
    artifacts = LocalStore()
    index_key = local_index_key(out_dir)
    index = load_index(artifacts, index_key)
    downloaded = skipped = copied = errors = 0

    try:
        async with httpx.AsyncClient(
            timeout=timeout, limits=limits, headers=headers, follow_redirects=True
        ) as client:
            store = StoreClient(client, semaphore, config, artifacts=artifacts, index=index)
            downloaded, skipped, copied, errors = await download_all_category_pdfs(
                store, out_dir, not_downloaded
            )
    finally:
        save_index(artifacts, index_key, index)

    LOG.info(
        "Done. downloaded=%s skipped=%s copied=%s errors=%s -> %s",
        downloaded,
        skipped,
        copied,
        errors,
        dest_dir,
    )
    if not_downloaded.path.exists():
        LOG.info("Failures logged to %s", not_downloaded.path)
    return 1 if errors else 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Download all category PDF catalogs into {out}/pdfs/"
    )
    parser.add_argument(
        "--base-url",
        default=DEFAULT_BASE_URL,
        help=f"Store API base URL (default: {DEFAULT_BASE_URL}; UAT: https://jccreations.boutique)",
    )
    parser.add_argument("--out", type=Path, default=Path("downloads"), help="Output directory")
    parser.add_argument("--concurrency", type=int, default=5, help="Max concurrent HTTP requests")
    parser.add_argument(
        "--consolidate-only",
        action="store_true",
        help="Only move leftover {category}/{category}.pdf files into pdfs/; do not download",
    )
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
