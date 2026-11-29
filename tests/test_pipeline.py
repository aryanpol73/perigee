"""End-to-end tests of the data job with HTTP replaced by a fake."""

from datetime import timedelta

from src.ingest import archive
from src.ingest.download import HttpStatusError, NetworkError, PoliteClient
from src.ingest.sources import SATCAT_URL
from src.main import main
from src.pipeline import rebuild_all, run_data
from src.storage import parquet_store as store
from src.storage.summary import altitude_band_counts, catalog_summary, format_summary
from tests.conftest import NOW, STATIONS_URL, FakeFetcher


def _run(settings, fetcher, now=NOW, fetch=True):
    client = PoliteClient(settings, fetcher=fetcher, sleep=lambda s: None)
    outcomes = run_data(settings, client=client, now=now, fetch=fetch)
    return {o.source: o for o in outcomes}


def _status(outcomes):
    return {name: o.status for name, o in outcomes.items()}


def test_first_run_fetches_validates_and_stores(settings, good_responses):
    outcomes = _run(settings, FakeFetcher(good_responses))
    assert _status(outcomes) == {"gp": "fetched", "satcat": "fetched", "space_weather": "fetched"}

    summary = catalog_summary(settings.processed_dir)
    assert summary.total_objects == 20
    assert summary.by_regime == {"LEO": 20}
    assert summary.by_group == {"stations": 20}
    assert summary.satcat_rows == 24
    assert summary.space_weather_last_observed == "2021-01-14"
    assert summary.epoch_age_median_h is not None and summary.epoch_age_median_h > 0
    assert "Objects with orbit data: 20" in format_summary(summary)


def test_run_within_interval_makes_no_requests(settings, good_responses):
    fetcher = FakeFetcher(good_responses)
    _run(settings, fetcher)
    outcomes = _run(settings, fetcher, now=NOW + timedelta(hours=1))
    assert len(fetcher.calls) == 3
    assert set(_status(outcomes).values()) == {"cached"}
    assert catalog_summary(settings.processed_dir).snapshots_stored == 1


def test_each_source_follows_its_own_interval(settings, good_responses):
    fetcher = FakeFetcher(good_responses)
    _run(settings, fetcher)
    outcomes = _run(settings, fetcher, now=NOW + timedelta(hours=3))
    assert _status(outcomes) == {"gp": "fetched", "satcat": "cached", "space_weather": "cached"}
    assert catalog_summary(settings.processed_dir).snapshots_stored == 2


def test_bad_download_is_quarantined_not_stored(settings, good_responses):
    fetcher = FakeFetcher(good_responses)
    first = _run(settings, fetcher)["gp"].snapshot_id

    fetcher.responses[STATIONS_URL] = b"<html>Service temporarily unavailable</html>"
    later = NOW + timedelta(hours=3)
    outcome = _run(settings, fetcher, now=later)["gp"]

    assert outcome.status == "rejected"
    assert archive.list_snapshots(settings.raw_dir, "gp") == [first]
    assert archive.list_snapshots(settings.quarantine_dir, "gp") == [archive.snapshot_id_for(later)]
    summary = catalog_summary(settings.processed_dir)
    assert summary.snapshot_id == first  # last good data stays live
    assert summary.total_objects == 20


def test_partial_download_is_rejected_by_count_drop(settings, good_responses, gp_bytes):
    fetcher = FakeFetcher(good_responses)
    _run(settings, fetcher)

    lines = gp_bytes.splitlines(keepends=True)
    fetcher.responses[STATIONS_URL] = b"".join(lines[:12])  # header + 11 objects
    outcome = _run(settings, fetcher, now=NOW + timedelta(hours=3))["gp"]
    assert outcome.status == "rejected"
    assert "fell from 20 to 11" in outcome.detail


def test_rejected_download_still_counts_against_interval(settings, good_responses):
    fetcher = FakeFetcher(good_responses)
    fetcher.responses[STATIONS_URL] = b"garbage"
    _run(settings, fetcher)
    calls = len(fetcher.calls)
    _run(settings, fetcher, now=NOW + timedelta(minutes=30))
    assert len(fetcher.calls) == calls


