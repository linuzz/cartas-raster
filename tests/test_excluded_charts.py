"""Charts on data/excluded_charts.json stay out of every stage of a run."""

import json
from datetime import datetime, timezone
from pathlib import Path

from cartas_raster.catalog import render_catalog
from cartas_raster.cli import _write_step_summary, extend_with_paper_catalogue
from cartas_raster.dhn import DhnCatalog
from cartas_raster.edition import assert_orphan_cleanup_allowed
from cartas_raster.http_client import GetResult, HeadResult
from cartas_raster.paper_catalogue import PaperCatalogue, PaperHint
from cartas_raster.store import drop_excluded_charts, load_excluded

ROOT = Path(__file__).resolve().parents[1]
EXCLUDED_IDS = ("806", "1513", "1515", "1001")
REPLACEMENTS = {"806": "820", "1513": "1542", "1515": "1545", "1001": "1011"}


def _record(title, uuid):
    return {
        "title": title,
        "format": ["KAP/BSB"],
        "status": "completed",
        "link": [],
        "geonet:info": {"uuid": uuid, "changeDate": "2026-06-01T00:00:00"},
    }


def _zip_head():
    return HeadResult(
        200,
        {
            "content-type": "application/zip",
            "content-length": "100",
            "last-modified": "Fri, 21 Mar 2025 12:00:00 GMT",
        },
        "",
    )


def test_index_skips_an_excluded_chart_and_keeps_its_replacement(monkeypatch):
    monkeypatch.setattr("cartas_raster.dhn.MIN_INDEX_COUNT", 1)
    monkeypatch.setattr("cartas_raster.dhn.MIN_RESOLVED_RATIO", 0.5)
    monkeypatch.setattr("cartas_raster.dhn.PAGE_SIZE", 10)
    items = [
        _record("Carta Nautica Raster 1:50.000 – Proximidades do Porto de Cabedelo – Carta 806", "old"),
        _record("Carta Nautica Raster 1:50.000 – Proximidades do Porto de Cabedelo – Carta 820", "new"),
    ]
    payload = json.dumps({"summary": {"@count": "2"}, "metadata": items}).encode()

    class Transport:
        def __init__(self):
            self.heads = []

        def get(self, url, **_kwargs):
            return GetResult(200, {}, payload, url)

        def head(self, url, **_kwargs):
            self.heads.append(url.rsplit("/", 1)[-1])
            if url.endswith("/820.zip"):
                return _zip_head()
            return HeadResult(404, {}, url)

    transport = Transport()
    discovery = DhnCatalog(transport).discover(set(EXCLUDED_IDS))
    assert [group.record.chart_id for group in discovery.charts] == ["820"]
    assert all(item.chart_id != "806" for item in discovery.unresolved)
    assert not any(name.startswith("806") for name in transport.heads)


def test_paper_catalogue_does_not_probe_an_excluded_number():
    class Transport:
        def __init__(self):
            self.heads = []

        def head(self, url):
            self.heads.append(url.rsplit("/", 1)[-1])
            if url.endswith("/1624.zip"):
                return HeadResult(
                    200,
                    {"content-type": "application/zip", "content-length": "10", "last-modified": "Fri, 21 Mar 2025 12:00:00 GMT"},
                    url,
                )
            return HeadResult(404, {}, url)

        def get(self, url):
            raise AssertionError(url)

    from cartas_raster.dhn import Discovery

    transport = Transport()
    discovery = Discovery(charts=[], unresolved=[], index_count=1)
    hints = {
        "1513": PaperHint(2009, "Terminais da Baía de Guanabara", "1:15000"),
        "1624": PaperHint(2020, "Terminal Marítimo da Ilha Guaíba", "1:22000"),
    }
    found, missing = extend_with_paper_catalogue(
        DhnCatalog(transport),
        discovery,
        PaperCatalogue(hints, None),
        {"1513"},
    )
    assert found == ["1624"]
    assert missing == []
    assert discovery.unresolved == []
    assert not any(name.startswith("1513") for name in transport.heads)


