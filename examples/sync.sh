#!/bin/sh
# Refresh the source, then project it. Reads /etc/obsidian-collectives/sync.env:
#   CONFIG=/etc/obsidian-collectives/config.toml
#   LIBDIR=/usr/local/lib/obsidian-collectives      holds projector.py and graph_to_notes.py
#   CHECKOUT=/var/lib/obsidian-collectives/source   the config's `source`
# Source is a link graph (JSON of nodes and links, for example a site crawler's output):
#   GRAPH_URL=https://example.org/map/graph.json
#   MIN_NODES=100                                    refuse a graph smaller than this
# or a git clone of an Obsidian vault, pulled with a read-only deploy key:
#   SSH_CONFIG=/etc/obsidian-collectives/ssh_config  (or DEPLOY_KEY=/etc/obsidian-collectives/deploy_key)
set -eu
# shellcheck source=/dev/null
. /etc/obsidian-collectives/sync.env
if [ -n "${GRAPH_URL:-}" ]; then
  tmp=$(mktemp)
  trap 'rm -f "$tmp"' EXIT
  curl -fsS --max-time 120 -o "$tmp" "$GRAPH_URL"
  python3 "$LIBDIR/graph_to_notes.py" "$tmp" "$CHECKOUT" --min-nodes "${MIN_NODES:-1}"
else
  if [ -n "${SSH_CONFIG:-}" ]; then
    GIT_SSH_COMMAND="ssh -F $SSH_CONFIG"
  else
    GIT_SSH_COMMAND="ssh -i $DEPLOY_KEY -o IdentitiesOnly=yes -o BatchMode=yes"
  fi
  export GIT_SSH_COMMAND
  branch=$(git -C "$CHECKOUT" rev-parse --abbrev-ref HEAD)
  git -C "$CHECKOUT" fetch --quiet origin "$branch"
  git -C "$CHECKOUT" reset --quiet --hard "origin/$branch"
fi
python3 "$LIBDIR/projector.py" "$CONFIG"
