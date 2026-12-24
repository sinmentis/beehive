#!/usr/bin/env bash
# Release Beehive from a clean commit, in the order the schema versioning needs:
#
#   deploy/release.sh version          check and print the numeric package version
#   deploy/release.sh build            build numeric and SHA image tags from a clean commit
#   deploy/release.sh migrate <tag>    back up, then run that image's `--mode migrate` once
#   deploy/release.sh promote <tag>    keep the old image as :rollback, point :latest at <tag>,
#                                      restart the always-on units, wait for /readyz, and check
#                                      that every unit stays up. An image that failed these checks
#                                      never becomes :rollback
#   deploy/release.sh prune            drop release images that no tag or unit above still needs
#
# Civic (ADR-0013) runs its own image but shares the database, so it must move with the rest. When
# its units are installed, `build` also builds civic-<tag> and `promote` moves :civic to it, with
# :civic-rollback as its counterpart. Units that name a tag of their own are never touched:
# `migrate` and `promote` only check that their image can still open the database.
#
# Every unit is always on (the web app and two workers, ADR-0012), so promote restarts them all.
# Roll back with `deploy/release.sh promote rollback`, which swaps :latest and :rollback. That
# works across additive migrations because older code accepts a newer, compatible schema (see
# src/beehive/db/connection.py). Rolling back past a release that changed the unit files also
# needs the old unit files; deploy/README.md says how.
#
# Override via env: BEEHIVE_IMAGE, BEEHIVE_VOLUME, BEEHIVE_READYZ_URL, BEEHIVE_SKIP_BACKUP=1,
# BEEHIVE_SETTLE_SECONDS, BEEHIVE_QUADLET_DIR. BEEHIVE_PODMAN, BEEHIVE_SYSTEMCTL and BEEHIVE_CURL exist for the test
# harness only.
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
IMAGE="${BEEHIVE_IMAGE:-localhost/beehive}"
VOLUME="${BEEHIVE_VOLUME:-beehive-data}"
READYZ_URL="${BEEHIVE_READYZ_URL:-http://127.0.0.1:8095/readyz}"
PODMAN="${BEEHIVE_PODMAN:-podman}"
SYSTEMCTL="${BEEHIVE_SYSTEMCTL:-systemctl}"
CURL="${BEEHIVE_CURL:-curl}"
ALWAYS_ON_UNITS=(beehive-research.service beehive-jobs.service beehive-web.service)
SETTLE_SECONDS="${BEEHIVE_SETTLE_SECONDS:-10}"
QUADLET_DIR="${BEEHIVE_QUADLET_DIR:-${XDG_CONFIG_HOME:-$HOME/.config}/containers/systemd}"
RELEASE_TAG='([0-9a-f]{7}|[0-9]+\.[0-9]+\.[0-9]+)'

die() {
  echo "release: $*" >&2
  exit 1
}

image_id() {
  "$PODMAN" image inspect "$1" --format '{{.Id}}'
}

require_tag() {
  [[ -n "${1:-}" ]] || die "missing image tag"
  "$PODMAN" image exists "$IMAGE:$1" || die "no image $IMAGE:$1"
}

# The images the installed Civic units run, one per line; nothing when Civic is not installed.
civic_unit_images() {
  cat "$QUADLET_DIR"/beehive-civic*.container 2>/dev/null | sed -n 's/^Image=//p' | sort -u
}

civic_follows_releases() {
  civic_unit_images | grep -xF "$IMAGE:civic" >/dev/null
}

schema_constant() {
  "$PODMAN" run --rm "$1" -c "from beehive.db import connection; print(connection.$2)" \
    2>/dev/null </dev/null
}

