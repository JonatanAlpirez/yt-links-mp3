"""Descargador: orquesta yt-dlp + ffmpeg para cada link."""

from __future__ import annotations

import glob
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path

from loguru import logger
from yt_dlp import YoutubeDL
from yt_dlp.postprocessor import PostProcessor
from yt_dlp.utils import (
    DownloadError,
    UnavailableVideoError,
)

from .cache import MetadataCache, extract_video_id
from .config import Config
from .linklist import LinkEntry
from .metadata import TrackMetadata, build_metadata
from .paths import build_filename, ensure_unique_path

# Errores que yt-dlp lanza cuando el video NO está disponible (no reintentar).
# Estos son permanentes: reintentar no va a cambiar el resultado.
_PERMANENT_ERROR_TYPES: tuple[type[Exception], ...] = (UnavailableVideoError,)

# Mensajes de error que indican que NO vale la pena reintentar (permanentes).
_PERMANENT_ERROR_MESSAGES: tuple[str, ...] = (
    "private video",
    "video is private",
    "this video is not available",
    "video unavailable",
    "this video has been removed",
    "account associated with this video",
    "sign in to confirm your age",
    "age-restricted",
    "this video is no longer available",
    "http error 404",
    "404 not found",
)

# Extensiones de audio válidas como "archivo final" (excluye thumbnails, .part, etc.)
_AUDIO_EXTS: frozenset[str] = frozenset(
    {"mp3", "m4a", "aac", "opus", "ogg", "flac", "wav", "alac", "vorbis"}
)


@dataclass
class DownloadResult:
    entry: LinkEntry
    success: bool
    output_path: str | None
    error: str | None
    skipped: bool = False  # True si fue skip por nombre existente
    metadata: TrackMetadata | None = None
    attempts: int = 1  # Cuántos intentos tomó (1 = sin retry)


def _is_transient_error(exc: Exception) -> bool:
    """Devuelve True si el error parece transitorio (vale la pena reintentar).

    Errores transitorios: network, timeouts, 5xx HTTP, errores genéricos.
    Errores permanentes: video privado, eliminado, 404, age-restricted.
    """
    # Tipo de excepción conocido como permanente
    if isinstance(exc, _PERMANENT_ERROR_TYPES):
        return False
    # yt-dlp envuelve la mayoría de errores en DownloadError; revisamos el mensaje
    msg = str(exc).lower()
    for permanent_msg in _PERMANENT_ERROR_MESSAGES:
        if permanent_msg in msg:
            return False
    # Cualquier otra cosa: tratar como transitorio (red, timeout, 5xx, etc.)
    return True


class _OverrideMetadataPP(PostProcessor):
    """Inyecta la metadata limpia (artista/título/track) en el info dict.

    Corre en la etapa `before_dl` (después de la normalización de campos que hace
    yt-dlp), así `FFmpegMetadata` escribe nuestros valores en los tags ID3 en vez
    de los crudos del video (canal, título con "Official Video", etc.).
    """

    def __init__(self, metadata: TrackMetadata) -> None:
        super().__init__()
        self._metadata = metadata

    def run(self, info: dict) -> tuple[list[str], dict]:
        info["artist"] = self._metadata.artist
        info["artists"] = [self._metadata.artist]
        info["track"] = self._metadata.title
        info["track_number"] = self._metadata.track_number
        return [], info


def _postprocessors(config: Config) -> list[dict]:
    """Cadena de postprocessors: extraer audio → tags ID3 → portada embebida.

    El orden importa: FFmpegMetadata debe correr después de la conversión de
    contenedor, y EmbedThumbnail al final (borra el thumbnail suelto al terminar).
    """
    pps: list[dict] = [
        {
            "key": "FFmpegExtractAudio",
            "preferredcodec": config.audio_format,
            "preferredquality": str(config.audio_quality),
        },
        {"key": "FFmpegMetadata", "add_metadata": True},
    ]
    if config.embed_thumbnail:
        # already_have_thumbnail=False → yt-dlp borra la imagen después de embeberla
        pps.append({"key": "EmbedThumbnail", "already_have_thumbnail": False})
    return pps


