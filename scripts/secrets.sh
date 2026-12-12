#!/bin/bash
# secrets.sh — charge setup/secrets.cfg SANS l'exécuter.
#
# Usage : source "$SCRIPT_DIR/secrets.sh"
#         load_secrets_cfg "$BASE_DIR/setup/secrets.cfg"
#
# L'ancien chargement — eval "$(grep -E '^[A-Z_]+=' secrets.cfg)" — exécutait
# toute syntaxe shell présente dans une valeur : $( ), backticks, « ; ». Un
# fichier de configuration devenait du code lancé par agent.sh, infra.sh et
# web.sh, hors de tout garde-fou. Ici chaque ligne KEY=valeur est lue
# littéralement puis exportée ; rien n'est évalué, rien ne passe par une ligne
# de commande. Même contrat que bus_protocol.py, redis.sh et le bridge.
#
# Forme des lignes (inchangée) : KEY en majuscules et « _ », puis :
#   KEY=valeur            mot nu, s'arrête au premier blanc
#   KEY="une valeur"      entre guillemets doubles ou simples
#   KEY=valeur  # note    le commentaire de fin de ligne est ignoré
#
# Clés d'ADMINISTRATION : lues pour le script qui charge le fichier, jamais
# exportées vers ses enfants. Tout ce qu'agent.sh, infra.sh et web.sh lancent
# ensuite — serveur tmux, donc panes des agents, CLI, outils, journaux et
# contexte envoyé au modèle — héritait du mot de passe admin de Keycloak, alors
# que rien de tout cela ne s'en sert et que le fichier lui-même est interdit
# aux agents (permissions.deny des profils). Une valeur déjà exportée par
# l'appelant perd aussi son export. REDIS_PASSWORD et HEALTH_TOKEN restent
# exportés : les outils des agents (bus, Chrome bridge) parlent à Redis.
MA_SECRETS_NOT_EXPORTED="KEYCLOAK_ADMIN_PASSWORD KEYCLOAK_DB_PASSWORD KC_BOOTSTRAP_ADMIN_PASSWORD KC_DB_PASSWORD"

load_secrets_cfg() {
    local file=$1 line key value
    local dq='^"([^"]*)"([[:space:]].*)?$'
    local sq="^'([^']*)'([[:space:]].*)?\$"
    if [ -f "$file" ]; then
        while IFS= read -r line || [ -n "$line" ]; do
            [[ "$line" =~ ^([A-Z_]+)=(.*)$ ]] || continue
            key=${BASH_REMATCH[1]}
            value=${BASH_REMATCH[2]}
            if [[ "$value" =~ $dq ]] || [[ "$value" =~ $sq ]]; then
                value=${BASH_REMATCH[1]}
            else
                value=${value%%[[:space:]]*}
            fi
            case " $MA_SECRETS_NOT_EXPORTED " in
                *" $key "*) printf -v "$key" '%s' "$value" ;;
                *) export "$key=$value" ;;
            esac
        done < "$file"
    fi
    for key in $MA_SECRETS_NOT_EXPORTED; do
        if [ -n "${!key+x}" ]; then
            export -n "$key"
        fi
    done
    return 0
}
