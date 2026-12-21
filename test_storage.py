"""Skip rules: existing non-empty objects are kept; empty ones are not stored."""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path

import httpx

from download_index import (
    DownloadIndex,
    load_index,
    local_index_key,
    machine_identity,
    pdf_identity,
    save_index,
)
from main import SiteConfig, StoreClient
from run_sync import SITES, assert_credentials, run_sites
from storage import LocalStore, MinioStore, content_type_for, remember_size


class MemoryStore:
    def __init__(self) -> None:
        self.sizes: dict[Path, int] = {}
        self.puts: list[Path] = []
        self.copies: list[tuple[Path, Path]] = []
        self.objects: dict[str, bytes] = {}

    def exists(self, dest: Path) -> bool:
        return self.sizes.get(dest, 0) > 0

    def size(self, dest: Path) -> int:
        return self.sizes.get(dest, 0)

    def put(self, dest: Path, src: Path) -> None:
        size = src.stat().st_size
        if size <= 0:
            raise ValueError(f"refusing empty upload for {dest}")
        self.puts.append(dest)
        self.sizes[dest] = size

    def copy(self, source: Path, dest: Path) -> None:
        if not self.exists(source):
            raise FileNotFoundError(source)
        self.copies.append((source, dest))
        self.sizes[dest] = self.sizes[source]

    def exists_key(self, key: str) -> bool:
        return self.exists(Path(key))

    def copy_key(self, src_key: str, dest: Path) -> None:
        self.copy(Path(src_key), dest)

    def get_bytes(self, key: str) -> bytes | None:
        return self.objects.get(key)

    def put_bytes(self, key: str, data: bytes) -> None:
        if not data:
            raise ValueError(f"refusing empty upload for {key}")
        self.objects[key] = data

    def location(self, dest: Path) -> str:
        return str(dest)


class ListedObject:
    def __init__(self, name: str, size: int | None, is_dir: bool = False) -> None:
        self.object_name = name
        self.size = size
        self.is_dir = is_dir


class ContentTypeTests(unittest.TestCase):
    def test_known_suffixes(self) -> None:
        self.assertEqual(content_type_for(Path("a.zip")), "application/zip")
        self.assertEqual(content_type_for(Path("catalog.PDF")), "application/pdf")
        self.assertEqual(content_type_for(Path("preview.jpg")), "image/jpeg")

    def test_unknown_suffix_is_generic(self) -> None:
        self.assertEqual(content_type_for(Path("a.bin")), "application/octet-stream")


class RememberSizeTests(unittest.TestCase):
    def test_positive_size_is_kept(self) -> None:
        present: set[str] = set()
        remember_size(present, "srivarsha/a.zip", 10)
        self.assertEqual(present, {"srivarsha/a.zip"})

    def test_zero_size_is_dropped(self) -> None:
        present = {"srivarsha/a.zip"}
        remember_size(present, "srivarsha/a.zip", 0)
        self.assertEqual(present, set())

    def test_missing_size_is_dropped(self) -> None:
        present = {"srivarsha/a.zip"}
        remember_size(present, "srivarsha/a.zip", None)
        self.assertEqual(present, set())


