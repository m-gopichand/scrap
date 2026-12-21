#!/usr/bin/env python3
"""Write scrap/.env with non-default MinIO credentials when that file is missing."""

from __future__ import annotations

import secrets
import stat
from pathlib import Path

ENV_PATH = Path(__file__).with_name(".env")


def main() -> None:
    if ENV_PATH.exists():
        print(f"{ENV_PATH} already exists")
        return
    user = f"files-{secrets.token_hex(4)}"
    password = secrets.token_urlsafe(24)
    ENV_PATH.write_text(
        "\n".join(
            [
                f"MINIO_ROOT_USER={user}",
                f"MINIO_ROOT_PASSWORD={password}",
                "MINIO_BUCKET=machine-files",
                "",
            ]
        ),
        encoding="utf-8",
    )
    ENV_PATH.chmod(stat.S_IRUSR | stat.S_IWUSR)
    print(f"Wrote MinIO credentials to {ENV_PATH}")


if __name__ == "__main__":
    main()
