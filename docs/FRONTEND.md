# Multi-Agent Frontend - Spécifications

## Vue d'ensemble

Interface web pour gérer et monitorer les 1000 agents multi-agent sans avoir 1000 terminaux ouverts.

---

## Architecture

```
┌─────────────────────────────────────────────────────────────────────┐
│                           NGINX                                      │
│                       (reverse proxy)                                │
├─────────────────────────────────────────────────────────────────────┤
│  /                 → Frontend React (static)                         │
│  /api/*            → Backend FastAPI :8050                           │
│  /ws/terminal/*    → Backend → ttyd (WebSocket)                      │
│  /auth/*           → Backend → Keycloak (realm multi-agent)          │
└─────────────────────────────────────────────────────────────────────┘
                                │
               ┌────────────────┼────────────────┐
               │                │                │
        ┌──────▼──────┐  ┌──────▼──────┐  ┌──────▼──────┐
        │  Keycloak   │  │   FastAPI   │  │    Redis    │
        │    :8080    │  │    :8050    │  │    :6379    │
        │             │  │             │  │             │
        │ - Auth      │  │ - API REST  │  │ - Streams   │
        │ - JWT       │  │ - WebSocket │  │ - Status    │
        │ - Roles     │  │ - ttyd pool │  │             │
        └─────────────┘  └──────┬──────┘  └─────────────┘
                                │
                        ┌───────▼───────┐
                        │  tmux sessions │
                        │  agent-100...  │
                        │  agent-900...  │
                        └───────────────┘
```

---

## Interface utilisateur

```
┌─────────────────────────────────────────────────────────────────────────────────────────────┐
│  MULTI-AGENT DASHBOARD                                         [dev1] [Logout]              │
├───────────────────────┬─────────────────────────────────┬───────────────────────────────────┤
│   AGENTS (1000)       │   CONTROL PLANE (100/900)       │   AGENT SÉLECTIONNÉ              │
│                       │                                 │   [▼ Agent 300 - Developer]      │
│  ┌──┬──┬──┬──┬──┬──┐  │  ┌─────────────────────────┐    │  ┌─────────────────────────────┐ │
│  │00│01│02│03│04│05│  │  │ $ agent-100             │    │  │ $ agent-300                 │ │
│  ├──┼──┼──┼──┼──┼──┤  │  │                         │    │  │                             │ │
│  │  │  │  │  │  │  │  │  │ HEARTBEAT 300 | WORKING │    │  │ Analyzing example.com...    │ │
│  │🟢│🟢│🟢│🟢│🟢│🟢│  │  │ HEARTBEAT 301 | IDLE    │    │  │ Found 479 pages             │ │
│  ├──┼──┼──┼──┼──┼──┤  │  │ HEARTBEAT 302 | WORKING │    │  │ Downloading: 234/479        │ │
│  │  │  │  │  │  │  │  │  │                         │    │  │ ████████████░░░░░░ 49%     │ │
│  │🟢│🟠│🟢│🟢│🟢│🟢│  │  │ FROM:300|DONE example   │    │  │                             │ │
│  └──┴──┴──┴──┴──┴──┘  │  │ SUCCESS - 479 pages     │    │  │                             │ │
│                       │  │                         │    │  │                             │ │
│  0XX Super-Masters 🟢 │  │ Dispatching to 306...   │    │  │                             │ │
│  1XX Masters       🟢 │  │                         │    │  │                             │ │
│  2XX Explorers     🟢 │  │ > send 306 "extract"    │    │  │ > _                         │ │
│  3XX Developers    🟠 │  │                         │    │  │                             │ │
│  4XX Integrators   🟢 │  └─────────────────────────┘    │  └─────────────────────────────┘ │
│  5XX Testers       🟢 │                                 │                                  │
│  6XX Releasers     🟢 │  [Send] [Clear] [Restart]       │  [Send] [Clear] [Restart]        │
│  9XX Architects    🟢 │                                 │                                  │
├───────────────────────┴─────────────────────────────────┴───────────────────────────────────┤
│  STATUS: 8 agents running | 1 active | Redis: ✓ | Last update: 2s ago          [Refresh]   │
└─────────────────────────────────────────────────────────────────────────────────────────────┘
```

### 3 colonnes

