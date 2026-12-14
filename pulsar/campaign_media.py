"""Serve campaign media from embedded payloads, local archives and local files."""

import asyncio
import math
import mimetypes
import os
import re
import sqlite3
import stat
import subprocess
import tarfile
import tempfile
import zlib
from contextlib import closing
from io import BytesIO
from pathlib import Path
from typing import BinaryIO

_UUID_PATTERN = re.compile(r"^[0-9a-fA-F-]{16,64}$")
_VIDEO_CHUNK_SIZE = 1024 * 1024


def _read_embedded_file(
    campaign_path: str, dataset_uuid: str, fileformat: str
) -> bytes | None:
    """Read an unencrypted embedded payload from a local ACA archive."""
    if not _UUID_PATTERN.fullmatch(str(dataset_uuid or "")):
        return None
    path = Path(campaign_path).expanduser()
    if not path.is_file():
        return None

    try:
        with sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True) as con:
            row = con.execute(
                """
                select f.data, f.compression, f.lenorig
                from dataset as d
                join replica as r on r.datasetid = d.rowid
                join repfiles as rf on rf.replicaid = r.rowid
                join file as f on f.fileid = rf.fileid
                where d.uuid = ? and upper(d.fileformat) = ?
                  and d.deltime = 0 and r.deltime = 0 and coalesce(r.keyid, 0) = 0
                order by r.rowid desc, f.fileid desc
                limit 1
                """,
                (dataset_uuid, fileformat),
            ).fetchone()
    except (sqlite3.Error, OSError):
        return None

    if row is None or row[0] is None:
        return None
    try:
        payload = bytes(row[0])
        if int(row[1] or 0):
            payload = zlib.decompress(payload)
        expected_size = int(row[2] or 0)
        if expected_size and len(payload) != expected_size:
            return None
        return payload
    except (TypeError, ValueError, zlib.error):
        return None


def read_embedded_video(campaign_path: str, dataset_uuid: str) -> bytes | None:
    return _read_embedded_file(campaign_path, dataset_uuid, "VIDEO")


def _open_tar_video(
    campaign_path: str, dataset_uuid: str
) -> tuple[BinaryIO, int, int] | None:
    """Open a local indexed member and return its stream, data offset and size."""
    if not _UUID_PATTERN.fullmatch(str(dataset_uuid or "")):
        return None
    path = Path(campaign_path).expanduser()
    try:
        with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as con:
            rows = con.execute(
                """
                select dir.name, a.tarname, r.name, ai.offset, ai.offset_data, ai.size
                from dataset as d
                join replica as r on r.datasetid = d.rowid
                join archiveidx as ai on ai.replicaid = r.rowid
                                     and ai.archiveid = r.archiveid
                join archive as a on a.rowid = ai.archiveid
                join directory as dir on dir.rowid = a.dirid
                where d.uuid = ? and upper(d.fileformat) = 'VIDEO'
                  and d.deltime = 0 and r.deltime = 0 and coalesce(r.keyid, 0) = 0
                  and lower(a.system) = 'fs' and a.tarname != '' and ai.filename = ''
                order by r.rowid desc
                """,
                (dataset_uuid,),
            ).fetchall()
    except (sqlite3.Error, OSError):
        return None

    for directory, tarname, member_name, header_offset, data_offset, size in rows:
        if not all(isinstance(value, int) for value in (header_offset, data_offset, size)):
            continue
        if header_offset < 0 or data_offset < header_offset + tarfile.BLOCKSIZE or size <= 0:
            continue
        stream = None
        try:
            tar_path = Path(directory).expanduser() / tarname
            if not tar_path.is_file():
                continue
            stream = tar_path.open("rb", buffering=0)
            if data_offset + size > os.fstat(stream.fileno()).st_size:
                continue
            # Read just this member's headers. This also handles long PAX names
            # and checks that the index still points at the expected member.
            stream.seek(header_offset)
            with tarfile.open(fileobj=stream, mode="r:") as archive:
                member = archive.next()
            if (
                member is None or not member.isfile() or member.issparse()
                or member.name != member_name or member.offset_data != data_offset
                or member.size != size
            ):
                continue
            result = (stream, data_offset, size)
            stream = None  # Ownership passes to the caller.
            return result
        except (OSError, TypeError, ValueError, OverflowError, tarfile.TarError):
            continue
        finally:
            if stream is not None:
                stream.close()
    return None


