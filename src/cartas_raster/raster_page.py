"""Structured snapshot of the DHN raster-chart download page.

The weekly job does not fetch that page. When a newer PDF arrives, replace
``data/raster_page.json`` (same columns as the extraction) and leave the PDF
out of git. ``arquivo_zip`` is the real hyperlink target on that page, not the
visible label (which often drops a ``_<n>`` suffix). The pipeline HEADs that
exact name. An unsuffixed name that answers HTTP 404 for a chart with no saved
file is followed by ``_0``, ``_1`` and ``_2``.
"""

from __future__ import annotations

import re
import unicodedata
from datetime import datetime

GEOTIFF_ONLY_REASON = (
    "somente GeoTIFF na página da DHN, sem ZIP BSB/KAP compatível com o catálogo OpenCPN"
)
_HS_NUMBER = re.compile(r"^HS-[A-Z]+[0-9]+$")
_DATE = re.compile(r"^(\d{1,2})/(\d{1,2})/(\d{4})$")
PAGE_NOTE = (
    "Extração estruturada da página de cartas raster da DHN. "
    "O campo arquivo_zip reflete o destino real do hyperlink na página da DHN "
    "(o arquivo para o qual o link aponta), e não apenas o texto visível, que "
    "pode omitir o sufixo _<n>. Quando chegar um PDF mais novo, regenere este "
    "JSON com as mesmas colunas (secao, numero, titulo, arquivo_zip, tamanho, "
    "data_arquivo, aviso, status, geotiff), gravando esse destino real, e não "
    "commite o PDF. O pipeline usa o nome exato de arquivo_zip. Plantas *PL "
    "sem ZIP próprio não entram. 25122geotiff.zip fica com bsb=false."
)


def _fold(text: str) -> str:
    stripped = unicodedata.normalize("NFKD", text)
    return "".join(char for char in stripped if not unicodedata.combining(char)).upper()


def chart_id_for_page(numero: str, secao: str) -> str:
    """Catalogue id for one row of the DHN download table.

    Rio Solimões sheets are published as ``hsb2.zip`` but the GeoNetwork record
    is ``4150-HS-B2``. Using that id avoids a second catalogue entry.
    """
    number = numero.strip().upper()
    if _HS_NUMBER.fullmatch(number) and "SOLIM" in _fold(secao):
        return f"4150-{number}"
    return number


def is_bsb_archive(arquivo_zip: str, geotiff: str) -> bool:
    """False when the page lists only a GeoTIFF zip, not a BSB/KAP chart."""
    name = arquivo_zip.strip().lower()
    note = geotiff.strip().lower()
    if name.endswith("geotiff.zip"):
        return False
    if "somente geotiff" in note or "somente geotiff" in _fold(note).lower():
        return False
    return name.endswith(".zip")


def iso_page_date(text: str) -> str | None:
    raw = (text or "").strip()
    match = _DATE.fullmatch(raw)
    if not match:
        return None
    day, month, year = (int(part) for part in match.groups())
    return datetime(year, month, day).date().isoformat()


def _clean(text: str) -> str | None:
    raw = (text or "").strip()
    if not raw or raw == "-":
        return None
    return raw


def document_from_rows(rows, *, extracted_at: str = "2026-12-17") -> dict:
    """Build the ``raster_page.json`` document from CSV-shaped rows."""
    charts: dict[str, dict] = {}
    for row in rows:
        numero = str(row.get("numero") or "").strip()
        secao = str(row.get("secao") or "").strip()
        arquivo = str(row.get("arquivo_zip") or "").strip()
        if not numero or not arquivo:
            raise ValueError(f"linha sem número ou ZIP: {row!r}")
        chart_id = chart_id_for_page(numero, secao)
        if chart_id in charts:
            raise ValueError(f"número repetido na página da DHN: {chart_id}")
        geotiff = str(row.get("geotiff") or "").strip()
        bsb = is_bsb_archive(arquivo, geotiff)
        charts[chart_id] = {
            "arquivo_zip": arquivo,
            "aviso": _clean(str(row.get("aviso") or "")),
            "bsb": bsb,
            "chart_id": chart_id,
            "data_arquivo": iso_page_date(str(row.get("data_arquivo") or "")),
            "geotiff": geotiff or None,
            "numero": numero.strip().upper(),
            "secao": secao,
            "skip_reason": None if bsb else GEOTIFF_ONLY_REASON,
            "status": _clean(str(row.get("status") or "")),
            "tamanho": _clean(str(row.get("tamanho") or "")),
            "titulo": _clean(str(row.get("titulo") or "")),
        }
    return {
        "charts": charts,
        "extracted_at": extracted_at,
        "note": PAGE_NOTE,
        "source": "Página de cartas raster da DHN",
        "version": 1,
    }
