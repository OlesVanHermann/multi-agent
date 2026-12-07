# Keycloak — Authentification Multi-Agent

## Vue d'ensemble

Keycloak est **obligatoire** pour l'authentification du dashboard. Il n'y a pas de fallback.
Si Keycloak est down, le login retourne HTTP 503.

```
Frontend (React)
    │
    ├─► LoginForm (username/password)
    │       │
    │       └─► POST /auth/realms/multi-agent/protocol/openid-connect/token
    │               ↓
    │           Backend Proxy (FastAPI)
    │               ↓
    │           Keycloak (localhost:8080)
    │               ↓
    │           { access_token, refresh_token, expires_in }
    │
    ├─► JWT décodé → { preferred_username, email, name, roles }
    │
    ├─► Auto-refresh 60s avant expiration
    │   └─► Keycloak 503 → retry 30s
    │
    └─► Jetons en cookies HttpOnly posés par le backend (docs/AUTH.md)
```

Le dashboard n'utilise **aucune redirection de navigateur** : le formulaire
poste les identifiants au relais du backend, qui ne transmet à Keycloak que
`grant_type=password` et `grant_type=refresh_token` pour le client
`multi-agent-web`. Le client du realm n'a donc besoin que du *direct access
grant* — ni flux standard, ni URI de redirection, ni origine web.

---

## Installation

```bash
./setup/install_keycloak.sh
```

Ce script :
1. Installe Docker si absent (Mac via Homebrew+Colima, Linux via apt)
2. Lance le conteneur Keycloak 26.8.2 en mode production (`start`)
3. Importe le realm depuis `web/keycloak/realm-multi-agent.json` (seulement
   si le realm n'existe pas encore dans le volume)
4. Vérifie le health check (`/health/ready`)

Il refuse de démarrer Keycloak si `KEYCLOAK_ADMIN_PASSWORD` est absent ou
vaut `admin` / `changeme`. Les mots de passe (admin, base) ne passent pas sur
la ligne de commande de `docker` : ils sont lus dans un fichier `--env-file`
privé (`mktemp`, mode 600), vidé puis rangé dans `removed/` aussitôt.

**Port** : `127.0.0.1:8080` (localhost uniquement)

### Premier compte — le realm n'en livre aucun

L'import du realm ne crée **aucun compte du dashboard** (les anciens comptes
`dev1`, `dev2`, `viewer` aux mots de passe connus ne sont plus livrés). Après
une installation neuve, personne ne peut se connecter tant que l'opérateur n'a
pas créé un compte :

```bash
./setup/keycloak_user_create.sh <username> - admin     # mot de passe lu sur stdin
# ou, mot de passe visible dans ps et l'historique du shell :
./setup/keycloak_user_create.sh <username> <password> admin
```

Sur un realm importé par Keycloak ≥ 24, la première création affiche une fois
`[WARN] Realm 'multi-agent' asked every account for a complete profile … —
disabled in the realm` : le script vient de désactiver l'action requise
`VERIFY_PROFILE`, sans quoi aucun compte fait d'un nom et d'un mot de passe ne
pourrait se connecter (voir Troubleshooting, « Account is not fully set up »).

---

## Mot de passe admin de Keycloak

`KEYCLOAK_ADMIN_PASSWORD` (`setup/secrets.cfg`) ne sert qu'à la **création
initiale** de Keycloak (`KC_BOOTSTRAP_ADMIN_PASSWORD`, volume de données
vide). Ensuite, modifier `secrets.cfg` ne change **pas** le mot de passe de
Keycloak : une installation créée en `admin` / `admin` (ou `admin` /
`changeme`) le garde, même si `secrets.cfg` porte depuis un mot de passe fort
— et les scripts `setup/keycloak_*.sh`, qui envoient la valeur de ce fichier,
ne s'authentifient plus.

Le changer sans rien écrire sur une ligne de commande — les deux commandes
demandent les mots de passe au terminal (remplacer `admin` par la valeur de
`KEYCLOAK_ADMIN` si elle diffère) :

