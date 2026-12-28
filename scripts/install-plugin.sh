#!/usr/bin/env bash
set -euo pipefail

# Verify a QwenPaw plugin archive and install it into the local QwenPaw runtime.
#
# Usage: install-plugin.sh --archive FILE [--sha256 HEX] [--manifest FILE]
#                            [--sha256sums FILE] [--dry-run]
# Env:   PLUGIN_ARCHIVE, SHA256, MANIFEST, SHA256SUMS, DRY_RUN=1, QWENPAW_BIN
#
# A checksum source is required: SHA256, MANIFEST/SHA256SUMS, or a sibling
# native-artifacts.json/sha256sums.txt. A mismatch stops before anything is
# installed. Zip artifacts are unpacked first because the QwenPaw installer
# expects a plugin directory; nested and root plugin.json layouts are both
# accepted. Local tarballs are rejected because the QwenPaw CLI cannot install
# them. Installation is delegated to `qwenpaw plugin install --force <dir>`,
# which hot-loads when QwenPaw is running. --dry-run prints the plan without
# invoking qwenpaw.

ARCHIVE="${PLUGIN_ARCHIVE:-}"
SHA256="${SHA256:-}"
MANIFEST="${MANIFEST:-}"
SUMS="${SHA256SUMS:-}"
DRY_RUN="${DRY_RUN:-0}"
QWENPAW_BIN="${QWENPAW_BIN:-qwenpaw}"

usage() {
  cat <<'EOF'
Usage: install-plugin.sh --archive FILE [--sha256 HEX] [--manifest FILE] [--sha256sums FILE] [--dry-run]

Environment: PLUGIN_ARCHIVE, SHA256, MANIFEST, SHA256SUMS, DRY_RUN=1, QWENPAW_BIN

Verifies the archive checksum (SHA256, a manifest, a sha256sums file, or a
sibling native-artifacts.json/sha256sums.txt), unpacks a QwenPaw plugin ZIP
with path-traversal protection, and runs `qwenpaw plugin install --force
<plugin-dir>`.
EOF
}

fail() {
  echo "ERROR: $*" >&2
  exit 1
}

while [ $# -gt 0 ]; do
  case "$1" in
    --archive)
      ARCHIVE="${2:-}"
      [ -n "$ARCHIVE" ] || { echo "ERROR: --archive requires a value" >&2; exit 2; }
      shift 2
      ;;
    --sha256)
      SHA256="${2:-}"
      [ -n "$SHA256" ] || { echo "ERROR: --sha256 requires a value" >&2; exit 2; }
      shift 2
      ;;
    --manifest)
      MANIFEST="${2:-}"
      [ -n "$MANIFEST" ] || { echo "ERROR: --manifest requires a value" >&2; exit 2; }
      shift 2
      ;;
    --sha256sums)
      SUMS="${2:-}"
      [ -n "$SUMS" ] || { echo "ERROR: --sha256sums requires a value" >&2; exit 2; }
      shift 2
      ;;
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "ERROR: unknown argument: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

[ -n "$ARCHIVE" ] || fail "--archive is required (or set PLUGIN_ARCHIVE)"
[ -f "$ARCHIVE" ] || fail "plugin archive not found: $ARCHIVE"
command -v python3 >/dev/null 2>&1 || fail "python3 is required to verify and extract a plugin archive"

# Resolve an absolute path so the checksum, extraction and QwenPaw CLI all see
# the same file regardless of the caller's working directory.
ARCHIVE="$(python3 - "$ARCHIVE" <<'PY'
import sys
from pathlib import Path
print(Path(sys.argv[1]).resolve())
PY
)"

case "$(printf '%s' "$DRY_RUN" | tr '[:upper:]' '[:lower:]')" in
  1|true|yes|on) dry_run=1 ;;
  *) dry_run=0 ;;
esac

lookup_checksum() {
  # $1: manifest|sums, $2: file, $3: 1 to fail when not listed, 0 to stay quiet.
  python3 - "$1" "$2" "$(basename "$ARCHIVE")" "$3" <<'PY'
import json
import sys

kind, path, name, required = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4] == "1"
value = ""
try:
    if kind == "manifest":
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
        artifacts = data.get("artifacts", []) if isinstance(data, dict) else []
        for artifact in artifacts:
            if isinstance(artifact, dict) and artifact.get("name") == name:
                value = str(artifact.get("sha256", ""))
                break
    else:
        with open(path, encoding="utf-8") as handle:
            for line in handle:
                parts = line.split()
                if len(parts) >= 2 and parts[1] == name:
                    value = parts[0]
                    break
except Exception as exc:
    if required:
        raise SystemExit(f"ERROR: cannot read {kind} file {path}: {exc}")
    raise SystemExit(0)
