# Authentication — Multi-Agent System

## Architecture

```
Internet
    |
    v
nginx :80/:443 (reverse proxy, TLS termination)
    |-- .git, .env, .map → deny all (404)
    |-- Security headers (nosniff, X-Frame, XSS-Protection, Referrer-Policy)
    |
    v
Dashboard :8050 (FastAPI — web/backend/multi_agent/, assemblé par server.py)
    |-- /auth/*  : relais Keycloak, realm multi-agent seulement — jetons en cookies HttpOnly (B3)
    |-- /api/*   : JWT obligatoire (header Bearer ou cookie) + rate limit (B5)
    |-- /ws/*    : ticket à usage unique ou cookie — jamais de JWT en URL (B4)
    |-- CORS whitelist + anti-CSRF double-submit
    |
    v
Keycloak :8080 realm "multi-agent" (issuer + JWKS)
Redis :6379 (requirepass obligatoire, 127.0.0.1 only — setup/REDIS.md)
Agent bridges : port libre par agent (127.0.0.1 only, Authorization: Bearer HEALTH_TOKEN)
```

Le frontend ne voit **jamais** les jetons : pas de `localStorage`, pas de
`?token=` en query string.

## Keycloak

- **Instance** : conteneur Docker `ma-keycloak` (version épinglée, C2)
- **Port** : 127.0.0.1:8080 (`KEYCLOAK_URL`)
- **Realm** : `multi-agent` (`KEYCLOAK_REALM`)
- **Client** : `multi-agent-web` (`KEYCLOAK_CLIENT_ID`)
- **Secrets** : `setup/secrets.cfg` (jamais versionné — voir
  `setup/secrets.cfg.template`)
- Gestion des comptes : `setup/keycloak_user_create.sh`,
  `keycloak_user_list.sh`, `keycloak_passwd_modify.sh`,
  `keycloak_user_delete.sh`

## Login (B3 — cookies HttpOnly)

Le navigateur ne parle jamais directement à Keycloak : le backend expose un
proxy `/auth/{path}` restreint aux endpoints OIDC du realm
(`/realms/multi-agent/protocol/openid-connect/…`, `/.well-known/…` ;
`/admin` refusé).

Sur un `POST …/token` réussi, le backend :

1. pose `ma_access` (access token) en cookie **HttpOnly**, `path=/`,
   `SameSite=Strict`, `Secure` derrière HTTPS ;
2. pose `ma_refresh` (refresh token) en cookie **HttpOnly**, `path=/auth` ;
3. pose `ma_csrf` (aléa) en cookie **non HttpOnly** — le JS le relit pour le
   double-submit anti-CSRF ;
4. renvoie un corps **sans jetons** (juste `expires_in` + profil utilisateur).

Refresh et logout : le JS appelle `/auth/...` sans connaître le refresh
token ; le backend l'injecte depuis le cookie `ma_refresh`. Le logout efface
les trois cookies.

### Reverse proxy frontal : router `/auth/*` vers le backend, PAS Keycloak

Si un reverse proxy (nginx, etc.) expose le dashboard sur un domaine public,
**tout** doit être routé vers le backend :8050 — y compris `/auth/*`. Router
`/auth/` directement vers Keycloak :8080 casse silencieusement le login : la
réponse token revient en JSON brut **sans cookies** (c'est le handler FastAPI
qui les pose), le login affiche 200 mais toutes les requêtes `/api/*`
suivantes prennent 401. Symptôme typique : « connecté » mais dashboard vide.

```nginx
location / { proxy_pass http://127.0.0.1:8050; }   # /auth/* inclus
```

Le relais `/auth/*` n'accepte qu'une liste exacte de chemins du realm
`multi-agent` (`_KEYCLOAK_RELAY_PATHS`, `config.py`) : token, logout et
discovery. Tout autre chemin, `..` ou `%2e%2e` compris, prend 403 sans
atteindre Keycloak. Le realm `master` et la console d'administration ne sont
jamais publiés : Keycloak n'écoute que sur 127.0.0.1 (`kcadm.sh` dans le
conteneur, ou `http://127.0.0.1:8080/admin/` par tunnel SSH ; console vérifiée
avec `KEYCLOAK_PUBLIC_URL` vide, pas avec un issuer public).