```bash
# 1. Session admin : demande le mot de passe ACTUEL
docker exec -it ma-keycloak /opt/keycloak/bin/kcadm.sh config credentials \
    --server http://localhost:8080 --realm master --user admin
# 2. Nouveau mot de passe : demandé, jamais affiché
docker exec -it ma-keycloak /opt/keycloak/bin/kcadm.sh set-password \
    -r master --username admin
```

3. Écrire la même valeur dans `setup/secrets.cfg` (`KEYCLOAK_ADMIN_PASSWORD`) :
   c'est elle qu'utilisent `keycloak_user_create.sh`, `keycloak_user_list.sh`,
   `keycloak_passwd_modify.sh` et `keycloak_user_delete.sh`. Si `secrets.cfg`
   porte déjà un mot de passe fort, le plus simple est de saisir celui-là à
   l'étape 2 : il n'y a alors rien à modifier dans le fichier.
4. Vérifier, Keycloak démarré — la commande n'affiche **rien** quand plus
   aucun mot de passe par défaut n'ouvre de compte (sinon une ligne
   `live` ou `pending`, realm, compte, et le code de sortie 3) :

```bash
python3 web/backend/multi_agent/default_credentials.py --keycloak-url http://127.0.0.1:8080
```

Les scripts `keycloak_*.sh` envoient la valeur de `secrets.cfg` (à défaut,
celle de l'environnement, puis `admin`) :

- elle diffère du mot de passe réel de Keycloak — cas d'un `secrets.cfg` fort
  sur un Keycloak resté en `admin` / `admin` : ils échouent (`Failed to get
  admin token`) **tant que les étapes 1 à 3 ne sont pas faites** ;
- c'est un défaut publié (`admin`, `changeme`, ou aucune valeur) et Keycloak
  l'accepte : ils fonctionnent, et l'annoncent par un avertissement à chaque
  exécution.

### Comptes par défaut des installations existantes

Jusqu'à v3.3.2, l'import du realm créait `dev1` (rôle `admin`), `dev2` et
`viewer` avec des mots de passe écrits dans le dépôt public. Un realm importé
n'est jamais réimporté : **après une mise à jour ces comptes existent
toujours**, avec ce mot de passe tant que personne ne l'a changé.

Les scripts ci-dessous s'authentifient avec le mot de passe admin : régler
**d'abord** « Mot de passe admin de Keycloak » (étapes 1 à 3), sinon ils
répondent `Failed to get admin token`.

```bash
./setup/keycloak_user_list.sh                   # comptes du realm
./setup/keycloak_passwd_modify.sh <compte> -    # nouveau mot de passe, lu sur stdin
./setup/keycloak_user_delete.sh <compte>        # ou retirer le compte
```

Deux garde-fous en attendant :

- le relais de login du dashboard **refuse** ces mots de passe (`changeme`,
  `viewer123`, `admin`) quel que soit le compte — HTTP 403
  `default_password_refused`. Un compte légitime qui en porte un doit en
  changer pour se reconnecter ;
- `./scripts/infra.sh start` essaie chaque couple publié sur le Keycloak
  local et termine par des lignes rouges, une par compte encore ouvert
  (dashboard et admin du realm `master`). Pour ne pas lancer cet audit :
  `MA_SKIP_DEFAULT_CREDENTIALS_AUDIT=1` (environnement ou `setup/secrets.cfg`).

Le refus du relais ne protège pas Keycloak lui-même : tant qu'un compte garde
son mot de passe par défaut, tout processus local peut s'en servir directement
sur `127.0.0.1:8080`.

---

## Gestion des utilisateurs

```bash
# Créer un utilisateur — rôle optionnel : admin | operator | viewer
./setup/keycloak_user_create.sh <username> <password|-> [rôle]

# Lister les utilisateurs
./setup/keycloak_user_list.sh

# Changer un mot de passe
./setup/keycloak_passwd_modify.sh <username> <new-password|->

# Supprimer un utilisateur
./setup/keycloak_user_delete.sh <username>
```

Règles appliquées par ces scripts **avant tout appel à Keycloak** :

| Élément | Règle |
|---------|-------|
| `<username>` | 1 à 63 caractères parmi lettres, chiffres, `.` `_` `@` `-` ; le premier est une lettre ou un chiffre |
| `<password>` | 8 caractères au moins ; refusés : `changeme`, `password`, `admin`, `viewer123` (défauts publiés, que le dashboard refuse aussi), le nom du compte |
| `-` à la place du mot de passe | lu sur stdin (une ligne ; saisie masquée au terminal). **À préférer** : un mot de passe en argument reste visible dans `ps` et dans l'historique du shell le temps de la commande |
| `[rôle]` | `admin`, `operator` ou `viewer` — rien d'autre |

```bash
# Depuis un gestionnaire de mots de passe, sans rien laisser dans ps :
pass show dashboard/alice | ./setup/keycloak_user_create.sh alice - operator
```

Les scripts lisent `setup/secrets.cfg` **sans l'exécuter**, avec le lecteur
commun `scripts/secrets.sh` (celui d'`infra.sh`, `agent.sh` et `web.sh`) : la
valeur est prise littéralement — un `$`, une apostrophe inverse ou `$(…)`
restent du texte. Ils n'en retiennent que les clés `KEYCLOAK_*` dont ils ont
besoin ; toute autre ligne du fichier est sans effet sur eux.

| Ligne | Valeur lue |
|-------|------------|
| `CLÉ=valeur` (clé en majuscules et `_`, en colonne 0) | mot nu, jusqu'au premier blanc |
| `CLÉ="une valeur"` ou `CLÉ='une valeur'` | le contenu des guillemets, tel quel — pas d'échappement |
| `CLÉ=valeur  # note` | le commentaire après un blanc est ignoré |

Un mot de passe qui contient un blanc s'écrit donc entre guillemets ; s'il
contient un `"`, l'entourer d'apostrophes (et inversement) ; un mot de passe
contenant à la fois un blanc, un `"` et une apostrophe ne peut pas s'écrire
dans ce fichier.

Si le fichier est lisible par d'autres comptes, un avertissement donne la
commande `chmod 600 setup/secrets.cfg`. Mots de passe et jetons ne passent
jamais en argument de `curl` (stdin ou descripteur de fichier).

---

## Rôles

| Rôle | Permissions |
|------|------------|
| **admin** | Tout : view, send, restart, kill, configuration |
| **operator** | View + send commands |
| **viewer** | Read only |

Hiérarchie `admin` > `operator` > `viewer`, **appliquée par le backend** à
partir des rôles realm du jeton (claims `roles` et `realm_access.roles`).

```javascript
isAdmin()    // admin
isOperator() // operator || admin
isViewer()   // viewer || operator || admin
```

### Donner un rôle

```bash
# À la création : rôle realm attribué juste après (créé dans le realm s'il manque)
./setup/keycloak_user_create.sh alice - viewer
```

Si l'attribution échoue, le compte tout juste créé est retiré : il ne reste
jamais de compte avec un autre niveau que celui demandé.

Sans troisième argument, le comportement d'avant est conservé : le compte n'a
**aucun rôle** et le script l'annonce en une ligne.

Compte existant : console d'administration (`http://127.0.0.1:8080/admin/`,
*Users → Role mapping*) ou `kcadm.sh` dans le conteneur —

```bash
docker exec -it ma-keycloak /opt/keycloak/bin/kcadm.sh config credentials \
    --server http://localhost:8080 --realm master --user admin   # mot de passe demandé
docker exec -it ma-keycloak /opt/keycloak/bin/kcadm.sh add-roles \
    -r multi-agent --uusername alice --rolename viewer
docker exec -it ma-keycloak /opt/keycloak/bin/kcadm.sh get-roles \
    -r multi-agent --uusername alice
```

### `MA_DEFAULT_ROLE` — comptes sans rôle

Un compte qui n'a **aucun** des trois rôles reçoit le niveau nommé par la
variable d'environnement `MA_DEFAULT_ROLE` du backend :

| Valeur | Effet sur un compte sans rôle |
|--------|-------------------------------|
| `admin` (**défaut**) | accès complet — compatibilité avec les installations dont les comptes n'ont jamais eu de rôle |
| `operator` / `viewer` | ce niveau-là |
| `none` (ou valeur inconnue) | aucun accès |

Tant que `MA_DEFAULT_ROLE` vaut `admin`, **les rôles ne restreignent que les
comptes qui en portent un**. Pour les rendre effectifs :

1. donner un rôle à **chaque** compte (`./setup/keycloak_user_list.sh` pour la
   liste, puis console ou `kcadm.sh add-roles` ci-dessus) — au moins un `admin` ;
2. poser `MA_DEFAULT_ROLE=viewer` (ou `none`) dans l'environnement du backend
   (`setup/secrets.cfg`), puis redémarrer le dashboard ;
3. se reconnecter : le rôle est lu dans le jeton, émis au login.

---

## Configuration du realm

**Fichier** : `web/keycloak/realm-multi-agent.json`

### Client

| Paramètre | Valeur |
|-----------|--------|
| Client ID | `multi-agent-web` |
| Type | Public (pas de secret) |
| Grant types | `password`, `refresh_token` (*direct access grant*) |
| Standard Flow (authorization code) | Non |
| Implicit Flow | Non |
| Service account | Non |
| Redirect URIs | aucune |
| Web Origins | aucune |

Le dashboard ne redirige jamais le navigateur vers Keycloak et n'appelle
Keycloak que depuis le backend : aucune URI de redirection ni origine CORS
n'est nécessaire. L'ancien import (`redirectUris: ["*"]`, `webOrigins: ["*"]`,
flux standard actif) laissait n'importe quel site obtenir un code
d'autorisation pour ce client.

### Realm

| Paramètre | Valeur |
|-----------|--------|
| `sslRequired` | `external` — HTTP accepté seulement depuis la boucle locale et les adresses privées (le backend joint Keycloak sur 127.0.0.1) |
| `bruteForceProtected` | `true` — verrouillage temporaire à partir de 10 échecs (`failureFactor`), +60 s par palier (`waitIncrementSeconds`), 15 min au plus (`maxFailureWaitSeconds`), compteur remis à zéro après 12 h (`maxDeltaTimeSeconds`) ; jamais de verrouillage définitif |
| Rôles realm | `admin`, `operator`, `viewer` |
| Comptes | aucun (voir « Premier compte ») |

### Installation existante — l'import n'est pas rejoué

`--import-realm` n'importe le fichier que si le realm **n'existe pas** : une
machine déjà installée garde son ancien réglage. À vérifier une fois, dans la
console d'administration (`http://127.0.0.1:8080/admin/`, realm `multi-agent`)
ou avec `kcadm.sh` :

1. **Comptes livrés par l'ancien import** (`dev1`, `dev2`, `viewer`) et
   **mot de passe admin de Keycloak** : voir « Mot de passe admin de
   Keycloak » et « Comptes par défaut des installations existantes ».
2. **Client `multi-agent-web`** (*Clients → multi-agent-web → Settings*) :
   *Standard flow* décoché, *Valid redirect URIs* et *Web origins* vides,
   *Direct access grants* coché.
3. **Realm settings** : *Require SSL* = *External requests* ; *Security
   defenses → Brute force detection* activé.
4. **Rôles** : voir « `MA_DEFAULT_ROLE` — comptes sans rôle ».

### Client Scopes (JWT claims)

Le JWT doit contenir `preferred_username`, `email`, `name` et `roles`.
Ces claims sont injectés via les **client scopes** définis dans le realm :

| Scope | Mappers | Claims dans le JWT |
|-------|---------|-------------------|
| `roles` | realm-role-mapper | `roles` (array) |
| `profile` | preferred_username, full name | `preferred_username`, `name` |
| `email` | email | `email` |

**Important** : sans les scopes `profile` et `email` explicitement définis avec `"access.token.claim": "true"`, le JWT ne contient pas `preferred_username` et le username ne s'affiche pas dans le frontend.

`keycloak_user_create.sh` le vérifie à chaque création (test de login) : si le
jeton n'a pas `preferred_username`, il ajoute le scope `profile` et son mapper
au client.

---

## Token refresh

Géré automatiquement par `AuthProvider.jsx` :

| Paramètre | Valeur | Description |
|-----------|--------|-------------|
| Expiration JWT | 300s (5 min) | Défaut Keycloak |
| Refresh margin | 60s | Refresh 60s avant expiration → à ~240s |
| Minimum delay | 10s | Pas de refresh avant 10s |
| Retry on 503 | 30s | Si Keycloak down |
| Refresh token expiré | Logout | Force re-login |

**Cycle** :
1. Login → JWT (5 min) + refresh token
2. À 4 min → auto-refresh via `refresh_token`
3. Nouveau JWT (5 min) + nouveau refresh token
4. Boucle infinie tant que Keycloak est up

---

## Architecture

### Docker Compose

```yaml
keycloak:
  # Version épinglée (C2) — voir web/docker-compose.yml pour le digest exact
  image: quay.io/keycloak/keycloak:26.8.2
  environment:
    - KC_BOOTSTRAP_ADMIN_USERNAME=${KEYCLOAK_ADMIN:-admin}
    - KC_BOOTSTRAP_ADMIN_PASSWORD=${KEYCLOAK_ADMIN_PASSWORD:?défini dans setup/secrets.cfg}
    - KC_DB=dev-file
    - KC_DB_USERNAME=${KEYCLOAK_DB_USERNAME:-sa}
    - KC_DB_PASSWORD=${KEYCLOAK_DB_PASSWORD:-password}
    - KC_HEALTH_ENABLED=true
    - KC_HTTP_ENABLED=true
    - KC_HOSTNAME=${KEYCLOAK_PUBLIC_URL:-http://keycloak:8080}
    - KC_PROXY_HEADERS=xforwarded
  command: start --import-realm
  volumes:
    - ./keycloak/realm-multi-agent.json:/opt/keycloak/data/import/realm-multi-agent.json:ro
    - keycloak_data:/opt/keycloak/data
  ports:
    - "127.0.0.1:8080:8080"
    - "127.0.0.1:9000:9000" # management/health Keycloak 26
```

### Proxy backend (FastAPI)

Le frontend appelle `/auth/*`, le backend relaie vers Keycloak les seuls
chemins exacts du realm `multi-agent` (token, logout, discovery) :

```python
@app.api_route("/auth/{path:path}", methods=["GET","POST","PUT","DELETE","OPTIONS"])
async def proxy_keycloak(request, path):
    if path not in _KEYCLOAK_RELAY_PATHS:  # config.py — liste exacte, jamais master ni /admin
        return 403
    url = f"{KEYCLOAK_URL}/{path}"  # KEYCLOAK_URL = http://localhost:8080
    # Forward request, return 503 if Keycloak unreachable
```

Le realm `master` et la console d'administration ne sont jamais publiés :
Keycloak n'écoute que sur 127.0.0.1 (`kcadm.sh` dans le conteneur, ou
`http://127.0.0.1:8080/admin/` par tunnel SSH ; console vérifiée avec
`KEYCLOAK_PUBLIC_URL` vide, pas avec un issuer public).

