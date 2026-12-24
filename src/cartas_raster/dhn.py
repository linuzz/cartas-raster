"""Discover raster charts published by DHN (Marinha do Brasil).

Two official surfaces, verified against the live site:

- The catalogue index is the IDEM GeoNetwork search used by
  https://idem.marinha.mil.br/ (``srv/por/q``, JSON). Each raster chart is a
  dataset whose title looks like
  ``Carta Nautica Raster 1:25.000 – Nome – Carta 3332`` and whose ``link``
  list points at the CHM page and, sometimes, only at a regional listing.
- The file itself is a ZIP of BSB/KAP named
  ``https://assets.marinha.mil.br/chm/sites/www.marinha.mil.br.chm/files/raster/<arquivo>.zip``.
  A new edition is often uploaded as ``<n>_0.zip``, ``<n>_1.zip``, ... while
  the previous ``<n>.zip`` stays online. The weekly run HEADs the exact name in
  ``data/raster_page.json`` (the real hyperlink target) and names already
  validated in the manifest or variant cache, plus at most the next suffix.
  When that page name has no numeric suffix, answers HTTP 404 and the chart
  has no name in the manifest or the variant cache, the same run also HEADs
  ``<base>_0.zip``, ``<base>_1.zip`` and ``<base>_2.zip`` without stopping at
  the first 404. A 200 or 304 on the page file does not add those requests.
  A full scan (flag, or the first Monday of the month in America/Sao_Paulo)
  still walks the suffix sequence. The newest BSB edition is chosen later.
  HTML pages on ``www.marinha.mil.br`` are not fetched.
  ``data/source_overrides.json`` can add one extra file name.
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Protocol
from urllib.parse import urlsplit

from cartas_raster.errors import SourceLayoutError, SourceUnavailableError
from cartas_raster.models import IndexRecord, RemoteFile, Unresolved
from cartas_raster.paper_catalogue import catalogue_links, newest_catalogue_url
from cartas_raster.raster_page import GEOTIFF_ONLY_REASON

SEARCH_URL = (
    "https://idem.marinha.mil.br/geonetwork/srv/por/q"
    "?fast=index&_content_type=json&any=Carta%20Nautica%20Raster&from={start}&to={end}"
)
RASTER_BASE = "https://assets.marinha.mil.br/chm/sites/www.marinha.mil.br.chm/files/raster/"
MIN_INDEX_COUNT = 400
MAX_TITLE_FAILURE_RATIO = 0.15
MIN_RESOLVED_RATIO = 0.70
PAGE_SIZE = 100
# GeoNetwork JSON pages are small. 25 s of read time still covers a slow
# index; two attempts stop a hung host from burning several minutes at the
# assets default of 60 s × 4 retries. These limits apply only to IDEM.
IDEM_READ_TIMEOUT = 25.0
IDEM_RETRIES = 2
_INDEX_FAILURES = (
    SourceLayoutError,
    SourceUnavailableError,
    TimeoutError,
    OSError,
    urllib.error.URLError,
    json.JSONDecodeError,
    UnicodeDecodeError,
)

# The DHN title is usually "Carta Nautica Raster 1:25.000 – Nome – Carta 3332",
# but a few records omit a word or the spaces around the dash.
_TITLE_PREFIX = re.compile(
    r"^(?:Carta\s+)?(?:N[aá]utica\s+)?Raster\s+(?P<scale>1\s*:\s*[\d.]+)\s*[–—-]\s*(?P<name>.+)$",
    re.IGNORECASE,
)
_SEPARATORS = (" – Carta ", " — Carta ", " - Carta ")


class Transport(Protocol):
    def head(self, url: str): ...
    def get(self, url: str): ...


class TransientSource(Exception):
    """A HEAD failed in a way that must not be recorded as 'file missing'."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


TRANSIENT_HTTP = {403, 429, 500, 502, 503, 504}
# A probe ZIP that answers 200, 304 or 404 on assets.marinha.mil.br is enough
# to show the host accepts connections. 404 stays healthy so a future renumbering
# of that one chart does not abort the run. 403, 429 and 5xx do not.
HEALTHY_HTTP = {200, 304, 404}
FALLBACK_HEALTH_ZIP = "1011.zip"
_HEALTH_ZIP_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*\.zip$")
PAPER_ONLY_MISSING = "no catálogo em papel, sem ZIP raster"
PLAN_WITHOUT_ZIP = "planta sem ZIP próprio na página da DHN; não consultada"
_PAPER_ID = re.compile(r"^\d{1,6}[A-Z]{0,6}$")
_ZIP_SUFFIX = re.compile(r"^(?P<base>.+)_(\d+)\.zip$")


@dataclass
class ChartVariants:
    record: IndexRecord
    variants: list[RemoteFile]


@dataclass
class Discovery:
    charts: list[ChartVariants]
    unresolved: list[Unresolved]
    index_count: int
    head_requests: int = 0
    catalogue_pdf_url: str | None = None
    index_fallback: bool = False

    @property
    def files(self) -> list[RemoteFile]:
        """First existing ZIP of each chart. Not the chosen edition."""
        return [chart.variants[0] for chart in self.charts if chart.variants]


def parse_title(title: str) -> tuple[str | None, str, str]:
    """Return ``(scale_label, name, token)`` from a GeoNetwork chart title."""
    token = None
    left = title.strip()
    for separator in _SEPARATORS:
        index = left.rfind(separator)
        if index != -1:
            token = left[index + len(separator) :].strip()
            left = left[:index].strip()
            break
    if not token:
        raise ValueError(title)
    match = _TITLE_PREFIX.match(left)
    if not match:
        raise ValueError(title)
    scale = re.sub(r"\s+", "", match.group("scale"))
    return scale, match.group("name").strip(), token


