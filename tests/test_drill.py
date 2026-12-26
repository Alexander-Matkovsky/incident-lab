"""One real drill, end to end: a fresh lab, real traffic, a real bad release, a real rollback.

Not part of the default run (`-m "not drill"`): it starts the whole lab and takes about two minutes.
It uses its own ports, state directory and runs directory, so it neither meets a lab that is already
running nor adds a record to the repository's runs/.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from incidentlab.lab import record, runner
from incidentlab.lab.scenarios import BY_ID

DRILL_PORT_BASE = 48200  # clear of the lab's default ports and of the drills' usual ones


@pytest.mark.drill
def test_the_bad_release_drill_is_noticed_and_rolled_back_without_a_person(tmp_path: Path) -> None:
    scenario = BY_ID["bad-release"]
    options = runner.Options(port_base=DRILL_PORT_BASE, runs_dir=tmp_path / "runs", state_root=tmp_path / "state")

    result, path = runner.run(scenario, options)

    failed = [
        f"{check['name']}: {check['observed']} (limit: {check['limit']})"
        for check in result["checks"]
        if not check["passed"]
    ]
    assert result["passed"], "; ".join(failed)
    assert record.load_all(tmp_path / "runs") == {scenario.id: [result]}
    assert path.is_file()
    assert result["durations"]["detect_s"] <= scenario.detect_budget_s
    assert result["durations"]["recover_s"] <= scenario.recover_budget_s
