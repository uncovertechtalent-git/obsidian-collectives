#!/bin/sh
# Refresh the source, then project it.
#   obsidian-collectives-sync [ENV_FILE]
# One env file per collective; without an argument it is /etc/obsidian-collectives/sync.env. It sets:
#   CONFIG=/etc/obsidian-collectives/config.toml
#   LIBDIR=/usr/local/lib/obsidian-collectives      holds projector.py and graph_to_notes.py
#   CHECKOUT=/var/lib/obsidian-collectives/source   the config's `source`
# Source is a link graph (JSON of nodes and links, for example a site crawler's output):
#   GRAPH_URL=https://example.org/map/graph.json
#   MIN_NODES=100                                    refuse a graph smaller than this
#   NOTES_STYLE=readable                             optional: pages that read as articles (default: list)
#   SUMMARIES=/var/lib/obsidian-collectives/summaries  optional, with NOTES_STYLE=readable: one summary per note
# NOTES_STYLE needs the graph_to_notes.py of the same release: install both files together.
# or a git clone of an Obsidian vault, pulled with a read-only deploy key:
#   SSH_CONFIG=/etc/obsidian-collectives/ssh_config  (or DEPLOY_KEY=/etc/obsidian-collectives/deploy_key)
# SCAN_DUE and SCAN_COMMAND belong to rescan.sh, for a sync that does not run as root.
set -eu
env_file=${1:-/etc/obsidian-collectives/sync.env}
case $env_file in
  /*) ;;
  *) echo "the env file needs an absolute path: $env_file" >&2; exit 2 ;;
esac
[ -r "$env_file" ] || { echo "no such env file: $env_file" >&2; exit 2; }
# shellcheck source=/dev/null
. "$env_file"
if [ -n "${GRAPH_URL:-}" ]; then
  tmp=$(mktemp)
  trap 'rm -f "$tmp"' EXIT
  curl -fsS --max-time 120 -o "$tmp" "$GRAPH_URL"
  style=${NOTES_STYLE:-list}
  case $style in
    list|readable) ;;
    *) echo "NOTES_STYLE=$style is unknown: using list" >&2; style=list ;;
  esac
  set -- --min-nodes "${MIN_NODES:-1}" --style "$style"
  if [ -n "${SUMMARIES:-}" ]; then
    # A wrong setting must not stop the sync: say so and go on without summaries.
    if [ "$style" = readable ] && [ -d "$SUMMARIES" ]; then
      set -- "$@" --summaries "$SUMMARIES"
    else
      echo "SUMMARIES=$SUMMARIES ignored: it needs NOTES_STYLE=readable and an existing folder" >&2
    fi
  fi
  python3 "$LIBDIR/graph_to_notes.py" "$tmp" "$CHECKOUT" "$@"
else
  # Git runs GIT_SSH_COMMAND through a shell, so the inner quotes are meant literally.
  # shellcheck disable=SC2089,SC2090
  if [ -n "${SSH_CONFIG:-}" ]; then
    GIT_SSH_COMMAND="ssh -F '$SSH_CONFIG'"
  else
    GIT_SSH_COMMAND="ssh -i '$DEPLOY_KEY' -o IdentitiesOnly=yes -o BatchMode=yes"
  fi
  # shellcheck disable=SC2090
  export GIT_SSH_COMMAND
  branch=$(git -C "$CHECKOUT" rev-parse --abbrev-ref HEAD)
  git -C "$CHECKOUT" fetch --quiet origin "$branch"
  git -C "$CHECKOUT" reset --quiet --hard "origin/$branch"
fi
python3 "$LIBDIR/projector.py" "$CONFIG"