# Units with a tag of their own keep it, so nothing here can move them forward. Code older than the
# oldest version the database accepts refuses to start, and only the journal would show it.
outdated_civic_images() {
  local image needed known
  needed="$(schema_constant "$IMAGE:$1" COMPATIBLE_SCHEMA_VERSION || true)"
  [[ -n "$needed" ]] || return 0
  while read -r image; do
    [[ -n "$image" && "$image" != "$IMAGE:civic" ]] || continue
    known="$(schema_constant "$image" SCHEMA_VERSION || true)"
    [[ -n "$known" ]] && (( known >= needed )) && continue
    echo "$image"
  done < <(civic_unit_images)
}

civic_advice() {
  echo "the installed Civic units run $1, which cannot open the database of $IMAGE:$2;" \
    "set Image= in both to a Civic image of this release ('build' makes $IMAGE:civic-$2)" \
    "and run 'systemctl --user daemon-reload'"
}

cmd_version() {
  python3 "$REPO/scripts/release_version.py"
}

cmd_build() {
  cd "$REPO"
  [[ -z "$(git status --porcelain)" ]] || die "working tree is dirty; release only committed code"
  local sha short version
  sha="$(git rev-parse HEAD)"
  short="$(git rev-parse --short=7 HEAD)"
  version="$(cmd_version)"
  "$PODMAN" build --build-arg "BEEHIVE_REVISION=$sha" \
    --label "org.opencontainers.image.revision=$sha" \
    --label "org.opencontainers.image.version=$version" \
    -t "$IMAGE:$version" -t "$IMAGE:$short" \
    -f Containerfile . >&2
  if [[ -n "$(civic_unit_images)" ]]; then
    "$PODMAN" build \
      --label "org.opencontainers.image.revision=$sha" \
      --label "org.opencontainers.image.version=$version" \
      -t "$IMAGE:civic-$version" -t "$IMAGE:civic-$short" \
      -f deploy/Containerfile.civic . >&2
  fi
  echo "$version"
}

