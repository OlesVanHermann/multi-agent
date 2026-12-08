"""Identifiants par défaut PUBLIÉS par les releases <= v3.3.2 — pour les refuser.

Jusqu'à v3.3.2 le realm importé au premier démarrage de Keycloak
(web/keycloak/realm-multi-agent.json) créait dev1 (rôle admin), dev2 et viewer
avec un mot de passe écrit dans le dépôt public ; l'écran de login affichait
« Default: admin / changeme » ; les scripts de setup se rabattaient sur
admin/admin pour la console Keycloak. Ces mots de passe sont connus de tout le
monde, et un realm déjà importé n'est jamais réimporté : retirer les comptes
du fichier ne protège que les installations neuves (relevé mx9, 2026-12-05 :
un compte par défaut était encore valide sur un dashboard publié).

Une seule liste, deux usages :

- relais /auth (routers/system.py) : un login qui présente un de ces mots de
  passe est refusé AVANT Keycloak, quel que soit le compte (Keycloak accepte
  aussi l'e-mail et ignore la casse du nom : filtrer par nom se contourne) ;
- audit au démarrage (scripts/infra.sh) :

      python3 web/backend/multi_agent/default_credentials.py \
          --keycloak-url http://127.0.0.1:8080 --state sessions/<fichier>.json

  essaie chaque couple UNE fois sur le Keycloak local et écrit une ligne par
  compte encore ouvert. Code de sortie 3 s'il y en a, 0 sinon.

Ce fichier ne contient aucun secret : rien que des valeurs déjà publiées.
Bibliothèque standard seulement — il s'exécute seul, hors du backend.
"""

import argparse
import json
import os
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_REALM = "multi-agent"
DEFAULT_CLIENT_ID = "multi-agent-web"

# (realm, client, compte, mot de passe). DEFAULT_REALM / DEFAULT_CLIENT_ID sont
# remplacés par le realm et le client configurés (voir accounts()).
PUBLISHED_ACCOUNTS = (
    ("master", "admin-cli", "admin", "admin"),
    ("master", "admin-cli", "admin", "changeme"),
    (DEFAULT_REALM, DEFAULT_CLIENT_ID, "dev1", "changeme"),
    (DEFAULT_REALM, DEFAULT_CLIENT_ID, "dev2", "changeme"),
    (DEFAULT_REALM, DEFAULT_CLIENT_ID, "viewer", "viewer123"),
    (DEFAULT_REALM, DEFAULT_CLIENT_ID, "admin", "changeme"),
)
PUBLISHED_PASSWORDS = frozenset(account[3] for account in PUBLISHED_ACCOUNTS)

# Un compte contrôlé « sain » n'est pas réessayé avant ce délai : chaque essai
# refusé compte dans la protection anti-force-brute de Keycloak, et un compte
# au mot de passe changé ne doit pas finir verrouillé par des redémarrages.
RECHECK_SECONDS = 24 * 3600

LIVE = "live"        # jeton émis : le mot de passe publié ouvre le compte
PENDING = "pending"  # mot de passe publié accepté, changement exigé au 1er login
SAFE = "ok"          # refusé
UNKNOWN = "unknown"  # Keycloak injoignable, compte verrouillé, réponse illisible


def is_published_password(password) -> bool:
    """True si ce mot de passe est un défaut publié (comparaison exacte)."""
    return isinstance(password, str) and password in PUBLISHED_PASSWORDS


def accounts(realm=DEFAULT_REALM, client_id=DEFAULT_CLIENT_ID):
    """Couples à contrôler, avec le realm et le client du dashboard configurés."""
    result = []
    for account_realm, account_client, username, password in PUBLISHED_ACCOUNTS:
        if account_realm == DEFAULT_REALM:
            account_realm, account_client = realm, client_id
        entry = (account_realm, account_client, username, password)
        if entry not in result:
            result.append(entry)
    return result


def _state_key(realm, username, password) -> str:
    # Pas le mot de passe en clair dans le fichier d'état (inutile, et un
    # lecteur pressé le prendrait pour un secret) : son rang dans la liste.
    rank = sorted(PUBLISHED_PASSWORDS).index(password)
    return f"{realm}/{username}/{rank}"


def _end_session(opener, base, realm, client_id, refresh_token, timeout) -> None:
    """Ferme la session que l'essai vient d'ouvrir : l'audit ne garde aucun
    jeton et ne laisse pas une session par démarrage dans Keycloak."""
    if not isinstance(refresh_token, str) or not refresh_token:
        return
    url = f"{base}/realms/{urllib.parse.quote(realm, safe='')}/protocol/openid-connect/logout"
    body = urllib.parse.urlencode({"client_id": client_id, "refresh_token": refresh_token}).encode()
    try:
        with opener.open(urllib.request.Request(url, data=body, method="POST"), timeout=timeout) as response:
            response.read(1024)
    except (OSError, ValueError):
        pass