### Nginx (production Docker)

`/auth/` passe par le backend (cookies HttpOnly) et seulement pour le realm
`multi-agent` (`web/nginx/nginx.conf`) :

```nginx
location /auth/ { return 403; }
location /auth/realms/multi-agent/protocol/openid-connect/ {
    proxy_pass http://backend/auth/realms/multi-agent/protocol/openid-connect/;
}
location /auth/realms/multi-agent/.well-known/ {
    proxy_pass http://backend/auth/realms/multi-agent/.well-known/;
}
```

---

## Persistance des données

Les données utilisateurs sont dans le **volume Docker `keycloak_data`** (ou `ma-keycloak-data` via install_keycloak.sh).

- Un `git pull` ou upgrade **ne les écrase pas**
- Le realm import (`--import-realm`) ne réimporte que si le realm n'existe pas encore
- Pour réinitialiser : supprimer le volume Docker

```bash
# Voir le volume
docker volume ls | grep keycloak

# Réinitialiser (PERD TOUS LES USERS)
docker volume rm ma-keycloak-data
./setup/install_keycloak.sh
./setup/keycloak_user_create.sh <username> - admin   # le realm réimporté n'a aucun compte
```

---

## API Keycloak (référence)

### Endpoints publics (OAuth2)

Un mot de passe ou un jeton placé en argument de `curl` se lit dans `ps` par
tous les comptes de la machine : les exemples le font passer par stdin.