cmd_migrate() {
  require_tag "${1:-}"
  if [[ "${BEEHIVE_SKIP_BACKUP:-0}" != "1" ]]; then
    "$SYSTEMCTL" --user start beehive-backup.service
  fi
  # No --log-driver passthrough here: Podman refuses it on a terminal, and this runs from one.
  "$PODMAN" run --rm -v "$VOLUME:/data" --env DB_PATH=/data/beehive.db \
    "$IMAGE:$1" -m scripts.run_collector --mode migrate
  local outdated
  outdated="$(outdated_civic_images "$1")"
  [[ -z "$outdated" ]] \
    || echo "release: before promoting: $(civic_advice "${outdated//$'\n'/ and }" "$1")" >&2
}

# /readyz only proves the web app. The workers serve no port, so a worker crash-looping on the new
# image would pass unnoticed: each unit must still be active, with no new restarts, a little later.
check_units_stay_up() {
  local unit restarts=()
  for unit in "${ALWAYS_ON_UNITS[@]}"; do
    restarts+=("$("$SYSTEMCTL" --user show -p NRestarts --value "$unit")")
  done
  sleep "$SETTLE_SECONDS"
  local i=0
  for unit in "${ALWAYS_ON_UNITS[@]}"; do
    "$SYSTEMCTL" --user is-active --quiet "$unit" \
      || die "$unit is not running on the new image; roll back with: $0 promote rollback"
    [[ "$("$SYSTEMCTL" --user show -p NRestarts --value "$unit")" == "${restarts[$i]}" ]] \
      || die "$unit restarted on the new image; roll back with: $0 promote rollback"
    i=$((i + 1))
  done
}

cmd_promote() {
  require_tag "${1:-}"
  local current target good keep_current=1 civic_current='' civic_target='' outdated
  # Resolve every target before moving any tag, so `promote rollback` really swaps the two images
  # instead of re-promoting :latest after :rollback has been pointed at it.
  target="$(image_id "$IMAGE:$1")"
  current="$(image_id "$IMAGE:latest" 2>/dev/null || true)"
  outdated="$(outdated_civic_images "$1")"
  if [[ -n "$outdated" ]]; then
    # A rollback is the way out of a broken release, so a Civic problem must not stand in its way.
    [[ "$1" == rollback ]] || die "$(civic_advice "${outdated//$'\n'/ and }" "$1")"
    echo "release: the installed Civic units run ${outdated//$'\n'/ and }, which cannot open the" \
      "database; rolling back anyway" >&2
  fi
  if civic_follows_releases; then
    if "$PODMAN" image exists "$IMAGE:civic-$1"; then
      civic_target="$(image_id "$IMAGE:civic-$1")"
      civic_current="$(image_id "$IMAGE:civic" 2>/dev/null || true)"
    elif [[ "$1" == rollback ]]; then
      echo "release: no $IMAGE:civic-rollback, so Civic keeps its image" >&2
    else
      die "no image $IMAGE:civic-$1 for the installed Civic units; build it with: $0 build"
    fi
  fi
  # :good marks the last image that passed the checks below. An image that did not is not worth
  # rolling back to, so it must not push the last good one out of :rollback. The first promote
  # finds no mark and takes the running image as good.
  good="$(image_id "$IMAGE:good" 2>/dev/null || true)"
  if [[ -z "$good" && -n "$current" ]]; then
    "$PODMAN" tag "$current" "$IMAGE:good"
  elif [[ "$good" != "$current" ]]; then
    keep_current=0
  fi
  if [[ -n "$current" && "$current" != "$target" && "$keep_current" == 1 ]]; then
    "$PODMAN" tag "$current" "$IMAGE:rollback"
  fi
  if [[ -n "$civic_current" && "$civic_current" != "$civic_target" && "$keep_current" == 1 ]]; then
    "$PODMAN" tag "$civic_current" "$IMAGE:civic-rollback"
  fi
  "$PODMAN" tag "$target" "$IMAGE:latest"
  # The Civic units are oneshots, so the next timer tick starts the new image by itself.
  [[ -z "$civic_target" ]] || "$PODMAN" tag "$civic_target" "$IMAGE:civic"
  "$SYSTEMCTL" --user restart "${ALWAYS_ON_UNITS[@]}"
  for _ in $(seq 1 60); do
    if "$CURL" -fsS "$READYZ_URL" >/dev/null 2>&1; then
      check_units_stay_up
      "$PODMAN" tag "$target" "$IMAGE:good"
      echo "release: $IMAGE:$1 is live and ready"
      return 0
    fi
    sleep 1
  done
  die "$READYZ_URL did not become ready; roll back with: $0 promote rollback"
}

cmd_prune() {
  local keep=() removed=() ref id tag_count
  while read -r ref; do
    if "$PODMAN" image exists "$ref"; then
      keep+=("$(image_id "$ref")")
    fi
  done < <(printf "$IMAGE:%s\n" latest rollback good civic civic-rollback; civic_unit_images)
  while read -r ref id; do
    [[ "${ref##*:}" =~ ^(civic-)?$RELEASE_TAG$ ]] || continue
    [[ " ${keep[*]} " == *" $id "* ]] && continue
    "$PODMAN" untag "$id" "$ref"
    removed+=("$id")
  done < <("$PODMAN" images "$IMAGE" --format '{{.Repository}}:{{.Tag}} {{.ID}}' --no-trunc \
    | sed 's/ sha256:/ /')
  # Delete only the Beehive images just untagged, and only once no other tag or container still
  # uses them. A host-wide `podman image prune` would also reach other projects' images.
  for id in "${removed[@]}"; do
    tag_count="$("$PODMAN" image inspect "$id" --format '{{len .RepoTags}}' 2>/dev/null)" || continue
    [[ "$tag_count" == "0" ]] || continue
    "$PODMAN" image rm "$id" >/dev/null 2>&1 || true
  done
}

case "${1:-}" in
  version) cmd_version ;;
  build) cmd_build ;;
  migrate) cmd_migrate "${2:-}" ;;
  promote) cmd_promote "${2:-}" ;;
  prune) cmd_prune ;;
  *) die "usage: $0 version | build | migrate <tag> | promote <tag> | prune" ;;
esac
