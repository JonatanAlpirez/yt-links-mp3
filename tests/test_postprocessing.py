"""Tests de la cadena de postprocesado: tags ID3 + portada embebida.

Incluye un test de integración real (yt-dlp + ffmpeg, sin red) usando una URL
file:// local. Se saltea si ffmpeg/ffprobe no están instalados.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from yt_dlp import YoutubeDL
from yt_dlp.postprocessor import PostProcessor

from yt_links_mp3.config import Config
from yt_links_mp3.downloader import (
    _AUDIO_EXTS,
    _OverrideMetadataPP,
    _postprocessors,
    _ydl_opts,
)
from yt_links_mp3.metadata import TrackMetadata


def _md(**kw: object) -> TrackMetadata:
    base: dict = {"artist": "Jay-Z", "title": "Empire", "track_number": 3, "video_id": "x"}
    base.update(kw)
    return TrackMetadata(**base)


# ------------------- unit -------------------


def test_postprocessors_order_with_thumbnail(tmp_path: Path) -> None:
    keys = [pp["key"] for pp in _postprocessors(Config(output_dir=tmp_path))]
    assert keys == ["FFmpegExtractAudio", "FFmpegMetadata", "EmbedThumbnail"]


def test_postprocessors_without_thumbnail(tmp_path: Path) -> None:
    cfg = Config(output_dir=tmp_path, embed_thumbnail=False)
    keys = [pp["key"] for pp in _postprocessors(cfg)]
    assert keys == ["FFmpegExtractAudio", "FFmpegMetadata"]
    assert _ydl_opts(cfg, "x")["writethumbnail"] is False


def test_embed_thumbnail_deletes_loose_image(tmp_path: Path) -> None:
    pps = _postprocessors(Config(output_dir=tmp_path))
    embed = next(pp for pp in pps if pp["key"] == "EmbedThumbnail")
    assert embed["already_have_thumbnail"] is False


def test_ydl_opts_noplaylist(tmp_path: Path) -> None:
    assert _ydl_opts(Config(output_dir=tmp_path), "x")["noplaylist"] is True


def test_override_metadata_pp_sets_fields() -> None:
    info = {"artist": "Raw", "artists": ["Raw"], "title": "Raw (Official Video)"}
    files, out = _OverrideMetadataPP(_md()).run(info)
    assert files == []
    assert out["artist"] == "Jay-Z"
    assert out["artists"] == ["Jay-Z"]
    assert out["track"] == "Empire"
    assert out["track_number"] == 3


def test_audio_exts_exclude_images() -> None:
    assert "mp3" in _AUDIO_EXTS
    for ext in ("webp", "jpg", "png", "part"):
        assert ext not in _AUDIO_EXTS


# ------------------- integración real (offline) -------------------

_HAS_FFMPEG = shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None


class _FakeThumbnailPP(PostProcessor):
    """Simula un video con thumbnail y metadata "sucia" (como YouTube)."""

    def __init__(self, cover: Path) -> None:
        super().__init__()
        self._cover = cover

    def run(self, info: dict) -> tuple[list[str], dict]:
        info["thumbnails"] = [{"url": self._cover.as_uri(), "id": "0"}]
        info["uploader"] = "RawChannelVEVO"
        info["title"] = "Raw Title (Official Video)"
        return [], info


@pytest.mark.skipif(not _HAS_FFMPEG, reason="requiere ffmpeg/ffprobe")
def test_real_pipeline_embeds_tags_and_cover(tmp_path: Path) -> None:
    src = tmp_path / "src.m4a"
    cover = tmp_path / "cover.jpg"
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    subprocess.run(
        [
            "ffmpeg",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "sine=duration=1",
            "-c:a",
            "aac",
            str(src),
        ],
        check=True,
    )
    subprocess.run(
        [
            "ffmpeg",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=red:s=32x32",
            "-frames:v",
            "1",
            str(cover),
        ],
        check=True,
    )

    cfg = Config(output_dir=out_dir)
    opts = _ydl_opts(cfg, "")
    opts["outtmpl"] = str(out_dir / "03 - Jay-Z - Empire.%(ext)s")
    opts["enable_file_urls"] = True

    with YoutubeDL(opts) as ydl:
        ydl.add_post_processor(_FakeThumbnailPP(cover), when="pre_process")
        ydl.add_post_processor(_OverrideMetadataPP(_md()), when="before_dl")
        ydl.download([src.as_uri()])

    # Solo queda el MP3: sin thumbnail suelto ni temporales
    files = sorted(p.name for p in out_dir.iterdir())
    assert files == ["03 - Jay-Z - Empire.mp3"]

    probe = subprocess.run(
        [
            "ffprobe",
            "-loglevel",
            "error",
            "-show_entries",
            "format_tags:stream=codec_type",
            "-of",
            "json",
            str(out_dir / files[0]),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    data = json.loads(probe.stdout)
    tags = {k.lower(): v for k, v in data["format"]["tags"].items()}
    assert tags["artist"] == "Jay-Z"
    assert tags["title"] == "Empire"
    assert tags["track"] == "3"
    # Portada embebida = stream de video (attached pic) dentro del MP3
    assert any(s["codec_type"] == "video" for s in data["streams"])
