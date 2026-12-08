# CDP Bridge — Chrome Extension

> Remplace `--remote-debugging-port=9222` par une extension Chrome.  
> Même API, mêmes commandes, mais Google ne bloque plus le login.

## Le Problème

```
Chrome + --remote-debugging-port=9222
  → Google détecte l'automation
  → Login bloqué / verification supplémentaire
```

## La Solution

```
Chrome NORMAL + Extension CDP Bridge
  → chrome.debugger API = même puissance que CDP
  → Google ne détecte rien
  → Login fonctionne normalement
```

## Architecture

```
┌─────────────────────┐          ┌────────────────────┐          ┌──────────────────────┐
│  chrome-bridge.py   │  HTTP    │  Native Host       │  pipes   │  Extension Chrome    │
│  (drop-in replace   │ ◄──────► │  (Node.js)         │ ◄──────► │  (service worker)    │
│   chrome-shared.py) │ :9222    │  cdp-bridge-host.js│ stdin/   │                      │
│                     │          │                    │ stdout   │  chrome.debugger     │
│  Même CLI:          │          │  Endpoints:        │          │  chrome.tabs         │
│  tab, goto, click,  │          │  /json             │          │  chrome.alarms       │
│  screenshot, etc.   │          │  /command           │          │                      │
└─────────────────────┘          └────────────────────┘          └──────────────────────┘
```

### Flux d'une commande

```
1. python3 chrome-bridge.py screenshot out.png
2. → HTTP POST http://localhost:9222/command
     {"action": "screenshot", "params": {"tabId": 42}}
3. → Node.js écrit sur stdout (pipe vers Chrome)
     [4 bytes longueur][JSON]
4. → Chrome lit le pipe, déclenche port.onMessage dans le service worker
5. → Extension exécute chrome.debugger.sendCommand("Page.captureScreenshot")
6. → Résultat remonte : extension → port.postMessage → stdout → Node.js stdin
7. → Node.js renvoie la réponse HTTP à Python
8. → Python décode le base64, écrit out.png
```

## Installation (macOS)

### Étape 1 — Charger l'extension dans Chrome

1. Ouvrir `chrome://extensions` dans Chrome
2. Activer **Mode développeur** (toggle en haut à droite)
3. Cliquer **Charger l'extension non empaquetée**
4. Sélectionner le dossier `extension/`
5. **Copier l'ID** affiché sous "CDP Bridge" (32 lettres)

### Étape 2 — Installer le Native Host

```bash
chmod +x install.sh
./install.sh <extension-id>
```

Le script :
- Écrit un lanceur privé (chemin de `node` de cette machine) dans
  `~/.config/cdp-bridge/` — rien n'est écrit dans le dépôt
- Génère le manifest native messaging avec l'ID de l'extension
- L'installe dans `~/Library/Application Support/Google/Chrome/NativeMessagingHosts/`

### Étape 3 — Redémarrer Chrome

