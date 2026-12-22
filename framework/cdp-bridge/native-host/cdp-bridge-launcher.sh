#!/bin/bash
# Lanceur du Native Messaging Host CDP Bridge : démarre le host Node.js.
#
# Fichier STATIQUE et versionné. Il se localise seul : aucun chemin de machine
# n'y est écrit (FW-07 — install.sh le régénérait avec les chemins absolus de
# la machine d'installation, qui partaient ensuite au commit).
#
# node : $CDP_BRIDGE_NODE s'il est défini — install.sh le fixe dans son lanceur
# privé, hors du dépôt, car Chrome démarre ses hosts avec un PATH minimal —
# sinon le PATH, puis les emplacements Homebrew habituels.

set -u

# Remonter les liens symboliques jusqu'au vrai fichier (pas de readlink -f sur macOS)
SELF="${BASH_SOURCE[0]}"
while [ -L "$SELF" ]; do
    LINK_DIR="$(cd -P "$(dirname "$SELF")" && pwd)"
    SELF="$(readlink "$SELF")"
    case "$SELF" in
        /*) ;;
        *) SELF="$LINK_DIR/$SELF" ;;
    esac
done
HOST_DIR="$(cd -P "$(dirname "$SELF")" && pwd)"

NODE_BIN="${CDP_BRIDGE_NODE:-}"
if [ -z "$NODE_BIN" ]; then
    NODE_BIN="$(command -v node || true)"
fi
if [ -z "$NODE_BIN" ]; then
    for candidate in /opt/homebrew/bin/node /usr/local/bin/node; do
        if [ -x "$candidate" ]; then
            NODE_BIN="$candidate"
            break
        fi
    done
fi
if [ -z "$NODE_BIN" ] || [ ! -x "$NODE_BIN" ]; then
    echo "cdp-bridge-launcher: node introuvable (PATH, Homebrew) — définir CDP_BRIDGE_NODE" >&2
    exit 127
fi
if [ -z "$HOST_DIR" ] || [ ! -f "$HOST_DIR/cdp-bridge-host.js" ]; then
    echo "cdp-bridge-launcher: cdp-bridge-host.js introuvable à côté du lanceur" >&2
    exit 1
fi

exec "$NODE_BIN" "$HOST_DIR/cdp-bridge-host.js"
