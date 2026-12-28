"""The Overview's hover text: every card has a definition, formula and source."""

from app.services.overview_metric_info import OVERVIEW_METRIC_INFO, OVERVIEW_METRIC_INFO_BY_ID, as_payload


def test_every_metric_states_what_it_is_how_it_is_calculated_and_where_it_comes_from():
    for metric in OVERVIEW_METRIC_INFO:
        assert metric.label.strip(), metric.id
        assert metric.definition.strip(), metric.id
        assert metric.formula.strip(), metric.id
        assert metric.source.strip(), metric.id
        assert metric.window in ("period", "now"), metric.id


def test_metric_ids_are_unique():
    assert len(OVERVIEW_METRIC_INFO_BY_ID) == len(OVERVIEW_METRIC_INFO)


def test_payload_is_keyed_by_id_without_repeating_it():
    payload = as_payload()
    assert set(payload) == set(OVERVIEW_METRIC_INFO_BY_ID)
    assert all("id" not in entry for entry in payload.values())
