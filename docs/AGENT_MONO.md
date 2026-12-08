# Mono v3.2 — Guide complet

> La topologie actuelle est documentée dans
> [Fonctionnement des agents](AGENT_ROLES.md#mono-v32-deux-agents). Un mono à
> fichier unique est un format v3.1 à migrer, pas une variante v3.2 valide.

Le format **mono v3.2** est une paire : un principal `3XX-1XX` et son
Contradictor `3XX-2XX`. Chacun utilise le triplet x45
`system.md + memory.md + methodology.md`.

Le Contradictor v3.2.7 audite d'abord la demande utilisateur reçue par le
principal. Les trois fichiers de son propre prompt décrivent sa méthode mais ne
sont jamais confondus avec cette demande. Il vérifie ensuite les échanges et
les preuves physiques avant de proposer une reprise au principal.

---

## Quand utiliser le format mono

| Format | Quand l'utiliser |
|--------|------------------|
| **mono** | Agent à tâche unique, workflow simple, pas d'auto-amélioration |
| **x45** | Agent auto-améliorant avec boucles de feedback (system + memory + methodology) |
| **z21** | Workflows complexes avec sous-contextes satellites |

Le format mono convient à la majorité des agents de production : Masters (1XX), Developers (3XX), Integrators (4XX), Testers (5XX), Releasers (6XX).

---

## Structure d'un mono v3.2

```
prompts/{ID}-{nom}/
├── agent.type                       → ../agent_mono.type
├── mono-pair.json                    # membres et type
├── contradictor.target              # ID du principal
├── {ID}-1{XX}.md                     → ../AGENT.md
├── {ID}-1{XX}-system.md              # mission fonctionnelle
├── {ID}-1{XX}-memory.md
├── {ID}-1{XX}-methodology.md
├── {ID}-1{XX}.model/.login/.effort
├── {ID}-2{XX}.md                     → ../AGENT.md
├── {ID}-2{XX}-system.md              # Contradictor du principal
├── {ID}-2{XX}-memory.md
├── {ID}-2{XX}-methodology.md
└── {ID}-2{XX}.model/.login/.effort
```

Pour `300-demo`, les suffixes dérivés sont `100` et `200`. Pour `345-demo`,
ils sont `145` et `245`.

## Upgrade d'un mono v3.1

`patch/upgrade.sh` détecte automatiquement l'ancien fichier unique, l'archive,
le conserve comme `system.md` du principal, puis crée le `2XX`. Aucun service
n'est démarré.

```bash
./patch/upgrade.sh --dry-run
./patch/upgrade.sh
python3 patch/migrate-v320-agents.py --check
```

Le contrôle final doit afficher `{"manual": 0, "migrate": 0}`. Une ligne
`MANUAL` signifie qu'aucune transformation ambiguë n'a été devinée.

## Annexe : format mono v3.1 obsolète

Les descriptions à fichier unique ci-dessous servent uniquement à reconnaître
une installation ancienne. Ne pas les utiliser pour créer un agent v3.2.

---

## Fichiers marqueurs dans `prompts/`

Ces trois fichiers vides à la racine de `prompts/` servent de cibles aux symlinks `agent.type` :

```
prompts/
├── agent_mono.type    # Vide — cible des agents mono
├── agent_x45.type     # Vide — cible des agents x45
├── agent_z21.type     # Vide — cible des agents z21
├── default.login      # Slot de compte par défaut (ex: "login1a")
├── default.model      # Modèle par défaut (ex: "claude-opus-4-8")
└── ...
```

Le symlink `agent.type` est toujours **relatif** (`../agent_mono.type`) et jamais un chemin absolu.

---

## Fichiers `.login` et `.model`

Ces fichiers contiennent une **chaîne de texte simple** (le nom du profil ou du modèle) :

```bash
cat prompts/default.login   # → "login1a"
cat prompts/default.model   # → "claude-opus-4-8"
```

Chaque agent peut avoir son propre login/modèle via symlink :

```bash
# Utiliser le login par défaut
ln -sf ../default.login 150-create-mono.login

# Ou un login spécifique
ln -sf ../login2b.login 150-create-mono.login
```

**Résolution** (par `resolve_config()` dans `agent.sh`) :
1. `prompts/{ID}-{nom}/{ID}.login` — spécifique à cet agent (dans le répertoire)
2. `prompts/{ID}.login` — flat dans `prompts/`
3. `prompts/default.login` — fallback système

---

## Le fichier `.history`

Fichier vide créé à l'initialisation (`touch`), puis rempli à chaque prompt
reçu : blocs `U-` / `U: …` / `U-` (tapé à la main par l'opérateur) et
`A- <date> de <expéditeur>` / `A: …` / `A-` (venu d'un autre agent). Le bouton
« historique » du dashboard en montre les 100 derniers messages, filtrés par
[login & model] → `history : [user] [agent] [both]`. Format :
`scripts/agent-bridge/prompt_history.py`.

---

## Démarrage

### Via `agent.sh`

```bash
# Démarrer un agent mono
./scripts/agent.sh start 150

# Démarrer tous les agents (auto-détection)
./scripts/agent.sh start all
```

### Ce qui se passe au démarrage

1. `agent.sh` crée une session tmux `agent-{ID}` (ex : `agent-150`)
2. Fenêtre `0` : `claude --dangerously-skip-permissions` (avec le bon `CLAUDE_CONFIG_DIR` si `.login` est défini)
3. Fenêtre `bridge` : `python3 scripts/agent-bridge/agent.py {ID}`

Le bridge **injecte automatiquement** le prompt au démarrage :
```
deviens agent prompts/150-create-mono/150-create-mono.md
```

En cas de compaction de contexte par Claude, le même prompt est **re-injecté automatiquement** (sans `/reset`) pour préserver la session.

---

## Détection automatique par `agent.sh`

`agent.sh start all` scanne `prompts/[0-9][0-9][0-9]*` et lit `agent.type` :

```bash
if [ -L "$agent_dir/agent.type" ]; then
    agent_type=$(basename "$(readlink "$agent_dir/agent.type")" .type | sed 's/agent_//')
fi

if [ "$agent_type" = "mono" ]; then
    # Session = bare 3-digit ID
    SESSION="$agent-${base_id}"
fi
```

Un agent mono est identifié par son **ID nu** (3 chiffres), contrairement aux agents x45/z21 qui utilisent un format composé (`{ID}-{ID}` pour le principal, `{ID}-{satellite}` pour les satellites).

---

## Communication

```bash
# Envoyer un message à l'agent 150
./scripts/send.sh 150 "CREER mono 910-project-memory pour gérer la mémoire persistante"

# Voir les réponses en temps réel
./scripts/watch.sh 150

# Attacher à la session tmux
tmux attach -t agent-150
```

**Redis Streams** (format direct) :
```bash
redis-cli XADD "agent:150:inbox" '*' \
    prompt "CREER mono 910-project-memory pour ..." \
    from_agent "100" \
    timestamp "$(date +%s)"
```

---

## Anatomie d'un prompt mono

Structure recommandée (basée sur `150-create-mono.md`) :

```markdown
# {ID} — {Nom lisible} — {Description courte}

## Identité
- **ID** : {ID}
- **Type** : mono
- **Rôle** : {description}

## Quand tu es appelé

{Décrire le déclencheur : quel message, de qui (utilisateur / Master 100 / autre agent)}

---

## Ta mission

{Étapes de travail dans l'ordre, concrètes et opérationnelles}

---

## Règles
- JAMAIS `rm` — toujours `mv` vers `$REMOVED/`
- Pas d'emoji dans le code, les commits, les messages

## Complétion

\```bash
$BASE/scripts/send.sh 100 \
  prompt "FROM:{ID}|DONE {description}" \
  from_agent "{ID}" timestamp "$(date +%s)"
\```
```

**Principes** :
- Pas un squelette vide — un prompt opérationnel complet
- Pas de contenu projet-spécifique dans les agents génériques
- Toujours notifier le Master 100 (ou l'émetteur) à la fin

---

## Créer un agent mono

### Via l'agent 150 (recommandé)

```bash
./scripts/send.sh 150 "CREER mono 400-merge pour intégrer les fichiers produits par les agents 3XX"
```

Options facultatives :
```bash
./scripts/send.sh 150 "CREER mono 620-release pour taguer et publier une release GitHub login:claude2a model:claude-sonnet-5"
```

### Manuellement

```bash
BASE="${BASE:-$HOME/multi-agent}"
ID="400"
NOM="merge"
DIR="$BASE/prompts/${ID}-${NOM}"
LOGIN="default"  # ou claude2a, claude1b, etc.
MODEL="default"  # ou claude-sonnet-5, etc.

mkdir -p "$DIR"
cd "$DIR"

# Marqueur de type (obligatoire)
ln -sf ../agent_mono.type agent.type

# Placeholder history
touch ${ID}-${NOM}.history

# Symlinks login et model
ln -sf ../${LOGIN}.login ${ID}-${NOM}.login
ln -sf ../${MODEL}.model ${ID}-${NOM}.model

# Créer le prompt (fichier réel)
$EDITOR ${ID}-${NOM}.md
```

**Vérification** :
```bash
ls -la "$DIR/"
# Vérifier que les symlinks ne sont pas cassés
find "$DIR/" -type l | while read link; do
    test -e "$link" || echo "BROKEN SYMLINK: $link"
done
```

---

## Conventions de nommage

| Élément | Convention | Exemple |
|---------|-----------|---------|
| Répertoire | `{ID}-{kebab-case}` | `150-create-mono` |
| Fichier prompt | `{ID}-{kebab-case}.md` | `150-create-mono.md` |
| ID agent | 3 chiffres, plage CLAUDE.md | `150` (100-199 = Masters) |
| Nom | slug kebab-case, descriptif | `create-mono`, `merge`, `release` |

---

## Arrêter un agent

```bash
# Arrêter un agent
./scripts/agent.sh stop 150

# Arrêter tous les agents (sauf 000)
./scripts/agent.sh stop all
```

---

## Différences avec x45

| Aspect | mono | x45 |
|--------|------|-----|
| Fichiers | 1 `.md` | 3 fichiers (`system.md`, `memory.md`, `methodology.md`) |
| Auto-amélioration | Non | Oui (boucles de feedback) |
| ID session | `{ID}` (ex: `150`) | `{ID}-{ID}` (ex: `352-352`) + satellites |
| Auto-init bridge | `deviens agent {path}` | `Lis ces fichiers dans l'ordre...` |
| Complexité | Simple | Avancée |

---

*Voir aussi : [`docs/AGENT_X45-METHODOLOGY.md`](AGENT_X45-METHODOLOGY.md) — format x45 | [`docs/BRIDGE.md`](BRIDGE.md) — communication Redis*
