"""Offline checks for the polite DHN client, the page snapshot and the workflow."""

import random
import ssl
import time
import urllib.error
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

import pytest
import urllib3

from cartas_raster.cli import main
from cartas_raster.dhn import (
    PLAN_WITHOUT_ZIP,
    DhnCatalog,
    RASTER_BASE,
    SourceLayoutError,
    health_probe_url,
    known_zip_metadata,
    next_suffix_name,
    polite_probe_names,
    records_from_raster_page,
    unsuffixed_page_fallbacks,
    variant_scan_is_full,
)
from cartas_raster.errors import SourceUnavailableError
from cartas_raster.http_client import (
    ALLOWED_HOSTS,
    FORBIDDEN_ATTEMPTS,
    HeadResult,
    UrllibTransport,
    _RETRY_STATUS,
)
from cartas_raster.models import IndexRecord
from cartas_raster.proposal import require_chart_id, require_zip_name
from cartas_raster.raster_page import GEOTIFF_ONLY_REASON, PAGE_NOTE, chart_id_for_page, document_from_rows
from cartas_raster.store import load_manifest, load_raster_page, load_variant_cache

ROOT = Path(__file__).resolve().parents[1]
LOWERCASE_ZIPS = {
    "4026a.zip",
    "4101b.zip",
    "4102a.zip",
    "4342a.zip",
    "4342b.zip",
    "4343a.zip",
    "4343b.zip",
    "4361a.zip",
    "4361b.zip",
    "4381b.zip",
    "4382a.zip",
    "4382b.zip",
}
ZIP = "https://assets.marinha.mil.br/chm/sites/www.marinha.mil.br.chm/files/raster/1404.zip"


def _record(chart_id: str, token: str | None = None) -> IndexRecord:
    token = chart_id if token is None else token
    return IndexRecord(chart_id, token, "Nome", None, None, f"Carta {chart_id}", "u", None, None, None, None)


class _Response:
    def __init__(self, status, headers, body, url):
        self.status = status
        self.headers = headers
        self._body = body
        self._url = url
        self.reads = 0

    def geturl(self):
        return self._url

    def read(self, _size=-1):
        self.reads += 1
        if self.reads > 1:
            return b""
        return self._body

    def release_conn(self):
        return None

    def close(self):
        return None


