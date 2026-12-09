"""Shared fixtures. Offline tests run on a copy of lab/ in a temp dir, so they never touch
the real lab/build/ (or a running lab's deployed.json)."""
from __future__ import annotations

import shutil
from pathlib import Path

import pytest
import yaml

from labctl.topology import Lab

REPO = Path(__file__).resolve().parent.parent


@pytest.fixture
def lab_dir(tmp_path: Path) -> Path:
    """A private copy of lab/topology.yaml + templates + setup/versions.env."""
    (tmp_path / "setup").mkdir()
    shutil.copy(REPO / "setup" / "versions.env", tmp_path / "setup" / "versions.env")
    (tmp_path / "lab").mkdir()
    shutil.copy(REPO / "lab" / "topology.yaml", tmp_path / "lab" / "topology.yaml")
    shutil.copytree(REPO / "lab" / "templates", tmp_path / "lab" / "templates")
    return tmp_path / "lab"


@pytest.fixture
def lab(lab_dir: Path) -> Lab:
    return Lab.load(lab_dir / "topology.yaml")


@pytest.fixture
def topo_dict() -> dict:
    return yaml.safe_load((REPO / "lab" / "topology.yaml").read_text())


@pytest.fixture(scope="session")
def live_lab() -> Lab:
    """The deployed lab, for tests marked `lab` (skipped when nothing is deployed)."""
    lab = Lab.load(REPO / "lab" / "topology.yaml")
    if not lab.is_deployed():
        pytest.skip("no lab deployed (python -m labctl.topology deploy)")
    return lab