```bash
# Login (password grant) — mot de passe lu sur stdin par --data-urlencode
read -rs PW      # saisie masquée
printf '%s' "$PW" | curl -s -X POST \
  http://localhost:8080/realms/multi-agent/protocol/openid-connect/token \
  -d grant_type=password -d client_id=multi-agent-web -d username=<user> \
  --data-urlencode password@-

# Health check
curl -s http://localhost:9000/health/ready
```

### Admin REST API (nécessite token admin)

```bash
# Obtenir un token admin (mot de passe de setup/secrets.cfg, lu sur stdin)
read -rs PW      # saisie masquée
TOKEN=$(printf '%s' "$PW" | curl -s -X POST \
  http://localhost:8080/realms/master/protocol/openid-connect/token \
  -d grant_type=password -d client_id=admin-cli -d username=admin \
  --data-urlencode password@- | jq -r .access_token)

# Lister les users — l'en-tête Authorization est lu sur stdin (-H @-)
printf 'Authorization: Bearer %s\n' "$TOKEN" | curl -s -H @- \
  http://localhost:8080/admin/realms/multi-agent/users
```

Créer un compte, changer un mot de passe, supprimer un compte : utiliser les
scripts `setup/keycloak_*.sh` (corps JSON encodé, jeton et mot de passe hors
des lignes de commande, nom résolu par correspondance exacte).