def _ydl_opts(config: Config, output_template: str) -> dict:
    """Opciones comunes para yt-dlp."""
    return {
        "format": "bestaudio/best",
        "noplaylist": True,
        "postprocessors": _postprocessors(config),
        "outtmpl": str(config.output_dir / output_template),
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "writeinfojson": False,
        # El thumbnail se baja solo para embeberlo; EmbedThumbnail lo borra después.
        # yt-dlp escribe los tags en ID3v2.3 (máxima compatibilidad con players).
        "writethumbnail": config.embed_thumbnail,
    }


def _build_metadata_for_entry(
    entry: LinkEntry, track_number: int, info: dict, config: Config
) -> TrackMetadata:
    """Construye TrackMetadata para un entry usando la info extraída."""
    return build_metadata(
        info=info,
        track_number=track_number,
        video_id=entry.video_id,
        hint=entry.description,
        cleanup_patterns=config.cleanup_patterns,
    )


def _try_download(entry: LinkEntry, config: Config, track_number: int) -> DownloadResult:
    """Intenta descargar un entry UNA vez (sin retry). Lanza excepción si falla."""
    config.output_dir.mkdir(parents=True, exist_ok=True)

    # 1) Extract info sin descargar para conseguir metadata
    with YoutubeDL(_ydl_opts(config, "%(id)s.%(ext)s")) as ydl:
        info = ydl.extract_info(entry.url, download=False)

    metadata = _build_metadata_for_entry(entry, track_number, info, config)
    target_filename = build_filename(config.filename_template, metadata, ext=config.audio_format)
    target_path = config.output_dir / target_filename

    # Skip si ya existe (a menos que --force)
    if target_path.exists() and not config.force:
        logger.info(f"⏭️  Skip {entry.url} → {target_path.name} ya existe")
        return DownloadResult(
            entry=entry,
            success=True,
            output_path=str(target_path),
            error=None,
            skipped=True,
            metadata=metadata,
            attempts=1,
        )

    # Asegurar path único si --force y existe
    if config.force and target_path.exists():
        target_path = ensure_unique_path(target_path)

    # 2) Descargar con el template final (nombre ya resuelto)
    outtmpl = str(target_path.with_suffix("")) + ".%(ext)s"
    opts = _ydl_opts(config, "")
    opts["outtmpl"] = outtmpl
    opts["format"] = "bestaudio/best"

    with YoutubeDL(opts) as ydl:
        ydl.add_post_processor(_OverrideMetadataPP(metadata), when="before_dl")
        logger.debug(f"Descargando {entry.url} → {target_path.name}")
        ydl.download([entry.url])

    # Verificar archivo final
    if not target_path.exists():
        # yt-dlp pudo haber escrito a un nombre ligeramente diferente.
        # Buscamos solo archivos de audio (no el thumbnail ni temporales).
        stem = target_path.stem
        candidates = [
            p
            for p in config.output_dir.glob(f"{glob.escape(stem)}.*")
            if p.suffix.lower().lstrip(".") in _AUDIO_EXTS
        ]
        if candidates:
            target_path = candidates[0]
        else:
            raise DownloadError(f"Archivo final no encontrado: {target_path}")

    return DownloadResult(
        entry=entry,
        success=True,
        output_path=str(target_path),
        error=None,
        skipped=False,
        metadata=metadata,
        attempts=1,
    )


