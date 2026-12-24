"""Drives deploy/release.sh against a fake podman that keeps image tags in a JSON file, so tag
moves during promote and prune are checked without touching real images or units."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import textwrap
import tomllib
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[2] / "deploy" / "release.sh"
_IMAGE = "localhost/beehive"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")

_FAKE_PODMAN = textwrap.dedent(
    """
    import json, sys
    state_path = sys.argv[1]
    args = sys.argv[2:]
    with open(state_path) as handle:
        state = json.load(handle)
    tags, images = state["tags"], state["images"]

    def resolve(ref):
        return tags.get(ref) or (ref if ref in images else None)

    def save():
        with open(state_path, "w") as handle:
            json.dump(state, handle)

    if args[0] == "build":
        state.setdefault("builds", []).append(args[1:])
        save()
    elif args[0] == "run":
        if "--mode" in args:  # the migration
            sys.exit(0)
        code = args[-1]
        known, compatible = state["schemas"].get(resolve(args[2]), (None, None))
        value = compatible if "COMPATIBLE" in code else known
        if value is None:
            sys.exit(1)
        print(value)
    elif args[:2] == ["image", "exists"]:
        sys.exit(0 if resolve(args[2]) else 1)
    elif args[:2] == ["image", "inspect"]:
        image_id = resolve(args[2])
        if image_id is None:
            sys.exit(125)
        if args[3:] == ["--format", "{{.Id}}"]:
            print(image_id)
        elif args[3:] == ["--format", "{{len .RepoTags}}"]:
            print(sum(value == image_id for value in tags.values()))
        else:
            sys.exit(f"unexpected inspect format: {args}")
    elif args[0] == "tag":
        tags[args[2]] = resolve(args[1])
        save()
    elif args[0] == "untag":
        image_id = resolve(args[1])
        if image_id is None:
            sys.exit(125)
        refs = args[2:] or [ref for ref, value in tags.items() if value == image_id]
        for ref in refs:
            if tags.get(ref) != image_id:
                sys.exit(125)
            del tags[ref]
        save()
    elif args[0] == "images":
        for ref, image_id in sorted(tags.items()):
            if ref.startswith(args[1] + ":"):
                print(f"{ref} sha256:{image_id}")
    elif args[:2] == ["image", "rm"]:
        image_id = resolve(args[2])
        if image_id is None:
            sys.exit(125)
        refs = [ref for ref, value in tags.items() if value == image_id]
        if len(refs) > 1:
            sys.exit(2)
        for ref in refs:
            del tags[ref]
        images.remove(image_id)
        save()
    else:
        sys.exit(f"unexpected podman call: {args}")
    """
)


@pytest.fixture
def harness(tmp_path):
    state = tmp_path / "podman.json"
    fake = tmp_path / "fake_podman.py"
    fake.write_text(_FAKE_PODMAN)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    podman = bin_dir / "podman"
    podman.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{fake}" "{state}" "$@"\n')
    calls = tmp_path / "systemctl.log"
    systemctl = bin_dir / "systemctl"
    systemctl.write_text(f'#!/bin/sh\necho "$@" >> "{calls}"\n')
    curl = bin_dir / "curl"
    curl.write_text("#!/bin/sh\nexit 0\n")
    for tool in (podman, systemctl, curl):
        tool.chmod(0o755)

    quadlets = tmp_path / "quadlets"

    def setup(tags: dict[str, str], *, civic: str | None = None, schemas=None) -> None:
        """`civic` is the Image= of the installed Civic units; `schemas` maps an image id to its
        schema version and its oldest compatible one."""
        if civic is not None:
            quadlets.mkdir()
            for unit in ("beehive-civic", "beehive-civic-maintenance"):
                (quadlets / f"{unit}.container").write_text(f"[Container]\nImage={civic}\n")
        state.write_text(json.dumps({
            "schemas": schemas or {},
            "tags": {f"{_IMAGE}:{tag}": image_id for tag, image_id in tags.items()},
            "images": sorted(set(tags.values()) | {"orphan"}),
        }))

    def run(*args: str) -> subprocess.CompletedProcess:
        env = {
            **os.environ,
            # Fakes first on PATH too, so even a direct `podman` call can never reach the host.
            "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
            "BEEHIVE_PODMAN": str(podman),
            "BEEHIVE_SYSTEMCTL": str(systemctl),
            "BEEHIVE_CURL": str(curl),
            "BEEHIVE_SETTLE_SECONDS": "0",
            "BEEHIVE_QUADLET_DIR": str(quadlets),
        }
        return subprocess.run(
            ["bash", str(_SCRIPT), *args], env=env, capture_output=True, text=True,
            check=False)

    def tags() -> dict[str, str]:
        stored = json.loads(state.read_text())["tags"]
        return {ref.split(":", 1)[1]: image_id for ref, image_id in stored.items()}

    def images() -> list[str]:
        return json.loads(state.read_text())["images"]

    return setup, run, tags, images, calls


@pytest.mark.parametrize("civic", [None, f"{_IMAGE}:civic", f"{_IMAGE}:own-7"])
def test_build_tags_the_package_version_and_keeps_commit_provenance(harness, civic):
    setup, run, _, _, calls = harness
    setup({}, civic=civic)
    revision = "abc1234" + "0" * 33
    git = calls.parent / "bin" / "git"
    git.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "-C" ]; then shift 2; fi\n'
        'case "$*" in\n'
        '  "status --porcelain") exit 0;;\n'
        '  "tag --list v*") exit 0;;\n'
        f'  "rev-parse HEAD") echo "{revision}";;\n'
        f'  "rev-parse --short=7 HEAD") echo "{revision[:7]}";;\n'
        "  *) exit 1;;\n"
        "esac\n"
    )
    git.chmod(0o755)

    result = run("build")

    assert result.returncode == 0, result.stderr
    version = tomllib.loads((_SCRIPT.parent.parent / "pyproject.toml").read_text())["project"]["version"]
    assert result.stdout.strip() == version
    args, *civic_builds = json.loads((calls.parent / "podman.json").read_text())["builds"]
    assert args[args.index("--build-arg") + 1] == f"BEEHIVE_REVISION={revision}"
    assert args[args.index("--label") + 1] == f"org.opencontainers.image.revision={revision}"
    assert f"org.opencontainers.image.version={version}" in args
    assert f"{_IMAGE}:{version}" in args
    assert f"{_IMAGE}:{revision[:7]}" in args

    assert len(civic_builds) == (0 if civic is None else 1)
    for build in civic_builds:
        assert build[build.index("-f") + 1] == "deploy/Containerfile.civic"
        assert f"{_IMAGE}:civic-{version}" in build
        assert f"{_IMAGE}:civic-{revision[:7]}" in build
        assert f"org.opencontainers.image.revision={revision}" in build


def test_promote_keeps_the_previous_image_as_rollback(harness):
    setup, run, tags, _, calls = harness
    setup({"latest": "aaa", "abc1234": "bbb"})

    result = run("promote", "abc1234")

    assert result.returncode == 0, result.stderr
    assert tags() == {"latest": "bbb", "rollback": "aaa", "abc1234": "bbb", "good": "bbb"}
    log = calls.read_text()
    assert "restart beehive-research.service beehive-jobs.service beehive-web.service" in log
    assert "is-active --quiet beehive-jobs.service" in log


def test_promote_rollback_swaps_back_to_the_previous_image(harness):
    setup, run, tags, _, _ = harness
    setup({"latest": "bad", "rollback": "good"})

    result = run("promote", "rollback")

    assert result.returncode == 0, result.stderr
    assert tags() == {"latest": "good", "rollback": "bad", "good": "good"}


def test_prune_removes_only_unused_release_images(harness):
    setup, run, tags, images, _ = harness
    setup({
        "latest": "new",
        "rollback": "old",
        "5f324c5": "new",
        "bf4553a": "old",
        "1234567": "stale",
        "1.2.0": "new",
        "1.1.0": "old",
        "1.0.0": "stale",
        "civic-projection": "civic",
    })

    result = run("prune")

    assert result.returncode == 0, result.stderr
    assert "1234567" not in tags()
    assert "1.0.0" not in tags()
    assert {
        "latest", "rollback", "5f324c5", "bf4553a", "1.2.0", "1.1.0", "civic-projection",
    } <= set(tags())
    assert "stale" not in images()
    # Images the script did not untag, including untagged ones from other work, stay put.
    assert {"new", "old", "civic", "orphan"} <= set(images())


def test_prune_preserves_non_release_aliases_of_a_shared_image(harness):
    setup, run, tags, images, _ = harness
    setup({
        "latest": "new",
        "rollback": "old",
        "1234567": "shared",
        "1.0.0": "shared",
        "civic-projection": "shared",
    })

    result = run("prune")

    assert result.returncode == 0, result.stderr
    assert tags() == {"latest": "new", "rollback": "old", "civic-projection": "shared"}
    assert "shared" in images()


def test_promote_fails_when_a_worker_keeps_restarting_on_the_new_image(harness):
    setup, run, tags, _, calls = harness
    setup({"latest": "aaa", "abc1234": "bbb"})
    counter = calls.parent / "restarts"
    counter.write_text("0")
    systemctl = calls.parent / "bin" / "systemctl"
    # Every NRestarts query for the jobs worker reports one more restart than the last.
    systemctl.write_text(
        "#!/bin/sh\n"
        f'echo "$@" >> "{calls}"\n'
        'case "$*" in *"NRestarts"*"beehive-jobs.service"*)\n'
        f'  n=$(cat "{counter}"); echo $((n + 1)) > "{counter}"; echo "$n";;\n'
        "esac\n"
    )

    result = run("promote", "abc1234")

    assert result.returncode != 0
    assert "beehive-jobs.service restarted on the new image" in result.stderr


def test_promote_and_rollback_move_the_civic_image_with_the_rest(harness):
    """Civic shares the database, so an old Civic image stops at the first incompatible schema."""
    setup, run, tags, _, _ = harness
    setup({"latest": "aaa", "civic": "caa", "1.4.0": "bbb", "civic-1.4.0": "cbb"},
          civic=f"{_IMAGE}:civic")

    assert run("promote", "1.4.0").returncode == 0
    assert (tags()["civic"], tags()["civic-rollback"]) == ("cbb", "caa")

    assert run("promote", "rollback").returncode == 0
    assert (tags()["latest"], tags()["civic"], tags()["civic-rollback"]) == ("aaa", "caa", "cbb")


def test_promote_refuses_a_release_without_its_civic_image(harness):
    setup, run, tags, _, _ = harness
    before = {"latest": "aaa", "civic": "caa", "1.4.0": "bbb"}
    setup(before, civic=f"{_IMAGE}:civic")

    result = run("promote", "1.4.0")

    assert result.returncode != 0
    assert "no image localhost/beehive:civic-1.4.0" in result.stderr
    assert tags() == before


def test_a_civic_unit_with_its_own_tag_is_checked_but_never_moved(harness):
    setup, run, tags, _, calls = harness
    before = {"latest": "aaa", "1.4.0": "bbb", "civic-1.4.0": "cbb", "own-7": "old"}
    setup(before, civic=f"{_IMAGE}:own-7",
          schemas={"bbb": (10, 10), "cbb": (10, 10), "old": (8, 1)})

    migrated = run("migrate", "1.4.0")
    assert migrated.returncode == 0, migrated.stderr
    assert "own-7, which cannot open the database" in migrated.stderr
    refused = run("promote", "1.4.0")
    assert refused.returncode != 0
    assert "beehive:civic-1.4.0" in refused.stderr
    assert tags() == before

    # The owner points the units at this release's Civic image; its tag is still theirs to move.
    for unit in (calls.parent / "quadlets").iterdir():
        unit.write_text(f"[Container]\nImage={_IMAGE}:civic-1.4.0\n")
    result = run("promote", "1.4.0")
    assert result.returncode == 0, result.stderr
    assert "civic" not in tags() and tags()["civic-1.4.0"] == "cbb"


def test_an_unusable_civic_image_never_blocks_a_rollback(harness):
    setup, run, tags, _, _ = harness
    setup({"latest": "bad", "rollback": "good", "good": "good"},
          civic=f"{_IMAGE}:own-7", schemas={"good": (10, 10)})  # the units' image is gone

    result = run("promote", "rollback")

    assert result.returncode == 0, result.stderr
    assert tags()["latest"] == "good"
    assert "own-7, which cannot open" in result.stderr


def test_an_image_that_failed_its_checks_never_replaces_the_rollback(harness):
    setup, run, tags, images, calls = harness
    setup({"latest": "good13", "1.3.0": "good13", "1.4.0": "bad14", "1.4.1": "fix"})
    systemctl = calls.parent / "bin" / "systemctl"
    healthy = systemctl.read_text()
    systemctl.write_text('#!/bin/sh\ncase "$*" in *is-active*) exit 1;; esac\n')

    assert run("promote", "1.4.0").returncode != 0
    systemctl.write_text(healthy)
    assert run("promote", "1.4.1").returncode == 0
    assert run("prune").returncode == 0

    assert (tags()["latest"], tags()["rollback"]) == ("fix", "good13")
    assert "good13" in images() and "bad14" not in images()


def test_prune_keeps_every_image_the_civic_units_need(harness):
    setup, run, tags, images, _ = harness
    setup({"latest": "new", "rollback": "old", "civic": "cnew", "civic-rollback": "cold",
           "civic-1.2.0": "cnew", "civic-1.1.0": "cold", "civic-1.0.0": "cstale"},
          civic=f"{_IMAGE}:civic")
    assert run("prune").returncode == 0
    assert "civic-1.0.0" not in tags() and "cstale" not in images()
    assert {"civic-1.2.0", "civic-1.1.0"} <= set(tags())


def test_prune_keeps_a_release_tag_an_installed_civic_unit_names(harness):
    setup, run, tags, images, _ = harness
    setup({"latest": "new", "5f324c5": "pinned", "1.0.0": "stale"}, civic=f"{_IMAGE}:5f324c5")
    assert run("prune").returncode == 0
    assert tags()["5f324c5"] == "pinned" and "stale" not in images()