---

## Troubleshooting

### Le username ne s'affiche pas dans le header

**Cause** : les scopes `profile`/`email` ne sont pas définis dans `clientScopes` du realm, ou n'ont pas `"access.token.claim": "true"`.

**Fix** : créer un compte avec `./setup/keycloak_user_create.sh` — son test de
login ajoute le scope `profile` (et le mapper `preferred_username`) au client
s'il manque — puis se reconnecter.

Ou vérifier manuellement :
```bash
# Décoder le JWT pour voir les claims
echo "<access_token>" | cut -d. -f2 | base64 -d 2>/dev/null | jq .
# Doit contenir: preferred_username, email, name, roles
```

### `Failed to get admin token` (scripts `keycloak_*.sh`)

**Cause** : `KEYCLOAK_ADMIN_PASSWORD` de `setup/secrets.cfg` n'est pas le mot
de passe admin réel de Keycloak (il n'est appliqué qu'à la création) ; ou la
valeur n'est plus lue comme le shell la lisait — `$`, apostrophe inverse et
`\` y sont littéraux, et une valeur contenant un blanc doit être entre
guillemets (voir « Gestion des utilisateurs »).

**Fix** : « Mot de passe admin de Keycloak ».

### « Account is not fully set up »

Réponse de Keycloak au login (`invalid_grant`) : le mot de passe est bon, mais
une **action requise** attend le compte. Le dashboard ne se connecte que par
mot de passe (direct grant) : il n'a aucune page où la remplir, et affiche un
refus d'identifiants.

**Cause 1 — le realm exige un profil complet.** Un realm importé par
Keycloak ≥ 24 (relevé sur l'image 26.8.2 du dépôt) a l'action requise
`VERIFY_PROFILE` active (e-mail, prénom et nom obligatoires) : un compte fait
d'un nom et d'un mot de passe y est refusé à chaque login. Si l'action est
déjà désactivée dans le realm, les scripts ne changent rien. `keycloak_user_create.sh` et `keycloak_passwd_modify.sh` le
voient à leur test de login, désactivent cette action **dans le realm**,
l'annoncent une fois (`[WARN] Realm '…' asked every account for a complete
profile … — disabled in the realm`) et rejouent le test. Rien d'autre du realm
n'est modifié. À la main :

```bash
# 1. Session admin : demande le mot de passe admin de Keycloak
docker exec -it ma-keycloak /opt/keycloak/bin/kcadm.sh config credentials \
    --server http://localhost:8080 --realm master --user admin
