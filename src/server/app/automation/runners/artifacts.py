"""Validate sandbox artifact archives without extracting onto the host."""

import io
import tarfile
from pathlib import PurePosixPath

from .base import RunnerError


def read_artifact_archive(data: bytes, max_bytes: int) -> dict[str, bytes]:
    """Read regular files within a bounded relative archive, rejecting links and traversal."""
    if len(data) > max_bytes + 1024 * 1024:
        raise RunnerError("Artifact archive exceeds the configured limit")
    files: dict[str, bytes] = {}
    total = 0
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as archive:
            for member in archive:
                path = PurePosixPath(member.name)
                if path.is_absolute() or ".." in path.parts or not path.parts:
                    raise RunnerError("Artifact path escapes the workspace")
                name = str(path)
                if member.isdir():
                    continue
                if not member.isfile() or name in files:
                    raise RunnerError("Artifact must be a unique regular file")
                total += member.size
                if total > max_bytes:
                    raise RunnerError("Artifacts exceed the configured limit")
                content = archive.extractfile(member)
                if content is None:
                    raise RunnerError("Artifact content is unavailable")
                files[name] = content.read(member.size + 1)
                if len(files[name]) != member.size:
                    raise RunnerError("Artifact content is incomplete")
    except (tarfile.TarError, OSError) as exc:
        raise RunnerError("Invalid artifact archive") from exc
    return files