def _open_file_video(
    campaign_path: str, dataset_uuid: str
) -> tuple[BinaryIO, int, int] | None:
    """Open a video registered by file path only (not embedded, not archived).

    This is the replica that ``Manager.video(..., store=False)`` records: the
    replica's directory plus its name. Only regular ``.mp4`` files are served,
    because the media route always answers with ``video/mp4``.
    """
    if not _UUID_PATTERN.fullmatch(str(dataset_uuid or "")):
        return None
    path = Path(campaign_path).expanduser()
    try:
        with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as con:
            rows = con.execute(
                """
                select dir.name, r.name
                from dataset as d
                join replica as r on r.datasetid = d.rowid
                join directory as dir on dir.rowid = r.dirid
                where d.uuid = ? and upper(d.fileformat) = 'VIDEO'
                  and d.deltime = 0 and r.deltime = 0 and coalesce(r.keyid, 0) = 0
                  and coalesce(r.archiveid, 0) = 0 and r.name != ''
                order by r.rowid desc
                """,
                (dataset_uuid,),
            ).fetchall()
    except (sqlite3.Error, OSError):
        return None

    for directory, name in rows:
        stream = None
        try:
            video_path = Path(directory).expanduser() / name
            # is_file() first so a FIFO or device is never opened (open would block).
            if video_path.suffix.lower() != ".mp4" or not video_path.is_file():
                continue
            stream = video_path.open("rb", buffering=0)
            status = os.fstat(stream.fileno())
            if not stat.S_ISREG(status.st_mode) or status.st_size <= 0:
                continue
            result = (stream, 0, status.st_size)
            stream = None  # Ownership passes to the caller.
            return result
        except (OSError, TypeError, ValueError):
            continue
        finally:
            if stream is not None:
                stream.close()
    return None


def _open_video(campaign_paths, dataset_uuid):
    for path in campaign_paths:
        payload = read_embedded_video(path, dataset_uuid)
        if payload is not None:
            return BytesIO(payload), 0, len(payload)
        member = _open_tar_video(path, dataset_uuid)
        if member is not None:
            return member
        member = _open_file_video(path, dataset_uuid)
        if member is not None:
            return member
    return None


def _video_chunks(stream, remaining):
    while remaining:
        chunk = stream.read(min(remaining, _VIDEO_CHUNK_SIZE))
        if not chunk:
            raise OSError("Video ended before the recorded size")
        remaining -= len(chunk)
        yield chunk


def read_archived_image(
    campaign_path: str, dataset_uuid: str
) -> tuple[bytes, str] | None:
    """Read an embedded IMAGE or a member of a locally available TAR archive."""
    payload = _read_embedded_file(campaign_path, dataset_uuid, "IMAGE")
    if payload is not None:
        from io import BytesIO

        from PIL import Image

        try:
            with Image.open(BytesIO(payload)) as image:
                mime = Image.MIME.get(image.format)
                if mime:
                    return payload, mime
        except (OSError, ValueError):
            return None

    if not _UUID_PATTERN.fullmatch(str(dataset_uuid or "")):
        return None
    path = Path(campaign_path).expanduser()
    if not path.is_file():
        return None

    try:
        with sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True) as con:
            row = con.execute(
                """
                select dir.name, a.tarname, ai.offset_data, ai.size, d.name
                from dataset as d
                join replica as r on r.datasetid = d.rowid
                join archiveidx as ai on ai.replicaid = r.rowid
                                     and ai.archiveid = r.archiveid
                join archive as a on a.rowid = ai.archiveid
                join directory as dir on dir.rowid = a.dirid
                where d.uuid = ? and upper(d.fileformat) = 'IMAGE'
                  and d.deltime = 0 and r.deltime = 0
                  and coalesce(r.keyid, 0) = 0 and a.tarname != ''
                order by r.rowid desc
                limit 1
                """,
                (dataset_uuid,),
            ).fetchone()
    except (sqlite3.Error, OSError):
        return None

    if row is None:
        return None
    directory, tarname, offset_data, size, dataset_name = row
    try:
        tar_path = Path(str(directory)).expanduser() / str(tarname)
        offset = int(offset_data)
        length = int(size)
        if not tar_path.is_file() or offset < 0 or length <= 0:
            return None
        with tar_path.open("rb") as tar_file:
            tar_file.seek(offset)
            payload = tar_file.read(length)
        if len(payload) != length:
            return None
    except (OSError, TypeError, ValueError):
        return None

    mime_type = (
        mimetypes.guess_type(str(dataset_name))[0] or "application/octet-stream"
    )
    if not mime_type.startswith("image/"):
        return None
    return payload, mime_type