# 2. Désactiver l'action dans le realm (enabled=true pour la rétablir)
docker exec -it ma-keycloak /opt/keycloak/bin/kcadm.sh update \
    authentication/required-actions/VERIFY_PROFILE -r multi-agent -s enabled=false
```

**Cause 2 — une action requise est posée sur le compte lui-même**
(`UPDATE_PROFILE`, `VERIFY_EMAIL`, `CONFIGURE_TOTP`… ajoutées depuis la console
Keycloak). Les scripts n'y touchent pas ; ils préviennent : `[WARN] … but
Keycloak refuses … login: « Account is not fully set up »`. La retirer dans la
console (Users → le compte → Required user actions), ou :

```bash
# Après l'étape 1 ci-dessus : comptes, identifiants et actions en attente
docker exec -it ma-keycloak /opt/keycloak/bin/kcadm.sh get users \
    -r multi-agent --fields id,username,requiredActions
docker exec -it ma-keycloak /opt/keycloak/bin/kcadm.sh update users/<id> \
    -r multi-agent -s 'requiredActions=[]'
```

### Keycloak 503 au login

**Cause** : Keycloak n'est pas démarré.

```bash
docker ps | grep keycloak          # Container tourne ?
curl -s http://localhost:9000/health/ready  # Prêt ?
./setup/install_keycloak.sh    # Relancer si nécessaire
```

### Token expiré, pas de refresh

**Cause** : version simplifiée de AuthProvider sans auto-refresh.

**Fix** : vérifier que `AuthProvider.jsx` contient `REFRESH_MARGIN_S`, `refreshAccessToken()`, et `applyTokens()`.

### Realm non importé

**Cause** : le realm existe déjà dans le volume → Keycloak ne réimporte pas.

```bash
# Supprimer et recréer
docker stop ma-keycloak && docker rm ma-keycloak
docker volume rm ma-keycloak-data
./setup/install_keycloak.sh
./setup/keycloak_user_create.sh <username> - admin   # le realm réimporté n'a aucun compte
```

---

## Valeurs de référence

| Paramètre | Valeur |
|-----------|--------|
| Image | `quay.io/keycloak/keycloak:26.8.2` (épinglée par digest, voir infra.sh) |
| Port | `127.0.0.1:8080` |
| Admin | `admin` / mot de passe fort dans `setup/secrets.cfg` — appliqué à la création seulement, voir « Mot de passe admin de Keycloak » |
| Realm | `multi-agent` |
| Client ID | `multi-agent-web` |
| Mode | `start` (production) |
| Health | `GET /health/ready` |
| Volume | `ma-keycloak-data` ou `keycloak_data` |
| Proxy timeout | 30s (backend FastAPI) |
| JWT expiration | 300s (défaut Keycloak) |
| Refresh margin | 60s avant expiration |
