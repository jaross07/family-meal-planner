#!/usr/bin/env bash
# Get audiobooks back out of the B2 backup (docs/AUDIOBOOK_BACKUP.md).
# Run from the VM, as ubuntu. Reads the same settings as the nightly backup.
#
#   audiobook-restore.sh list [FOLDER]               what is in the backup (FOLDER e.g. "Brandon Sanderson")
#   audiobook-restore.sh deleted [SINCE]             files backed up at SINCE (default 30 days ago) but gone now
#   audiobook-restore.sh to-seedbox FOLDER|all       copy back to ~/media/Audiobooks on the seedbox
#   audiobook-restore.sh to-dir FOLDER|all DIR       copy to a folder on this VM (mind the free space)
#
# Options, before the command:
#   --at TIME     use the backup as it was at TIME (e.g. 2026-12-20 or 2026-12-20T08:00:00Z);
#                 B2 keeps deleted and replaced files for 30 days
#   --dry-run     show what would be copied, copy nothing
#
# Copies never delete anything and never overwrite a file that is already there
# (--ignore-existing), so restoring into a half-damaged library only fills the gaps.
# Afterwards, rescan the library in Audiobookshelf.
set -euo pipefail

ENV_FILE="${ENV_FILE:-/etc/default/fmp-audiobook-backup}"
if [ -f "$ENV_FILE" ]; then set -a; . "$ENV_FILE"; set +a; fi
SRC="${SRC:-whatbox-sftp:media/Audiobooks}"      # the seedbox library (restore target)
DEST="${DEST:-b2-audiobooks-crypt:}"             # the backup (restore source)

usage() { sed -n '2,18p' "$0" | sed 's/^# \{0,1\}//'; exit 2; }

AT="" DRY=()
while [ $# -gt 0 ]; do
  case "$1" in
    --at) AT="${2:?--at needs a time}"; shift 2 ;;
    --dry-run) DRY=(--dry-run); shift ;;
    -h|--help) usage ;;
    *) break ;;
  esac
done
[ $# -ge 1 ] || usage
cmd="$1"; shift

# A plain date means the start of that day, UTC.
at_flags() { # time
  local t="$1"
  [[ "$t" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]] && t="${t}T00:00:00Z"
  printf '%s\n' --b2-version-at "$t"
}
VERSION=()
[ -n "$AT" ] && mapfile -t VERSION < <(at_flags "$AT")

folder() { # FOLDER|all -> path under the library root, refusing ".." tricks
  case "$1" in
    all) echo "" ;;
    ""|/*|*..*) echo "bad folder: '$1' (use a path under the library, e.g. \"Author/Series\", or all)" >&2; exit 2 ;;
    *) echo "${1%/}" ;;
  esac
}
join() { # remote:base + sub ("remote:" + "A" is "remote:A", not "remote:/A")
  if [ -z "$2" ]; then echo "$1"
  elif [[ "$1" == *: ]]; then echo "$1$2"
  else echo "${1%/}/$2"
  fi
}

case "$cmd" in
  list)
    sub="$(folder "${1:-all}")"
    rclone lsf "${VERSION[@]}" "$(join "$DEST" "$sub")"
    ;;
  deleted)
    since="${1:-$(date -u -d '30 days ago' +%FT%TZ)}"
    mapfile -t THEN < <(at_flags "$since")
    then_list="$(mktemp)" now_list="$(mktemp)"
    trap 'rm -f "$then_list" "$now_list"' EXIT
    rclone lsf -R --files-only "${THEN[@]}" "$DEST" | LC_ALL=C sort > "$then_list"
    rclone lsf -R --files-only "$DEST" | LC_ALL=C sort > "$now_list"
    LC_ALL=C comm -23 "$then_list" "$now_list"
    ;;
  to-seedbox)
    sub="$(folder "${1:?to-seedbox needs a folder or all}")"
    echo "Copying $(join "$DEST" "$sub") -> $(join "$SRC" "$sub") ${AT:+(as of $AT)}"
    rclone copy "${VERSION[@]}" "${DRY[@]}" --ignore-existing --transfers 4 -P \
      "$(join "$DEST" "$sub")" "$(join "$SRC" "$sub")"
    echo "Done. Rescan the library in Audiobookshelf."
    ;;
  to-dir)
    sub="$(folder "${1:?to-dir needs a folder or all}")"
    dir="${2:?to-dir needs a target folder}"
    echo "Copying $(join "$DEST" "$sub") -> $dir ${AT:+(as of $AT)}"
    rclone copy "${VERSION[@]}" "${DRY[@]}" --ignore-existing --transfers 4 -P \
      "$(join "$DEST" "$sub")" "$dir"
    ;;
  *) usage ;;
esac
