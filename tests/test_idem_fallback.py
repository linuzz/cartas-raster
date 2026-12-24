"""GeoNetwork fora do ar não aborta a rodada nem aposenta cartas."""

from __future__ import annotations

import io
import json
import time
import urllib.error
import zipfile
from pathlib import Path

import pytest
import urllib3

from cartas_raster.cli import _select_editions
from cartas_raster.dhn import (
    IDEM_READ_TIMEOUT,
    IDEM_RETRIES,
    RASTER_BASE,
    DhnCatalog,
    records_from_local_sources,
)
from cartas_raster.edition import retire_absorbed
from cartas_raster.errors import SourceLayoutError, SourceUnavailableError
from cartas_raster.http_client import GetResult, HeadResult, UrllibTransport
from cartas_raster.pipeline import manifest_entry, package_chart
from cartas_raster.models import RemoteFile

ROOT = Path(__file__).resolve().parents[1]


def _zip_head(length=100):
    return HeadResult(
        200,
        {
            "content-type": "application/zip",
            "content-length": str(length),
            "last-modified": "Thu, 12 Mar 2026 17:21:17 GMT",
            "etag": '"abc"',
        },
        "",
    )


def _page(*chart_ids: str) -> dict:
    charts = {}
    for chart_id in chart_ids:
        charts[chart_id] = {
            "arquivo_zip": f"{chart_id}.zip",
            "bsb": True,
            "chart_id": chart_id,
            "data_arquivo": "2026-11-25",
            "numero": chart_id,
            "titulo": f"TITULO PAGINA {chart_id}",
        }
    return {"charts": charts}


def _manifest_entry(chart_id: str, **extra) -> dict:
    entry = {
        "chart_id": chart_id,
        "name": f"Nome publicado {chart_id}",
        "title": f"Nome publicado {chart_id} (1:25000)",
        "official_title": f"Carta Nautica Raster 1:25.000 – Nome publicado {chart_id} – Carta {chart_id}",
        "scale": 25000,
        "uuid": f"uuid-{chart_id}",
        "change_date": "2026-06-03T16:16:56",
        "page_url": f"https://www.marinha.mil.br/chm/{chart_id}",
        "number": chart_id,
        "zip_name": f"{chart_id}.zip",
        "source_url": RASTER_BASE + f"{chart_id}.zip",
        "sha256": "aa" * 32,
        "source_edition": 1,
        "source_date": "01/01/2020",
        "content_length": 100,
        "last_modified": "Thu, 12 Mar 2026 17:21:17 GMT",
        "etag": '"abc"',
    }
    entry.update(extra)
    return entry


class FallbackTransport:
    def __init__(self, *, get_error=None, get_result=None, heads=None, health_status=200):
        self.get_error = get_error
        self.get_result = get_result
        self.heads = heads or {}
        self.health_status = health_status
        self.get_calls = []
        self.head_urls = []

    def get(self, url, **kwargs):
        self.get_calls.append((url, kwargs))
        if "idem.marinha.mil.br" in url:
            if self.get_error is not None:
                raise self.get_error
            if self.get_result is not None:
                return self.get_result
            raise urllib.error.URLError("Read timed out")
        raise AssertionError(url)

    def head(self, url, **_kwargs):
        self.head_urls.append(url)
        if url in self.heads:
            result = self.heads[url]
            return HeadResult(result.status, result.headers, url)
        return HeadResult(404, {}, url)


def _heads_for(*chart_ids: str) -> dict:
    return {RASTER_BASE + f"{chart_id}.zip": _zip_head() for chart_id in chart_ids}


def _catalog(transport, chart_ids=("3332", "3333"), **kwargs) -> DhnCatalog:
    manifest = {"charts": {chart_id: _manifest_entry(chart_id) for chart_id in chart_ids}}
    paper = {
        "url": "https://assets.marinha.mil.br/chm/catalogue.pdf",
        "titles": {chart_id: f"PAPEL {chart_id}" for chart_id in chart_ids},
        "scales": {chart_id: "1:25000" for chart_id in chart_ids},
        "charts": {chart_id: 2020 for chart_id in chart_ids},
    }
    defaults = dict(
        raster_page=_page(*chart_ids),
        known_files={chart_id: {f"{chart_id}.zip": {"content_length": 100, "etag": '"abc"'}} for chart_id in chart_ids},
        manifest=manifest,
        paper_cache=paper,
        variant_cache={"charts": {chart_id: {} for chart_id in chart_ids}},
    )
    defaults.update(kwargs)
    return DhnCatalog(transport, **defaults)


@pytest.fixture
def loose_ratio(monkeypatch):
    monkeypatch.setattr("cartas_raster.dhn.MIN_RESOLVED_RATIO", 0.5)


