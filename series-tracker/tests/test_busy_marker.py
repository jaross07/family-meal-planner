import asyncio
from pathlib import Path

import pytest

from backend.busy import running_marker


@pytest.mark.asyncio
async def test_marker_kept_fresh_and_removed(tmp_path: Path) -> None:
    db = tmp_path / "tracker.db"
    async with running_marker(db, "catalog-sync", refresh=0.01) as marker:
        assert marker == tmp_path / "catalog-sync.running" and marker.exists()
        first = marker.read_text()
        marker.write_text("old\n")
        await asyncio.sleep(0.05)
        assert marker.read_text() != "old\n" and marker.read_text()[:4] == first[:4]
    assert not marker.exists()


@pytest.mark.asyncio
async def test_marker_removed_when_the_job_fails(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError):
        async with running_marker(tmp_path / "tracker.db", "catalog-sync"):
            raise RuntimeError("boom")
    assert list(tmp_path.glob("*.running")) == []
