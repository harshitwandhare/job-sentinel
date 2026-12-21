"""Local state under data/ must never be committable."""

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
GIT = shutil.which("git")

pytestmark = pytest.mark.skipif(
    GIT is None or not (ROOT / ".git").exists(), reason="needs a git checkout"
)


def _ignored(path: str) -> bool:
    assert GIT is not None
    result = subprocess.run(
        [GIT, "check-ignore", "--quiet", "--no-index", path], cwd=ROOT, check=False
    )
    return result.returncode == 0


@pytest.mark.parametrize(
    "path",
    [
        "data/answers.yaml",
        "data/answers.yaml.bak-20260101",
        "data/profile.yaml.old",
        "data/jobs.db-journal",
        "data/browser-profile/Default/Cookies",
        "data/notes.txt",
    ],
)
def test_local_state_is_ignored(path: str) -> None:
    assert _ignored(path)


def test_data_directory_placeholder_stays_tracked() -> None:
    assert not _ignored("data/.gitkeep")
