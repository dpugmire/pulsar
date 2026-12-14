import asyncio
import io
import sqlite3
import tarfile
import tempfile
import unittest
import zlib
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pytest
from adios2 import Stream
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from PIL import Image

from db import CampaignDb
from ingest_campaign import (
    _load_visualization_api_index,
    _video_variables_from_provenance,
    parse_campaign,
)
from pulsar.campaign_media import (
    _byte_range,
    _open_file_video,
    _video_chunks,
    read_archived_image,
    read_campaign_preview,
    read_embedded_video,
    register_campaign_media_route,
)
from sqlite_store import open_sqlite_collection


@pytest.fixture
def indexed_tar_video(tmp_path, monkeypatch):
    manager_module = pytest.importorskip("hpc_campaign.manager")
    from hpc_campaign.taridx import create_tar_index

    monkeypatch.chdir(tmp_path)
    campaign = tmp_path / "campaign.aca"
    movie = Path("simulation") / ("a" * 110) / "diagnostic-images.mp4"
    movie.parent.mkdir(parents=True)
    payload = bytes(range(256)) * 5000 + b"end of movie"
    movie.write_bytes(payload)
    manager = manager_module.Manager(
        archive=str(campaign), campaign_store=str(tmp_path), hostname="local"
    )
    try:
        with Stream("analysis.bp", "w") as stream:
            stream.begin_step()
            stream.write("P", np.arange(4))
            stream.end_step()
        manager.data("analysis.bp", name="simulation/analysis")
        manager.video(
            movie, name="simulation/analysis/diagnostic-images",
            sequence_name="simulation/analysis/visualizations/diagnostic-images",
            source_dataset="simulation/analysis", variables=["P"], vis_type="VIDEO",
            frame_times=[0.25], frame_count=1, store=False,
        )
        neighbor = Path("neighbor")
        neighbor.write_bytes(b"separate tar member")
        archive_path = tmp_path / "movie.tar"
        with tarfile.open(archive_path, "w", format=tarfile.PAX_FORMAT) as archive:
            archive.add(neighbor)
            archive.add(movie)
            archive.add(neighbor, arcname="after-movie")
        create_tar_index(str(archive_path), "movie.tar.idx")
        for tar_name in (archive_path.name, "missing.tar"):
            manager.add_archival_storage("fs", "local", str(tmp_path), tar_name, "movie.tar.idx")
        (uuid,) = manager.con.execute("select uuid from dataset where fileformat='VIDEO'").fetchone()
        (offset,) = manager.con.execute("select offset_data from archiveidx limit 1").fetchone()
    finally:
        manager.close()
    movie.rename(movie.with_suffix(".offline"))
    return campaign, archive_path, uuid, offset, payload


def test_indexed_tar_video_serves_full_and_bounded_ranges(indexed_tar_video):
    campaign, archive_path, uuid, offset, payload = indexed_tar_video

    async def check():
        callbacks = []
        server = SimpleNamespace(
            controller=SimpleNamespace(on_server_bind=SimpleNamespace(add=callbacks.append))
        )
        register_campaign_media_route(server, str(campaign))
        app = web.Application()
        callbacks[0](SimpleNamespace(app=app))
        async with TestClient(TestServer(app)) as client:
            url = f"/pulsar-media/{uuid}"
            response = await client.head(url)
            assert response.status == 200
            assert int(response.headers["Content-Length"]) == len(payload)
            assert await response.read() == b""

            response = await client.get(url)
            assert response.status == 200
            assert response.headers["Content-Type"] == "video/mp4"
            assert response.headers["Accept-Ranges"] == "bytes"
            assert await response.read() == payload

            with patch("pulsar.campaign_media._video_chunks", wraps=_video_chunks) as reads:
                response = await client.get(url, headers={"Range": "bytes=1020-1035"})
                assert response.status == 206
                assert response.headers["Content-Range"] == f"bytes 1020-1035/{len(payload)}"
                assert await response.read() == payload[1020:1036]
                assert reads.call_args.args[1] == 16

            for header in ("bytes=-12", f"bytes={len(payload) - 12}-"):
                response = await client.get(url, headers={"Range": header})
                assert response.status == 206
                assert await response.read() == b"end of movie"

            response = await client.get(url, headers={"Range": f"bytes={len(payload)}-"})
            assert response.status == 416
            assert response.headers["Content-Range"] == f"bytes */{len(payload)}"

            with archive_path.open("r+b") as archive:
                archive.truncate(offset + len(payload) - 1)
            response = await client.get(url)
            assert response.status == 404

    asyncio.run(check())


