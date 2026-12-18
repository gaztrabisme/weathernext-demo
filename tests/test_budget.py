import json
from datetime import UTC, datetime

import pytest
import wn_helpers as h


def today():
    return datetime.now(UTC).date().isoformat()


def new(tmp_path, limit=100, name="b.json"):
    from wndemo.budget import DailyBudget

    return DailyBudget(limit=limit, path=tmp_path / name), tmp_path / name


def test_record_persists_date_and_used_as_json(tmp_path):
    b, p = new(tmp_path)
    b.record(60)
    data = json.loads(p.read_text())
    assert data["used"] == pytest.approx(60)
    assert data["date_utc"] == today()


def test_reserve_within_limit_ok_and_exactly_at_limit_ok(tmp_path):
    b, _ = new(tmp_path)
    b.record(60)
    b.reserve(40)  # used + units == limit is allowed (only > raises)


def test_reserve_over_limit_raises(tmp_path):
    b, _ = new(tmp_path)
    b.record(60)
    with pytest.raises(h.sym("BudgetExceeded")):
        b.reserve(40.5)


def test_used_survives_a_new_instance(tmp_path):
    b, _ = new(tmp_path)
    b.record(70)
    b2, _ = new(tmp_path)
    with pytest.raises(h.sym("BudgetExceeded")):
        b2.reserve(31)
    b2.reserve(30)


def test_reset_when_utc_date_changes(tmp_path):
    p = tmp_path / "b.json"
    p.write_text(json.dumps({"date_utc": "2000-01-01", "used": 99}))
    b, _ = new(tmp_path)
    b.reserve(100)  # yesterday's usage no longer counts
    b.record(5)
    data = json.loads(p.read_text())
    assert data["date_utc"] == today()
    assert data["used"] == pytest.approx(5)


def test_same_day_file_is_not_reset(tmp_path):
    p = tmp_path / "b.json"
    p.write_text(json.dumps({"date_utc": today(), "used": 99}))
    b, _ = new(tmp_path)
    with pytest.raises(h.sym("BudgetExceeded")):
        b.reserve(2)


def test_missing_file_starts_at_zero(tmp_path):
    b, _ = new(tmp_path)
    b.reserve(100)
