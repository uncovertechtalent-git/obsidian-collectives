#!/bin/sh
# Run Nextcloud's file scan when the sync left a note that one is due.
#   obsidian-collectives-rescan ENV_FILE
# Runs as root after a sync that does not (see examples/systemd/obsidian-collectives@.service).
# It reads the env file and looks whether the note exists; it reads nothing that came from the source.
#   SCAN_DUE=/var/lib/obsidian-collectives-handbook/scan-due    made by the config's post_command
#   SCAN_COMMAND="..."                                          run through sh
#   SCAN_OK=/var/lib/obsidian-collectives/handbook.ok           optional: written when nothing is left to scan, for a
#                                                               freshness alert. Root writes it, so keep it in a folder
#                                                               that only root can write to, never in the state folder.
set -eu
env_file=${1:-}
case $env_file in
  /*) ;;
  *) echo "the env file needs an absolute path: $env_file" >&2; exit 2 ;;
esac
[ -r "$env_file" ] || { echo "no such env file: $env_file" >&2; exit 2; }
# shellcheck source=/dev/null
. "$env_file"
[ -n "${SCAN_DUE:-}" ] && [ -n "${SCAN_COMMAND:-}" ] || { echo "$env_file: SCAN_DUE and SCAN_COMMAND are needed" >&2; exit 2; }
if [ -e "$SCAN_DUE" ]; then
  sh -c "$SCAN_COMMAND"
  rm -f "$SCAN_DUE"  # only after a scan that went through, so a failed one is tried again
fi
if [ -n "${SCAN_OK:-}" ]; then date +%Y-%m-%dT%H:%M:%S%z >"$SCAN_OK"; fi