def test_http_refusal_halts_all_requests(settings, good_responses):
    fetcher = FakeFetcher(good_responses)
    fetcher.responses[SATCAT_URL] = HttpStatusError(SATCAT_URL, 403)
    outcomes = _run(settings, fetcher)

    assert _status(outcomes) == {"satcat": "refused", "space_weather": "skipped", "gp": "skipped"}
    assert fetcher.calls == [SATCAT_URL]
    assert (settings.state_dir / "STOP_CELESTRAK").exists()

    outcomes = _run(settings, fetcher, now=NOW + timedelta(days=1))
    assert outcomes["satcat"].status == "stopped"
    assert fetcher.calls == [SATCAT_URL]


def test_unreachable_celestrak_ends_the_run_without_failing(settings, good_responses):
    # 29 Nov 2026: a runner could not reach CelesTrak at all (timeouts on every source).
    fetcher = FakeFetcher(good_responses)
    fetcher.responses[SATCAT_URL] = NetworkError("timed out")
    outcomes = _run(settings, fetcher)
    assert _status(outcomes) == {"satcat": "unavailable", "space_weather": "skipped", "gp": "skipped"}
    assert fetcher.calls == [SATCAT_URL] * settings.http_max_attempts  # retried, then nothing else
    assert not (settings.state_dir / "STOP_CELESTRAK").exists()


def test_offline_run_makes_no_requests(settings, good_responses):
    fetcher = FakeFetcher(good_responses)
    outcomes = _run(settings, fetcher, fetch=False)
    assert fetcher.calls == []
    assert set(_status(outcomes).values()) == {"skipped"}


def test_rebuild_from_raw_is_idempotent(settings, good_responses):
    _run(settings, FakeFetcher(good_responses))
    _run(settings, FakeFetcher(good_responses), now=NOW + timedelta(hours=3))

    for _ in range(2):
        assert rebuild_all(settings) == 2
    files = list((settings.processed_dir / store.CATALOG).rglob("*.parquet"))
    assert len(files) == 2
    assert store.latest_catalog_count(settings.processed_dir) == 20


def test_processed_tables_can_be_regenerated_from_raw(settings, good_responses):
    import shutil

    _run(settings, FakeFetcher(good_responses))
    shutil.rmtree(settings.processed_dir)
    rebuild_all(settings)
    assert catalog_summary(settings.processed_dir).total_objects == 20


def test_snapshot_records_sgp4_status(settings, good_responses):
    _run(settings, FakeFetcher(good_responses))
    con = store.connect()
    rows = con.execute(
        f"SELECT sgp4_error, count(*) FROM {store.catalog_relation(settings.processed_dir)} GROUP BY 1"
    ).fetchall()
    assert rows == [(0, 20)]
    summary = catalog_summary(settings.processed_dir)
    assert summary.sgp4_failures == {}
    assert "SGP4 at snapshot time: 20 ok, 0 flagged" in format_summary(summary)


def test_altitude_band_totals_equal_catalog_count(settings, good_responses):
    _run(settings, FakeFetcher(good_responses))
    bands = altitude_band_counts(settings.processed_dir, band_km=25, lo_km=0, hi_km=100_000)
    assert bands["objects"].sum() == catalog_summary(settings.processed_dir).total_objects
    assert (bands["band_km"] % 25 == 0).all()
    # The crewed stations (ISS ~413 km, Tiangong ~385 km) and their visiting
    # vehicles account for most of the stations group.
    assert bands.loc[bands["band_km"].between(350, 400), "objects"].sum() >= 10