| Colonne | Contenu | Interaction |
|---------|---------|-------------|
| **Gauche** | Grille des agents (carrés colorés) | Clic = sélectionne agent pour colonne droite |
| **Centre** | Terminal Control Plane (100 ou 900) | Input/output direct via ttyd |
| **Droite** | Terminal agent sélectionné (200-800) | Input/output direct via ttyd |

### Légende couleurs

| Couleur | État | Description |
|---------|------|-------------|
| 🟢 Vert | IDLE | Agent en attente, pas de tâche |
| 🟠 Orange | WORKING | Agent en cours d'exécution |
| 🔴 Rouge | BLOCKED/ERROR | Agent bloqué ou en erreur |
| ⚫ Gris | STOPPED | Session tmux arrêtée |

---

## Structure du projet

```
multi-agent/
└── web/
    ├── docker-compose.yml
    ├── nginx/
    │   └── nginx.conf
    ├── keycloak/
    │   └── realm-multi-agent.json
    ├── backend/
    │   ├── Dockerfile
    │   ├── requirements.txt
    │   ├── server.py          # FastAPI principal
    │   ├── auth.py            # Validation JWT Keycloak
    │   └── ttyd_pool.py       # Gestion pool ttyd
    └── frontend/
        ├── package.json
        ├── vite.config.js
        ├── index.html
        └── src/
            ├── main.jsx
            ├── App.jsx
            ├── AuthProvider.jsx
            ├── components/
            │   ├── AgentGrid.jsx
            │   ├── Terminal.jsx
            │   └── StatusBar.jsx
            └── index.css
```

---

## Stack technique

| Composant | Technologie |
|-----------|-------------|
| Frontend | React + Vite |
| Terminal web | ttyd + xterm.js |
| Backend | FastAPI (Python) |
| Auth | Keycloak (local) |
| Communication | Redis Streams + WebSocket |
| Reverse proxy | Nginx |
| Conteneurs | Docker Compose |

---

## API Backend

### REST

```
GET  /api/agents              → Liste agents avec statut
GET  /api/agent/{id}          → Détails d'un agent
POST /api/agent/{id}/send     → Envoyer message à un agent
POST /api/agent/{id}/restart  → Redémarrer un agent
POST /api/agent/{id}/update   → Relancer le CLI en reprenant sa session
```

Le bouton **update** de l'en-tête du terminal appelle `/update` : nouvelle
version du CLI, même conversation, même profil (voir `docs/ENGINES.md`,
section `update`). Un agent pas au repos (tour en cours, question, menu…), un
bridge à recharger ou un profil changé donnent un refus 409 sans effet,
affiché tel quel ; aucun forçage n'est proposé.

### WebSocket

```
WS /ws/messages               → Stream temps réel des messages inter-agents
WS /ws/terminal/{agent_id}    → Terminal interactif (proxy ttyd)
```

---

## Authentification

### Keycloak local

```json
{
  "realm": "multi-agent",
  "clients": ["multi-agent-web"],
  "roles": ["admin", "operator", "viewer"],
  "users": [
    { "username": "dev1", "roles": ["admin"] }
  ]
}
```

### Flux

```
Frontend → Keycloak (login) → JWT token
Frontend → Backend (+ JWT) → Validation locale (clé publique)
```

### Rôles

| Rôle | Droits |
|------|--------|
| admin | Tout (view, send, restart, kill) |
| operator | View + send commands |
| viewer | Read only |

---

## Fonctionnalités

### Login Keep Alive et usage

Le panneau Keepalive affiche une ligne compacte par profil : profil, login
tronqué à 15 caractères, état, sliders de quotas et action Start/Stop. Les
libellés et resets restent disponibles au survol. Les détails secondaires
(organisation, modèle, CWD, version CLI) restent dans le snapshot sans
encombrer le tableau.

Chaque en-tête de fenêtre Agent résout le slot neutre `login1a…login4b` vers
son profil moteur effectif (`claude1a` ou `codex1a`) et affiche ce profil suivi
uniquement des sliders et pourcentages. La requête part dès le premier rendu
avec le client authentifié, puis est rafraîchie toutes les 15 secondes.

`Start` collecte les données avant de rendre la main. Une session déjà active
sans snapshot valide est sondée à l'ouverture du panneau. Le sweep périodique
reste fixé par `MA_KEEPALIVE_SWEEP_MIN` (défaut 720 minutes).