class _Pool:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def urlopen(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        if not self.responses:
            return _Response(200, {"content-length": "1", "content-type": "application/zip"}, b"x", url)
        status, headers, body = self.responses.pop(0)
        return _Response(status, headers, body, url)


def test_page_ids_reconcile_solimoes_and_keep_tiete_names():
    assert chart_id_for_page("HS-B2", "RIO SOLIMÕES") == "4150-HS-B2"
    assert chart_id_for_page("HS-D12", "RIO SOLIMÕES") == "4150-HS-D12"
    assert chart_id_for_page("BA-1", "RIO TIETÊ") == "BA-1"
    assert chart_id_for_page("4026A", "RIO AMAZONAS E FOZ") == "4026A"
    assert require_chart_id("BA-1") == "BA-1"
    assert require_chart_id("TI-NA") == "TI-NA"
    assert require_chart_id("4150-HS-B1") == "4150-HS-B1"
    assert require_zip_name("4026a.zip") == "4026a.zip"
    assert require_zip_name("hs-b1.zip") == "hs-b1.zip"
    assert require_zip_name("hsb2.zip") == "hsb2.zip"
    assert require_zip_name("4011_.zip") == "4011_.zip"
    with pytest.raises(Exception):
        require_chart_id("../etc")


def test_committed_raster_page_lists_every_bsb_chart_from_the_dhn_table():
    page = load_raster_page(ROOT)
    assert page is not None
    charts = page["charts"]
    assert len(charts) == 556
    assert sum(1 for entry in charts.values() if entry["bsb"]) == 555
    assert sum(1 for entry in charts.values() if entry["secao"] == "RIO TIETÊ") == 86
    solimoes = [entry for entry in charts.values() if "SOLIM" in entry["secao"].upper()]
    assert len(solimoes) == 39
    hs = [chart_id for chart_id in charts if chart_id.startswith("4150-HS-")]
    assert len(hs) == 33
    assert charts["4150-HS-B1"]["arquivo_zip"] == "hs-b1.zip"
    assert charts["4150-HS-B1"]["numero"] == "HS-B1"
    assert charts["4150-HS-B2"]["arquivo_zip"] == "hsb2.zip"
    assert charts["4150-HS-D12"]["arquivo_zip"] == "hsd12.zip"
    assert charts["BA-1"]["arquivo_zip"] == "ba-1.zip"
    assert charts["SJD-1"]["arquivo_zip"] == "sjd-1.zip"
    assert charts["TI-NA"]["arquivo_zip"] == "ti-na.zip"
    assert charts["4015"]["arquivo_zip"] == "4015.zip"
    for number in ("3330", "3381", "3382", "3385", "3386", "3442", "4056"):
        assert charts[number]["arquivo_zip"] == f"{number}_1.zip"
        assert charts[number]["bsb"] is True
    assert charts["BB-6"]["arquivo_zip"] == "bb-6_0.zip"
    assert charts["IB-1"]["arquivo_zip"] == "ib-1_1.zip"
    assert charts["IB-6"]["arquivo_zip"] == "ib-6_1.zip"
    assert charts["PR-10"]["arquivo_zip"] == "pr-10_0.zip"
    assert charts["PR-IB"]["arquivo_zip"] == "pr-ib_0.zip"
    assert page["note"] == PAGE_NOTE
    assert "destino real do hyperlink" in page["note"]
    for zip_name in LOWERCASE_ZIPS:
        match = [entry for entry in charts.values() if entry["arquivo_zip"] == zip_name]
        assert len(match) == 1
        assert match[0]["bsb"] is True
    assert charts["25122"]["bsb"] is False
    assert charts["25122"]["arquivo_zip"] == "25122geotiff.zip"
    assert "GeoTIFF" in charts["25122"]["skip_reason"]
    assert charts["221"]["arquivo_zip"] == "221_9.zip"
    assert charts["1003"]["arquivo_zip"] == "1003_1.zip"
    assert charts["4011"]["arquivo_zip"] == "4011_.zip"
    assert charts["23600"]["arquivo_zip"] == "23600_0.zip"
    assert not any(chart_id.endswith("PL") for chart_id in charts)
    rebuilt = document_from_rows(
        [
            {
                "secao": "RIO SOLIMÕES",
                "numero": "HS-B1",
                "titulo": "COARÍ",
                "arquivo_zip": "hs-b1.zip",
                "tamanho": "1 KB",
                "data_arquivo": "11/11/2021",
                "aviso": "2021-166",
                "status": "disponível",
                "geotiff": "Sim",
            }
        ]
    )
    assert rebuilt["charts"]["4150-HS-B1"]["data_arquivo"] == "2021-11-11"
    assert rebuilt["charts"]["4150-HS-B1"]["arquivo_zip"] == "hs-b1.zip"


def test_known_names_keep_the_validated_zip_and_only_one_next_suffix():
    assert next_suffix_name(["221_9.zip", "221.zip"]) == "221_10.zip"
    assert next_suffix_name(["4026a.zip"]) is None
    assert next_suffix_name(["4011_.zip", "4011.zip"]) is None
    assert polite_probe_names("110.zip", ["110_0.zip"]) == ["110.zip", "110_0.zip", "110_1.zip"]
    assert "110_2.zip" not in polite_probe_names("110.zip", ["110_0.zip"])
    assert polite_probe_names("4026a.zip", []) == ["4026a.zip"]
    assert polite_probe_names("hsb2.zip", []) == ["hsb2.zip"]
    assert polite_probe_names("221_9.zip", ["221.zip", "221_0.zip"]) == [
        "221_9.zip",
        "221.zip",
        "221_0.zip",
        "221_10.zip",
    ]
    assert "221_8.zip" not in polite_probe_names("221_9.zip", ["221.zip", "221_0.zip"])
    page = load_raster_page(ROOT)
    known = known_zip_metadata(load_manifest(ROOT), load_variant_cache(ROOT))
    catalog = DhnCatalog(object(), raster_page=page, known_files=known)

    class Transport:
        def __init__(self):
            self.names = []

        def head(self, url, **_kwargs):
            name = url.rsplit("/", 1)[-1]
            self.names.append(name)
            if name.endswith("geotiff.zip"):
                return HeadResult(404, {}, url)
            return HeadResult(
                200,
                {
                    "content-type": "application/zip",
                    "content-length": "10",
                    "last-modified": "Mon, 02 Dec 2024 13:37:07 GMT",
                    "etag": '"abc"',
                },
                url,
            )

    transport = Transport()
    catalog.transport = transport
    records = [
        _record("52"),
        _record("52PL", "52 PL"),
        _record("4026A"),
        _record("4150-HS-B2", "4150 (HS-B2)"),
        _record("25122"),
        _record("BA-1"),
        _record("221"),
        _record("4011"),
        _record("1003"),
        _record("23600"),
        _record("110"),
    ]
    charts, unresolved, _heads = catalog._resolve(records)
    names = transport.names
    resolved = {group.record.chart_id for group in charts}
    assert "BA-1" in resolved
    assert "4026A" in resolved
    assert "4150-HS-B2" in resolved
    assert "25122" not in resolved
    assert "52PL" not in resolved
    assert "4026a.zip" in names and "4026A.zip" not in names
    assert "hsb2.zip" in names and "4150-HS-B2.zip" not in names
    assert "ba-1.zip" in names
    assert "25122geotiff.zip" not in names
    assert not any("PL" in name for name in names)
    assert "221_9.zip" in names and "221_10.zip" in names and "221_8.zip" not in names
    assert "4011_.zip" in names and "4011.zip" in names
    assert "1003_1.zip" in names and "1003.zip" in names and "1003_2.zip" in names
    assert "1003_3.zip" not in names
    assert "23600_0.zip" in names and "23600_1.zip" in names
    assert "23600.zip" not in names and "23600_2.zip" not in names
    assert "110_0.zip" in names and "110_1.zip" in names
    assert "110.zip" not in names and "110_2.zip" not in names
    reasons = {item.chart_id: item.reason for item in unresolved}
    assert reasons["25122"] == GEOTIFF_ONLY_REASON
    assert reasons["52PL"].startswith("coberta pela carta 52")
    assert PLAN_WITHOUT_ZIP.startswith("planta sem ZIP")
    added = records_from_raster_page(page, {"4150-HS-B2", "4026A"})
    added_ids = {record.chart_id for record in added}
    assert "BA-1" in added_ids
    assert "4015" in added_ids
    assert "4150-HS-B2" not in added_ids
    assert "25122" not in added_ids


def test_full_scan_still_walks_suffixes_and_known_mode_does_not():
    page = {
        "charts": {
            "1636": {"bsb": True, "arquivo_zip": "1636_1.zip", "titulo": "Carta"},
        }
    }

    class Transport:
        def __init__(self):
            self.names = []

        def head(self, url, **_kwargs):
            name = url.rsplit("/", 1)[-1]
            self.names.append(name)
            present = {"1636.zip", "1636_0.zip", "1636_1.zip"}
            if name not in present:
                return HeadResult(404, {}, url)
            return HeadResult(
                200,
                {"content-type": "application/zip", "content-length": "8", "etag": '"e"'},
                url,
            )

    weekly = Transport()
    DhnCatalog(weekly, raster_page=page)._resolve([_record("1636")])
    assert weekly.names == ["1636_1.zip", "1636_2.zip"]

    monthly = Transport()
    DhnCatalog(monthly, raster_page=page, full_scan=True)._resolve([_record("1636")])
    assert monthly.names[:4] == ["1636.zip", "1636_0.zip", "1636_1.zip", "1636_2.zip"]


def _status_transport(responses: dict[str, int]):
    class Transport:
        def __init__(self):
            self.names: list[str] = []

        def head(self, url, **_kwargs):
            name = url.rsplit("/", 1)[-1]
            self.names.append(name)
            status = responses.get(name, 404)
            if status == 304:
                return HeadResult(304, {"etag": '"abc"'}, url)
            if status != 200:
                return HeadResult(status, {}, url)
            return HeadResult(
                200,
                {
                    "content-type": "application/zip",
                    "content-length": "10",
                    "etag": '"abc"',
                    "last-modified": "Mon, 02 Dec 2024 13:37:07 GMT",
                },
                url,
            )

    return Transport()


def test_unsuffixed_404_tries_0_1_and_2_without_stopping_on_the_first_404():
    """<base>.zip 404, <base>_0.zip 404, <base>_1.zip 200 still finds the chart."""
    assert unsuffixed_page_fallbacks("3330.zip", [], 404) == [
        "3330_0.zip",
        "3330_1.zip",
        "3330_2.zip",
    ]
    assert unsuffixed_page_fallbacks("3330_1.zip", [], 404) == []
    assert unsuffixed_page_fallbacks("3330.zip", ["3330_5.zip"], 404) == []
    page = {"charts": {"3330": {"bsb": True, "arquivo_zip": "3330.zip", "titulo": "Carta 3330"}}}
    transport = _status_transport(
        {
            "3330.zip": 404,
            "3330_0.zip": 404,
            "3330_1.zip": 200,
            "3330_2.zip": 404,
        }
    )
    charts, unresolved, heads = DhnCatalog(transport, raster_page=page, known_files={})._resolve(
        [_record("3330")]
    )
    assert transport.names == ["3330.zip", "3330_0.zip", "3330_1.zip", "3330_2.zip"]
    assert heads == 4
    assert unresolved == []
    assert [item.zip_name for item in charts[0].variants] == ["3330_1.zip"]


@pytest.mark.parametrize("status", [200, 304])
def test_unsuffixed_page_hit_does_not_request_suffix_fallbacks(status):
    assert unsuffixed_page_fallbacks("3330.zip", [], status) == []
    page = {"charts": {"3330": {"bsb": True, "arquivo_zip": "3330.zip", "titulo": "Carta 3330"}}}
    known: dict = {}
    if status == 304:
        known = {
            "3330": {
                "3330.zip": {
                    "etag": '"abc"',
                    "last_modified": "Mon, 02 Dec 2024 13:37:07 GMT",
                    "content_length": 10,
                }
            }
        }
    transport = _status_transport({"3330.zip": status})
    charts, unresolved, _heads = DhnCatalog(transport, raster_page=page, known_files=known)._resolve(
        [_record("3330")]
    )
    assert transport.names == ["3330.zip"]
    assert unresolved == []
    assert [item.zip_name for item in charts[0].variants] == ["3330.zip"]
    assert charts[0].variants[0].content_length == 10


def test_known_zip_does_not_open_the_blind_suffix_fallback_on_page_404():
    page = {"charts": {"110": {"bsb": True, "arquivo_zip": "110.zip", "titulo": "Carta"}}}
    known = {
        "110": {
            "110_5.zip": {
                "etag": '"abc"',
                "last_modified": "Mon, 02 Dec 2024 13:37:07 GMT",
                "content_length": 10,
            }
        }
    }
    transport = _status_transport({"110.zip": 404, "110_5.zip": 200, "110_6.zip": 404})
    charts, unresolved, _heads = DhnCatalog(transport, raster_page=page, known_files=known)._resolve(
        [_record("110")]
    )
    assert transport.names == ["110.zip", "110_5.zip", "110_6.zip"]
    assert "110_0.zip" not in transport.names
    assert "110_2.zip" not in transport.names
    assert unresolved == []
    assert charts[0].variants[0].zip_name == "110_5.zip"


def test_304_reuses_saved_length_when_nginx_omits_content_length():
    seen = {}

    class Transport:
        def head(self, url, **kwargs):
            seen.update(kwargs)
            return HeadResult(304, {"etag": '"abc"'}, url)

    remote = DhnCatalog(Transport())._head_zip(
        _record("1404"),
        "1404.zip",
        {
            "etag": '"abc"',
            "last_modified": "Mon, 02 Dec 2024 13:37:07 GMT",
            "content_length": 764208,
        },
    )
    assert remote is not None
    assert remote.content_length == 764208
    assert remote.etag == '"abc"'
    assert remote.last_modified == "Mon, 02 Dec 2024 13:37:07 GMT"
    assert "content-length" not in seen
    assert seen["etag"] == '"abc"'
    assert seen["last_modified"].startswith("Mon, 02 Dec 2024")


def test_variant_scan_flag_and_first_monday():
    assert variant_scan_is_full("") is False
    assert variant_scan_is_full("known") is False
    assert variant_scan_is_full("full") is True
    assert variant_scan_is_full("monthly", date(2026, 12, 7)) is True
    assert variant_scan_is_full("monthly", date(2026, 12, 14)) is False
    assert variant_scan_is_full("monthly", date(2026, 12, 8)) is False
    with pytest.raises(SourceLayoutError):
        variant_scan_is_full("semanal")


def test_monthly_scan_uses_brasilia_on_the_scheduled_night(monkeypatch):
    """Monday 21:15 in Brasília is Tuesday 00:15 UTC, when the weekly cron fires."""

    def at(moment: datetime) -> None:
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                if tz is None:
                    return moment.replace(tzinfo=None)
                return moment.astimezone(tz)

        monkeypatch.setattr("cartas_raster.dhn.datetime", Clock)

    # 8 Dec 2026 00:15 UTC is still Monday 7 Dec 21:15 in Brasília (first Monday).
    at(datetime(2026, 12, 8, 0, 15, tzinfo=timezone.utc))
    assert variant_scan_is_full("monthly") is True
    # 15 Dec 2026 00:15 UTC is Monday 14 Dec 21:15 in Brasília, not the first Monday.
    at(datetime(2026, 12, 15, 0, 15, tzinfo=timezone.utc))
    assert variant_scan_is_full("monthly") is False


def test_health_probe_uses_a_zip_from_the_page_the_manifest_or_1011():
    """The directory URL redirects off the allowlist. The probe must be a real ZIP."""
    assert "www.marinha.mil.br" not in ALLOWED_HOSTS
    assert ALLOWED_HOSTS == frozenset({"assets.marinha.mil.br", "idem.marinha.mil.br"})

    fallback = health_probe_url(None, None)
    assert fallback == RASTER_BASE + "1011.zip"
    assert not fallback.endswith("/")
    assert health_probe_url({"charts": {}}, {}) == fallback
    assert health_probe_url(
        {"charts": {"1": {"arquivo_zip": "https://evil.example/a.zip", "bsb": True}}},
        None,
    ) == fallback
    assert health_probe_url(
        {"charts": {"1": {"arquivo_zip": "../1011.zip", "bsb": True}}},
        None,
    ) == fallback

    page = {"charts": {"1404": {"arquivo_zip": "1404.zip", "bsb": True}}}
    known = {"3332": {"3332_0.zip": {"content_length": 10}}}
    assert health_probe_url(page, known) == RASTER_BASE + "1404.zip"
    assert health_probe_url(None, known) == RASTER_BASE + "3332_0.zip"
    mixed = {
        "charts": {
            "25122": {"arquivo_zip": "25122geotiff.zip", "bsb": False},
            "1011": {"arquivo_zip": "1011.zip", "bsb": True},
        }
    }
    assert health_probe_url(mixed, known) == RASTER_BASE + "1011.zip"
    geotiff_only = {"charts": {"25122": {"arquivo_zip": "25122geotiff.zip", "bsb": False}}}
    assert health_probe_url(geotiff_only, None) == RASTER_BASE + "25122geotiff.zip"

    committed = load_raster_page(ROOT)
    assert committed is not None
    probed = health_probe_url(committed, None)
    probed_name = probed.rsplit("/", 1)[-1]
    assert probed.startswith(RASTER_BASE) and probed.endswith(".zip")
    match = [
        entry
        for entry in committed["charts"].values()
        if entry.get("arquivo_zip") == probed_name and entry.get("bsb") is not False
    ]
    assert match
    manifest_names = known_zip_metadata(load_manifest(ROOT), None)
    from_manifest = health_probe_url(None, manifest_names)
    manifest_zip = from_manifest.rsplit("/", 1)[-1]
    assert any(manifest_zip in names for names in manifest_names.values())


def test_health_check_aborts_before_the_scan_and_is_distinct_from_layout():
    assert not issubclass(SourceUnavailableError, SourceLayoutError)
    seen = []

    class Down:
        def health_check(self, url):
            seen.append(url)
            return type("H", (), {"status": 503})()

    with pytest.raises(SourceUnavailableError, match="health-check"):
        DhnCatalog(Down())._health_check()
    assert seen == [RASTER_BASE + "1011.zip"]

    class Offline:
        def head(self, url, retries=1):
            seen.append(url)
            raise urllib.error.URLError("timed out")

    with pytest.raises(SourceUnavailableError, match="não respondeu"):
        DhnCatalog(Offline())._health_check()
    assert seen[-1].endswith("/1011.zip")


@pytest.mark.parametrize("status", [200, 304, 404])
def test_health_check_accepts_200_304_and_404_from_assets(status):
    seen = []

    class Transport:
        def head(self, url, retries=1):
            seen.append((url, retries))
            return HeadResult(status, {}, url)

    page = {"charts": {"1404": {"arquivo_zip": "1404.zip", "bsb": True}}}
    DhnCatalog(Transport(), raster_page=page)._health_check()
    assert seen == [(RASTER_BASE + "1404.zip", 1)]


@pytest.mark.parametrize("status", [403, 408, 429, 500, 502, 503, 504])
def test_health_check_rejects_403_429_and_5xx(status):
    class Transport:
        def health_check(self, url):
            assert url.endswith(".zip") and not url.endswith("/")
            return HeadResult(status, {}, url)

    with pytest.raises(SourceUnavailableError, match="health-check"):
        DhnCatalog(Transport())._health_check()


@pytest.mark.parametrize(
    "exc",
    [
        urllib.error.URLError("timed out"),
        TimeoutError("timed out"),
        OSError("connection refused"),
    ],
)
def test_health_check_rejects_network_errors_and_timeouts(exc):
    class Transport:
        def head(self, url, retries=1):
            raise exc

    with pytest.raises(SourceUnavailableError, match="não respondeu"):
        DhnCatalog(Transport())._health_check()


def test_health_check_rejects_a_reply_that_left_assets():
    class Transport:
        def health_check(self, url):
            return HeadResult(
                200,
                {},
                "https://www.marinha.mil.br/chm/sites/www.marinha.mil.br.chm/files/raster/1011.zip",
            )

    with pytest.raises(SourceUnavailableError, match="assets.marinha.mil.br"):
        DhnCatalog(Transport())._health_check()

    class Idem:
        def health_check(self, url):
            return HeadResult(404, {}, "https://idem.marinha.mil.br/geonetwork/srv")

    with pytest.raises(SourceUnavailableError, match="assets.marinha.mil.br"):
        DhnCatalog(Idem())._health_check()


def test_health_check_refused_redirect_stays_on_the_allowlist(monkeypatch):
    """The directory bug: a 302 to www.marinha.mil.br must still abort, and the probe is a ZIP."""
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)
    pool = _Pool(
        [
            (
                302,
                {"location": "https://www.marinha.mil.br/chm/sites/www.marinha.mil.br.chm/files/raster/1404.zip"},
                b"",
            )
        ]
    )
    transport = UrllibTransport(min_interval=0, retries=1)
    transport._pool = pool
    page = {"charts": {"1404": {"arquivo_zip": "1404.zip", "bsb": True}}}
    with pytest.raises(SourceUnavailableError, match="URL recusada"):
        DhnCatalog(transport, raster_page=page)._health_check()
    assert [call[0] for call in pool.calls] == ["HEAD"]
    assert [call[1] for call in pool.calls] == [RASTER_BASE + "1404.zip"]
    assert [urlsplit(call[1]).hostname for call in pool.calls] == ["assets.marinha.mil.br"]


