"""Sandbox archive boundaries."""

import io
import tarfile

import pytest

from server.app.automation.runners.artifacts import read_artifact_archive
from server.app.automation.runners.base import RunnerError


def archive(name: str, content: bytes, *, symlink: bool = False) -> bytes:
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w") as tar:
        entry = tarfile.TarInfo(name)
        if symlink:
            entry.type = tarfile.SYMTYPE
            entry.linkname = "/etc/passwd"
            tar.addfile(entry)
        else:
            entry.size = len(content)
            tar.addfile(entry, io.BytesIO(content))
    return output.getvalue()


@pytest.mark.unit
def test_artifacts_are_bounded_relative_regular_files():
    assert read_artifact_archive(archive("output/result.json", b"{}"), 100) == {"output/result.json": b"{}"}
    for item in (archive("../escape", b"x"), archive("/absolute", b"x"), archive("link", b"", symlink=True)):
        with pytest.raises(RunnerError):
            read_artifact_archive(item, 100)
    with pytest.raises(RunnerError, match="limit"):
        read_artifact_archive(archive("large", b"123"), 2)