Fermer et rouvrir Chrome. L'extension se connecte automatiquement au native host.
À son premier démarrage, le host crée son jeton d'accès :
`~/.config/cdp-bridge/token` (voir [Contrôle d'accès](#contrôle-daccès)).

### Étape 4 — Tester

```bash
# Le jeton est remis à curl par un descripteur (-H @<(...), bash ou zsh) :
# sur la ligne de commande, il se lirait dans ps.

# Vérifier que le bridge tourne
curl -s -H @<(printf 'Authorization: Bearer %s\n' "$(cat ~/.config/cdp-bridge/token)") http://localhost:9222/health

# Lister les onglets
curl -s -H @<(printf 'Authorization: Bearer %s\n' "$(cat ~/.config/cdp-bridge/token)") http://localhost:9222/json

# Tester depuis Python (lit le jeton tout seul)
python3 chrome-bridge.py status
python3 chrome-bridge.py tab https://www.google.com
python3 chrome-bridge.py screenshot test.png
```

## Migration depuis chrome-shared.py

**Le changement est minimal** — juste remplacer le nom du script :

```bash
# AVANT (CDP direct — login Google bloqué)
python3 chrome-shared.py tab https://google.com
python3 chrome-shared.py screenshot out.png
python3 chrome-shared.py click "#login"

# APRÈS (Extension bridge — login OK)
python3 chrome-bridge.py tab https://google.com
python3 chrome-bridge.py screenshot out.png
python3 chrome-bridge.py click "#login"
```

**Toutes les commandes sont identiques.** La classe `CDP` et la fonction `get_cdp()` ont la même interface.

## Commandes disponibles

Identiques à chrome-shared.py :

| Catégorie | Commandes |
|-----------|-----------|
| **Tabs** | `tab <url>`, `get`, `close`, `list`, `status` |
| **Navigation** | `goto <url>`, `reload`, `back`, `forward`, `url`, `title` |
| **Lecture** | `read <f>`, `read-text <f>`, `read-element <sel> <f>`, `read-attr <sel> <attr>`, `read-links`, `eval <expr>` |
| **Click** | `click <sel>`, `click-text <txt>`, `dblclick <sel>`, `hover <sel>` |
| **Input** | `type <sel> <txt>`, `fill <sel> <txt>`, `clear <sel>`, `press <key>` |
| **Forms** | `select <sel> <val>`, `check <sel>`, `uncheck <sel>`, `submit` |
| **Scroll** | `scroll <dir>`, `scroll-to <sel>` |
| **Wait** | `wait <s>`, `wait-element <sel>`, `wait-hidden <sel>`, `wait-text <txt>` |
| **Capture** | `screenshot <f>`, `screenshot-full <f>`, `pdf <f>` |
| **Images** | `read-images [f]`, `capture-element <sel> <f>`, `download-images <dir>` |

## API HTTP (pour intégration custom)

Le native host expose ces endpoints sur `http://localhost:9222` :

```bash
# CDP-compatible
GET  /json              # Liste des onglets
GET  /json/version      # Version info
PUT  /json/new?<url>    # Créer un onglet (POST accepté)
POST /json/close/<id>   # Fermer un onglet (PUT accepté) — <id> entier obligatoire

# Extension bridge
POST /command           # Commande générique
     {"action": "screenshot", "params": {"tabId": 42}}

# Raccourcis
POST /navigate          # {"tabId": 42, "url": "https://..."}
POST /screenshot        # {"tabId": 42, "fullPage": true}
POST /pdf               # {"tabId": 42}
POST /eval              # {"tabId": 42, "expression": "document.title"}

# Monitoring
GET  /health            # État du bridge
```

`GET` ne sert qu'aux lectures (`/json`, `/json/version`, `/health`). Tout ce qui
agit sur le navigateur exige `POST` ou `PUT` (sinon `405`) ; un corps doit être
en `Content-Type: application/json` (sinon `415`).

### Contrôle d'accès

Ce port pilote le vrai Chrome de l'opérateur. Chaque requête, lecture comprise,
doit porter le jeton — jamais dans l'URL :

```
Authorization: Bearer <jeton>
```

- **Jeton** : créé par le native host à son premier démarrage (32 octets
  aléatoires) dans `~/.config/cdp-bridge/token` (`$XDG_CONFIG_HOME/cdp-bridge/token`
  si défini), fichier `600` dans un répertoire `700`. `chrome-bridge.py` et
  `crawl3.py` le lisent tout seuls : rien à configurer.
- **Fichier lisible par d'autres** (ou appartenant à un autre compte, ou lien
  symbolique) : le host refuse de démarrer, le client l'ignore. Corriger avec
  `chmod 600`.
- **Sans jeton valide** : `401`.
- **Surcharges**, à poser côté host ET côté client : `CDP_BRIDGE_TOKEN_FILE`
  (autre emplacement) ou `CDP_BRIDGE_TOKEN` (valeur fournie par l'environnement).
- **Toujours actifs, même sans jeton** : `Host` autre que `127.0.0.1:9222`,
  `localhost:9222` ou `[::1]:9222` → `403` ; en-tête `Origin`, ou
  `Sec-Fetch-Site` autre que `none` → `403` (requête émise par une page web) ;
  identifiant d'onglet non entier → `400` — `close` ne retombe jamais sur
  l'onglet actif.
- **Opt-out** pour d'anciens outils : `CDP_BRIDGE_ALLOW_NO_TOKEN=1` dans
  l'environnement du native host (à exporter dans
  `~/.config/cdp-bridge/native-host-launcher.sh`, réécrit par `install.sh`).
  Il ne coupe que le jeton. Déconseillé : tout processus local peut alors
  piloter le navigateur.

## Périmètre et permissions (D2)

L'extension est volontairement réduite au strict nécessaire :

| Permission | Pourquoi |
|------------|----------|
| `debugger` | Cœur du bridge : `chrome.debugger.attach` + `sendCommand` (CDP) |
| `tabs` | Créer/fermer/lister les onglets, lire url/titre (`chrome.tabs.*`) |
| `nativeMessaging` | Connexion au native host (`chrome.runtime.connectNative`) |
| `alarms` | Keepalive du service worker (reconnexion toutes les ~25 s) |

**Pas de `host_permissions`** (ni `<all_urls>`, ni liste de domaines) :
`chrome.debugger` n'en a pas besoin pour s'attacher à un onglet web, et
l'extension n'injecte aucun content script (`scripting` retiré). Retirés
également car non utilisés dans le code : `activeTab`, `downloads`,
`pageCapture`, `storage`.

### Risque résiduel

`chrome.debugger` reste une permission puissante : une fois attachée à un
onglet, l'extension peut lire et injecter sur la page de cet onglet (c'est
sa fonction). Mitigations en place :