def test_carry_over_drops_only_excluded_charts_and_does_not_warn(capsys, tmp_path, monkeypatch):
    manifest = {
        "charts": {
            "806": {"zip_filename": "BR_806.zip", "title": "Proximidades do Porto de Cabedelo"},
            "999": {"zip_filename": "BR_999.zip", "title": "Continua publicada"},
        }
    }
    excluded = {
        "806": {
            "reason": "Substituída pela DHN pela carta 820 (Proximidades do Porto de Cabedelo).",
            "replaced_by": "820",
        }
    }
    removed = drop_excluded_charts(manifest, excluded)
    assert removed == ["806"]
    assert set(manifest["charts"]) == {"999"}
    indexed: set[str] = set()
    excluded_ids = set(excluded)
    absent = sorted(
        chart_id
        for chart_id in manifest["charts"]
        if chart_id not in indexed and chart_id not in excluded_ids
    )
    assert absent == ["999"]
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    _write_step_summary([], None, 0, False, absent=absent)
    text = summary.read_text(encoding="utf-8")
    assert "999" in text
    assert "Possível cancelamento" in text
    assert "806" not in text
    captured = capsys.readouterr().out
    assert "806" in captured
    assert "820" in captured


def test_catalog_xml_omits_excluded_charts_and_keeps_replacements():
    document = (ROOT / "docs" / "BR_RNCProdCat.xml").read_text(encoding="utf-8")
    manifest = json.loads((ROOT / "data" / "manifest.json").read_text(encoding="utf-8"))
    for chart_id, replacement in REPLACEMENTS.items():
        assert f"<number>{chart_id}</number>" not in document
        assert chart_id not in manifest["charts"]
        assert f"<number>{replacement}</number>" in document
        assert replacement in manifest["charts"]
    entry = {
        "chart_id": "820",
        "title": "Proximidades do Porto de Cabedelo (1:50000)",
        "source_edition": 1,
        "raster_edition": 1,
        "source_date": "06/22/2022",
        "zip_datetime": "2026-01-01T00:00:00Z",
        "zip_size": 10,
        "target_filename": "820.zip",
    }
    xml = render_catalog([entry], generated_at=datetime.now(timezone.utc), repository="linuzz/cartas-raster")
    assert "<number>820</number>" in xml
    assert "BR_820.zip" in xml
    assert "<number>806</number>" not in xml
    assert "assets.marinha.mil.br" not in xml


def test_cleanup_allows_the_three_release_assets():
    kept = {str(index): {"zip_filename": f"BR_{index}.zip"} for index in range(1, 417)}
    release = [entry["zip_filename"] for entry in kept.values()] + [
        "BR_806.zip",
        "BR_1513.zip",
        "BR_1515.zip",
    ]
    removed = assert_orphan_cleanup_allowed(
        kept,
        release,
        previous_chart_count=419,
        max_deletions=25,
        max_deletion_ratio=0.10,
        min_retain_ratio=0.90,
    )
    assert removed == ["BR_1513.zip", "BR_1515.zip", "BR_806.zip"]
    # cleanup-assets calls delete-orphans without the previous count.
    removed = assert_orphan_cleanup_allowed(
        kept,
        release,
        max_deletions=25,
        max_deletion_ratio=0.10,
        min_retain_ratio=0.90,
    )
    assert removed == ["BR_1513.zip", "BR_1515.zip", "BR_806.zip"]


def test_cleanup_allows_the_replaced_1001_asset():
    kept = {str(index): {"zip_filename": f"BR_{index}.zip"} for index in range(1, 417)}
    release = [entry["zip_filename"] for entry in kept.values()] + ["BR_1001.zip"]
    removed = assert_orphan_cleanup_allowed(
        kept,
        release,
        previous_chart_count=417,
        max_deletions=25,
        max_deletion_ratio=0.10,
        min_retain_ratio=0.90,
    )
    assert removed == ["BR_1001.zip"]
    removed = assert_orphan_cleanup_allowed(
        kept,
        release,
        max_deletions=25,
        max_deletion_ratio=0.10,
        min_retain_ratio=0.90,
    )
    assert removed == ["BR_1001.zip"]


def test_committed_exclusion_list_names_the_replacements():
    excluded = load_excluded(ROOT)
    assert set(excluded) == set(EXCLUDED_IDS)
    for chart_id, replacement in REPLACEMENTS.items():
        assert excluded[chart_id]["replaced_by"] == replacement
        assert replacement in excluded[chart_id]["reason"]
    cache = json.loads((ROOT / "data" / "variant_cache.json").read_text(encoding="utf-8"))
    unresolved = json.loads((ROOT / "data" / "unresolved.json").read_text(encoding="utf-8"))
    for chart_id in EXCLUDED_IDS:
        assert chart_id not in cache["charts"]
        assert all(item.get("chart_id") != chart_id for item in unresolved["charts"])
