#!/usr/bin/env bash
# The second off-server backup copy (S141e2, the owner's choice of 2026-12-22): run daily by the
# owner's workstation (cron). It copies the newest complete encrypted backup set from the VM over
# the home network, checks it against the set's own .sha256, keeps 7 daily + 4 weekly + 3
# monthly sets here, and appends one line to home-copies.jsonl next to the backups on the server
# (the worker reads it; System health shows it). The sets stay encrypted: a copy never needs the
# private key. Nothing on the server is changed except that one appended line.
#
# Usage: scripts/copy-backups-home.sh [--drill]
#   --drill: then the monthly restore drill, on this copy (scripts/drill-backups.sh --from-home).
# Environment: COSMIC_SSH (default cosmictrading-lan: the home network, never the internet line
#   the trading computer uses), COSMIC_REMOTE_BACKUPS (default /srv/cosmic/backups),
#   COSMIC_HOME_BACKUPS (default ~/cosmic-backups).
set -euo pipefail
drill=0
if [ "${1:-}" = "--drill" ]; then drill=1; shift; fi
host="${COSMIC_SSH:-cosmictrading-lan}"
remote="${COSMIC_REMOTE_BACKUPS:-/srv/cosmic/backups}"
dest="${COSMIC_HOME_BACKUPS:-$HOME/cosmic-backups}"
here="$(cd "$(dirname "$0")/.." && pwd)"
py="${COSMIC_PYTHON:-$here/.venv/bin/python}"

ssh1() { ssh -o BatchMode=yes -o ConnectTimeout=25 "$host" "$@"; }
ssh_() {  # the read-only listing: three tries (name lookups here sometimes fail for a minute)
  local n
  for n in 1 2 3; do
    if ssh1 "$@"; then return 0; fi
    [ "$n" = 3 ] || sleep 20
  done
  return 1
}

install -d -m 0700 "$dest"
names="$(ssh_ "ls -1 $remote")"
# A set named after tomorrow is refused (the review): a server that is not well, or not ours,
# could otherwise fill every kept day, week and month here with sets from the future.
latest="cosmic-$(date -u -d '+1 day' +%Y%m%dT%H%M%SZ)"
stem=""
for s in $(printf '%s\n' "$names" | sed -n 's/^\(cosmic-[0-9]\{8\}T[0-9]\{6\}Z\)\.manifest\.json$/\1/p' | sort -r); do
  if [[ "$s" > "$latest" ]]; then echo "refused: $s is dated in the future" >&2; continue; fi
  whole=1  # the newest set with all four files (a set being written has fewer)
  for f in dump.age config.tar.age sha256 manifest.json; do
    printf '%s\n' "$names" | grep -qxF "$s.$f" || whole=0
  done
  if [ "$whole" = 1 ]; then stem="$s"; break; fi
done
[ -n "$stem" ] || { echo "no complete backup set on $host:$remote" >&2; exit 1; }
files=("$stem.dump.age" "$stem.config.tar.age" "$stem.sha256" "$stem.manifest.json")

if [ -e "$dest/$stem.manifest.json" ]; then
  echo "already here: $stem"
else
  work="$(mktemp -d "$dest/.partial-XXXXXX")"
  trap 'rm -rf "$work"' EXIT
  # One try (a piped stream is never sent twice); only the four files are taken out.
  ssh1 "tar -C $remote -cf - ${files[*]}" | tar -C "$work" --no-same-owner -xf - "${files[@]}"
  odd="$(find "$work" -mindepth 1 \( ! -type f -o -links +1 \) -print -quit)"
  [ -z "$odd" ] || { echo "the copy of $stem holds something not a plain file: not kept" >&2; exit 1; }
  (cd "$work" && sha256sum --quiet -c "$stem.sha256") \
    || { echo "the copy of $stem does not match its checksums: not kept" >&2; exit 1; }
  for f in "${files[@]}"; do chmod 0600 "$work/$f"; mv "$work/$f" "$dest/$f"; done
  echo "copied: $stem"
fi

# 7 daily + 4 weekly + 3 monthly (the newest always kept), the server's own rule at other numbers
PYTHONPATH="$here/src" "$py" -m cosmic.cli backup prune --dir "$dest" \
  --daily 7 --weekly 4 --monthly 3 --recent 1 | tail -1
sets="$(find "$dest" -maxdepth 1 -name 'cosmic-*.manifest.json' | wc -l)"
bytes="$(find "$dest" -maxdepth 1 -name 'cosmic-*' -printf '%s\n' | awk '{t += $1} END {print t + 0}')"
line="$(printf '{"stem":"%s","copied_at":"%s","sets":%d,"bytes":%d,"where":"workstation"}' \
  "$stem" "$(date -u +%Y-%m-%dT%H:%M:%S+00:00)" "$sets" "$bytes")"
printf '%s\n' "$line" | ssh1 "cat >> $remote/home-copies.jsonl"  # one try: its input is read once
echo "recorded on $host: $sets sets, $bytes bytes here"

if [ "$drill" = 1 ]; then
  COSMIC_SSH="$host" "$here/scripts/drill-backups.sh" --from-home "$dest"  # the home network too
fi
