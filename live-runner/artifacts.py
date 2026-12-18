"""File validation and streaming for session-scoped tool output."""

import asyncio
import mimetypes
import os
import shutil
import stat
import uuid
from pathlib import Path

from aiohttp import web


def open_artifact(work_dir: Path, path: Path):
    """Open beneath the job directory without following symlinks, including parents."""
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("output must be an absolute path inside work_dir")
    parts = path.relative_to(work_dir).parts
    if not parts:
        raise ValueError("invalid artifact path")
    fd = os.open(work_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in parts[:-1]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        output = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        try:
            if not stat.S_ISREG(os.fstat(output).st_mode):
                raise ValueError("artifact is not a regular file")
            return os.fdopen(output, "rb")
        except BaseException:
            os.close(output)
            raise
    finally:
        os.close(fd)


class OversizedArtifact(ValueError):
    pass


class Artifacts:
    def __init__(self, root: Path):
        root.mkdir(parents=True, exist_ok=True)
        self.work_dir = root / uuid.uuid4().hex
        self.work_dir.mkdir()
        self.entries: dict[str, tuple[Path, str]] = {}

    def manifest(self, path: Path, max_bytes: int | None) -> dict:
        content_type = "image/webp" if path.suffix.lower() == ".webp" else mimetypes.guess_type(path.name)[0]
        content_type = content_type or "application/octet-stream"
        with open_artifact(self.work_dir, path) as source:
            size = os.fstat(source.fileno()).st_size
        if max_bytes is not None and size > max_bytes:
            raise OversizedArtifact()
        artifact_id = uuid.uuid4().hex
        self.entries[artifact_id] = (path, content_type)
        return {"artifacts": [{"url": f"/artifacts/{artifact_id}", "filename": path.name,
                               "content_type": content_type, "size_bytes": size}]}

    def cleanup(self):
        self.entries.clear()
        shutil.rmtree(self.work_dir, ignore_errors=True)

    async def stream(self, request, artifact_id):
        entry = self.entries.get(artifact_id)
        if entry is None:
            raise web.HTTPNotFound(text="artifact not found")
        path, content_type = entry
        try:
            source = open_artifact(self.work_dir, path)
        except (OSError, ValueError):
            raise web.HTTPNotFound(text="artifact not found") from None
        with source:
            response = web.StreamResponse(headers={"Content-Type": content_type})
            response.content_length = os.fstat(source.fileno()).st_size
            await response.prepare(request)
            while chunk := await asyncio.to_thread(source.read, 64 * 1024):
                await response.write(chunk)
            await response.write_eof()
            return response