def test_circuit_breaker_jitter_403_and_keepalive(monkeypatch):
    sleeps = []
    monkeypatch.setattr(time, "sleep", lambda seconds: sleeps.append(seconds))
    monkeypatch.setattr(random, "uniform", lambda low, high: low)

    broken = _Pool([(503, {}, b"")] * 6)
    transport = UrllibTransport(min_interval=0, retries=1, circuit_threshold=5)
    transport._pool = broken
    for _ in range(4):
        assert transport.head(ZIP).status == 503
    with pytest.raises(SourceUnavailableError, match="5 vezes"):
        transport.head(ZIP)
    assert len(broken.calls) == 5
    assert 403 not in _RETRY_STATUS
    assert FORBIDDEN_ATTEMPTS == 1

    forbidden = _Pool([(403, {}, b"")] * 3)
    polite = UrllibTransport(min_interval=0, retries=4, circuit_threshold=10)
    polite._pool = forbidden
    assert polite.head(ZIP).status == 403
    assert len(forbidden.calls) == 1

    slowed = _Pool([(429, {"retry-after": "0"}, b"")])
    adaptive = UrllibTransport(min_interval=0, retries=1, circuit_threshold=10)
    adaptive._pool = slowed
    assert adaptive.head(ZIP).status == 429
    assert adaptive._slowdown >= 1

    monkeypatch.setattr(random, "uniform", lambda low, high: high)
    paced = UrllibTransport(min_interval=1.2, max_interval=2.0, retries=1, circuit_threshold=10)
    paced._pool = _Pool([])
    paced.head(ZIP)
    paced.head(ZIP)
    assert sleeps
    assert sleeps[-1] == pytest.approx(2.0, abs=0.05)
    headers = paced._pool.calls[-1][2]["headers"]
    assert headers["User-Agent"].startswith("cartas-raster/")
    timeout = paced._pool.calls[-1][2]["timeout"]
    assert isinstance(timeout, urllib3.Timeout)
    assert timeout.connect_timeout == paced.connect_timeout
    assert timeout.read_timeout == paced.timeout
    assert paced._pool.calls[-1][2]["redirect"] is False
    assert paced._pool.calls[-1][2]["preload_content"] is False

    conditional = UrllibTransport(min_interval=0, retries=1)
    conditional._pool = _Pool([(304, {}, b"")])
    result = conditional.head(ZIP, etag='"abc"', last_modified="Mon, 02 Dec 2024 13:37:07 GMT")
    assert result.status == 304
    sent = conditional._pool.calls[0][2]["headers"]
    assert sent["If-None-Match"] == '"abc"'
    assert sent["If-Modified-Since"] == "Mon, 02 Dec 2024 13:37:07 GMT"
    assert isinstance(transport._ssl, ssl.SSLContext)


