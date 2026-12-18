"""Parser del archivo de links.

Tolera comentarios (# y //), líneas vacías, IDs solos, dedupe preservando orden
y descripción opcional después de la URL.

Sitios soportados:
  - YouTube: URLs completas (youtube.com/watch?v=ID, youtu.be/ID, /shorts/ID)
             o ID solo de 11 chars.
  - Otros sitios soportados por yt-dlp (SoundCloud, Bandcamp, Vimeo, etc.):
    cualquier URL http(s)://. Se descarga vía el extractor correspondiente.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

# Acepta IDs de YouTube de 11 chars: A-Z, a-z, 0-9, -, _
_YT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")

# URL completa de YouTube
_FULL_URL_RE = re.compile(
    r"https?://(?:www\.|m\.)?(?:youtube\.com/watch\?v=|youtu\.be/|youtube\.com/shorts/)([A-Za-z0-9_-]{11})"
)

# Cualquier URL http(s):// — para sitios no-YouTube (SoundCloud, Bandcamp, Vimeo, etc.)
_GENERIC_URL_RE = re.compile(r"^https?://\S+$")

# Comentario en línea después del link: "<url>   # comentario" o "<url>  // comentario"
_INLINE_COMMENT_RE = re.compile(r"(?:^|\s)(?:#|//)(?:\s.*)?$")


@dataclass(frozen=True)
class LinkEntry:
    """Una entrada parseada del archivo de links.

    `video_id` es el identificador natural del video:
      - YouTube: el video_id de 11 chars.
      - Otros sitios: la URL completa (porque no hay ID corto universal).
    """

    video_id: str
    url: str
    description: str | None
    line_number: int
    raw: str


@dataclass(frozen=True)
class ParseResult:
    """Resultado del parseo del archivo."""

    entries: list[LinkEntry]
    skipped: list[tuple[int, str, str]]  # (line_number, raw_line, reason)

    @property
    def total(self) -> int:
        return len(self.entries)

    @property
    def unique_ids(self) -> set[str]:
        return {e.video_id for e in self.entries}


def _extract_video_id(token: str) -> str | None:
    """Extrae el video_id de un token.

    Acepta:
      - URL completa de YouTube → devuelve el video_id de 11 chars
      - ID solo de YouTube (11 chars) → lo devuelve tal cual
      - URL genérica http(s):// (SoundCloud, Bandcamp, etc.) → devuelve la URL
        completa como identificador
    """
    m = _FULL_URL_RE.search(token)
    if m:
        return m.group(1)
    if _YT_ID_RE.match(token):
        return token
    if _GENERIC_URL_RE.match(token):
        # Para sitios no-YouTube, usamos la URL como identificador de dedupe.
        # yt-dlp determina el extractor por la URL al momento de descargar.
        return token
    return None


def parse_link_line(line: str) -> tuple[str | None, str | None]:
    """Parsea una línea no vacía y devuelve (video_id, description) o (None, None).

    Acepta que después del ID/URL haya texto separado por espacios o tab,
    que se devuelve como descripción opcional (sin # inicial si la línea
    empieza con eso, se maneja en parse_link_file).
    """
    # Tomamos el primer token como candidato a URL/ID
    parts = line.split(maxsplit=1)
    if not parts:
        return None, None

    first = parts[0]
    video_id = _extract_video_id(first)
    if not video_id:
        return None, None

    description = _strip_inline_comment(parts[1]) if len(parts) > 1 else None
    return video_id, description


def _strip_inline_comment(text: str) -> str | None:
    """Quita un comentario en línea (`# ...` o `// ...`) de la descripción.

    El marcador debe estar al inicio o precedido por espacio, y seguido de espacio
    o fin de línea, para no romper títulos como "Song #1" o "AC//DC".
    """
    cleaned = _INLINE_COMMENT_RE.sub("", text).strip()
    return cleaned or None


def parse_link_file(path: str | Path) -> ParseResult:
    """Parsea un archivo de links tolerante.

    Reglas:
      - Línea vacía o solo whitespace: ignorada
      - Línea que empieza con # o //: ignorada (comentario)
      - URLs completas de YouTube o youtu.be/<id>: aceptadas, normalizadas a https://youtu.be/<id>
      - URLs genéricas http(s):// (SoundCloud, Bandcamp, Vimeo, etc.): aceptadas tal cual
      - IDs solos de 11 chars (YouTube): aceptados, normalizados a https://youtu.be/<id>
      - Texto después de la URL/ID: se guarda como descripción
      - Duplicados: deduplicados preservando primera aparición
      - Encoding: UTF-8 estricto, BOM tolerado
      - Líneas que no matchean: warning + skip (no aborta)
    """
    file_path = Path(path)
    raw_text = file_path.read_text(encoding="utf-8-sig")

    entries: list[LinkEntry] = []
    skipped: list[tuple[int, str, str]] = []
    seen_ids: dict[str, int] = {}  # video_id -> primera line_number donde apareció

    for line_number, raw_line in enumerate(raw_text.splitlines(), start=1):
        stripped = raw_line.strip()

        # Vacía o comentario
        if not stripped or stripped.startswith(("#", "//")):
            continue

        video_id, description = parse_link_line(stripped)

        if video_id is None:
            skipped.append((line_number, raw_line, "no parece ser un link o ID válido"))
            continue

        # Dedupe preservando primera aparición
        if video_id in seen_ids:
            first_line = seen_ids[video_id]
            skipped.append((line_number, raw_line, f"duplicado de línea {first_line}"))
            continue

        seen_ids[video_id] = line_number
        # Para YouTube, normalizamos a youtu.be/<id>. Para otros sitios, usamos la URL.
        if video_id == stripped.split()[0] and _YT_ID_RE.match(video_id):
            url = f"https://youtu.be/{video_id}"
        else:
            url = video_id  # URL completa para sitios no-YouTube
        entries.append(
            LinkEntry(
                video_id=video_id,
                url=url,
                description=description,
                line_number=line_number,
                raw=raw_line,
            )
        )

    return ParseResult(entries=entries, skipped=skipped)