def test_tar_video_preview_stages_only_the_indexed_member(indexed_tar_video):
    campaign, _, uuid, _, payload = indexed_tar_video
    png = io.BytesIO()
    Image.new("RGB", (8, 8), "green").save(png, format="PNG")

    def decode(command, **kwargs):
        assert command[0] == "ffmpeg"
        assert Path(command[command.index("-i") + 1]).read_bytes() == payload
        assert "select=eq(n\\,0)" in command
        return SimpleNamespace(stdout=png.getvalue())

    with patch("pulsar.campaign_media.subprocess.run", side_effect=decode):
        preview = read_campaign_preview({
            "campaign_path": str(campaign), "video_uuid": uuid, "video_frame_index": 0,
        })
    with Image.open(io.BytesIO(preview)) as image:
        assert image.format == "JPEG"
        assert image.getpixel((4, 4))[1] > 100
    with patch(
        "pulsar.campaign_media.read_archived_image", return_value=(png.getvalue(), "image/png")
    ), patch("pulsar.campaign_media._open_tar_video") as open_member:
        assert read_campaign_preview({
            "campaign_path": str(campaign), "video_uuid": uuid, "uuid": "poster",
        })
        open_member.assert_not_called()


def test_indexed_tar_video_appears_under_its_source_variable(indexed_tar_video):
    campaign, _, uuid, _, _ = indexed_tar_video
    with closing(open_sqlite_collection(
        str(campaign), db_path=str(campaign.with_suffix(".sqlite"))
    )) as collection:
        parse_campaign(str(campaign), collection)
        (tile,) = CampaignDb(collection).get_first_movie_tiles_for_variable("P")
        assert tile["source_dataset"] == "simulation/analysis"
        assert tile["visualization_name"] == "diagnostic-images"
        assert tile["src"] == f"/pulsar-media/{uuid}"
        assert tile["time_values"] == [0.25]


@pytest.fixture
def plain_file_video(tmp_path, monkeypatch):
    """A video registered by path only: not embedded and not in any tar."""
    manager_module = pytest.importorskip("hpc_campaign.manager")

    monkeypatch.chdir(tmp_path)
    campaign = tmp_path / "campaign.aca"
    movie = Path("simulation") / "diagnostic-images.mp4"
    movie.parent.mkdir(parents=True)
    payload = bytes(range(256)) * 5000 + b"end of movie"
    movie.write_bytes(payload)
    manager = manager_module.Manager(
        archive=str(campaign), campaign_store=str(tmp_path), hostname="local"
    )
    try:
        with Stream("analysis.bp", "w") as stream:
            stream.begin_step()
            stream.write("P", np.arange(4))
            stream.end_step()
        manager.data("analysis.bp", name="simulation/analysis")
        manager.video(
            movie, name="simulation/analysis/diagnostic-images",
            source_dataset="simulation/analysis", variables=["P"], vis_type="VIDEO",
            frame_times=[0.25], frame_count=1, store=False,
        )
        (uuid,) = manager.con.execute("select uuid from dataset where fileformat='VIDEO'").fetchone()
    finally:
        manager.close()
    return campaign, tmp_path / movie, uuid, payload


def _media_client_app(campaign):
    callbacks = []
    server = SimpleNamespace(
        controller=SimpleNamespace(on_server_bind=SimpleNamespace(add=callbacks.append))
    )
    register_campaign_media_route(server, str(campaign))
    app = web.Application()
    callbacks[0](SimpleNamespace(app=app))
    return app


def test_plain_file_video_serves_full_and_bounded_ranges(plain_file_video):
    campaign, movie, uuid, payload = plain_file_video

    async def check():
        async with TestClient(TestServer(_media_client_app(campaign))) as client:
            url = f"/pulsar-media/{uuid}"
            response = await client.get(url)
            assert response.status == 200
            assert response.headers["Content-Type"] == "video/mp4"
            assert await response.read() == payload

            response = await client.get(url, headers={"Range": "bytes=1020-1035"})
            assert response.status == 206
            assert response.headers["Content-Range"] == f"bytes 1020-1035/{len(payload)}"
            assert await response.read() == payload[1020:1036]

            response = await client.get(url, headers={"Range": "bytes=-12"})
            assert response.status == 206
            assert await response.read() == b"end of movie"

            movie.rename(movie.with_suffix(".gone"))
            response = await client.get(url)
            assert response.status == 404

    asyncio.run(check())