def test_local_records_keep_published_metadata_and_fill_scale_from_paper():
    records = records_from_local_sources(
        _page("3332", "1624"),
        {"charts": {"3332": _manifest_entry("3332")}},
        {"charts": {"3332": {}}},
        {
            "titles": {"1624": "Terminal Marítimo da Ilha Guaíba", "3332": "PAPEL"},
            "scales": {"1624": "1:22000", "3332": "1:1"},
        },
    )
    by_id = {record.chart_id: record for record in records}
    published = by_id["3332"]
    assert published.name == "Nome publicado 3332"
    assert published.scale == 25000
    assert published.title.startswith("Carta Nautica Raster 1:25.000")
    assert published.uuid == "uuid-3332"
    assert published.change_date == "2026-06-03T16:16:56"
    fresh = by_id["1624"]
    assert fresh.name == "TITULO PAGINA 1624"
    assert fresh.scale == 22000
    assert fresh.scale_label == "1:22000"
    assert fresh.status == "local"


@pytest.mark.parametrize(
    "failure",
    [
        urllib.error.URLError("ReadTimeoutError: read timeout=60.0"),
        TimeoutError("timed out"),
        OSError("connection refused"),
        GetResult(503, {}, b"erro", "https://idem.marinha.mil.br/geonetwork/srv/por/q"),
        GetResult(404, {}, b"missing", "https://idem.marinha.mil.br/geonetwork/srv/por/q"),
        GetResult(200, {}, b"not-json", "https://idem.marinha.mil.br/geonetwork/srv/por/q"),
        GetResult(200, {}, json.dumps({"metadata": []}).encode(), "https://idem.marinha.mil.br/geonetwork/srv/por/q"),
    ],
)
def test_idem_failure_falls_back_to_local_sources(failure, loose_ratio, capsys):
    kwargs = {}
    if isinstance(failure, GetResult):
        kwargs["get_result"] = failure
    else:
        kwargs["get_error"] = failure
    transport = FallbackTransport(heads=_heads_for("3332", "3333"), **kwargs)
    discovery = _catalog(transport).discover()
    assert discovery.index_fallback is True
    assert sorted(group.record.chart_id for group in discovery.charts) == ["3332", "3333"]
    published = next(group.record for group in discovery.charts if group.record.chart_id == "3332")
    assert published.scale == 25000
    assert published.name == "Nome publicado 3332"
    assert published.uuid == "uuid-3332"
    assert discovery.catalogue_pdf_url.endswith("catalogue.pdf")
    log = capsys.readouterr().out
    assert "AVISO:" in log
    assert "idem.marinha.mil.br" in log
    assert transport.get_calls
    _url, call = transport.get_calls[0]
    assert call["timeout"] == IDEM_READ_TIMEOUT
    assert call["retries"] == IDEM_RETRIES
    assert call["count_circuit"] is False


def test_fallback_does_not_retire_published_charts(loose_ratio, tmp_path):
    transport = FallbackTransport(
        get_error=urllib.error.URLError("timed out"),
        heads=_heads_for("3332", "3333"),
    )
    discovery = _catalog(transport).discover()
    manifest = {
        "charts": {
            "3332": _manifest_entry("3332"),
            "3333": _manifest_entry("3333"),
        }
    }
    indexed = {group.record.chart_id for group in discovery.charts}
    indexed.update(item.chart_id for item in discovery.unresolved if item.chart_id != "?")
    absent = [chart_id for chart_id in manifest["charts"] if chart_id not in indexed]
    assert absent == []

    class Downloader:
        def get(self, url, **_kwargs):
            raise AssertionError(f"não deveria baixar de novo: {url}")

    prepared, failures, retired = _select_editions(
        Downloader(),
        discovery.charts,
        manifest,
        tmp_path,
        variant_cache={
            "charts": {
                "3332": {
                    "3332.zip": {
                        "content_length": 100,
                        "last_modified": "Thu, 12 Mar 2026 17:21:17 GMT",
                        "etag": '"abc"',
                        "sha256": "aa" * 32,
                        "source_edition": 1,
                        "source_date": "01/01/2020",
                    }
                },
                "3333": {
                    "3333.zip": {
                        "content_length": 100,
                        "last_modified": "Thu, 12 Mar 2026 17:21:17 GMT",
                        "etag": '"abc"',
                        "sha256": "aa" * 32,
                        "source_edition": 1,
                        "source_date": "01/01/2020",
                    }
                },
            }
        },
    )
    assert prepared == []
    assert failures == []
    assert retired == []
    considered = {
        remote.source_url: group.record.chart_id
        for group in discovery.charts
        for remote in group.variants
    }
    chosen = {entry["source_url"]: chart_id for chart_id, entry in manifest["charts"].items()}
    assert retire_absorbed(manifest["charts"], chosen, considered) == []
    assert set(manifest["charts"]) == {"3332", "3333"}