def chart_id_from_token(token: str) -> str:
    raw = token.strip()
    parenthetical = re.fullmatch(r"(\d+)\s*\(([^)]+)\)", raw)
    if parenthetical:
        extra = re.sub(r"[^A-Za-z0-9]+", "-", parenthetical.group(2)).strip("-").upper()
        if not extra:
            raise ValueError(token)
        return f"{parenthetical.group(1)}-{extra}"
    match = re.fullmatch(r"(\d+)([A-Za-z]+)?\s*(PL)?", raw, flags=re.I)
    if not match:
        raise ValueError(token)
    letters = (match.group(2) or "").upper()
    plan = "PL" if match.group(3) else ""
    return f"{match.group(1)}{letters}{plan}"


MAX_VARIANT_INDEX = 30


def variant_stem(token: str) -> str:
    """File stem for this chart only. A plan does not reuse the parent number."""
    return chart_id_from_token(token)


def zip_candidates(token: str) -> list[str]:
    """The two names that are always checked: ``<stem>.zip`` and ``<stem>_0.zip``."""
    stem = variant_stem(token)
    return [f"{stem}.zip", f"{stem}_0.zip"]


class _NotBsb(Exception):
    """The chart is on the page but is not a BSB/KAP zip, or it is a plan inset."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def next_suffix_name(names: list[str]) -> str | None:
    """``<base>_<k+1>.zip`` for the highest numeric suffix already known.

    ``4011_.zip`` and ``4026a.zip`` have no numeric suffix, so they do not
    invent a ``_0``. The base keeps the case of the file that carried ``_k``.
    """
    best_base = None
    best_n = -1
    for name in names:
        if not name:
            continue
        match = _ZIP_SUFFIX.fullmatch(name)
        if not match:
            continue
        number = int(match.group(2))
        if number > best_n:
            best_n = number
            best_base = match.group("base")
    if best_base is None:
        return None
    return f"{best_base}_{best_n + 1}.zip"


def polite_probe_names(
    page_zip: str | None,
    known_zip_names: list[str],
    override: str | None = None,
) -> list[str]:
    """Exact names to HEAD, plus at most the next numeric suffix.

    The page name is kept verbatim (``4026a.zip``, ``hsb2.zip``, ``4011_.zip``).
    Validated manifest and cache names are included too, so an old chart whose
    page still says ``110.zip`` while the server file is ``110_0.zip`` is not
    dropped. The synthetic ``_0`` of an unknown chart is not added here; a page
    name with no numeric suffix that later answers HTTP 404 is extended by
    ``unsuffixed_page_fallbacks``.
    """
    extra = None
    if override:
        extra = override if str(override).endswith(".zip") else f"{override}.zip"
    base = _unique([page_zip or "", extra or "", *known_zip_names])
    if not base:
        return []
    nxt = next_suffix_name(base)
    if nxt and nxt not in base:
        base.append(nxt)
    return base


def unsuffixed_page_fallbacks(
    page_zip: str | None,
    known_zip_names: list[str] | None,
    page_status: int | None,
) -> list[str]:
    """``<base>_0.zip``, ``<base>_1.zip`` and ``<base>_2.zip`` after a bare page name 404s.

    Used only when ``arquivo_zip`` has no numeric ``_<n>`` suffix, that exact
    file answers HTTP 404, and the chart has no zip name in the manifest or
    the variant cache. All three names are returned together: ``_0`` is often
    missing while ``_1`` exists, so the caller must not stop at the first 404.
    HTTP 200 or 304 means the page file is already there and these names stay
    empty. A chart that already has a saved name keeps the usual one-next-suffix
    probe instead of this blind trio.
    """
    if page_status != 404 or known_zip_names:
        return []
    if not isinstance(page_zip, str) or not page_zip.endswith(".zip"):
        return []
    if _ZIP_SUFFIX.fullmatch(page_zip):
        return []
    base = page_zip[: -len(".zip")]
    if not base:
        return []
    return [f"{base}_{index}.zip" for index in range(3)]


def stem_pair(token: str) -> list[str]:
    """``<stem>.zip`` and ``<stem>_0.zip`` for a chart with no known file name."""
    try:
        stem = variant_stem(token)
    except ValueError:
        return []
    return [f"{stem}.zip", f"{stem}_0.zip"]


def known_zip_metadata(manifest: dict | None, variant_cache: dict | None) -> dict[str, dict[str, dict]]:
    """Zip names already checked, with the validators needed for a conditional HEAD."""
    found: dict[str, dict[str, dict]] = {}
    charts = (variant_cache or {}).get("charts") or {}
    if isinstance(charts, dict):
        for chart_id, entry in charts.items():
            if not isinstance(entry, dict):
                continue
            for zip_name, meta in entry.items():
                if not str(zip_name).endswith(".zip") or not isinstance(meta, dict):
                    continue
                found.setdefault(str(chart_id), {})[str(zip_name)] = {
                    "etag": meta.get("etag"),
                    "last_modified": meta.get("last_modified"),
                    "content_length": meta.get("content_length"),
                }
    manifest_charts = (manifest or {}).get("charts") or {}
    if isinstance(manifest_charts, dict):
        for chart_id, entry in manifest_charts.items():
            if not isinstance(entry, dict):
                continue
            name = entry.get("zip_name") or entry.get("target_filename")
            if not name or not str(name).endswith(".zip"):
                continue
            slot = found.setdefault(str(chart_id), {}).setdefault(str(name), {})
            for key in ("etag", "last_modified", "content_length"):
                if not slot.get(key) and entry.get(key):
                    slot[key] = entry.get(key)
    return found


# Brasília stays at UTC-3 (no daylight saving). GitHub cron is UTC, so the
# Monday 21:15 America/Sao_Paulo run is already Tuesday there.
BRASILIA = timezone(timedelta(hours=-3))


def variant_scan_is_full(mode: str | None, today: date | None = None) -> bool:
    """``full`` always walks suffixes. ``monthly`` does it on the first Monday.

    That Monday is the calendar day in America/Sao_Paulo (fixed UTC-3). The
    weekly job runs Monday 21:15 there, which is already Tuesday in UTC, so a
    UTC date would never see that night as Monday. The default (empty or
    ``known``) only HEADs names already on the page, in the manifest or in the
    variant cache, plus one next suffix.
    """
    text = (mode or "").strip().lower()
    if text in {"", "known"}:
        return False
    if text in {"full", "true", "1", "yes"}:
        return True
    if text == "monthly":
        current = today if today is not None else datetime.now(BRASILIA).date()
        return current.weekday() == 0 and current.day <= 7
    raise SourceLayoutError(
        f"VARIANT_SCAN inválido: {mode}. Use known, full ou monthly. Nada foi publicado."
    )


def records_from_raster_page(page: dict, existing: set[str]) -> list[IndexRecord]:
    """BSB rows of the DHN page that the GeoNetwork index did not list."""
    charts = page.get("charts") or {}
    if not isinstance(charts, dict):
        return []
    records: list[IndexRecord] = []
    for chart_id in sorted(charts):
        entry = charts[chart_id]
        if not isinstance(entry, dict) or chart_id in existing or entry.get("bsb") is False:
            continue
        if not entry.get("arquivo_zip"):
            continue
        title = str(entry.get("titulo") or f"Carta {chart_id}")
        records.append(
            IndexRecord(
                chart_id=str(chart_id),
                token=str(entry.get("numero") or chart_id),
                name=title,
                scale=None,
                scale_label=None,
                title=title,
                uuid=f"page-{chart_id}",
                status="page",
                revision_date=entry.get("data_arquivo"),
                change_date=None,
                page_url=None,
            )
        )
    return records


def _paper_cache_url(paper_cache: dict | None) -> str | None:
    if not isinstance(paper_cache, dict):
        return None
    url = paper_cache.get("url")
    return url if isinstance(url, str) and url.strip() else None


def _paper_maps(paper_cache: dict | None) -> tuple[dict, dict]:
    if not isinstance(paper_cache, dict):
        return {}, {}
    titles = paper_cache.get("titles") if isinstance(paper_cache.get("titles"), dict) else {}
    scales = paper_cache.get("scales") if isinstance(paper_cache.get("scales"), dict) else {}
    return titles, scales


def _paper_lookup(table: dict, chart_id: str):
    if chart_id in table:
        return table[chart_id]
    if chart_id.endswith("PL") and len(chart_id) > 2:
        return table.get(chart_id[:-2])
    return None


def records_from_local_sources(
    raster_page: dict | None,
    manifest: dict | None,
    variant_cache: dict | None,
    paper_cache: dict | None,
    known_files: dict | None = None,
) -> list[IndexRecord]:
    """Chart list used when GeoNetwork does not answer.

    Identifiers come from the page snapshot, the published manifest, the
    variant cache and names already probed. Title, scale, uuid and
    ``change_date`` prefer the manifest, then the page, then the paper
    catalogue, so a missing index does not rewrite published metadata.
    """
    page_charts = (raster_page or {}).get("charts") if isinstance(raster_page, dict) else {}
    if not isinstance(page_charts, dict):
        page_charts = {}
    manifest_charts = (manifest or {}).get("charts") if isinstance(manifest, dict) else {}
    if not isinstance(manifest_charts, dict):
        manifest_charts = {}
    cache_charts = (variant_cache or {}).get("charts") if isinstance(variant_cache, dict) else {}
    if not isinstance(cache_charts, dict):
        cache_charts = {}
    titles, scales = _paper_maps(paper_cache)

    ids: set[str] = set()
    for chart_id, entry in page_charts.items():
        if not isinstance(entry, dict) or entry.get("bsb") is False or not entry.get("arquivo_zip"):
            continue
        ids.add(str(chart_id))
    ids.update(str(chart_id) for chart_id in manifest_charts)
    ids.update(str(chart_id) for chart_id in cache_charts)
    if isinstance(known_files, dict):
        ids.update(str(chart_id) for chart_id in known_files)

    records: list[IndexRecord] = []
    for chart_id in sorted(ids):
        page = page_charts.get(chart_id) if isinstance(page_charts.get(chart_id), dict) else {}
        stored = manifest_charts.get(chart_id) if isinstance(manifest_charts.get(chart_id), dict) else {}
        paper_title = _paper_lookup(titles, chart_id)
        paper_scale = _paper_lookup(scales, chart_id)
        name = stored.get("name") or page.get("titulo") or paper_title or f"Carta {chart_id}"
        title = stored.get("official_title") or stored.get("title") or str(name)
        scale = stored.get("scale") if isinstance(stored.get("scale"), int) else None
        scale_label = f"1:{scale}" if scale else None
        if scale is None and paper_scale:
            scale_label = str(paper_scale)
            scale = scale_denominator(scale_label)
        records.append(
            IndexRecord(
                chart_id=chart_id,
                token=str(page.get("numero") or stored.get("number") or chart_id),
                name=str(name),
                scale=scale,
                scale_label=scale_label,
                title=str(title),
                uuid=str(stored.get("uuid") or f"local-{chart_id}"),
                status="local",
                revision_date=page.get("data_arquivo") or stored.get("source_date"),
                change_date=stored.get("change_date"),
                page_url=stored.get("page_url"),
            )
        )
    return records


def _saved_validators(saved: dict | None) -> dict | None:
    """Metadata complete enough to send a conditional HEAD and to honour a 304."""
    if not isinstance(saved, dict):
        return None
    length = saved.get("content_length")
    if isinstance(length, str) and length.isdigit():
        length = int(length)
    if not isinstance(length, int) or length <= 0:
        return None
    if length >= 2 * 1024 * 1024 * 1024 or length >= 2**31:
        return None
    if not saved.get("etag") and not saved.get("last_modified"):
        return None
    return {
        "content_length": length,
        "etag": saved.get("etag"),
        "last_modified": saved.get("last_modified"),
    }


def probe_variant_files(stem: str, head):
    """HEAD ``<stem>.zip`` and ``<stem>_0.zip``, then ``_1``, ``_2``, ... until one is missing.

    ``head(name)`` returns a value when the file exists and a false value when it does not.
    The missing suffix that stops the sequence is still requested. ``_1`` is not
    requested when ``_0`` is already missing.
    """
    found = []
    plain = head(f"{stem}.zip")
    if plain:
        found.append(plain)
    suffix_zero = head(f"{stem}_0.zip")
    if not suffix_zero:
        return found
    found.append(suffix_zero)
    index = 1
    while index <= MAX_VARIANT_INDEX:
        item = head(f"{stem}_{index}.zip")
        if not item:
            break
        found.append(item)
        index += 1
    return found


def _plans_covered_by_parent(charts: list[ChartVariants], unresolved: list[Unresolved]) -> list[Unresolved]:
    """A plan with no ZIP of its own is inside the parent chart, not a missing file."""
    resolved = {chart.record.chart_id for chart in charts}
    rewritten: list[Unresolved] = []
    for item in unresolved:
        chart_id = item.chart_id
        parent = chart_id[:-2] if chart_id.endswith("PL") and len(chart_id) > 2 else ""
        if parent and parent in resolved:
            rewritten.append(
                Unresolved(
                    chart_id=chart_id,
                    title=item.title,
                    reason=f"coberta pela carta {parent}; a planta está no BSB da carta principal",
                    page_url=item.page_url,
                )
            )
        else:
            rewritten.append(item)
    return rewritten


def extra_suffix_names(stem: str, found_names: list[str], extra: int = 2) -> list[str]:
    """Names past the first missing suffix. Used only when the paper catalogue is newer."""
    highest = -1
    for name in found_names:
        match = re.fullmatch(re.escape(stem) + r"_(\d+)\.zip", name)
        if match:
            highest = max(highest, int(match.group(1)))
    start = 1 if highest < 0 else highest + 2
    return [f"{stem}_{start + offset}.zip" for offset in range(extra)]


def paper_only_records(hints: dict, known: set[str]) -> list[IndexRecord]:
    """Index rows for paper-catalogue numbers the GeoNetwork index does not have."""
    records: list[IndexRecord] = []
    for number in sorted(hints):
        if number in known or not _PAPER_ID.fullmatch(str(number)):
            continue
        hint = hints[number]
        title = hint.title or f"Carta {number}"
        records.append(
            IndexRecord(
                chart_id=str(number),
                token=str(number),
                name=title,
                scale=scale_denominator(hint.scale_label),
                scale_label=hint.scale_label,
                title=title,
                uuid=f"paper-{number}",
                status="paper",
                revision_date=None,
                change_date=None,
                page_url=None,
            )
        )
    return records


def scale_denominator(scale_label: str | None) -> int | None:
    if not scale_label:
        return None
    digits = re.sub(r"[\s.]", "", scale_label.split(":", 1)[-1])
    if not digits.isdigit():
        return None
    return int(digits)


def parse_search_payload(payload: dict) -> tuple[int, list[dict]]:
    summary = payload.get("summary")
    if not isinstance(summary, dict) or "@count" not in summary:
        raise SourceLayoutError(
            "A resposta do GeoNetwork da DHN não tem summary.@count. "
            "O índice mudou de formato; nada foi publicado."
        )
    try:
        count = int(summary["@count"])
    except (TypeError, ValueError) as exc:
        raise SourceLayoutError("summary.@count da DHN não é um inteiro.") from exc
    metadata = payload.get("metadata")
    if metadata is None:
        raise SourceLayoutError("A resposta do GeoNetwork da DHN não tem 'metadata'.")
    if isinstance(metadata, dict):
        records = [metadata]
    elif isinstance(metadata, list):
        records = metadata
    else:
        raise SourceLayoutError("O campo metadata da DHN não é uma lista de registros.")
    return count, records


def records_from_metadata(items: list[dict]) -> tuple[list[IndexRecord], list[str]]:
    """Parse index hits. The second list is titles that look like raster charts but did not parse."""
    records: list[IndexRecord] = []
    failures: list[str] = []
    for item in items:
        if not _looks_like_raster(item):
            continue
        title = str(item.get("title") or "").strip()
        try:
            scale_label, name, token = parse_title(title)
            chart_id = chart_id_from_token(token)
        except ValueError:
            failures.append(title or "<sem título>")
            continue
        info = item.get("geonet:info") or {}
        records.append(
            IndexRecord(
                chart_id=chart_id,
                token=token,
                name=name,
                scale=scale_denominator(scale_label),
                scale_label=scale_label,
                title=title,
                uuid=str(info.get("uuid") or item.get("source") or chart_id),
                status=(item.get("status") or None),
                revision_date=item.get("revisionDate") or None,
                change_date=(info.get("changeDate") or None),
                page_url=_download_page(item.get("link") or []),
            )
        )
    return records, failures


def assert_index_sane(count: int, records: list[IndexRecord], failures: list[str]) -> None:
    if count < MIN_INDEX_COUNT:
        raise SourceLayoutError(
            f"O índice da DHN devolveu {count} registros; o esperado é pelo menos "
            f"{MIN_INDEX_COUNT}. O site mudou ou a busca falhou. Nada foi publicado."
        )
    observed = len(records) + len(failures)
    if observed and len(failures) / observed > MAX_TITLE_FAILURE_RATIO:
        sample = "; ".join(failures[:5])
        raise SourceLayoutError(
            "Não foi possível ler o título da maior parte das cartas raster "
            f"({len(failures)} de {observed}). Exemplo: {sample}. "
            "O padrão dos títulos mudou. Nada foi publicado."
        )
    if len(records) < MIN_INDEX_COUNT:
        raise SourceLayoutError(
            f"Só {len(records)} cartas raster tiveram o título reconhecido "
            f"(índice anunciou {count}). Nada foi publicado."
        )


def min_resolved_ratio() -> float:
    raw = os.environ.get("MIN_RESOLVED_RATIO", "").strip()
    if not raw:
        return MIN_RESOLVED_RATIO
    try:
        value = float(raw)
    except ValueError as exc:
        raise SourceLayoutError("MIN_RESOLVED_RATIO não é um número entre 0 e 1.") from exc
    if not 0 < value <= 1:
        raise SourceLayoutError("MIN_RESOLVED_RATIO deve ser maior que 0 e no máximo 1.")
    return value


def assert_resolution_sane(resolved: int, attempted: int) -> None:
    if attempted == 0 or resolved / attempted < min_resolved_ratio():
        raise SourceLayoutError(
            f"Só {resolved} de {attempted} cartas tiveram um ZIP em "
            f"{RASTER_BASE}. O padrão de nomes dos arquivos mudou. Nada foi publicado."
        )


def _plain_zip_name(value: object) -> str | None:
    """A single path segment ending in ``.zip``. Rejects URLs, ``..`` and directories."""
    if not isinstance(value, str):
        return None
    name = value.strip()
    if not name or ".." in name or not _HEALTH_ZIP_NAME.fullmatch(name):
        return None
    return name


def _zip_from_raster_page(page: dict | None) -> str | None:
    charts = page.get("charts") if isinstance(page, dict) else None
    if not isinstance(charts, dict):
        return None
    bsb_name = None
    any_name = None
    for chart_id in sorted(charts, key=str):
        entry = charts[chart_id]
        if not isinstance(entry, dict):
            continue
        name = _plain_zip_name(entry.get("arquivo_zip"))
        if name is None:
            continue
        if any_name is None:
            any_name = name
        if entry.get("bsb") is not False:
            bsb_name = name
            break
    return bsb_name or any_name


def _zip_from_known_files(known: dict | None) -> str | None:
    """First ZIP name already recorded in the manifest or the variant cache."""
    if not isinstance(known, dict):
        return None
    for chart_id in sorted(known, key=str):
        entry = known[chart_id]
        if not isinstance(entry, dict):
            continue
        for name in sorted(entry, key=str):
            plain = _plain_zip_name(name)
            if plain:
                return plain
    return None


def health_probe_url(raster_page: dict | None = None, known_files: dict | None = None) -> str:
    """One real ZIP on ``assets.marinha.mil.br``, never the ``/files/raster/`` directory.

    The directory URL redirects to ``www.marinha.mil.br``, which the host allowlist
    refuses. A file from ``data/raster_page.json`` is preferred, then a name already
    in the manifest or variant cache. ``1011.zip`` is only the last resort.
    """
    name = (
        _zip_from_raster_page(raster_page)
        or _zip_from_known_files(known_files)
        or FALLBACK_HEALTH_ZIP
    )
    return RASTER_BASE + name


def _https_assets_host(url: str) -> bool:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    return parts.scheme == "https" and host == "assets.marinha.mil.br"


class DhnCatalog:
    def __init__(
        self,
        transport: Transport,
        overrides: dict[str, str] | None = None,
        *,
        raster_page: dict | None = None,
        known_files: dict[str, dict[str, dict]] | None = None,
        full_scan: bool = False,
        manifest: dict | None = None,
        paper_cache: dict | None = None,
        variant_cache: dict | None = None,
    ):
        self.transport = transport
        self.overrides = overrides or {}
        self.raster_page = raster_page
        self.known_files = known_files or {}
        self.full_scan = full_scan
        self.manifest = manifest
        self.paper_cache = paper_cache
        self.variant_cache = variant_cache

    def discover(self, excluded: set[str] | None = None) -> Discovery:
        self._health_check()
        excluded_ids = set(excluded or ())
        index_fallback = False
        catalogue_pdf_url = None
        try:
            raw_items, count = self._collect_index()
            records, failures = records_from_metadata(raw_items)
            assert_index_sane(count, records, failures)
            catalogue_pdf_url = newest_catalogue_url(catalogue_links(raw_items))
        except _INDEX_FAILURES as exc:
            records = records_from_local_sources(
                self.raster_page,
                self.manifest,
                self.variant_cache,
                self.paper_cache,
                self.known_files,
            )
            if not records:
                raise
            print(
                "AVISO: o índice GeoNetwork em idem.marinha.mil.br falhou "
                f"({exc}). A execução segue com data/raster_page.json, "
                "data/catalogue_pdf.json e o manifesto/cache de variantes locais. "
                "Nenhuma carta será aposentada só porque o IDEM não respondeu.",
                flush=True,
            )
            failures = []
            count = len(records)
            catalogue_pdf_url = _paper_cache_url(self.paper_cache)
            index_fallback = True
            raw_items = []
        records, conflicts = _drop_duplicate_ids(records)
        records, conflicts = _drop_excluded_records(records, conflicts, excluded_ids)
        if self.raster_page and not index_fallback:
            existing = {record.chart_id for record in records}
            existing.update(item.chart_id for item in conflicts)
            records.extend(records_from_raster_page(self.raster_page, existing | excluded_ids))
        charts, unresolved, head_requests = self._resolve(records)
        unresolved.extend(conflicts)
        for title in failures:
            unresolved.append(
                Unresolved(chart_id="?", title=title, reason="título fora do padrão conhecido")
            )
        assert_resolution_sane(len(charts), len(records) + len(conflicts))
        if self.raster_page:
            seen = {group.record.chart_id for group in charts}
            seen.update(item.chart_id for item in unresolved)
            for chart_id, entry in (self.raster_page.get("charts") or {}).items():
                if not isinstance(entry, dict) or entry.get("bsb") is not False or chart_id in seen:
                    continue
                unresolved.append(
                    Unresolved(
                        chart_id=str(chart_id),
                        title=str(entry.get("titulo") or chart_id),
                        reason=str(entry.get("skip_reason") or GEOTIFF_ONLY_REASON),
                    )
                )
        return Discovery(
            charts=charts,
            unresolved=unresolved,
            index_count=count,
            head_requests=head_requests,
            catalogue_pdf_url=catalogue_pdf_url,
            index_fallback=index_fallback,
        )

    def _collect_index(self) -> tuple[list[dict], int]:
        collected: list[dict] = []
        seen: set[str] = set()
        count = None
        start = 1
        while True:
            payload = self._get_json(SEARCH_URL.format(start=start, end=start + PAGE_SIZE - 1))
            page_count, items = parse_search_payload(payload)
            if count is None:
                count = page_count
            elif page_count != count:
                raise SourceLayoutError(
                    f"O total do índice da DHN mudou no meio da leitura ({count} → {page_count})."
                )
            if not items:
                break
            new_items = []
            for item in items:
                info = item.get("geonet:info") or {}
                key = str(info.get("uuid") or item.get("title"))
                if key in seen:
                    raise SourceLayoutError(
                        "A paginação do GeoNetwork repetiu um registro. "
                        "O parâmetro from/to deixou de funcionar. Nada foi publicado."
                    )
                seen.add(key)
                new_items.append(item)
            collected.extend(new_items)
            if len(collected) >= count or len(items) < PAGE_SIZE:
                break
            start += PAGE_SIZE
            if start > count + PAGE_SIZE:
                raise SourceLayoutError("A paginação do GeoNetwork não terminou.")
        return collected, int(count or 0)

    def _resolve(
        self,
        records: list[IndexRecord],
        *,
        missing_reason: str = "nenhum ZIP encontrado para o número da carta",
    ) -> tuple[list[ChartVariants], list[Unresolved], int]:
        charts: list[ChartVariants] = []
        unresolved: list[Unresolved] = []
        head_requests = 0
        for index, record in enumerate(records, start=1):
            try:
                found, used = self._probe_record(record)
            except _NotBsb as exc:
                unresolved.append(
                    Unresolved(
                        chart_id=record.chart_id,
                        title=record.title,
                        reason=exc.reason,
                        page_url=record.page_url,
                    )
                )
                continue
            except SourceUnavailableError:
                raise
            except TransientSource as exc:
                print(f"AVISO: carta {record.chart_id}: {exc.reason}", flush=True)
                unresolved.append(
                    Unresolved(
                        chart_id=record.chart_id,
                        title=record.title,
                        reason=exc.reason,
                        page_url=record.page_url,
                    )
                )
                continue
            except (TimeoutError, OSError, urllib.error.URLError) as exc:
                reason = f"erro temporário de rede ao consultar as variantes: {exc}"
                print(f"AVISO: carta {record.chart_id}: {reason}", flush=True)
                unresolved.append(
                    Unresolved(
                        chart_id=record.chart_id,
                        title=record.title,
                        reason=reason,
                        page_url=record.page_url,
                    )
                )
                continue
            head_requests += used
            if index % 50 == 0 or index == len(records):
                print(
                    f"Conferidos {index} de {len(records)} números; "
                    f"{len(charts)} com ZIP; {head_requests} HEADs.",
                    flush=True,
                )
            if not found:
                unresolved.append(
                    Unresolved(
                        chart_id=record.chart_id,
                        title=record.title,
                        reason=missing_reason,
                        page_url=record.page_url,
                    )
                )
            else:
                charts.append(ChartVariants(record=record, variants=found))
        return charts, _plans_covered_by_parent(charts, unresolved), head_requests

    def _health_check(self) -> None:
        """HEAD one real ZIP before the scan.

        HTTP 200, 304 or 404 from ``assets.marinha.mil.br`` itself means the host
        is accepting connections. Connection errors, timeouts, 403, 429, 5xx and
        a redirect the allowlist refuses abort the run. The raster directory is
        not requested: that URL redirects off the allowlisted host.
        """
        url = health_probe_url(self.raster_page, self.known_files)
        checker = getattr(self.transport, "health_check", None)
        try:
            if checker is not None:
                result = checker(url)
            else:
                result = self.transport.head(url, retries=1)
        except SourceUnavailableError:
            raise
        except (TimeoutError, OSError, urllib.error.URLError) as exc:
            raise SourceUnavailableError(
                f"A DHN não respondeu ao health-check ({url}): {exc}. Nada foi publicado."
            ) from exc
        status = int(getattr(result, "status", 0) or 0)
        final = str(getattr(result, "url", "") or "").strip() or url
        if not _https_assets_host(final):
            raise SourceUnavailableError(
                f"A DHN não respondeu ao health-check ({url}) em assets.marinha.mil.br "
                f"(resposta em {final}). Nada foi publicado."
            )
        if status not in HEALTHY_HTTP:
            raise SourceUnavailableError(
                f"A DHN respondeu HTTP {status} no health-check. "
                "A varredura não começou. Nada foi publicado."
            )
        print(f"Health-check da DHN: HTTP {status} em {url}.", flush=True)

    def _page_entry(self, chart_id: str) -> dict | None:
        charts = (self.raster_page or {}).get("charts") or {}
        entry = charts.get(chart_id)
        return entry if isinstance(entry, dict) else None

    def _skip_plan(self, chart_id: str) -> bool:
        if self.raster_page is None:
            return False
        if not (chart_id.endswith("PL") and len(chart_id) > 2):
            return False
        entry = self._page_entry(chart_id)
        return not (entry and entry.get("bsb") is not False and entry.get("arquivo_zip"))

    def _use_classic_walk(self) -> bool:
        """Blind ``_0, _1, _2`` walk. Tests without a page keep this path.

        A loaded page uses exact names unless ``full_scan`` is set (monthly or
        ``VARIANT_SCAN=full``).
        """
        if self.full_scan:
            return True
        return self.raster_page is None and not self.known_files

    def _probe_record(self, record: IndexRecord) -> tuple[list[RemoteFile], int]:
        entry = self._page_entry(record.chart_id)
        if entry and entry.get("bsb") is False:
            raise _NotBsb(str(entry.get("skip_reason") or GEOTIFF_ONLY_REASON))
        if self._skip_plan(record.chart_id):
            raise _NotBsb(PLAN_WITHOUT_ZIP)
        headed = 0
        cache: dict[str, RemoteFile | None] = {}
        statuses: dict[str, int] = {}

        def head(name: str):
            nonlocal headed
            if name not in cache:
                headed += 1
                saved = (self.known_files.get(record.chart_id) or {}).get(name)
                box: dict[str, int] = {}
                cache[name] = self._head_zip(
                    record,
                    name,
                    saved if isinstance(saved, dict) else None,
                    status_box=box,
                )
                if "status" in box:
                    statuses[name] = box["status"]
            return cache[name]

        page_zip = None
        if entry and entry.get("bsb") is not False:
            page_zip = entry.get("arquivo_zip") or None
        known = list(self.known_files.get(record.chart_id) or {})
        override = self.overrides.get(record.chart_id)
        found: list[RemoteFile] = []
        if self._use_classic_walk():
            if override:
                override_name = override if str(override).endswith(".zip") else f"{override}.zip"
                hit = head(override_name)
                if hit is not None:
                    found.append(hit)
            try:
                stem = variant_stem(record.token)
            except ValueError:
                stem = ""
            if stem:
                found.extend(item for item in probe_variant_files(stem, head) if item is not None)
            if self.full_scan:
                for name in polite_probe_names(page_zip, known, None):
                    hit = head(name)
                    if hit is not None:
                        found.append(hit)
        else:
            names = polite_probe_names(page_zip, known, override)
            if not page_zip and not known:
                for name in stem_pair(record.token):
                    if name not in names:
                        names.append(name)
            for name in names:
                hit = head(name)
                if hit is not None:
                    found.append(hit)
        # Same transport as every other HEAD: interval, circuit breaker, keep-alive,
        # host allowlist and TLS stay in UrllibTransport. These three are skipped
        # when the page file itself answers 200/304 or the chart already has a name.
        for name in unsuffixed_page_fallbacks(page_zip, known, statuses.get(page_zip) if page_zip else None):
            hit = head(name)
            if hit is not None:
                found.append(hit)
        return _dedupe_files(found), headed

    def _head_zip(
        self,
        record: IndexRecord,
        zip_name: str,
        saved: dict | None = None,
        *,
        status_box: dict[str, int] | None = None,
    ) -> RemoteFile | None:
        url = RASTER_BASE + zip_name
        validators = _saved_validators(saved)
        try:
            if validators:
                result = self.transport.head(
                    url,
                    etag=validators.get("etag"),
                    last_modified=validators.get("last_modified"),
                )
            else:
                result = self.transport.head(url)
        except SourceUnavailableError:
            raise
        except (TimeoutError, OSError, urllib.error.URLError) as exc:
            raise TransientSource(f"erro temporário de rede ao consultar {zip_name}: {exc}") from exc
        if status_box is not None:
            status_box["status"] = int(result.status)
        if result.status in TRANSIENT_HTTP:
            raise TransientSource(f"erro temporário HTTP {result.status} em {zip_name}")
        if result.status == 304:
            if validators is None:
                raise TransientSource(f"HTTP 304 em {zip_name} sem metadados salvos para reaproveitar")
            refreshed = _saved_validators(saved)
            assert refreshed is not None
            return RemoteFile(
                chart_id=record.chart_id,
                record=record,
                source_url=url,
                zip_name=zip_name,
                content_length=refreshed["content_length"],
                last_modified=refreshed.get("last_modified") or result.headers.get("last-modified"),
                etag=refreshed.get("etag") or result.headers.get("etag"),
            )
        if result.status != 200:
            return None
        content_type = result.headers.get("content-type", "")
        if "zip" not in content_type.lower() and "octet-stream" not in content_type.lower():
            return None
        length = _content_length(result.headers.get("content-length"))
        if length is None or length <= 0:
            return None
        if length >= 2 * 1024 * 1024 * 1024 or length >= 2**31:
            raise SourceLayoutError(
                f"{zip_name} tem {length} bytes, acima do limite de asset do GitHub (2 GB) "
                "e do inteiro que o Chart Downloader lê com wxAtoi."
            )
        return RemoteFile(
            chart_id=record.chart_id,
            record=record,
            source_url=url,
            zip_name=zip_name,
            content_length=length,
            last_modified=result.headers.get("last-modified"),
            etag=result.headers.get("etag"),
        )

    def _get_json(self, url: str) -> dict:
        result = self._idem_get(url)
        if result.status != 200:
            raise SourceLayoutError(
                f"O índice da DHN respondeu HTTP {result.status} em {url}."
            )
        try:
            payload = json.loads(result.body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SourceLayoutError(
                "O índice da DHN não devolveu JSON."
            ) from exc
        if not isinstance(payload, dict):
            raise SourceLayoutError("O índice da DHN não devolveu um objeto JSON.")
        return payload

    def _idem_get(self, url: str):
        """GET the GeoNetwork index with a short timeout that does not trip the assets breaker."""
        getter = self.transport.get
        try:
            return getter(
                url,
                timeout=IDEM_READ_TIMEOUT,
                retries=IDEM_RETRIES,
                count_circuit=False,
            )
        except TypeError:
            try:
                return getter(url, timeout=IDEM_READ_TIMEOUT, retries=IDEM_RETRIES)
            except TypeError:
                return getter(url)


def _looks_like_raster(item: dict) -> bool:
    formats = item.get("format") or []
    if isinstance(formats, str):
        formats = [formats]
    blob = " ".join(str(fmt) for fmt in formats).upper()
    if "KAP" in blob or "BSB" in blob:
        return True
    title = str(item.get("title") or "").upper()
    return "CARTA NAUTICA RASTER" in title or "CARTA NÁUTICA RASTER" in title


def _download_page(links: list) -> str | None:
    if isinstance(links, str):
        links = [links]
    for raw in links:
        parts = str(raw).split("|")
        if len(parts) < 3:
            continue
        name = parts[0].lower()
        url = parts[2].strip()
        if "download" in name and "raster" in name and url.startswith("http"):
            return url
    return None


def _content_length(value: str | None) -> int | None:
    if not value:
        return None
    try:
        return int(value)
    except ValueError:
        return None


def _drop_excluded_records(
    records: list[IndexRecord],
    conflicts: list[Unresolved],
    excluded: set[str],
) -> tuple[list[IndexRecord], list[Unresolved]]:
    """Skip numbers on the exclusion list before any ZIP is requested."""
    if not excluded:
        return records, conflicts
    skipped = sorted(
        {record.chart_id for record in records if record.chart_id in excluded}
        | {item.chart_id for item in conflicts if item.chart_id in excluded}
    )
    for chart_id in skipped:
        print(f"Carta {chart_id} ignorada no índice: está na lista de exclusão.", flush=True)
    return (
        [record for record in records if record.chart_id not in excluded],
        [item for item in conflicts if item.chart_id not in excluded],
    )


def _drop_duplicate_ids(
    records: list[IndexRecord],
) -> tuple[list[IndexRecord], list[Unresolved]]:
    grouped: dict[str, list[IndexRecord]] = {}
    for record in records:
        grouped.setdefault(record.chart_id, []).append(record)
    kept: list[IndexRecord] = []
    conflicts: list[Unresolved] = []
    for chart_id in sorted(grouped):
        group = grouped[chart_id]
        if len(group) == 1:
            kept.append(group[0])
            continue
        titles = {record.title for record in group}
        if len(titles) == 1:
            kept.append(sorted(group, key=lambda record: record.change_date or "")[-1])
            continue
        conflicts.append(
            Unresolved(
                chart_id=chart_id,
                title=group[0].title,
                reason="mais de um registro do índice usa este número com títulos diferentes",
                page_url=group[0].page_url,
            )
        )
    return kept, conflicts


def _drop_shared_urls(files: list[RemoteFile]) -> tuple[list[RemoteFile], list[Unresolved]]:
    by_url: dict[str, list[RemoteFile]] = {}
    for remote in files:
        by_url.setdefault(remote.source_url, []).append(remote)
    kept: list[RemoteFile] = []
    unresolved: list[Unresolved] = []
    for url, group in by_url.items():
        if len(group) == 1:
            kept.append(group[0])
            continue
        chosen = _prefer_shared(group)
        if chosen is None:
            for remote in group:
                unresolved.append(
                    Unresolved(
                        chart_id=remote.chart_id,
                        title=remote.record.title,
                        reason=f"o ZIP {url} também foi atribuído a outra carta",
                        page_url=remote.record.page_url,
                    )
                )
            continue
        kept.append(chosen)
        for remote in group:
            if remote is chosen:
                continue
            unresolved.append(
                Unresolved(
                    chart_id=remote.chart_id,
                    title=remote.record.title,
                    reason=f"o painel usa o mesmo ZIP da carta {chosen.chart_id}",
                    page_url=remote.record.page_url,
                )
            )
    kept.sort(key=lambda remote: remote.chart_id)
    return kept, unresolved


def _prefer_shared(group: list[RemoteFile]) -> RemoteFile | None:
    """Keep the sheet and drop plan insets that point at the same ZIP."""
    sheets = [remote for remote in group if not remote.chart_id.endswith("PL")]
    if len(sheets) == 1:
        return sheets[0]
    if len(group) == 1:
        return group[0]
    return None


def _dedupe_files(found: list[RemoteFile]) -> list[RemoteFile]:
    unique: list[RemoteFile] = []
    urls: set[str] = set()
    for item in found:
        if item.source_url in urls:
            continue
        urls.add(item.source_url)
        unique.append(item)
    return unique


def _unique(names: list[str]) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    for name in names:
        if name and name not in seen:
            seen.add(name)
            ordered.append(name)
    return ordered
