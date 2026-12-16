#!/usr/bin/env python3
"""Looks for this installation's keys and data in Docker images, in every layer.

    scripts/check_image_secrets.py sutra-os-backend sutra-os-celery sutra-os-frontend

A file deleted in a later layer is still in the earlier one, so each layer is read by itself.
Prints names and paths, never a value. Exit status 1 if something was found.
"""

import fnmatch
import json
import re
import subprocess
import sys
import tarfile
from pathlib import Path

ENV_FILE = Path(__file__).resolve().parent.parent / "backend" / ".env"
FORBIDDEN = ("app/.env", "app/.env.*", "app/.local/*", "app/.venv/*", "app/**/*.db", "app/*.plist")
ALLOWED = ("app/.env.example",)
CHUNK = 1 << 20


def secrets(text: str) -> dict[bytes, str]:
    """value → its name, for everything that looks like a credential and isn't a public default."""
    example = ENV_FILE.with_name(".env.example")
    public = example.read_text() if example.exists() else ""
    found = {}
    for line in text.splitlines():
        name, sep, value = line.strip().partition("=")
        value = value.strip().strip("\"'")
        if (
            sep
            and not name.startswith("#")
            and re.search("KEY|TOKEN|SECRET|PASSWORD", name)
            and len(value) >= 12
            and value not in public
        ):
            found[value.encode()] = name
    return found


def forbidden(path: str) -> bool:
    path = path.removeprefix("./")
    return path not in ALLOWED and any(fnmatch.fnmatch(path, p) for p in FORBIDDEN)


def scan(stream, values: dict[bytes, str]) -> set[str]:
    """Names of the values in a stream, also where one lies across two chunks."""
    hits, tail, keep = set(), b"", max(map(len, values), default=1) - 1
    while chunk := stream.read(CHUNK):
        data = tail + chunk
        hits |= {name for value, name in values.items() if value in data}
        tail = data[-keep:] if keep else b""
    return hits


def check(image: str, values: dict[bytes, str]) -> tuple[list[str], int, int]:
    problems, layers, files = [], 0, 0
    save = subprocess.Popen(["docker", "save", image], stdout=subprocess.PIPE)
    with tarfile.open(fileobj=save.stdout, mode="r|") as outer:
        for part in outer:
            if not part.isfile():
                continue
            blob = outer.extractfile(part)
            head = blob.read(512)
            rest = _Joined(head, blob)
            if head[:2] == b"\x1f\x8b" or head[257:262] == b"ustar":
                layers += 1
                with tarfile.open(fileobj=rest, mode="r|*") as layer:
                    for item in layer:
                        if not item.isfile():
                            continue
                        files += 1
                        if forbidden(item.name):
                            problems.append(f"{image}: file {item.name}")
                        for name in scan(layer.extractfile(item), values):
                            problems.append(f"{image}: {name} in {item.name}")
            else:  # the image's settings and history
                for name in scan(rest, values):
                    problems.append(f"{image}: {name} in the image's settings")
    if save.wait() or not layers:
        raise SystemExit(f"{image}: couldn't be read")
    return problems, layers, files


class _Joined:
    def __init__(self, head: bytes, rest):
        self.head, self.rest = head, rest

    def read(self, size: int = -1) -> bytes:
        if self.head:
            out, self.head = (self.head, b"") if size < 0 else (self.head[:size], self.head[size:])
            return out if 0 <= size <= len(out) else out + self.rest.read(size if size < 0 else size - len(out))
        return self.rest.read(size)


def main() -> None:
    values = secrets(ENV_FILE.read_text())
    if not values or len(sys.argv) < 2:
        raise SystemExit("Give image names, and run it where backend/.env has keys.")
    failed = False
    for image in sys.argv[1:]:
        problems, layers, files = check(image, values)
        failed |= bool(problems)
        print(json.dumps({"image": image, "layers": layers, "files": files, "keys": len(values), "found": len(problems)}))
        print("\n".join(sorted(set(problems))[:40]))
    raise SystemExit(failed)


if __name__ == "__main__":
    main()