def _byte_range(value: str, size: int) -> tuple[int, int] | None:
    """Parse one HTTP byte range; return inclusive endpoints."""
    match = re.fullmatch(r"bytes=(\d*)-(\d*)", str(value or "").strip())
    if not match or size <= 0:
        return None
    first, last = match.groups()
    try:
        if not first:
            suffix_size = int(last or 0)
            if suffix_size <= 0:
                return None
            return max(0, size - suffix_size), size - 1
        start = int(first)
        end = int(last) if last else size - 1
    except ValueError:
        return None
    if start >= size or end < start:
        return None
    return start, min(end, size - 1)


def register_campaign_media_route(server, campaign_path: str) -> None:
    """Add the same-origin HTTP endpoint used by browser video elements."""
    campaign_paths = (
        tuple(campaign_path)
        if isinstance(campaign_path, (list, tuple))
        else (campaign_path,)
    )

    def on_server_bind(http_server):
        from aiohttp import web
        from pulsar.campaign_overview import campaign_key

        def request_paths(request):
            selected = request.query.get("campaign", "")
            return tuple(path for path in campaign_paths if not selected or campaign_key(path) == selected)

        async def video_handler(request):
            dataset_uuid = request.match_info.get("dataset_uuid", "")
            source = await asyncio.to_thread(_open_video, request_paths(request), dataset_uuid)
            if source is None:
                raise web.HTTPNotFound(text="Local campaign video is unavailable")

            stream, offset, size = source
            headers = {
                "Accept-Ranges": "bytes",
                "Cache-Control": "no-store",
                "Content-Type": "video/mp4",
            }
            with stream:
                start, end = 0, size - 1
                status = 200
                byte_range = request.headers.get("Range", "")
                if byte_range:
                    selected = _byte_range(byte_range, size)
                    if selected is None:
                        raise web.HTTPRequestRangeNotSatisfiable(
                            headers={"Content-Range": f"bytes */{size}"}
                        )
                    start, end = selected
                    headers["Content-Range"] = f"bytes {start}-{end}/{size}"
                    status = 206

                length = end - start + 1
                headers["Content-Length"] = str(length)
                response = web.StreamResponse(status=status, headers=headers)
                if request.method == "HEAD":
                    return response

                await asyncio.to_thread(stream.seek, offset + start)
                await response.prepare(request)
                chunks = _video_chunks(stream, length)
                while chunk := await asyncio.to_thread(next, chunks, b""):
                    await response.write(chunk)
                return response

        async def image_handler(request):
            dataset_uuid = request.match_info.get("dataset_uuid", "")
            result = next(
                (value for path in request_paths(request)
                 if (value := read_archived_image(path, dataset_uuid)) is not None),
                None,
            )
            if result is None:
                raise web.HTTPNotFound(text="Archived local image is unavailable")
            payload, mime_type = result
            return web.Response(
                body=payload,
                content_type=mime_type,
                headers={"Cache-Control": "private, max-age=300"},
            )

        http_server.app.router.add_get(
            "/pulsar-media/{dataset_uuid}", video_handler
        )
        http_server.app.router.add_get(
            "/pulsar-image/{dataset_uuid}", image_handler
        )

    server.controller.on_server_bind.add(on_server_bind)