class LocalStoreTests(unittest.TestCase):
    def test_zero_byte_file_is_replaced(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = LocalStore()
            dest = root / "BLOUSE" / "JC1" / "a.zip"
            dest.parent.mkdir(parents=True)
            dest.write_bytes(b"")
            self.assertFalse(store.exists(dest))

            src = root / "src.zip"
            src.write_bytes(b"zip-bytes")
            store.put(dest, src)
            self.assertTrue(store.exists(dest))
            self.assertEqual(dest.read_bytes(), b"zip-bytes")

    def test_put_rejects_empty_upload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = LocalStore()
            empty = root / "empty.bin"
            empty.write_bytes(b"")
            dest = root / "BLOUSE" / "out.zip"
            with self.assertRaises(ValueError):
                store.put(dest, empty)
            self.assertFalse(dest.exists())

    def test_copy_places_a_second_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = LocalStore()
            source = root / "a.zip"
            source.write_bytes(b"abc")
            dest = root / "nested" / "b.zip"
            store.copy(source, dest)
            self.assertEqual(dest.read_bytes(), b"abc")
            self.assertTrue(store.exists(dest))


class MinioStoreTests(unittest.TestCase):
    def test_key_uses_site_prefix(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = MinioStore(object(), "machine-files", "jccreations", root)
            dest = root / "BLOUSE" / "JC5524" / "DST-FULL" / "JC5524-DSTFULL.zip"
            self.assertEqual(
                store.key_for(dest),
                "jccreations/BLOUSE/JC5524/DST-FULL/JC5524-DSTFULL.zip",
            )

    def test_load_ignores_zero_byte_objects(self) -> None:
        class Client:
            def list_objects(self, bucket: str, prefix: str = "", recursive: bool = False):
                self.bucket = bucket
                self.prefix = prefix
                self.recursive = recursive
                return [
                    ListedObject("srivarsha/BLOUSE/empty.zip", 0),
                    ListedObject("srivarsha/BLOUSE/kept.zip", 20),
                    ListedObject("srivarsha/logs/", 0, is_dir=True),
                ]

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            client = Client()
            store = MinioStore(client, "machine-files", "srivarsha", root)
            self.assertEqual(store.load(), 1)
            self.assertEqual(client.prefix, "srivarsha/")
            self.assertTrue(client.recursive)
            self.assertFalse(store.exists(root / "BLOUSE" / "empty.zip"))
            self.assertTrue(store.exists(root / "BLOUSE" / "kept.zip"))

    def test_load_ignores_index_and_logs(self) -> None:
        class Client:
            def list_objects(self, bucket: str, prefix: str = "", recursive: bool = False):
                return [
                    ListedObject("srivarsha/index.json", 120),
                    ListedObject("srivarsha/logs/20261221-not-downloaded.txt", 40),
                    ListedObject("srivarsha/BLOUSE/kept.zip", 20),
                ]

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = MinioStore(Client(), "machine-files", "srivarsha", root)
            self.assertEqual(store.load(), 1)
            self.assertFalse(store.exists_key("srivarsha/index.json"))
            self.assertFalse(store.exists_key("srivarsha/logs/20261221-not-downloaded.txt"))
            self.assertTrue(store.exists(root / "BLOUSE" / "kept.zip"))

    def test_put_rejects_empty_without_uploading(self) -> None:
        class Client:
            def fput_object(self, *args, **kwargs):
                raise AssertionError("empty object must not be uploaded")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = MinioStore(Client(), "machine-files", "srivarsha", root)
            empty = root / "empty.bin"
            empty.write_bytes(b"")
            dest = root / "BLOUSE" / "a.zip"
            with self.assertRaises(ValueError):
                store.put(dest, empty)
            self.assertFalse(store.exists(dest))

    def test_copy_requires_a_stored_source(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = MinioStore(object(), "machine-files", "srivarsha", root)
            source = root / "BLOUSE" / "a.zip"
            dest = root / "BLOUSE" / "b.zip"
            with self.assertRaises(FileNotFoundError):
                store.copy(source, dest)

    def test_copy_marks_the_destination_present(self) -> None:
        class Client:
            def __init__(self) -> None:
                self.calls: list[tuple[str, str]] = []

            def copy_object(self, bucket: str, key: str, source: object) -> None:
                self.calls.append((bucket, key))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            client = Client()
            store = MinioStore(client, "machine-files", "srivarsha", root)
            source = root / "BLOUSE" / "a.zip"
            dest = root / "Saree" / "b.zip"
            store._sizes[store.key_for(source)] = 15
            store.copy(source, dest)
            self.assertTrue(store.exists(dest))
            self.assertEqual(store.size(dest), 15)
            self.assertEqual(client.calls, [("machine-files", store.key_for(dest))])

    def test_get_and_put_bytes_round_trip(self) -> None:
        class Response:
            def __init__(self, data: bytes) -> None:
                self._data = data

            def read(self) -> bytes:
                return self._data

            def close(self) -> None:
                return None

            def release_conn(self) -> None:
                return None

        class Client:
            def __init__(self) -> None:
                self.objects: dict[str, bytes] = {}

            def put_object(self, bucket: str, key: str, data: object, length: int, content_type: str = "") -> None:
                self.objects[key] = data.read()  # type: ignore[attr-defined]

            def get_object(self, bucket: str, key: str) -> Response:
                if key not in self.objects:
                    raise type("S3Error", (Exception,), {"code": "NoSuchKey"})()
                return Response(self.objects[key])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            client = Client()
            store = MinioStore(client, "machine-files", "srivarsha", root)
            self.assertIsNone(store.get_bytes("srivarsha/index.json"))
            store.put_bytes("srivarsha/index.json", b'{"version":1}')
            self.assertEqual(store.get_bytes("srivarsha/index.json"), b'{"version":1}')
            self.assertFalse(store.exists_key("srivarsha/index.json"))


def _client(
    handler,
    artifacts: MemoryStore,
    index: DownloadIndex | None = None,
) -> tuple[httpx.AsyncClient, StoreClient]:
    config = SiteConfig.from_base_url("https://srivarshacreations.in")
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return client, StoreClient(
        client,
        asyncio.Semaphore(2),
        config,
        artifacts=artifacts,
        index=index,
    )


class DownloadSkipTests(unittest.IsolatedAsyncioTestCase):
    async def test_existing_file_is_not_requested(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise AssertionError(f"unexpected request {request.url}")

        store = MemoryStore()
        dest = Path("/logical/BLOUSE/JC1/a.zip")
        store.sizes[dest] = 100
        client, api = _client(handler, store)
        async with client:
            result = await api._download_once("https://example.test/a.zip", dest)
        self.assertEqual(result, "skipped")
        self.assertEqual(store.puts, [])

    async def test_zero_byte_record_is_downloaded_again(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=b"zip-bytes")

        store = MemoryStore()
        dest = Path("/logical/BLOUSE/JC1/a.zip")
        store.sizes[dest] = 0
        client, api = _client(handler, store)
        async with client:
            result = await api._download_once("https://example.test/a.zip", dest)
        self.assertEqual(result, "downloaded")
        self.assertEqual(store.sizes[dest], len(b"zip-bytes"))
        self.assertEqual(store.puts, [dest])

    async def test_empty_body_is_not_stored(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=b"")

        store = MemoryStore()
        dest = Path("/logical/BLOUSE/JC1/a.zip")
        client, api = _client(handler, store)
        async with client:
            result = await api._download_once("https://example.test/a.zip", dest)
        self.assertEqual(result, "empty")
        self.assertEqual(store.puts, [])
        self.assertFalse(store.exists(dest))

    async def test_not_found_does_not_store_a_placeholder(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(404)

        store = MemoryStore()
        dest = Path("/logical/BLOUSE/JC1/missing.zip")
        client, api = _client(handler, store)
        async with client:
            result, urls = await api.download_file("https://example.test/missing.zip", dest)
        self.assertEqual(result, "not-found")
        self.assertEqual(urls, ["https://example.test/missing.zip"])
        self.assertEqual(store.puts, [])

    async def test_same_url_is_copied_for_a_second_folder(self) -> None:
        seen: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(str(request.url))
            return httpx.Response(200, content=b"zip-bytes")

        store = MemoryStore()
        first = Path("/logical/BLOUSE/JC1/a.zip")
        second = Path("/logical/Saree/JC1/a.zip")
        url = "https://example.test/a.zip"
        client, api = _client(handler, store)
        async with client:
            self.assertEqual(await api._download_once(url, first), "downloaded")
            self.assertEqual(await api._download_once(url, second), "copied")
        self.assertEqual(seen, [url])
        self.assertEqual(store.copies, [(first, second)])
        self.assertEqual(store.sizes[second], len(b"zip-bytes"))

    async def test_renamed_dest_is_copied_from_index(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise AssertionError(f"unexpected request {request.url}")

        store = MemoryStore()
        old = Path("/logical/BLOUSE/JC1/a.zip")
        new = Path("/logical/Saree/JC1/a.zip")
        store.sizes[old] = 100
        index = DownloadIndex()
        identity = machine_identity(12, "4", "a.zip")
        index.record(identity, key=str(old), size=100, url="https://example.test/a.zip")
        client, api = _client(handler, store, index)
        async with client:
            result = await api._download_once(
                "https://example.test/a.zip",
                new,
                identity=identity,
            )
        self.assertEqual(result, "copied")
        self.assertEqual(store.puts, [])
        self.assertEqual(store.copies, [(old, new)])
        self.assertEqual(store.sizes[new], 100)
        recorded = index.lookup(identity)
        self.assertIsNotNone(recorded)
        self.assertEqual(recorded["key"], str(new))

    async def test_missing_indexed_object_is_downloaded_again(self) -> None:
        seen: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(str(request.url))
            return httpx.Response(200, content=b"zip-bytes")

        store = MemoryStore()
        dest = Path("/logical/Saree/JC1/a.zip")
        index = DownloadIndex()
        identity = machine_identity(12, "4", "a.zip")
        index.record(
            identity,
            key="/logical/BLOUSE/JC1/a.zip",
            size=100,
            url="https://example.test/a.zip",
        )
        client, api = _client(handler, store, index)
        async with client:
            result = await api._download_once(
                "https://example.test/a.zip",
                dest,
                identity=identity,
            )
        self.assertEqual(result, "downloaded")
        self.assertEqual(seen, ["https://example.test/a.zip"])
        self.assertEqual(store.puts, [dest])

    async def test_zero_byte_indexed_object_is_downloaded_again(self) -> None:
        seen: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(str(request.url))
            return httpx.Response(200, content=b"zip-bytes")

        store = MemoryStore()
        old = Path("/logical/BLOUSE/JC1/a.zip")
        dest = Path("/logical/Saree/JC1/a.zip")
        store.sizes[old] = 0
        index = DownloadIndex()
        identity = machine_identity(12, "4", "a.zip")
        index.record(identity, key=str(old), size=100, url="https://example.test/a.zip")
        client, api = _client(handler, store, index)
        async with client:
            result = await api._download_once(
                "https://example.test/a.zip",
                dest,
                identity=identity,
            )
        self.assertEqual(result, "downloaded")
        self.assertEqual(seen, ["https://example.test/a.zip"])
        self.assertEqual(store.puts, [dest])

    async def test_renamed_category_pdf_is_copied_from_index(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise AssertionError(f"unexpected request {request.url}")

        store = MemoryStore()
        old = Path("/logical/pdfs/BLOUSE.pdf")
        new = Path("/logical/pdfs/Blouses.pdf")
        store.sizes[old] = 80
        index = DownloadIndex()
        identity = pdf_identity(7)
        index.record(identity, key=str(old), size=80, url="https://example.test/pdf")
        client, api = _client(handler, store, index)
        async with client:
            result, urls = await api.download_category_pdf("Blouses", new, identity=identity)
        self.assertEqual(result, "copied")
        self.assertEqual(urls, [])
        self.assertEqual(store.copies, [(old, new)])
        self.assertEqual(store.sizes[new], 80)


class DownloadIndexTests(unittest.TestCase):
    def test_round_trip_keeps_entries(self) -> None:
        index = DownloadIndex()
        identity = machine_identity(12, "4", "a.zip")
        index.record(identity, key="srivarsha/BLOUSE/a.zip", size=20, url="https://example.test/a.zip")
        restored = DownloadIndex()
        restored.loads(index.dumps())
        self.assertEqual(restored.lookup(identity), index.lookup(identity))

    def test_local_store_persists_index(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = LocalStore()
            key = local_index_key(root)
            index = DownloadIndex()
            identity = pdf_identity(7)
            index.record(identity, key=str(root / "pdfs" / "BLOUSE.pdf"), size=80, url="pdf")
            save_index(store, key, index)
            loaded = load_index(store, key)
            self.assertEqual(loaded.lookup(identity), index.lookup(identity))

    def test_zero_size_entries_are_dropped(self) -> None:
        index = DownloadIndex()
        index.loads(
            b'{"version":1,"entries":{"pdf:7":{"key":"srivarsha/pdfs/a.pdf","size":0,"url":"x"}}}'
        )
        self.assertIsNone(index.lookup("pdf:7"))


class SiteFailureTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_failed_site_does_not_skip_the_other(self) -> None:
        seen: list[str] = []

        async def run_site(site: str, base_url: str) -> int:
            seen.append(site)
            if site == SITES[0][0]:
                raise RuntimeError("srivarsha failed")
            return 0

        code = await run_sites(run_site)
        self.assertEqual(seen, [name for name, _url in SITES])
        self.assertEqual(code, 1)

    async def test_a_nonzero_site_does_not_skip_the_other(self) -> None:
        seen: list[str] = []

        async def run_site(site: str, base_url: str) -> int:
            seen.append(site)
            return 1 if site == SITES[0][0] else 0

        code = await run_sites(run_site)
        self.assertEqual(seen, [name for name, _url in SITES])
        self.assertEqual(code, 1)


class CredentialTests(unittest.TestCase):
    def test_rejects_default_user(self) -> None:
        with self.assertRaises(SystemExit):
            assert_credentials("minioadmin", "a-long-password")

    def test_rejects_default_password_ignoring_case(self) -> None:
        with self.assertRaises(SystemExit):
            assert_credentials("files-admin", "MinioAdmin")

    def test_rejects_short_password(self) -> None:
        with self.assertRaises(SystemExit):
            assert_credentials("files-admin", "short")

    def test_rejects_blank_credentials(self) -> None:
        with self.assertRaises(SystemExit):
            assert_credentials("  ", "a-long-password")

    def test_accepts_non_default_credentials(self) -> None:
        assert_credentials("files-abcd1234", "a-long-password-value")


if __name__ == "__main__":
    unittest.main()