def test_redirect_to_another_host_is_not_followed(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)

    class Pool:
        def __init__(self):
            self.urls = []

        def urlopen(self, method, url, **_kwargs):
            self.urls.append(url)
            if "evil" in url:
                raise AssertionError(url)
            if len(self.urls) == 1:
                return _Response(302, {"location": "https://evil.example/x.zip"}, b"oi", url)
            return _Response(200, {"content-length": "1"}, b"x", url)

    pool = Pool()
    transport = UrllibTransport(min_interval=0, retries=1)
    transport._pool = pool
    with pytest.raises(Exception):
        transport.head("https://assets.marinha.mil.br/chm/a.zip")
    assert pool.urls == ["https://assets.marinha.mil.br/chm/a.zip"]

    class Good:
        def __init__(self):
            self.urls = []

        def urlopen(self, method, url, **_kwargs):
            self.urls.append(url)
            if len(self.urls) == 1:
                return _Response(
                    302,
                    {"location": "https://idem.marinha.mil.br/geonetwork/srv"},
                    b"",
                    url,
                )
            return _Response(204, {}, b"", url)

    good = Good()
    transport._pool = good
    assert transport.head("https://assets.marinha.mil.br/chm/a.zip").status == 204
    assert good.urls[1] == "https://idem.marinha.mil.br/geonetwork/srv"


def test_unavailable_run_exits_3(monkeypatch, tmp_path, capsys):
    class Boom:
        def __init__(self, *_args, **_kwargs):
            return None

        def discover(self, *_args, **_kwargs):
            raise SourceUnavailableError("servidor fora")

    monkeypatch.setattr("cartas_raster.cli.DhnCatalog", Boom)
    code = main(["run", "--mode", "review", "--root", str(tmp_path), "--dry-run"])
    assert code == 3
    assert "INDISPONIBILIDADE" in capsys.readouterr().err


def test_update_workflow_does_not_publish_when_the_update_fails():
    text = (ROOT / ".github" / "workflows" / "update.yml").read_text(encoding="utf-8")
    assert 'cron: "15 0 * * 2"' in text
    assert "21:15" in text
    assert "America/Sao_Paulo" in text
    assert '[ "$code" -eq 0 ] && [ "$RUN_MODE" = "auto" ]' in text
    assert "if: always()" not in text
    assert "steps.outcome.outcome == 'success'" in text
    assert "needs.update.result == 'success' && needs.update.outputs.pages == 'true'" in text
    assert "data/last_checked.txt" in text