def test_plain_file_video_only_serves_regular_mp4_files(plain_file_video):
    campaign, movie, uuid, payload = plain_file_video
    campaign_path = str(campaign)

    assert _open_file_video(campaign_path, "../outside") is None
    assert _open_file_video(campaign_path, "0" * 32) is None

    stream, offset, size = _open_file_video(campaign_path, uuid)
    with stream:
        assert (offset, size) == (0, len(payload))
        assert stream.read(4) == payload[:4]

    # Same file under a name that is not .mp4 is refused.
    renamed = movie.with_suffix(".bin")
    movie.rename(renamed)
    with closing(sqlite3.connect(campaign_path)) as con:
        con.execute("update replica set name = ?", ("simulation/diagnostic-images.bin",))
        con.commit()
    assert _open_file_video(campaign_path, uuid) is None

    # A directory named like a movie is refused.
    renamed.unlink()
    movie.mkdir()
    with closing(sqlite3.connect(campaign_path)) as con:
        con.execute("update replica set name = ?", ("simulation/diagnostic-images.mp4",))
        con.commit()
    assert _open_file_video(campaign_path, uuid) is None


def test_plain_file_video_skips_archived_and_encrypted_replicas(plain_file_video):
    campaign, _, uuid, _ = plain_file_video
    campaign_path = str(campaign)
    with closing(sqlite3.connect(campaign_path)) as con:
        con.execute("update replica set archiveid = 1")
        con.commit()
    assert _open_file_video(campaign_path, uuid) is None
    with closing(sqlite3.connect(campaign_path)) as con:
        con.execute("update replica set archiveid = 0, keyid = 1")
        con.commit()
    assert _open_file_video(campaign_path, uuid) is None


def test_plain_file_video_preview_uses_the_file(plain_file_video):
    campaign, _, uuid, payload = plain_file_video
    png = io.BytesIO()
    Image.new("RGB", (8, 8), "green").save(png, format="PNG")

    def decode(command, **kwargs):
        assert command[0] == "ffmpeg"
        assert Path(command[command.index("-i") + 1]).read_bytes() == payload
        return SimpleNamespace(stdout=png.getvalue())

    with patch("pulsar.campaign_media.subprocess.run", side_effect=decode):
        preview = read_campaign_preview({
            "campaign_path": str(campaign), "video_uuid": uuid, "video_frame_index": 0,
        })
    with Image.open(io.BytesIO(preview)) as image:
        assert image.format == "JPEG"


