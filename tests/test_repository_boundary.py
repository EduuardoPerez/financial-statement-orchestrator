import subprocess
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_scaffold_has_no_runtime_integrations() -> None:
    with (ROOT / "pyproject.toml").open("rb") as stream:
        project = tomllib.load(stream)["project"]
    assert project["requires-python"] == ">=3.15"
    assert project["dependencies"] == []


def test_private_inputs_and_outputs_are_ignored() -> None:
    for path in (
        ".local-notes/example",
        "input/statement.pdf",
        "output/report.json",
        "credentials/oauth.json",
        ".env",
        "sample.xlsx",
        "sample.csv",
    ):
        result = subprocess.run(
            ["git", "check-ignore", "-q", path], cwd=ROOT, check=False
        )
        assert result.returncode == 0, path