def _video_preview_bytes(payload, frame_index=None, *, size=None):
    """Extract one movie frame using the existing FFmpeg dependency."""
    try:
        with tempfile.TemporaryDirectory(prefix="pulsar_preview_") as directory:
            movie = Path(directory) / "preview.mp4"
            if size is None:
                movie.write_bytes(payload)
            else:
                with movie.open("wb") as output:
                    for chunk in _video_chunks(payload, size):
                        output.write(chunk)
            options = []
            if frame_index is None:
                probe = subprocess.run(
                    ["ffprobe", "-v", "error", "-show_entries", "format=duration",
                     "-of", "default=noprint_wrappers=1:nokey=1", str(movie)],
                    capture_output=True, text=True, check=True, timeout=15,
                )
                duration = float(probe.stdout.strip())
                if not math.isfinite(duration) or duration <= 0:
                    return None
                options = ["-ss", str(duration / 2)]
            command = ["ffmpeg", "-hide_banner", "-loglevel", "error", *options, "-i", str(movie)]
            if frame_index is not None:
                command.extend(["-vf", f"select=eq(n\\,{int(frame_index)})"])
            command.extend(["-frames:v", "1", "-an", "-f", "image2pipe", "-vcodec", "png", "pipe:1"])
            frame = subprocess.run(command, capture_output=True, check=True, timeout=30)
            return frame.stdout or None
    except (OSError, subprocess.SubprocessError, ValueError, OverflowError):
        return None


def read_campaign_preview(descriptor):
    """Read one thumbnail on demand; metadata ingestion never calls this."""
    from PIL import Image

    payload = None
    archived_video = ""
    if descriptor.get("video_uuid"):
        movie = read_embedded_video(descriptor["campaign_path"], descriptor["video_uuid"])
        if movie:
            payload = _video_preview_bytes(movie, descriptor.get("video_frame_index"))
        else:
            archived_video = descriptor["video_uuid"]
    if payload is None and descriptor.get("uuid"):
        result = read_archived_image(descriptor["campaign_path"], descriptor["uuid"])
        if result:
            payload = result[0]
    if payload is None and archived_video:
        member = _open_tar_video(descriptor["campaign_path"], archived_video)
        if member is None:
            member = _open_file_video(descriptor["campaign_path"], archived_video)
        if member is not None:
            stream, offset, size = member
            with stream:
                stream.seek(offset)
                payload = _video_preview_bytes(stream, descriptor.get("video_frame_index"), size=size)
    if payload is None and descriptor.get("variable_path"):
        from adios2 import FileReader
        from db import adios_image_to_png_bytes

        with FileReader(descriptor["campaign_path"]) as reader:
            payload = adios_image_to_png_bytes(reader.read(descriptor["variable_path"]))
    if payload is None:
        return None
    with Image.open(BytesIO(payload)) as image:
        image.thumbnail((1280, 960))
        buffer = BytesIO()
        image.convert("RGB").save(buffer, format="JPEG", quality=85)
        return buffer.getvalue()


def register_campaign_preview_route(server, results):
    """Serve previews only for result IDs from the loaded campaign inventory."""
    def on_server_bind(http_server):
        from aiohttp import web

        async def preview_handler(request):
            result = results.get(request.match_info["result_id"])
            if result is None:
                raise web.HTTPNotFound()
            try:
                descriptor = result["_preview"]
                if descriptor.get("video_uuid"):
                    payload = await asyncio.to_thread(read_campaign_preview, descriptor)
                else:
                    payload = read_campaign_preview(descriptor)
            except (OSError, ValueError, RuntimeError, KeyError):
                payload = None
            if payload is None:
                raise web.HTTPNotFound(text="No recorded preview is available")
            return web.Response(body=payload, content_type="image/jpeg", headers={"Cache-Control": "no-store"})

        http_server.app.router.add_get("/pulsar-campaign-preview/{result_id}", preview_handler)

    event = getattr(server.controller, "on_server_bind", None)
    if event is not None:
        event.add(on_server_bind)
