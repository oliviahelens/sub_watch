import json
import pathlib
from datetime import datetime

import httpx
import pytest

from app import feed

FIXTURES = pathlib.Path(__file__).parent / "fixtures"
SAVED = {d.id: json.loads((FIXTURES / f"{name}.json").read_text())
         for name, d in (("general", feed.GENERAL), ("insurance", feed.INSURANCE), ("bond", feed.BOND))}
# The day the fixtures were captured.
NOW = datetime(2026, 12, 26, 11, 30, tzinfo=feed.PACIFIC)


def records(dataset, license_number):
    return [r for r in SAVED[dataset.id]["rows"] if r[feed.LIC] == license_number]


class FakeState:
    """Serves the saved responses. `change(dataset_id, is_count, attempt)` may replace one."""

    def __init__(self, change=lambda *a: None):
        self.change, self.calls = change, []

    def __call__(self, request):
        dataset = request.url.path.split("/")[-1].removesuffix(".json")
        saved, is_count = SAVED[dataset], "count" in request.url.params["$select"]
        attempt = self.calls.count((dataset, is_count)) + 1
        self.calls.append((dataset, is_count))
        if (changed := self.change(dataset, is_count, attempt)) is not None:
            return changed
        body = saved["count"] if is_count else [
            r for r in saved["rows"] if f"'{r[feed.LIC]}'" in request.url.params["$where"]]
        return httpx.Response(200, json=body, headers={"last-modified": saved["last_modified"]})


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    monkeypatch.setattr(feed, "RETRY_SECONDS", 0)