def test_cli_summary_with_no_data(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("PERIGEE_DATA_DIR", str(tmp_path / "empty"))
    assert main(["summary"]) == 0
    assert "No catalog snapshot stored yet" in capsys.readouterr().out


NOT_UPDATED = "GP data has not updated since your last successful download of GROUP=active at 2026-11-23 14:00:00 UTC."


def test_not_updated_403_skips_gp_without_stopping(settings, good_responses):
    # On a shared IP someone else took this GP update first: no data now, nothing wrong.
    fetcher = FakeFetcher(good_responses)
    fetcher.responses[STATIONS_URL] = HttpStatusError(STATIONS_URL, 403, NOT_UPDATED)
    outcomes = _run(settings, fetcher)
    assert _status(outcomes) == {"satcat": "fetched", "space_weather": "fetched", "gp": "not_updated"}
    assert not (settings.state_dir / "STOP_CELESTRAK").exists()
    assert main(["data", "--offline"]) == 0  # and the job does not fail

    # Asked again only after GP's interval; a success resets the count.
    fetcher.responses[STATIONS_URL] = good_responses[STATIONS_URL]
    fetcher.calls.clear()
    assert _run(settings, fetcher, now=NOW + timedelta(minutes=30))["gp"].status == "cached"
    assert fetcher.calls == []
    assert _run(settings, fetcher, now=NOW + timedelta(hours=2))["gp"].status == "fetched"
    assert "gp" not in (settings.state_dir / "not_updated.json").read_text()


def test_not_updated_three_times_in_a_row_stops_for_a_human(settings, good_responses):
    fetcher = FakeFetcher(good_responses)
    fetcher.responses[STATIONS_URL] = HttpStatusError(STATIONS_URL, 403, NOT_UPDATED)
    for k, expected in enumerate(["not_updated", "not_updated", "refused"]):
        assert _run(settings, fetcher, now=NOW + timedelta(hours=2 * k))["gp"].status == expected
    stop = (settings.state_dir / "STOP_CELESTRAK").read_text()
    assert "3 downloads in a row" in stop and "another IP" in stop
    calls = len(fetcher.calls)
    assert _run(settings, fetcher, now=NOW + timedelta(hours=8))["gp"].status in {"stopped", "skipped"}
    assert len(fetcher.calls) == calls  # nothing more is requested


def test_any_other_403_still_stops_at_once(settings, good_responses):
    fetcher = FakeFetcher(good_responses)
    fetcher.responses[STATIONS_URL] = HttpStatusError(STATIONS_URL, 403, "Access denied: abusive behaviour")
    assert _run(settings, fetcher)["gp"].status == "refused"
    assert (settings.state_dir / "STOP_CELESTRAK").exists()


OUTAGE = "<HTML><HEAD><TITLE>Service Unavailable</TITLE></HEAD><BODY><h2>Service Unavailable</h2></BODY></HTML>"


def _run_at(settings, fetcher, now):
    client = PoliteClient(settings, fetcher=fetcher, sleep=lambda s: None, clock=lambda: now)
    return {o.source: o for o in run_data(settings, client=client, now=now)}


def test_outage_503_cools_down_and_resumes_without_a_human(settings, good_responses):
    # 25 Nov 2026: CelesTrak's server was down for a while (plain IIS 503).
    fetcher = FakeFetcher(good_responses)
    fetcher.responses[SATCAT_URL] = HttpStatusError(SATCAT_URL, 503, OUTAGE)
    outcomes = _run_at(settings, fetcher, NOW)
    assert _status(outcomes) == {"satcat": "unavailable", "space_weather": "skipped", "gp": "skipped"}
    assert fetcher.calls == [SATCAT_URL]  # nothing more after a 503
    assert not (settings.state_dir / "STOP_CELESTRAK").exists()

    # Inside the cool-down: no request at all, and the fetch log is not touched.
    fetcher.calls.clear()
    outcomes = _run_at(settings, fetcher, NOW + timedelta(minutes=30))
    assert fetcher.calls == []
    assert _status(outcomes) == {"satcat": "cached", "space_weather": "skipped", "gp": "skipped"}

    # After it: the server is back. SATCAT's failed attempt still counts against its
    # interval (polite); the sources never asked are fetched now.
    fetcher.responses[SATCAT_URL] = good_responses[SATCAT_URL]
    outcomes = _run_at(settings, fetcher, NOW + timedelta(hours=1, minutes=5))
    assert _status(outcomes) == {"satcat": "cached", "space_weather": "fetched", "gp": "fetched"}
    assert (settings.state_dir / "outage.json").read_text() == "{}"  # count reset (emptied, see OutageLog.clear)


def test_outage_exit_code_is_zero(settings, good_responses, monkeypatch):
    fetcher = FakeFetcher(good_responses)
    fetcher.responses[SATCAT_URL] = HttpStatusError(SATCAT_URL, 503, OUTAGE)
    _run_at(settings, fetcher, NOW)
    # A later run in the cool-down makes no request and does not fail the job.
    import src.main as cli

    monkeypatch.setattr(
        cli,
        "run_data",
        lambda s, fetch: run_data(s, client=PoliteClient(s, fetcher=fetcher, sleep=lambda x: None, clock=lambda: NOW), now=NOW),
    )
    assert main(["data"]) == 0


def test_many_outages_in_a_row_stop_for_a_human(settings, good_responses):
    fetcher = FakeFetcher(good_responses)
    fetcher.responses[STATIONS_URL] = HttpStatusError(STATIONS_URL, 503, OUTAGE)
    statuses = [_run_at(settings, fetcher, NOW + timedelta(hours=2 * k))["gp"].status for k in range(settings.max_outages)]
    assert statuses == ["unavailable"] * (settings.max_outages - 1) + ["refused"]
    stop = (settings.state_dir / "STOP_CELESTRAK").read_text()
    assert f"{settings.max_outages} outages in a row" in stop


def test_unreachable_cools_down_then_resumes_with_the_count_reset(settings, good_responses):
    fetcher = FakeFetcher(good_responses)
    fetcher.responses[SATCAT_URL] = NetworkError("timed out")
    _run_at(settings, fetcher, NOW)
    fetcher.calls.clear()
    assert set(_status(_run_at(settings, fetcher, NOW + timedelta(minutes=30))).values()) <= {"cached", "skipped"}
    assert fetcher.calls == []  # inside the cool-down

    outcomes = _run_at(settings, fetcher, NOW + timedelta(hours=1, minutes=5))
    assert outcomes["space_weather"].status == "fetched" and outcomes["gp"].status == "fetched"
    assert (settings.state_dir / "outage.json").read_text() == "{}"


def test_unreachable_many_runs_in_a_row_fails_the_job_but_writes_no_stop_file(settings, good_responses):
    fetcher = FakeFetcher(good_responses)
    fetcher.responses[STATIONS_URL] = NetworkError("timed out")
    statuses = [
        _run_at(settings, fetcher, NOW + timedelta(hours=2 * k))["gp"].status for k in range(settings.max_outages)
    ]
    assert statuses == ["unavailable"] * (settings.max_outages - 1) + ["network_error"]
    assert not (settings.state_dir / "STOP_CELESTRAK").exists()

    # Reachable again: it resumes by itself.
    fetcher.responses[STATIONS_URL] = good_responses[STATIONS_URL]
    later = NOW + timedelta(hours=2 * settings.max_outages + 1)
    assert _run_at(settings, fetcher, later)["gp"].status == "fetched"


def test_outage_count_reset_survives_the_archive_push(settings, good_responses):
    # push uploads state files but never deletes them: the reset must be a file.
    fetcher = FakeFetcher(good_responses)
    fetcher.responses[SATCAT_URL] = HttpStatusError(SATCAT_URL, 503, OUTAGE)
    _run_at(settings, fetcher, NOW)
    fetcher.responses[SATCAT_URL] = good_responses[SATCAT_URL]
    _run_at(settings, fetcher, NOW + timedelta(hours=13))
    path = settings.state_dir / "outage.json"
    assert path.exists() and path.read_text() == "{}"