class CampaignMediaTests(unittest.TestCase):
    def _archive_with_video(self, path: Path, payload: bytes, *, keyid=0):
        con = sqlite3.connect(path)
        con.executescript(
            """
            create table dataset(
              rowid integer primary key, name text, uuid text,
              fileformat text, deltime int
            );
            create table replica(
              rowid integer primary key, datasetid int, dirid int, archiveid int,
              name text, deltime int, keyid int, size int
            );
            create table repfiles(replicaid int, fileid int);
            create table file(fileid integer primary key, compression int, lenorig int, data blob);
            """
        )
        con.execute(
            "insert into dataset values (1, ?, ?, 'VIDEO', 0)",
            ("runs/run-a/movie.mp4", "12345678-1234-1234"),
        )
        con.execute("insert into replica values (1, 1, 0, 0, '', 0, ?, 0)", (keyid,))
        con.execute(
            "insert into file values (1, 1, ?, ?)",
            (len(payload), zlib.compress(payload)),
        )
        con.execute("insert into repfiles values (1, 1)")
        con.commit()
        con.close()

    def _archive_with_tar_image(
        self, campaign_path: Path, tar_path: Path, payload: bytes
    ):
        member_name = "images/vis0/frame.0000.png"
        with tarfile.open(tar_path, "w:") as archive:
            member = tarfile.TarInfo(member_name)
            member.size = len(payload)
            archive.addfile(member, io.BytesIO(payload))
        with tarfile.open(tar_path, "r:") as archive:
            offset_data = archive.getmember(member_name).offset_data

        con = sqlite3.connect(campaign_path)
        con.executescript(
            """
            create table dataset(
              rowid integer primary key, name text, uuid text, fileformat text,
              deltime integer, tsid integer, tsorder integer
            );
            create table replica(
              rowid integer primary key, datasetid integer, hostid integer,
              dirid integer, archiveid integer, name text, deltime integer,
              keyid integer, size integer
            );
            create table archive(rowid integer primary key, dirid integer, tarname text);
            create table directory(rowid integer primary key, hostid integer, name text);
            create table archiveidx(
              archiveid integer, replicaid integer, filename text,
              offset integer, offset_data integer, size integer
            );
            create table visualization_sequence(
              visid integer primary key, name text, vistype text, metadata text
            );
            create table visualization_item(
              visid integer, item_order integer, item_type text,
              item_uuid text, metadata text
            );
            create table visualization_variable(
              visid integer, datasetid integer, variable_name text, role text
            );
            create table repfiles(replicaid int, fileid int);
            create table file(
              fileid integer primary key, compression int, lenorig int, data blob
            );
            """
        )
        con.execute(
            "insert into dataset values (1, ?, ?, 'BP', 0, null, null)",
            ("runs/run-a/output.bp", "source-uuid"),
        )
        con.execute(
            "insert into dataset values (2, ?, ?, 'IMAGE', 0, null, null)",
            (member_name, "12345678-1234-1234-1234"),
        )
        con.execute(
            "insert into directory values (1, 1, ?)", (str(tar_path.parent),)
        )
        con.execute("insert into archive values (1, 1, ?)", (tar_path.name,))
        con.execute(
            "insert into replica values (1, 2, 1, 1, 1, ?, 0, 0, ?)",
            (member_name, len(payload)),
        )
        con.execute(
            "insert into archiveidx values (1, 1, '', 0, ?, ?)",
            (offset_data, len(payload)),
        )
        con.execute(
            "insert into visualization_sequence values (1, ?, 'image_sequence', '{}')",
            ("runs/run-a/visualizations/pressure",),
        )
        con.execute(
            "insert into visualization_item values (1, 0, 'IMAGE', ?, '{}')",
            ("12345678-1234-1234-1234",),
        )
        con.execute(
            "insert into visualization_variable values (1, 1, 'pressure', 'color-by')"
        )
        con.execute(
            "insert into dataset values (3, ?, ?, 'TEXT', 0, null, null)",
            ("__campaign_schema.yaml", "schema-uuid"),
        )
        schema_text = (
            "schema_version: 1\n"
            "name: test-schema\n"
            "files:\n"
            "  sources:\n"
            "    role: time_series\n"
            "    mode: append\n"
            "    path: runs/run-a/output.bp\n"
            "    time:\n"
            "      variable: time\n"
        ).encode("utf-8")
        con.execute(
            "insert into replica values (2, 3, 1, 0, 0, ?, 0, 0, ?)",
            ("__campaign_schema.yaml", len(schema_text)),
        )
        con.execute(
            "insert into file values (2, 0, ?, ?)",
            (len(schema_text), schema_text),
        )
        con.execute("insert into repfiles values (2, 2)")
        con.commit()
        con.close()

    def test_reads_embedded_video_from_local_archive(self):
        payload = b"\x00\x00\x00\x18ftypmp42-test-video"
        with tempfile.TemporaryDirectory() as temp_dir:
            archive = Path(temp_dir) / "campaign.aca"
            self._archive_with_video(archive, payload)

            self.assertEqual(
                read_embedded_video(str(archive), "12345678-1234-1234"),
                payload,
            )

    def test_encrypted_or_invalid_video_is_unavailable(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            archive = Path(temp_dir) / "campaign.aca"
            self._archive_with_video(archive, b"video", keyid=4)

            self.assertIsNone(
                read_embedded_video(str(archive), "12345678-1234-1234")
            )
            self.assertIsNone(read_embedded_video(str(archive), "../outside"))

    def test_reads_image_from_registered_local_tar_member(self):
        payload = b"\x89PNG\r\n\x1a\nimage-payload"
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            campaign = root / "campaign.aca"
            tar_path = root / "images.tar"
            self._archive_with_tar_image(campaign, tar_path, payload)

            self.assertEqual(
                read_archived_image(str(campaign), "12345678-1234-1234-1234"),
                (payload, "image/png"),
            )
            self.assertIsNone(read_archived_image(str(campaign), "../outside"))

    def test_byte_ranges_include_open_and_suffix_forms(self):
        self.assertEqual(_byte_range("bytes=2-5", 10), (2, 5))
        self.assertEqual(_byte_range("bytes=7-", 10), (7, 9))
        self.assertEqual(_byte_range("bytes=-3", 10), (7, 9))
        self.assertIsNone(_byte_range("bytes=10-", 10))

    def test_media_route_serves_mp4_and_http_byte_ranges(self):
        async def check_route():
            payload = b"\x00\x00\x00\x18ftypmp42-test-video"
            with tempfile.TemporaryDirectory() as temp_dir:
                archive = Path(temp_dir) / "campaign.aca"
                self._archive_with_video(archive, payload)
                callbacks = []
                server = SimpleNamespace(
                    controller=SimpleNamespace(
                        on_server_bind=SimpleNamespace(add=callbacks.append)
                    )
                )
                register_campaign_media_route(server, str(archive))
                app = web.Application()
                callbacks[0](SimpleNamespace(app=app))
                client = TestClient(TestServer(app))
                await client.start_server()
                try:
                    full = await client.get("/pulsar-media/12345678-1234-1234")
                    self.assertEqual(full.status, 200)
                    self.assertEqual(full.headers["Content-Type"], "video/mp4")
                    self.assertEqual(await full.read(), payload)

                    partial = await client.get(
                        "/pulsar-media/12345678-1234-1234",
                        headers={"Range": "bytes=4-11"},
                    )
                    self.assertEqual(partial.status, 206)
                    self.assertEqual(partial.headers["Content-Range"], f"bytes 4-11/{len(payload)}")
                    self.assertEqual(await partial.read(), payload[4:12])
                finally:
                    await client.close()

        import asyncio

        asyncio.run(check_route())

    def test_media_route_serves_registered_tar_image(self):
        async def check_route():
            payload = b"\x89PNG\r\n\x1a\nimage-payload"
            with tempfile.TemporaryDirectory() as temp_dir:
                root = Path(temp_dir)
                campaign = root / "campaign.aca"
                self._archive_with_tar_image(campaign, root / "images.tar", payload)
                callbacks = []
                server = SimpleNamespace(
                    controller=SimpleNamespace(
                        on_server_bind=SimpleNamespace(add=callbacks.append)
                    )
                )
                register_campaign_media_route(server, str(campaign))
                app = web.Application()
                callbacks[0](SimpleNamespace(app=app))
                client = TestClient(TestServer(app))
                await client.start_server()
                try:
                    response = await client.get(
                        "/pulsar-image/12345678-1234-1234-1234"
                    )
                    self.assertEqual(response.status, 200)
                    self.assertEqual(response.headers["Content-Type"], "image/png")
                    self.assertEqual(await response.read(), payload)
                finally:
                    await client.close()

        import asyncio

        asyncio.run(check_route())

    def test_visualization_index_includes_video_item_and_physical_times(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            archive = Path(temp_dir) / "campaign.aca"
            con = sqlite3.connect(archive)
            con.executescript(
                """
                create table dataset(name text, uuid text, fileformat text);
                create table visualization_sequence(
                  visid integer, name text, vistype text, metadata text
                );
                create table visualization_item(
                  visid integer, item_order integer, item_type text,
                  item_uuid text, metadata text
                );
                create table visualization_variable(
                  visid integer, datasetid integer, variable_name text, role text
                );
                """
            )
            con.execute(
                "insert into dataset values (?, ?, ?)",
                ("runs/run-a/movie.mp4", "12345678-1234-1234", "VIDEO"),
            )
            con.execute(
                "insert into dataset values (?, ?, ?)",
                ("runs/run-a/output.bp", "source-uuid-12345678", "BP"),
            )
            con.execute(
                "insert into visualization_sequence values (1, ?, ?, ?)",
                (
                    "runs/run-a/visualizations/pressure",
                    "heatmap",
                    "{}",
                ),
            )
            con.execute(
                "insert into visualization_item values (1, 0, 'VIDEO', ?, ?)",
                (
                    "12345678-1234-1234",
                    '{"time_mode":"physical_time","time_values":[0.0,0.25],"frame_count":2}',
                ),
            )
            con.execute(
                "insert into visualization_variable values (1, 2, 'pressure', 'color-by')"
            )
            con.commit()
            con.close()

            item = _load_visualization_api_index(str(archive))["runs/run-a/movie.mp4"]

        self.assertEqual(item["item_type"], "VIDEO")
        self.assertEqual(item["item_dataset_uuid"], "12345678-1234-1234")
        self.assertEqual(item["item_metadata"]["time_values"], [0.0, 0.25])
        self.assertEqual(item["display_variables"][0]["name"], "pressure")

    def test_tar_images_are_ingested_as_lazy_image_sequence_sources(self):
        import ingest_campaign

        class EmptyCampaignReader:
            def __init__(self, _path):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def available_variables(self):
                return {
                    "runs/run-a/output.bp/pressure": {
                        "AvailableStepsCount": "1"
                    },
                    "runs/run-a/output.bp/time": {
                        "AvailableStepsCount": "1"
                    },
                }

            def available_attributes(self):
                return {}

            def read(self, path, step_selection=None):
                if path.endswith("/time"):
                    return [0.25]
                raise AssertionError(f"unexpected campaign read: {path}")

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            campaign = root / "campaign.aca"
            self._archive_with_tar_image(
                campaign,
                root / "images.tar",
                b"\x89PNG\r\n\x1a\nimage-payload",
            )
            index = _load_visualization_api_index(str(campaign))
            entry = index["images/vis0/frame.0000.png"]
            self.assertEqual(entry["image_storage"], "tar")

            collection = open_sqlite_collection(
                str(campaign), db_path=str(root / "sidecar.sqlite")
            )
            original_reader = ingest_campaign.FileReader
            ingest_campaign.FileReader = EmptyCampaignReader
            try:
                parse_campaign(str(campaign), collection)
                image_docs = list(
                    collection.find({"variable_type": "image"}, {"_id": 0})
                )
                image_docs = [
                    doc for doc in image_docs if doc.get("image_storage") == "tar"
                ]
                self.assertEqual(len(image_docs), 1)
                self.assertEqual(image_docs[0]["variable_id"], "pressure")
                self.assertEqual(image_docs[0]["physical_time"], 0.25)
                self.assertEqual(image_docs[0]["time_index"], 0)

                tiles = CampaignDb(collection).get_first_movie_tiles_for_variable(
                    "pressure"
                )
                self.assertEqual(len(tiles), 1)
                self.assertEqual(tiles[0]["media_type"], "image")
                self.assertEqual(
                    tiles[0]["src"], "/pulsar-image/12345678-1234-1234-1234"
                )
                self.assertEqual(tiles[0]["time_mode"], "physical_time")
                self.assertEqual(tiles[0]["time_values"], [0.25])
            finally:
                ingest_campaign.FileReader = original_reader
                collection.close()

    def test_video_provenance_repairs_semantic_variable_roles(self):
        variables = _video_variables_from_provenance(
            {
                "activity_metadata": {
                    "semantic_variables": {
                        "color_by": "pressure",
                        "streamline_by": ["velocity_x", "velocity_y"],
                    }
                },
                "inputs": [
                    {
                        "name": "pressure",
                        "source_dataset": "runs/run-a/output.bp",
                    },
                    {
                        "name": "velocity_x",
                        "source_dataset": "runs/run-a/output.bp",
                    },
                    {
                        "name": "velocity_y",
                        "source_dataset": "runs/run-a/output.bp",
                    },
                ],
            }
        )

        self.assertEqual(
            [(item["name"], item["roles"]) for item in variables],
            [
                ("pressure", ["color-by"]),
                ("velocity_x", ["streamline-x"]),
                ("velocity_y", ["streamline-y"]),
            ],
        )
        self.assertEqual(
            {item["source_dataset"] for item in variables},
            {"runs/run-a/output.bp"},
        )

    def test_video_tile_uses_media_route_and_time_metadata(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            archive = Path(temp_dir) / "campaign.aca"
            archive.touch()
            collection = open_sqlite_collection(
                str(archive), db_path=str(Path(temp_dir) / "sidecar.sqlite")
            )
            try:
                collection.insert_one(
                    {
                        "campaign_path": str(archive),
                        "variable_id": "pressure",
                        "variable_name": "pressure",
                        "variable_type": "video",
                        "visualization_name": "pressure_movie",
                        "visualization_item_uuid": "12345678-1234-1234",
                        "visualization_item_type": "VIDEO",
                        "visualization_item_metadata": {
                            "frame_count": 2,
                            "time_values": [0.0, 0.25],
                        },
                        "frame_count": 2,
                        "frame_indices": [0, 1],
                        "time_values": [0.0, 0.25],
                        "time_mode": "physical_time",
                    }
                )
                tile = CampaignDb(collection).get_first_movie_tiles_for_variable(
                    "pressure", fps=10
                )[0]
            finally:
                collection.close()

        self.assertEqual(tile["media_type"], "video")
        self.assertEqual(tile["src"], "/pulsar-media/12345678-1234-1234")
        self.assertEqual(tile["frame_count"], 2)
        self.assertEqual(tile["time_values"], [0.0, 0.25])
        self.assertEqual(tile["time_mode"], "physical_time")
        self.assertEqual(tile["fps"], 10)


if __name__ == "__main__":
    unittest.main()