def test_fallback_uses_bsb_name_for_a_chart_not_yet_published(tmp_path):
    record = records_from_local_sources(
        _page("1624"),
        {"charts": {}},
        {"charts": {}},
        {"titles": {"1624": "Terminal"}, "scales": {"1624": "1:22000"}},
    )[0]
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(
            "1624/1624.BSB",
            b"CHT/NA=TERMINAL MARITIMO DA ILHA GUAIBA,NU=1624\r\nCED/SE=1,RE=1,ED=01/01/2020\r\n",
        )
        archive.writestr("1624/162401.KAP", b"VER/3.07\r\n")
    data = buffer.getvalue()
    path = tmp_path / "1624.zip"
    path.write_bytes(data)
    remote = RemoteFile(
        "1624",
        record,
        RASTER_BASE + "1624.zip",
        "1624.zip",
        len(data),
        "Fri, 21 Mar 2025 12:00:00 GMT",
        None,
    )
    entry = manifest_entry(package_chart(remote, path))
    assert entry["name"] == "TERMINAL MARITIMO DA ILHA GUAIBA"
    assert entry["scale"] == 22000
    assert entry["title"] == "TERMINAL MARITIMO DA ILHA GUAIBA (1:22000)"


def test_assets_health_check_still_aborts_when_idem_would_fall_back():
    class Down(FallbackTransport):
        def head(self, url, **_kwargs):
            self.head_urls.append(url)
            return HeadResult(503, {}, url)

    transport = Down(get_error=urllib.error.URLError("idem down"), heads=_heads_for("3332"))
    with pytest.raises(SourceUnavailableError, match="health-check"):
        _catalog(transport, chart_ids=("3332",)).discover()
    assert transport.get_calls == []


def test_idem_failure_without_local_sources_still_raises():
    transport = FallbackTransport(get_error=urllib.error.URLError("timed out"))
    with pytest.raises(urllib.error.URLError):
        DhnCatalog(transport).discover()


def test_idem_timeout_does_not_trip_the_assets_circuit_breaker(monkeypatch, loose_ratio):
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)

    class Pool:
        def __init__(self):
            self.calls = []

        def urlopen(self, method, url, **kwargs):
            self.calls.append((method, url, kwargs))
            if "idem.marinha.mil.br" in url:
                raise urllib3.exceptions.ReadTimeoutError(None, url, "read timeout=25.0")
            return _ZipResponse(url)

    class _ZipResponse:
        def __init__(self, url):
            self.status = 200
            self.headers = {
                "content-type": "application/zip",
                "content-length": "100",
                "last-modified": "Thu, 12 Mar 2026 17:21:17 GMT",
                "etag": '"abc"',
            }
            self._url = url

        def geturl(self):
            return self._url

        def read(self, _size=-1):
            return b""

        def release_conn(self):
            return None

        def close(self):
            return None

    pool = Pool()
    transport = UrllibTransport(min_interval=0, retries=4, circuit_threshold=1)
    transport._pool = pool
    discovery = _catalog(transport).discover()
    assert discovery.index_fallback is True
    assert {group.record.chart_id for group in discovery.charts} == {"3332", "3333"}
    idem_calls = [call for call in pool.calls if "idem.marinha.mil.br" in call[1]]
    assets_calls = [call for call in pool.calls if "assets.marinha.mil.br" in call[1]]
    assert len(idem_calls) == IDEM_RETRIES
    assert assets_calls
    timeout = idem_calls[0][2]["timeout"]
    assert timeout.read_timeout == IDEM_READ_TIMEOUT
    assert transport._consecutive_failures == 0


def test_committed_local_sources_cover_every_published_chart():
    page = json.loads((ROOT / "data" / "raster_page.json").read_text(encoding="utf-8"))
    manifest = json.loads((ROOT / "data" / "manifest.json").read_text(encoding="utf-8"))
    paper = json.loads((ROOT / "data" / "catalogue_pdf.json").read_text(encoding="utf-8"))
    cache = json.loads((ROOT / "data" / "variant_cache.json").read_text(encoding="utf-8"))
    records = records_from_local_sources(page, manifest, cache, paper)
    ids = {record.chart_id for record in records}
    assert set(manifest["charts"]) <= ids
    sample = next(record for record in records if record.chart_id == "3332")
    stored = manifest["charts"]["3332"]
    assert sample.scale == stored["scale"]
    assert sample.name == stored["name"]
    assert sample.uuid == stored["uuid"]