def download_one(
    entry: LinkEntry,
    config: Config,
    track_number: int,
) -> DownloadResult:
    """Descarga un entry con reintentos y backoff exponencial.

    Reintenta hasta `config.max_retries` veces en errores transitorios.
    En errores permanentes (video privado, eliminado, 404, age-restricted)
    no reintenta — falla inmediatamente.
    """
    max_retries = max(1, config.max_retries)
    last_exc: Exception | None = None

    for attempt in range(1, max_retries + 1):
        try:
            result = _try_download(entry, config, track_number)
            if attempt > 1:
                logger.info(f"✅ {entry.url} exitoso en intento {attempt}/{max_retries}")
            return DownloadResult(
                entry=result.entry,
                success=result.success,
                output_path=result.output_path,
                error=result.error,
                skipped=result.skipped,
                metadata=result.metadata,
                attempts=attempt,
            )
        except Exception as e:  # noqa: BLE001 - capturar todo yt-dlp
            last_exc = e
            is_transient = _is_transient_error(e)

            if not is_transient:
                logger.error(f"⛔ {entry.url} falló (error permanente): {e}")
                break

            if attempt >= max_retries:
                logger.error(f"❌ {entry.url} falló tras {attempt}/{max_retries} intentos: {e}")
                break

            # Backoff: 1s, 5s, 15s (configurable vía retry_backoff_base)
            backoff = config.retry_backoff_base * (5 ** (attempt - 1))
            logger.warning(
                f"⚠️  {entry.url} intento {attempt}/{max_retries} falló: {e}. "
                f"Reintentando en {backoff:.0f}s..."
            )
            time.sleep(backoff)

    return DownloadResult(
        entry=entry,
        success=False,
        output_path=None,
        error=str(last_exc) if last_exc else "unknown error",
        skipped=False,
        metadata=None,
        attempts=attempt if last_exc else 1,
    )


def download_all(entries: list[LinkEntry], config: Config) -> list[DownloadResult]:
    """Descarga todos los entries con concurrencia del config."""
    if config.dry_run:
        logger.info(f"[dry-run] {len(entries)} links NO se descargarán")
        for e in entries:
            logger.info(f"  - {e.url}  ({e.description or 'sin descripción'})")
        return [
            DownloadResult(
                entry=e,
                success=True,
                output_path=None,
                error="dry-run",
                skipped=False,
                metadata=None,
            )
            for e in entries
        ]

    # Asignar track_number a cada entry según orden en el archivo
    indexed = [(idx + 1, entry) for idx, entry in enumerate(entries)]

    results: list[DownloadResult] = []
    with ThreadPoolExecutor(max_workers=config.concurrency) as executor:
        future_to_idx = {
            executor.submit(download_one, entry, config, idx): idx for idx, entry in indexed
        }
        for future in as_completed(future_to_idx):
            result = future.result()
            results.append(result)

    return results


def write_failed_links(results: list[DownloadResult], output_path: str) -> int:
    """Escribe los links fallidos a un archivo para reintentar. Devuelve cuántos escribió."""
    failed = [r for r in results if not r.success]
    if not failed:
        return 0
    # Preservar orden original del archivo de entrada (no el orden de completación)
    failed.sort(key=lambda r: r.entry.line_number)
    lines = ["# Links fallidos - reintentá con: yt-links-mp3 download <este archivo>\n"]
    for r in failed:
        lines.append(f"{r.entry.url}    {r.entry.description or ''}\n")
    Path(output_path).write_text("".join(lines), encoding="utf-8")
    return len(failed)


def fetch_metadata(url: str) -> dict:
    """Consulta metadata de un video sin descargar nada.

    Útil para el comando `info`. Lanza yt-dlp.utils.* si hay error.
    """
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "skip_download": True,
        "extract_flat": False,
    }
    with YoutubeDL(opts) as ydl:
        return ydl.extract_info(url, download=False)


def fetch_metadata_cached(
    url: str,
    cache: MetadataCache | None = None,
) -> dict:
    """fetch_metadata con cache opcional por video_id.

    Si `cache` es None, hace una llamada directa a yt-dlp (sin cache).
    Si hay cache, primero busca por video_id; si está (y no expiró), devuelve
    eso. Si no, llama a yt-dlp y guarda el resultado.
    """
    if cache is None:
        return fetch_metadata(url)

    video_id = extract_video_id(url)
    cached = cache.get(video_id)
    if cached is not None:
        logger.debug(f"Cache hit para {video_id}")
        return cached

    info = fetch_metadata(url)
    # Preferir el ID que devolvió yt-dlp sobre el extraído de la URL
    final_id = info.get("id") or video_id
    cache.set(final_id, info)
    logger.debug(f"Cache miss para {final_id}, guardado")
    return info


def build_cache(config: Config) -> MetadataCache | None:
    """Construye el cache desde Config. Devuelve None si cache_path es None."""
    if config.cache_path is None:
        return None
    path = Path(config.cache_path) if not isinstance(config.cache_path, Path) else config.cache_path
    return MetadataCache(path=path, ttl_seconds=config.cache_ttl_seconds)
