"""The check for keys in Docker images finds them wherever they are, and never prints one."""

import importlib.util
import io
import tarfile
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "check_image_secrets.py"
if not SCRIPT.exists():
    pytest.skip("only in a checkout", allow_module_level=True)
spec = importlib.util.spec_from_file_location("check_image_secrets", SCRIPT)
check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check)
KEY = b"abcdefghijklmnopqrstuvwxyz"


def tar(files: dict[str, bytes], gz="") -> bytes:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode=f"w:{gz}") as t:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            t.addfile(info, io.BytesIO(data))
    return out.getvalue()


@pytest.mark.parametrize("offset", [0, check.CHUNK - 10, check.CHUNK - 1, check.CHUNK, 2 * check.CHUNK - 5])
def test_a_key_is_found_also_across_two_chunks(offset):
    assert check.scan(io.BytesIO(b"x" * offset + KEY + b"y" * 50), {KEY: "A_KEY"}) == {"A_KEY"}


def test_only_credentials_that_arent_public_defaults_count(tmp_path, monkeypatch):
    (tmp_path / ".env.example").write_text("VERIFY_TOKEN=a-public-default\n")
    monkeypatch.setattr(check, "ENV_FILE", tmp_path / ".env")
    text = f'A_KEY="{KEY.decode()}"\n#OLD_KEY={"o" * 30}\nVERIFY_TOKEN=a-public-default\nPORT=80\nSHORT_KEY=abc\nURL={"u" * 30}\n'
    assert check.secrets(text) == {KEY: "A_KEY"}


@pytest.mark.parametrize("path,bad", [
    ("app/.env", True), ("./app/.env", True), ("app/.env.local", True), ("app/.local/x/y.db", True), ("app/.venv/bin/python", True),
    ("app/.env.example", False), ("app/app/main.py", False), ("usr/lib/x.db", False)])
def test_files_that_dont_belong_in_an_image(path, bad):
    assert check.forbidden(path) is bad


def test_every_layer_and_the_settings_are_read(tmp_path, monkeypatch, capsys):
    """Also a file that a later layer deletes, and a key given as a build argument."""
    image = tar({"blobs/1": tar({"app/.env": b"A_KEY=" + KEY}, "gz"), "blobs/2": tar({"app/.wh..env": b""}),
                 "blobs/config": b'{"history":[{"created_by":"ARG K=' + KEY + b'"}]}' + b" " * 600})
    (tmp_path / "image").write_bytes(image)
    (tmp_path / "docker").write_text(f"#!/bin/sh\ncat '{tmp_path}/image'\n")
    (tmp_path / "docker").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
    problems, layers, _ = check.check("x", {KEY: "A_KEY"})
    assert layers == 2
    assert problems == ["x: file app/.env", "x: A_KEY in app/.env", "x: A_KEY in the image's settings"]
    assert KEY.decode() not in str(problems)
