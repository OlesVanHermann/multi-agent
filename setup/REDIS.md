# Redis — Setup Multi-Agent

## Vue d'ensemble

Redis est utilisé pour la communication inter-agents via **Redis Streams**.
Il tourne en container Docker local, accessible uniquement en localhost.

---

## Démarrage (recommandé)

```bash
./scripts/infra.sh start
```

Ce script démarre `ma-redis` automatiquement si absent, avec le mot de passe
`REDIS_PASSWORD` de `setup/secrets.cfg`.

---

## Authentification (obligatoire)

Écrire dans `agent:<id>:inbox`, c'est faire exécuter des commandes à un agent
lancé sans confirmation de permissions. « Localhost uniquement » ne suffit
pas : tout process local, et tout conteneur du réseau docker, atteint Redis.

- `REDIS_PASSWORD` dans `setup/secrets.cfg` (`openssl rand -hex 24` ; ni
  espace, ni guillemet double, ni antislash).
- `infra.sh start` et `setup/install_redis.sh` **refusent de créer** un Redis
  sans mot de passe. Le mot de passe passe par l'environnement du conteneur,
  jamais par une ligne de commande (lisible dans `ps`).
- Une instance qui accepte les commandes anonymes est signalée à chaque
  `infra.sh start` ; c'est une erreur bloquante si `REDIS_PASSWORD` est défini
  (conteneur créé avant le mot de passe : il ne protège rien).
- Assumer un Redis ouvert : `MA_ALLOW_REDIS_NOAUTH=1` dans `setup/secrets.cfg`.

Passer une installation existante sous mot de passe :

```bash
./scripts/infra.sh stop
# setup/secrets.cfg : REDIS_PASSWORD=<valeur de : openssl rand -hex 24>
docker rename ma-redis ma-redis-sans-auth     # conteneur créé sans mot de passe
# Redis natif : « requirepass <même valeur> » dans /etc/redis/redis.conf,
#               puis sudo systemctl restart redis-server
./scripts/infra.sh start
```

---

## Démarrage manuel

```bash
./setup/install_redis.sh        # lit REDIS_PASSWORD dans setup/secrets.cfg
```

```bash
# Vérifier (authentifié par setup/secrets.cfg)
./scripts/redis.sh PING         # → PONG
redis-cli ping                  # → NOAUTH Authentication required.
```

---

## Paramètres

| Paramètre | Valeur |
|-----------|--------|
| Image | `redis:8-alpine` |
| Container | `ma-redis` |
| Port | `127.0.0.1:6379` (localhost uniquement) |
| Volume | `ma-redis-data` |
| Persistance | `appendonly yes` (AOF) |
| Password | `REDIS_PASSWORD` de `setup/secrets.cfg` (obligatoire) |
| Restart | `unless-stopped` |

---

## Structure des clés

Les adresses sont canoniques et indépendantes de l'installation.

| Clé | Type | Description |
|-----|------|-------------|
| `agent:{id}:inbox` | Stream | Messages entrants d'un agent |
| `agent:{id}` | Hash | Statut heartbeat (IDLE/WORKING/BLOCKED) |
| `agent:{id}:outbox` | Stream | Réponses d'un agent |

Une instance multi-agent utilise son propre Redis ; aucun préfixe variable ne
doit être ajouté aux clés.

---

## Commandes utiles

```bash
# Ping
./scripts/redis.sh ping

# Voir tous les streams d'agents
./scripts/redis.sh --scan --pattern 'agent:*:inbox'

# Lire les messages d'un agent
./scripts/redis.sh XRANGE agent:300:inbox - +

# Envoyer un message manuellement
./scripts/redis.sh XADD agent:300:inbox '*' prompt "go" from_agent "cli" timestamp "$(date +%s)"

# Voir le statut de tous les agents
./scripts/redis.sh --scan --pattern 'agent:*' | xargs -I{} ./scripts/redis.sh HGETALL {}

# Flusher (ATTENTION : efface tout)
./scripts/redis.sh FLUSHALL
```

---

## Gestion du container

```bash
# Démarrer
docker start ma-redis

# Arrêter
docker stop ma-redis

# Logs
docker logs ma-redis

# Supprimer (conserve le volume)
docker rm ma-redis

# Supprimer le volume (PERD LES DONNÉES)
docker volume rm ma-redis-data
```

---

## Troubleshooting

| Symptôme | Vérification |
|----------|-------------|
| `./scripts/redis.sh PING` échoue | `docker ps \| grep ma-redis` — container tourne ? |
| Port 6379 déjà occupé | `sudo ss -tlnp \| grep 6379` — autre Redis actif ? |
| Container absent de `docker ps` | `docker ps -a \| grep ma-redis` — stoppé ? → `docker start ma-redis` |
| Données perdues au restart | Normal si `FLUSHALL` lancé par `infra.sh start` (flush au démarrage frais) |

---

## Valeurs de référence

| Paramètre | Valeur |
|-----------|--------|
| Image | `redis:8-alpine` |
| Port | `127.0.0.1:6379` |
| Container | `ma-redis` |
| Volume | `ma-redis-data` |
| Auth | `REDIS_PASSWORD` (obligatoire ; `MA_ALLOW_REDIS_NOAUTH=1` pour y renoncer) |
| Flush au start | Oui (via `infra.sh start`) |