Jusqu'à v3.2.36, un contrôle par préfixe laissait passer
`…/openid-connect/../../../master/…` (realm master, endpoint token, console
d'administration) derrière tout proxy qui transmet le chemin brut :
`scripts/proxy.sh`, ou nginx avec `proxy_pass` sans URI comme ci-dessus.

En défense en profondeur, le proxy public peut aussi refuser `/auth/` hors du
realm. Garder `proxy_pass` **avec** URI : nginx transmet alors le chemin
normalisé, `..` et `%2e` résolus avant le choix du bloc (mêmes
`proxy_set_header` que pour `location /`) :

```nginx
location /auth/ { return 403; }
location /auth/realms/multi-agent/protocol/openid-connect/ {
    proxy_pass http://127.0.0.1:8050/auth/realms/multi-agent/protocol/openid-connect/;
}
location /auth/realms/multi-agent/.well-known/ {
    proxy_pass http://127.0.0.1:8050/auth/realms/multi-agent/.well-known/;
}
```

Dans cette topologie, configurer aussi `KEYCLOAK_PUBLIC_URL` (voir
ci-dessous) pour que l'issuer émis corresponde au domaine public.

### Anti-CSRF (double-submit)

Quand l'auth provient du cookie (envoyé automatiquement par le navigateur),
toute requête mutative (`POST/PUT/PATCH/DELETE`) sur `/api/*` doit porter le
header `X-CSRF-Token` égal au cookie `ma_csrf`, sinon 403.

## Rôles (appliqués par le serveur)

Les rôles du realm Keycloak (`realm_access.roles` du jeton d'accès) sont
contrôlés **par le backend**, sur chaque requête — masquer un bouton dans
l'interface n'a jamais été une protection.

| Rôle | Peut |
|------|------|
| `viewer` | lire (`GET`/`HEAD`/`OPTIONS`), ouvrir les WebSockets, gérer ses favoris |
| `operator` | + écrire : envoyer des messages aux agents, uploads, crontab |
| `admin` | + `/api/config/*` et cycle de vie des agents (start, stop, update, new, moteur, login) |

Un compte **sans aucun de ces rôles** reçoit le rôle `MA_DEFAULT_ROLE`
(défaut : `admin`, pour ne pas casser une installation dont les comptes n'ont
pas de rôle). Pour rendre les rôles effectifs : attribuer un rôle à chaque
compte (`./setup/keycloak_user_create.sh <user> - <rôle>`, mot de passe lu sur stdin), puis
poser `MA_DEFAULT_ROLE=viewer` dans l'environnement du dashboard. Une valeur
inconnue ne donne aucun droit.

## Origines, en-têtes et limites

- **Origine** : par défaut, seule l'origine du dashboard lui-même est acceptée
  (CORS et WebSocket). `ALLOWED_ORIGINS` (liste séparée par des virgules)
  ajoute des origines ; `*` n'est jamais accepté avec des cookies. Une
  WebSocket refusée pour son `Origin` est fermée en 1008 et journalisée
  (`[ws] ORIGIN REFUSED …`).
- **Relais `/auth`** : `POST` seulement sur token et logout, `GET` sur la
  discovery (405 sinon) ; `grant_type` `password` ou `refresh_token`, pour le
  client du dashboard uniquement ; la query string n'est pas transmise, le
  corps est réencodé, les en-têtes passent par une liste blanche, le corps est
  plafonné (1 Mo). Seuls les jetons d'**accès** sont acceptés sur l'API (un
  ID token ou un refresh token présenté en `Bearer` est rejeté).
- **Mots de passe par défaut publiés** : jusqu'à v3.3.2 le realm importé
  créait `dev1`, `dev2` et `viewer` avec un mot de passe écrit dans le dépôt
  public, et un realm importé n'est jamais réimporté. Le relais refuse donc
  lui-même tout login présentant un de ces mots de passe (`changeme`,
  `viewer123`, `admin`), quel que soit le compte : HTTP 403
  `default_password_refused`, sans appel à Keycloak, journalisé
  (`[auth] DEFAULT PASSWORD REFUSED …`). `infra.sh start` signale en rouge
  les comptes qui les acceptent encore — changer le mot de passe
  (`./setup/keycloak_passwd_modify.sh <compte> -`) ou supprimer le compte. Liste
  et audit : `web/backend/multi_agent/default_credentials.py`.
- **En-têtes de réponse** : `Content-Security-Policy` (défaut strict,
  `script-src 'self'` ; `MA_CSP` le remplace, vide le désactive),
  `Strict-Transport-Security` sur HTTPS seulement (`MA_HSTS_MAX_AGE`),
  `X-Content-Type-Options`, `X-Frame-Options`, `Referrer-Policy`,
  `Cache-Control: no-store` sur `/api/*` et `/auth/*` — y compris sur les
  réponses 401/403/429.

## Durées de session

Valeurs du realm livré (`web/keycloak/realm-multi-agent.json`),
verrouillées par `tests/test_realm_sessions.py` :

| Paramètre | Valeur | Effet |
|-----------|--------|-------|
| `ssoSessionIdleTimeout` | 604800 (7 j) | Re-login exigé après 7 jours **sans aucune visite** du dashboard |
| `ssoSessionMaxLifespan` | 2592000 (30 j) | Re-login exigé au plus tard tous les 30 jours |
| `accessTokenLifespan` | 900 (15 min) | Transparent : le frontend refresh 60 s avant expiration, au chargement et au réveil (`AuthProvider.jsx`) |

L'access token reste volontairement court : la longévité vient du refresh
token (= idle), jamais d'un JWT longue durée.

### Instances existantes : le realm ne se réimporte pas

`--import-realm` ne joue qu'à la **création** du realm — le volume
`ma-keycloak-data` persiste l'ancien réglage à travers les upgrades et les
recréations de conteneur. Pour appliquer les nouvelles durées sur une
machine déjà installée (`kcadm.sh` demande le mot de passe admin, sans écho :
le passer par `--password` le laisserait dans `ps` et l'historique du shell) :

```bash
docker exec -it ma-keycloak /opt/keycloak/bin/kcadm.sh config credentials \
  --server http://localhost:8080 --realm master --user admin
docker exec ma-keycloak /opt/keycloak/bin/kcadm.sh update realms/multi-agent \
  -s ssoSessionIdleTimeout=604800 -s ssoSessionMaxLifespan=2592000
```

Effet immédiat sur les nouvelles sessions (les sessions déjà ouvertes
gardent leur ancienne échéance idle jusqu'au prochain login).

## Vérification JWT (B2 — stricte)

`_verify_jwt_minimal` (`web/backend/multi_agent/auth.py`), via **PyJWT** +
`PyJWKClient` (cache JWKS 3600 s) :

- **Signature** : RS256 contre les clés publiques du realm (JWKS) ;
- **Issuer strict** : égalité exacte avec
  `{KEYCLOAK_URL}/realms/{KEYCLOAK_REALM}` (un suffixe du type
  `…/realms/multi-agent.evil.com` est rejeté). Derrière un reverse proxy
  public (TLS), définir `KEYCLOAK_PUBLIC_URL` dans `setup/secrets.cfg` :
  Keycloak émet alors cet issuer (`KC_HOSTNAME`) et le backend l'exige,
  `KEYCLOAK_URL` restant l'URL interne (JWKS + proxy `/auth`).
  `KEYCLOAK_ISSUER` permet un override explicite complet ;
- **Audience** : `multi-agent-web` doit figurer dans `aud` **ou** dans `azp`
  (les clients publics Keycloak sans mapper d'audience mettent le client ID
  dans `azp`) ;
- **Expiration** vérifiée ; tout échec ⇒ 401.

Ordre d'extraction du jeton : header `Authorization: Bearer …` d'abord,
cookie `ma_access` sinon. Aucun jeton accepté en query string.

Chemins publics (sans auth) : `/api/agent-chat/health`,
`/api/agent-chat/spec`, et les préfixes `/auth/`, `/assets/`, `/favicon`.

## WebSocket (B4 — ticket à usage unique)

Le JWT ne transite jamais en URL (les `?token=` finissent dans les access
logs nginx/proxies). À la place :

1. le client (déjà authentifié) appelle `POST /api/ws-ticket` →
   `{"ticket": "...", "expires_in": 30}` (stocké dans Redis, TTL 30 s) ;
2. il ouvre `wss://…/ws/agent/300?ticket=<ticket>` ;
3. le backend valide **et invalide** le ticket (DEL atomique → non
   rejouable). Fallback : cookie `ma_access` (vérification JWT complète).

L'Origin est contrôlé contre la whitelist CORS.

### Codes de fermeture WS

| Code | Signification |
|------|---------------|
| 4001 | JWT/ticket invalide ou absent |
| 4002 | Rate limit dépassé (`/ws/agent`) |
| 4005 | Agent 000 interdit en streaming |
| 1008 | Violation de policy (origin, format d'agent_id, limite sur `/ws/status` et `/ws/messages`) |
| 1013 | Serveur saturé (max connexions) |

## Rate limiting (B5 — partagé Redis)

300 requêtes / 60 s par IP (`web/backend/multi_agent/ratelimit.py`),
compteur **partagé entre workers** dans Redis
(`ratelimit:{ip}`), avec fallback local par process si Redis est
indisponible. Appliqué :

- sur toutes les requêtes `/api/*` (HTTP 429) ;
- à l'ouverture des WebSockets (close 4002 / 1008), avant origin et auth ;
- sur le relais `/auth/*`, avec un compteur séparé (300 / 60 s) : un onglet
  resté ouvert qui rafraîchit sa session ne peut pas bloquer le login ;
- sur les **tentatives de mot de passe** (`grant_type=password`), compteur
  propre de 30 / 60 s par IP (HTTP 429, `Retry-After: 60`).

L'IP est celle de l'en-tête `X-Real-IP` posé par le reverse proxy, sinon celle
du pair. Le proxy doit **écraser** cet en-tête (nginx : `proxy_set_header
X-Real-IP $remote_addr;` ; `scripts/proxy.sh` le fait) : transmis tel quel, un
client choisirait sa propre clé de limitation.

## Tests

```bash
python3 -m pytest tests/test_jwt_verification.py -v   # B2/G2 : issuer, audience, exp, signature
python3 -m pytest tests/test_auth_cookies.py -v       # B3
python3 -m pytest tests/test_ws_ticket.py -v          # B4
python3 -m pytest tests/test_rate_limit_redis.py -v   # B5/G2 : compteur partagé + codes WS
```
