import tomllib
from pathlib import Path

import pytest

_ROOT = Path(__file__).parents[2]


@pytest.mark.parametrize("recipe_path", ["Containerfile", "deploy/Containerfile.civic"])
def test_images_use_locked_runtime_dependencies_and_pinned_base_images(recipe_path):
    recipe = (_ROOT / recipe_path).read_text()
    bases = [line for line in recipe.splitlines() if line.startswith("FROM ")]
    assert len(bases) == 2
    assert all("@sha256:" in line for line in bases)
    assert "COPY pyproject.toml uv.lock README.md" in recipe
    assert "uv sync --locked --no-dev --extra ai --extra email --no-editable" in recipe
    assert "pip install" not in recipe
    assert 'ENV PATH="/app/.venv/bin:$PATH"' in recipe
    # The import smoke test has to run in the locked environment, not the base image's Python.
    assert recipe.index("uv sync") < recipe.index("ENV PATH=") < recipe.index("RUN python -c")


def test_both_images_share_their_pinned_bases():
    main, civic = (
        [line for line in (_ROOT / path).read_text().splitlines() if line.startswith("FROM ")]
        for path in ("Containerfile", "deploy/Containerfile.civic"))
    assert main == civic


def test_the_main_image_keeps_the_ca_refresh_and_its_revision():
    recipe = (_ROOT / "Containerfile").read_text()
    assert "--only-upgrade ca-certificates" in recipe
    assert "ENV BEEHIVE_REVISION=$BEEHIVE_REVISION" in recipe


@pytest.mark.parametrize("package, fixed_in", [
    ("urllib3", (2, 8, 0)),  # PYSEC-2026-4175, -4176, -4177
    ("lxml-html-clean", (0, 4, 7)),  # CVE-2026-141555
])
def test_the_lock_holds_no_release_with_a_known_vulnerability(package, fixed_in):
    lock = tomllib.loads((_ROOT / "uv.lock").read_text())
    locked = next(entry["version"] for entry in lock["package"] if entry["name"] == package)
    assert tuple(int(part) for part in locked.split(".")) >= fixed_in


def test_civic_units_run_the_civic_image():
    for unit in ("beehive-civic.container", "beehive-civic-maintenance.container"):
        config = (_ROOT / "deploy" / "quadlet" / unit).read_text()
        assert "Image=localhost/beehive:civic\n" in config
        assert "Image=localhost/beehive:latest\n" not in config