### Historique des prompts : user / agent / both

Le bouton « historique » d'un terminal affiche les **100 derniers messages**
de `prompts/…/<id>.history` (un message sur plusieurs lignes compte pour un).
Le filtre est global, dans [login & model], ligne tmux, après « scrollback » :
`history : [user] [agent] [both]` (défaut `both`, persisté dans
`prompts/history.view`, `GET/POST /api/config/history-view`).

- `user` : prompts tapés à la main dans le dashboard ;
- `agent` : tout ce qui arrive par le bus (autres agents, pont au démarrage,
  watchdog, crontab, `send.sh` — expéditeur `cli` compris) ;
- `both` : les deux, plus les anciennes lignes `date | texte` sans source.

Le filtre ne change que l'affichage : le fichier reçoit toujours les deux
sortes, en blocs `U-` / `U: …` / `U-` et `A- <date> de <expéditeur>` /
`A: …` / `A-` (format : `scripts/agent-bridge/prompt_history.py`).

### MVP (v1)

- [ ] Grille agents avec statut couleur
- [ ] Terminal Control Plane (100/900)
- [ ] Terminal agent sélectionné
- [ ] Auth Keycloak
- [ ] Refresh automatique statut

### v2 (futures)

- [ ] Timeline messages entre agents (graphe visuel)
- [ ] Boutons kill/restart groupés
- [ ] Filtres par type d'agent
- [ ] Export logs
- [ ] Mode sombre/clair
- [ ] Notifications (agent bloqué, erreur)

---

## Lancement

**Rebuild à chaud** : le backend monte les routes statiques
inconditionnellement et résout les fichiers à la requête
(`web/backend/server.py`). Pendant un `npm run build` / `web.sh rebuild`,
`/` répond `503 Retry-After: 5` et les assets `404`, puis tout revient en
`200` dès que `dist/` est reconstruit — sans redémarrage du backend, même
si systemd le relance en plein rebuild.

```bash
# 1. Build frontend
cd web/frontend
npm install
npm run build

# 2. Lancer les services
cd ..
docker-compose up -d

# 3. Accéder
# → http://localhost
# → Login : aucun compte par défaut. Créer le premier (mot de passe lu sur stdin) :
#   ./setup/keycloak_user_create.sh <username> - admin
```

### Durcissement systemd : ReadWritePaths obligatoires

Si le backend tourne sous une unité systemd durcie (`ProtectHome=read-only`
ou `ProtectSystem=strict`), il faut autoriser explicitement **tous** les
répertoires que le backend écrit — sinon les endpoints échouent en 500
silencieux (`[Errno 30] Read-only file system`), vécu sur l'upload :

```ini
[Service]
EnvironmentFile=%h/multi-agent/setup/secrets.cfg
ReadWritePaths=%h/multi-agent/logs
ReadWritePaths=%h/multi-agent/uploads
ReadWritePaths=%h/multi-agent/crontab
ReadWritePaths=%h/multi-agent/keepalive
ReadWritePaths=%h/multi-agent/prompts
```

Écritures du backend par répertoire : `logs/` (logs frontend B7),
`uploads/` (`/api/upload`), `crontab/` (prompts planifiés),
`keepalive/` (`.active`/`.suspended` + fichiers du sweep),
`prompts/` (`*.model`, `*.login`, `*.effort`, `*.notes`, `*.history`,
`tmux.width`, `history.view` et `favoris-*.json`). Le modèle de drop-in versionné est
`setup/multiagent-dashboard-hardening.conf.example`.
Vérifier après déploiement depuis le namespace réel du service :

```bash
sudo systemd-run -p JoinsNamespaceOf=multiagent-dashboard.service -p ProtectHome=read-only \
  --wait -P touch ~/multi-agent/uploads/.rw-test

./scripts/check-dashboard-systemd.sh
```

---

## Intégration avec multi-agent existant

Le frontend se branche sur :

1. **Redis** - Déjà utilisé pour la communication inter-agents
2. **tmux** - Sessions `agent-{id}` existantes
3. **Heartbeat** - Données de statut déjà envoyées au Master (100)

Aucune modification du code agent existant requise.

---

*Document créé : Janvier 2026*