if not value:
    if required:
        raise SystemExit(f"ERROR: artifact not listed in {kind} {path}: {name}")
    raise SystemExit(0)
print(value)
PY
}

if [ -z "$SHA256" ]; then
  if [ -n "$MANIFEST" ]; then
    [ -f "$MANIFEST" ] || fail "manifest not found: $MANIFEST"
    SHA256="$(lookup_checksum manifest "$MANIFEST" 1)"
  elif [ -n "$SUMS" ]; then
    [ -f "$SUMS" ] || fail "sha256sums not found: $SUMS"
    SHA256="$(lookup_checksum sums "$SUMS" 1)"
  else
    archive_dir="$(dirname "$ARCHIVE")"
    if [ -f "$archive_dir/native-artifacts.json" ]; then
      SHA256="$(lookup_checksum manifest "$archive_dir/native-artifacts.json" 0 || true)"
    fi
    if [ -z "$SHA256" ] && [ -f "$archive_dir/sha256sums.txt" ]; then
      SHA256="$(lookup_checksum sums "$archive_dir/sha256sums.txt" 0 || true)"
    fi
  fi
fi
[ -n "$SHA256" ] || fail "no checksum source for $(basename "$ARCHIVE"); pass SHA256=<hex> (or MANIFEST=/SHA256SUMS=), or place native-artifacts.json/sha256sums.txt next to the archive"

ACTUAL="$(python3 - "$ARCHIVE" <<'PY'
import hashlib
import sys

digest = hashlib.sha256()
with open(sys.argv[1], "rb") as handle:
    for chunk in iter(lambda: handle.read(1 << 20), b""):
        digest.update(chunk)
print(digest.hexdigest())
PY
)"
EXPECTED="$(printf '%s' "$SHA256" | tr 'A-F' 'a-f')"
if [ "$ACTUAL" != "$EXPECTED" ]; then
  fail "sha256 mismatch for $(basename "$ARCHIVE") (want $SHA256, got $ACTUAL)"
fi

ARCHIVE_LOWER="$(printf '%s' "$ARCHIVE" | tr '[:upper:]' '[:lower:]')"
case "$ARCHIVE_LOWER" in
  *.tar.gz|*.tgz|*.tar|*.tar.bz2|*.tar.xz)
    fail "local tarball install is not supported by the QwenPaw CLI; use the qwenpaw zip"
    ;;
  *.zip)
    ;;
  *)
    fail "unsupported plugin archive: $ARCHIVE (expected a QwenPaw plugin .zip)"
    ;;
esac

if [ "$dry_run" -eq 1 ]; then
  echo "dry-run: verify sha256 ok: $(basename "$ARCHIVE") $ACTUAL"
  echo "dry-run: qwenpaw plugin install --force $ARCHIVE (after extracting the zip to a temporary plugin directory)"
  exit 0
fi

command -v "$QWENPAW_BIN" >/dev/null 2>&1 || fail "qwenpaw command not found: $QWENPAW_BIN"

tmp_dir=""
cleanup() {
  if [ -n "$tmp_dir" ]; then
    rm -rf "$tmp_dir"
  fi
}
trap cleanup EXIT

tmp_dir="$(mktemp -d "${TMPDIR:-/tmp}/qwenpaw-plugin-install.XXXXXX")"
install_source="$(python3 - "$ARCHIVE" "$tmp_dir" <<'PY'
import sys
import zipfile
from pathlib import Path, PurePosixPath

archive = Path(sys.argv[1])
target = Path(sys.argv[2])
target.mkdir(parents=True, exist_ok=True)
target_root = target.resolve()

try:
    with zipfile.ZipFile(archive) as zf:
        for name in zf.namelist():
            if name.startswith("/") or chr(0) in name or any(part == ".." for part in PurePosixPath(name).parts):
                raise SystemExit(f"ERROR: unsafe qwenpaw plugin package path: {name}")
            resolved = (target / name).resolve()
            try:
                resolved.relative_to(target_root)
            except ValueError:
                raise SystemExit(f"ERROR: unsafe qwenpaw plugin package path: {name}")
        zf.extractall(target)
except zipfile.BadZipFile as exc:
    raise SystemExit(f"ERROR: invalid zip archive {archive}: {exc}")

root = target
if (root / "plugin.json").is_file():
    print(root)
else:
    dirs = [path for path in root.iterdir() if path.is_dir()]
    if len(dirs) != 1:
        raise SystemExit("ERROR: zip must contain exactly one plugin directory or plugin.json at root")
    candidate = dirs[0]
    if not (candidate / "plugin.json").is_file():
        raise SystemExit("ERROR: plugin.json not found in the zip top-level directory")
    print(candidate)
PY
)"

echo "installing qwenpaw plugin from: $install_source"
"$QWENPAW_BIN" plugin install --force "$install_source"
echo "ok: installed $ARCHIVE"