def probe(keycloak_url, realm, client_id, username, password, timeout=5.0) -> str:
    """Un essai de login direct sur Keycloak. Retourne LIVE, PENDING, SAFE ou UNKNOWN."""
    base = (keycloak_url or "").rstrip("/")
    if urllib.parse.urlsplit(base).scheme not in ("http", "https"):
        return UNKNOWN
    url = f"{base}/realms/{urllib.parse.quote(realm, safe='')}/protocol/openid-connect/token"
    body = urllib.parse.urlencode({
        "grant_type": "password", "client_id": client_id,
        "username": username, "password": password,
    }).encode()
    request = urllib.request.Request(url, data=body, method="POST")
    # Jamais par un proxy d'environnement (http_proxy) : l'essai ne quitte pas
    # la machine où tourne Keycloak.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=timeout) as response:
            status, raw = response.status, response.read(65536)
    except urllib.error.HTTPError as exc:
        status, raw = exc.code, exc.read(65536)
    except (OSError, ValueError):
        return UNKNOWN
    try:
        payload = json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
        payload = None
    if not isinstance(payload, dict):
        return UNKNOWN
    if status == 200 and payload.get("access_token"):
        _end_session(opener, base, realm, client_id, payload.get("refresh_token"), timeout)
        return LIVE
    description = str(payload.get("error_description") or "").lower()
    if status in (400, 401) and payload.get("error") == "invalid_grant":
        if "not fully set up" in description:
            return PENDING
        if "invalid user credentials" in description:
            return SAFE
    # « Account disabled », compte verrouillé par l'anti-force-brute, client
    # inconnu, realm absent… : rien ne permet de conclure.
    return UNKNOWN


def _load_state(path) -> dict:
    if not path:
        return {}
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {key: value for key, value in data.items()
            if isinstance(key, str) and isinstance(value, (int, float))}


def _save_state(path, state) -> None:
    if not path:
        return
    directory = os.path.dirname(os.path.abspath(path))
    tmp = f"{path}.tmp.{os.getpid()}"
    try:
        os.makedirs(directory, exist_ok=True)
        descriptor = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(state, handle, sort_keys=True)
        os.replace(tmp, path)
    except OSError:
        # État facultatif : sans lui l'audit se refait au prochain démarrage.
        pass


def audit(keycloak_url, realm=DEFAULT_REALM, client_id=DEFAULT_CLIENT_ID,
          state_path=None, now=None, probe_fn=probe):
    """Liste des (état, realm, compte) encore ouverts par un mot de passe publié.

    Un compte LIVE ou PENDING est réessayé à chaque appel (jusqu'à correction) ;
    un compte SAFE ne l'est plus pendant RECHECK_SECONDS.
    """
    now = time.time() if now is None else now
    state = _load_state(state_path)
    findings = []
    changed = False
    for account_realm, account_client, username, password in accounts(realm, client_id):
        key = _state_key(account_realm, username, password)
        checked = state.get(key)
        if checked is not None and 0 <= now - checked < RECHECK_SECONDS:
            continue
        result = probe_fn(keycloak_url, account_realm, account_client, username, password)
        if result == SAFE:
            state[key] = now
            changed = True
        elif result in (LIVE, PENDING):
            findings.append((result, account_realm, username))
            if key in state:
                del state[key]
                changed = True
    if changed:
        _save_state(state_path, state)
    return findings


def reachable(keycloak_url, timeout=2.0) -> bool:
    """Keycloak accepte-t-il une connexion TCP ? Évite six essais qui expirent
    l'un après l'autre quand il est arrêté ou pas encore prêt."""
    try:
        parts = urllib.parse.urlsplit(keycloak_url or "")
        port = parts.port or (443 if parts.scheme == "https" else 80)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            return False
        with socket.create_connection((parts.hostname, port), timeout=timeout):
            return True
    except (OSError, ValueError):
        return False


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Signale les comptes Keycloak encore ouverts par un mot de passe par défaut publié.")
    parser.add_argument("--keycloak-url", required=True)
    parser.add_argument("--realm", default=DEFAULT_REALM)
    parser.add_argument("--client-id", default=DEFAULT_CLIENT_ID)
    parser.add_argument("--state", default="")
    args = parser.parse_args(argv)
    if not reachable(args.keycloak_url):
        return 0
    findings = audit(args.keycloak_url, args.realm, args.client_id, args.state or None)
    for status, realm, username in findings:
        # Une ligne « état<TAB>realm<TAB>compte » par compte : lue par infra.sh.
        print(f"{status}\t{realm}\t{username}")
    return 3 if findings else 0


if __name__ == "__main__":
    sys.exit(main())