- Les commandes ne viennent que du native host, dont le manifest
  (`allowed_origins`) est épinglé à l'ID exact de cette extension —
  aucune autre extension ni page web ne peut lui parler.
- Le native host écoute uniquement sur `127.0.0.1:9222`, exige un jeton sur
  chaque requête, vérifie `Host`, refuse `Origin` / `Sec-Fetch-Site` et n'émet
  aucun en-tête CORS : injoignable depuis le réseau ou depuis une page web
  (voir [Contrôle d'accès](#contrôle-daccès)).
- Chemin du host : `~/.config/cdp-bridge/native-host-launcher.sh` (généré par
  `install.sh`, hors dépôt) → `native-host/cdp-bridge-launcher.sh` (versionné,
  se localise seul) → `node native-host/cdp-bridge-host.js`.
- L'attache debugger est visible (barre jaune, voir ci-dessous) et
  détachable par onglet (`detach`).

Chrome bloque par construction l'attache sur `chrome://*` et le Web Store.

## La barre jaune

Quand l'extension utilise `chrome.debugger.attach()`, Chrome affiche :
> **"CDP Bridge est en train de déboguer ce navigateur"**

C'est **normal et inoffensif**. Cette barre :
- ✅ N'empêche PAS le login Google
- ✅ N'est PAS détectée comme automation
- ❌ Est visible (cosmétique uniquement)

L'extension garde le debugger attaché pendant l'utilisation.

## Différences avec chrome-shared.py

| Aspect | chrome-shared.py | chrome-bridge.py |
|--------|-----------------|-----------------|
| Transport | WebSocket CDP direct | HTTP → Native Messaging → chrome.debugger |
| Chrome requis | `--remote-debugging-port=9222` | Chrome normal + extension |
| Google login | ❌ Bloqué/détecté | ✅ Fonctionne |
| Dépendances | `websocket-client` | Aucune (stdlib Python) |
| Latence | ~5ms par commande | ~20-50ms par commande |
| Barre jaune | Non | Oui (cosmétique) |
| Redis | Supporté | Supporté (identique) |
| Multi-agent | Supporté | Supporté (identique) |

## Dépannage

### Le bridge ne répond pas (`curl: Connection refused`)

Avec `curl -s`, l'échec est muet : aucune sortie, code de retour 7.

1. Vérifier que Chrome est ouvert
2. Vérifier l'extension dans `chrome://extensions` (doit être active)
3. Vérifier les logs : clic droit sur l'extension → "Inspecter le service worker"
4. Vérifier le manifest : `cat ~/Library/Application\ Support/Google/Chrome/NativeMessagingHosts/com.cdpbridge.host.json`

### `401 Unauthorized`

Le jeton manque ou ne correspond pas : vérifier `~/.config/cdp-bridge/token`
(mode `600`, créé au démarrage du host — redémarrer Chrome s'il est absent).

### L'extension ne se connecte pas au native host

- Vérifier que l'ID dans le manifest correspond à celui de l'extension
- Vérifier que Node.js est installé : `which node`
- Relancer Chrome après l'installation

### Port 9222 déjà utilisé

Si Chrome tourne encore avec `--remote-debugging-port=9222` :
```bash
# Trouver et tuer le process
lsof -i :9222
kill <PID>
# Relancer Chrome normalement (SANS le flag)
```

### Limite de taille des messages (1 MB)

Les screenshots viewport passent en général (< 500 KB base64).
Les screenshots full-page de très longues pages peuvent dépasser 1 MB.
Solution : réduire `MAX_IMAGE_DIM` ou capturer par sections.

## Fichiers

```
cdp-bridge/
├── README.md                    # Ce fichier
├── install.sh                   # Installeur macOS
├── chrome-bridge.py             # Client Python (drop-in chrome-shared.py)
├── extension/
│   ├── manifest.json            # Extension MV3
│   ├── background.js            # Service worker (cœur)
│   ├── popup.html               # UI de test
│   ├── popup.js                 # Logique popup
│   └── icons/
│       ├── icon16.png
│       ├── icon48.png
│       └── icon128.png
└── native-host/
    ├── cdp-bridge-host.js       # Serveur HTTP + Native Messaging
    ├── cdp-bridge-launcher.sh   # Lanceur statique (se localise seul)
    └── com.cdpbridge.host.json.template  # Template manifest
```

## Désinstallation

```bash
./install.sh --uninstall
```
Puis retirer l'extension depuis `chrome://extensions`.
