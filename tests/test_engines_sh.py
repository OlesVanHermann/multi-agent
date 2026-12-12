"""E1 — Couche moteur CLI côté shell (scripts/engines.sh).

engines.sh est la source unique de vérité pour : moteurs supportés, variable
d'authentification, drapeau de bypass, compatibilité modèle↔moteur et
construction de la commande de lancement. Une régression ici démarre un agent
avec le mauvais binaire, le mauvais profil, ou un modèle que le TUI ignore
silencieusement.
"""
import os
import subprocess

import pytest


def _find_project_root(start, markers=('CLAUDE.md', '.git')):
    current = os.path.realpath(start)
    while current != os.path.dirname(current):
        if any(os.path.exists(os.path.join(current, m)) for m in markers):
            return current
        current = os.path.dirname(current)
    raise FileNotFoundError(f"Marqueur {markers} introuvable depuis {start}")


BASE_DIR = _find_project_root(os.path.dirname(os.path.realpath(__file__)))
ENGINES_SH = os.path.join(BASE_DIR, 'scripts', 'engines.sh')
AGENT_SH = os.path.join(BASE_DIR, 'scripts', 'agent.sh')
INFRA_SH = os.path.join(BASE_DIR, 'scripts', 'infra.sh')


def sh(snippet, check_rc=False):
    """Exécute un snippet bash après avoir sourcé engines.sh."""
    r = subprocess.run(
        ['bash', '-c', f'source "{ENGINES_SH}"\n{snippet}'],
        capture_output=True, text=True, timeout=15,
    )
    if check_rc:
        assert r.returncode == 0, r.stderr
    return r


class TestEnginesSourcing:
    def test_engines_sh_exists(self):
        assert os.path.isfile(ENGINES_SH)

    def test_sources_cleanly(self):
        r = sh('echo "${ENGINES[*]}"', check_rc=True)
        assert r.stdout.strip() == 'claude codex'

    def test_default_engine_is_claude(self):
        """Rétro-compat : sans modèle GPT, une installation reste sur Claude."""
        r = sh('echo "$ENGINE_DEFAULT"', check_rc=True)
        assert r.stdout.strip() == 'claude'

    def test_agent_sh_sources_engines(self):
        assert 'engines.sh' in open(AGENT_SH).read()

    def test_infra_sh_sources_engines(self):
        assert 'engines.sh' in open(INFRA_SH).read()


class TestEngineIsValid:
    @pytest.mark.parametrize('cli', ['claude', 'codex'])
    def test_accepts_supported(self, cli):
        assert sh(f'engine_is_valid {cli}').returncode == 0

    @pytest.mark.parametrize('cli', ['gemini', 'bash', 'claude2', '', 'CLAUDE'])
    def test_rejects_unsupported(self, cli):
        assert sh(f'engine_is_valid "{cli}"').returncode != 0


class TestConfigEnv:
    def test_claude_uses_claude_config_dir(self):
        assert sh('engine_config_env claude', check_rc=True).stdout.strip() == 'CLAUDE_CONFIG_DIR'

    def test_codex_uses_codex_home(self):
        assert sh('engine_config_env codex', check_rc=True).stdout.strip() == 'CODEX_HOME'


class TestBypassFlag:
    def test_claude_flag_unchanged(self):
        """Le drapeau historique ne doit pas bouger — README + isolation."""
        out = sh('engine_bypass_flag claude', check_rc=True).stdout.strip()
        assert out == '--dangerously-skip-permissions'

    def test_codex_flag(self):
        out = sh('engine_bypass_flag codex', check_rc=True).stdout.strip()
        assert out == '--dangerously-bypass-approvals-and-sandbox'


class TestModelCompatibility:
    """Garde-fou central : un modèle OpenAI envoyé à Claude Code est IGNORÉ
    par le TUI, sans erreur. L'agent tourne alors sur le mauvais modèle."""

    @pytest.mark.parametrize('cli,model', [
        ('claude', 'claude-opus-4-8'),
        ('claude', 'claude-sonnet-4-5-20250929'),
        ('codex', 'gpt-5.6-sol'),
        ('codex', 'gpt-5.6-terra'),
    ])
    def test_compatible_pairs(self, cli, model):
        assert sh(f'engine_model_is_compatible {cli} {model}').returncode == 0

    @pytest.mark.parametrize('cli,model', [
        ('claude', 'gpt-5.6-sol'),
        ('codex', 'claude-opus-4-8'),
        ('codex', 'sonnet-5'),
    ])
    def test_incompatible_pairs_rejected(self, cli, model):
        assert sh(f'engine_model_is_compatible {cli} {model}').returncode != 0

    def test_empty_model_always_ok(self):
        """Pas de modèle imposé → le CLI garde son défaut : combinaison valide."""
        assert sh('engine_model_is_compatible codex ""').returncode == 0
        assert sh('engine_model_is_compatible claude ""').returncode == 0


class TestModelViaSlash:
    def test_claude_uses_slash_command(self):
        """Claude Code n'a pas d'option de lancement fiable → /model dans le TUI."""
        assert sh('engine_model_via_slash claude').returncode == 0

    def test_codex_uses_slash_like_claude(self):
        assert sh('engine_model_via_slash codex').returncode == 0


class TestNeutralLoginSlots:
    def test_slot_maps_to_claude_profile(self):
        assert sh('engine_effective_profile claude login2b', check_rc=True).stdout.strip() == 'claude2b'

    def test_slot_maps_to_codex_profile(self):
        assert sh('engine_effective_profile codex login2b', check_rc=True).stdout.strip() == 'codex2b'


class TestEffortCommand:
    """L'effort passe par la COMMANDE du CLI (modifiable en cours de session),
    pas par une option de lancement. Lettres = noms réels des CLI (décision
    opérateur, 2026-10-09) : L→low, M→medium, H→high, X→xhigh, MAX→max.
    Ultracode est un interrupteur séparé ; Ultra (codex) n'est jamais proposé."""

    @pytest.mark.parametrize('level,expected', [
        ('L', 'low'), ('M', 'medium'), ('H', 'high'),
        ('X', 'xhigh'), ('MAX', 'max'), ('U', ''), ('AUTO', 'auto'),
    ])
    def test_effort_level_mapping(self, level, expected):
        out = sh(f'engine_effort_level claude {level}', check_rc=True).stdout.strip()
        assert out == expected

    # Écrans relevés sur codex-cli 0.177.4 (Codex jetable codex1a, tmux isolé
    # 110x54, mx9, 2026-12-12). GPT-6.3-Astra insère « 5. Persistent ».
    EFFORT_6_2_ASTRA = (
        "  Select Reasoning Level for GPT-6.2-Astra\n"
        "› 1. Low (default)    Fast responses with lighter reasoning\n"
        "  2. Medium           Balances speed and reasoning depth for everyday tasks\n"
        "  3. High             Greater reasoning depth for complex problems\n"
        "  4. Extra high       Extra high reasoning depth for complex problems\n"
        "  5. More reasoning…  Max and Ultra consume usage limits faster\n"
        "  enter default · s session · esc back\n")
    EFFORT_6_3_ASTRA = (
        "  Select Reasoning Level for GPT-6.3-Astra\n"
        "  1. Low               Fast responses with lighter reasoning\n"
        "› 2. Medium (default)  Balances speed and reasoning depth for everyday tasks\n"
        "  3. High              Greater reasoning depth for complex problems\n"
        "  4. Extra high        Extra high reasoning depth for complex problems\n"
        "  5. Persistent        Keep working on long-running tasks\n"
        "  6. More reasoning…   Max and Ultra consume usage limits faster\n"
        "  enter default · s session · esc back\n")

    @staticmethod
    def _effort_row(pane, level):
        r = subprocess.run(
            ['bash', '-c', f'source "{ENGINES_SH}"\nengine_codex_effort_row "$1" "$2"',
             '_', pane, level], capture_output=True, text=True, timeout=15)
        return r.stdout if r.returncode == 0 else None

    @pytest.mark.parametrize('level,digit', [
        ('L', '1'), ('M', '2'), ('H', '3'), ('X', '4'), ('MAX', '5'),
        ('AUTO', '3'),
    ])
    def test_codex_effort_row_is_read_in_the_screen(self, level, digit):
        """Picker codex « Select Reasoning Level » : 1=Low 2=Medium 3=High
        4=Extra high 5=More reasoning (0.144.4 … 0.177.4, GPT-6.2-Astra)."""
        assert self._effort_row(self.EFFORT_6_2_ASTRA, level) == digit

    @pytest.mark.parametrize('level,digit', [
        ('L', '1'), ('M', '2'), ('H', '3'), ('X', '4'), ('MAX', '6'),
        ('AUTO', '3'),
    ])
    def test_codex_effort_row_skips_persistent_on_gpt_6_3_astra(self, level, digit):
        """GPT-6.3-Astra : « 5. Persistent », More reasoning… en 6. Avec le
        chiffre fixe 5, MAX laissait l'agent en « persistent »."""
        assert self._effort_row(self.EFFORT_6_3_ASTRA, level) == digit

    def test_codex_effort_row_reads_the_last_screen_and_never_guesses(self):
        # Écran d'un autre modèle resté au-dessus : seul le dernier compte.
        assert self._effort_row(self.EFFORT_6_2_ASTRA + self.EFFORT_6_3_ASTRA, 'MAX') == '6'
        assert self._effort_row(self.EFFORT_6_3_ASTRA + self.EFFORT_6_2_ASTRA, 'MAX') == '5'
        # « High » ne se lit pas dans « Extra high » ; libellé absent → rien.
        no_high = self.EFFORT_6_2_ASTRA.replace("  3. High   ", "  3. Deep   ")
        assert self._effort_row(no_high, 'H') is None
        assert self._effort_row(no_high, 'X') == '4'
        assert self._effort_row("› Ask Codex to do anything\n", 'H') is None
        # Persistent n'est pas un niveau : jamais la ligne 5 de GPT-6.3-Astra.
        assert self._effort_row(self.EFFORT_6_3_ASTRA, 'PERSISTENT') == '3'
        # Écran minimal sans description (factice des tests bout en bout).
        assert self._effort_row("  Select Reasoning Level for X\n› 1. Low\n  5. More reasoning…\n",
                                'MAX') == '5'

    def test_codex_max_uses_advanced_reasoning_never_ultra(self):
        source = open(ENGINES_SH).read()
        assert 'grep -q "Advanced Reasoning"' in source
        assert 'if [ "$effort" = "MAX" ]; then' in source
        assert 'tmux send-keys -t "$target" -l "1"' in source
        assert 'tmux send-keys -t "$target" -l "2"' not in source
        assert 'tmux send-keys -t "$target" Enter' in source

    def test_ultracode_is_a_separate_claude_switch(self):
        source = open(ENGINES_SH).read()
        body = source.split('engine_apply_ultracode() {', 1)[1].split('\n}\n', 1)[0]
        assert '[ "$cli" = "claude" ] || return 0' in body
        assert '"/effort ultracode $state"' in body
        assert 'marker="Ultracode $state"' in body
        assert '[ "$after" -gt "$before" ]' in body
        assert sh('engine_apply_ultracode s codex on', check_rc=True).returncode == 0

    def test_ultracode_is_reapplied_at_start(self):
        source = open(AGENT_SH).read()
        settings = source.split("apply_cli_settings() {", 1)[1].split("\n}", 1)[0]
        assert 'engine_apply_ultracode "$SESSION_NAME" "$CLI" on' in settings
        # start_single et start_all lancent par launch_agent_cli, qui applique
        # les réglages ; update les réapplique après la reprise.
        launch = source.split("launch_agent_cli() {", 1)[1].split("\n}", 1)[0]
        assert 'apply_cli_settings "$agent_id" "$SESSION" "$LAUNCH_CLI"' in launch
        for caller in ("start_single() {", "start_all() {"):
            body = source.split(caller, 1)[1].split("\n}\n", 1)[0]
            assert 'launch_agent_cli "$agent_id"' in body, caller
        assert 'engine_apply_ultracode "$SESSION_NAME" "$CLI" on' in open(INFRA_SH).read()

    def test_agent_config_resolution_does_not_trust_first_named_directory(self):
        source = open(AGENT_SH).read()
        resolve_body = source.split("resolve_config() {", 1)[1].split(
            "# The engine is inferred", 1)[0]
        assert '"$PROMPTS_DIR"/${base}-*/' in resolve_body
        assert 'plusieurs overrides' in resolve_body
        assert 'find_x45_dir "$base"' not in resolve_body

    def test_empty_effort_emits_nothing(self):
        assert sh('engine_effort_level codex ""', check_rc=True).stdout.strip() == ''

    def test_apply_defaults_to_high_when_effort_file_is_absent(self):
        """Le backend affiche H (high) sans default.effort : la couche moteur
        doit normaliser une valeur absente vers H/high (ligne « High » de
        l'écran codex, lue dans le pane)."""
        source = open(ENGINES_SH).read()
        assert 'effort="${4:-H}"' in source
        for unknown in ('', 'ZZ'):
            assert self._effort_row(self.EFFORT_6_3_ASTRA, unknown) == '3'

    def test_default_effort_uses_current_letters(self):
        """Le défaut livré (ou choisi par l'opérateur) est une lettre valide
        du jeu actuel — jamais U, ancien niveau ultracode."""
        path = os.path.join(BASE_DIR, 'prompts', 'default.effort')
        assert open(path).read().strip() in ('AUTO', 'L', 'M', 'H', 'X', 'MAX')

    def test_apply_function_is_shared(self):
        """Une seule danse TUI, partagée par agent.sh, infra.sh et le backend."""
        assert 'engine_apply_model_effort()' in open(ENGINES_SH).read()
        assert 'engine_apply_model_effort' in open(AGENT_SH).read()
        assert 'engine_apply_model_effort' in open(INFRA_SH).read()

    def test_claude_effort_requires_a_new_confirmation(self):
        """Une ancienne confirmation dans le scrollback ne vaut pas ACK."""
        source = open(ENGINES_SH).read()
        assert 'before_count=$(tmux capture-pane' in source
        assert 'after_count=$(tmux capture-pane' in source
        assert 'grep -Fc "$confirm"' in source
        assert '[ "$after_count" -gt "$before_count" ]' in source

    @pytest.mark.parametrize('lvl,line', [
        ('high', 'Set effort level to high'),
        ('max', 'Set effort level to max'),
        # Relevé Claude Code 2.1.337 (2026-12-06) : forme inversée pour auto.
        ('auto', 'Effort level set to auto'),
    ])
    def test_effort_confirmation_line(self, lvl, line):
        out = sh(f'engine_effort_confirmation {lvl}', check_rc=True).stdout
        assert out == line


class TestAutocompactCommand:
    """/autocompact auto|<tokens> (Claude Code 2.1.337, relevé 2026-12-06)."""

    def test_codex_is_a_noop(self):
        assert sh('engine_apply_autocompact s codex 200k', check_rc=True).returncode == 0

    @pytest.mark.parametrize('value', ['200', '1500k', 'off', '2m', '', 'auto;ls', '000k'])
    def test_invalid_values_are_refused_before_typing(self, value):
        assert sh(f"engine_autocompact_valid '{value}'").returncode == 1
        if value:
            res = sh(f"engine_apply_autocompact s claude '{value}'")
            assert res.returncode == 1
            assert 'refusée' in res.stderr

    def test_shell_and_python_choices_agree(self):
        """Miroir verrouillé : engines.sh accepte exactement AUTOCOMPACT_CHOICES."""
        import engines
        for value in engines.AUTOCOMPACT_CHOICES:
            assert sh(f'engine_autocompact_valid {value}').returncode == 0, value
        assert engines.AUTOCOMPACT_CHOICES[0] == 'auto'
        # Défaut 1m (décision opérateur, 2026-12-06), même valeur des deux côtés.
        assert engines.AUTOCOMPACT_DEFAULT == '1m'
        assert sh('engine_autocompact_default', check_rc=True).stdout == engines.AUTOCOMPACT_DEFAULT

    def test_confirmation_requires_a_new_line(self):
        source = open(ENGINES_SH).read()
        body = source.split('engine_apply_autocompact() {', 1)[1].split('\n}\n', 1)[0]
        assert '"/autocompact $value"' in body
        assert "Auto-compact window for .* (set to|unchanged)" in body
        assert '[ "$after" -gt "$before" ]' in body

    def test_autocompact_is_sent_at_every_start(self):
        source = open(AGENT_SH).read()
        settings = source.split("apply_cli_settings() {", 1)[1].split("\n}", 1)[0]
        assert 'engine_apply_autocompact "$SESSION_NAME" "$CLI" "${autocompact:-$(engine_autocompact_default)}"' in settings
        # après /model : réglage par modèle
        assert settings.index('engine_apply_model_effort') < settings.index('engine_apply_autocompact')
        assert 'engine_apply_autocompact "$SESSION_NAME" "$CLI" "${AUTOCOMPACT:-$(engine_autocompact_default)}"' in open(INFRA_SH).read()

    def test_infra_applies_effort_once(self):
        """000 ne doit pas rejouer une ancienne slash-command après la danse."""
        source = open(INFRA_SH).read()
        assert source.count('engine_apply_model_effort "$SESSION_NAME"') == 1
        assert 'engine_effort_slash' not in source


class TestPerAgentResponseTimeout:
    def test_timeout_is_validated_before_shell_injection(self):
        """A8 : les lancements de bridge sont factorisés dans
        start_bridge_window — la validation vit UNE fois, sur ce chemin
        unique, et tous les sites de lancement passent par lui."""
        source = open(AGENT_SH).read()
        assert "resolve_agent_timeout()" in source
        assert "[[ ! \"$value\" =~ ^[0-9]+$ ]]" in source
        assert '[ "$value" -lt 30 ]' in source
        assert '[ "$value" -gt 86400 ]' in source
        assert source.count('resolve_agent_timeout "$agent_id"') == 1
        window_body = source.split("start_bridge_window() {", 1)[1]
        window_body = window_body.split("\n}", 1)[0]
        assert 'resolve_agent_timeout "$agent_id"' in window_body
        assert "python3 '$BRIDGE_SCRIPT'" in window_body
        # Aucun lancement de bridge hors de la fonction factorisée.
        outside = source.replace(window_body, "")
        assert "python3 '$BRIDGE_SCRIPT'" not in outside
        # start_single et start_all passent par launch_agent_cli, reload-bridge
        # l'appelle directement : deux sites, tous deux par elle.
        assert source.count('start_bridge_window "$agent_id"') == 2
        launch = source.split("launch_agent_cli() {", 1)[1].split("\n}", 1)[0]
        assert 'start_bridge_window "$agent_id" "$LAUNCH_CLI" "$LAUNCH_RESUMED"' in launch
        assert source.count('launch_agent_cli "$agent_id"') == 2

    def test_bridge_receives_validated_timeout(self):
        source = open(AGENT_SH).read()
        assert "RESPONSE_TIMEOUT='$AGENT_TIMEOUT'" in source


class TestLaunchCmd:
    def test_claude_command_is_byte_identical_to_v3(self):
        """RÉGRESSION : la commande claude doit rester CELLE de v3.0.13."""
        out = sh(
            'engine_launch_cmd claude /opt/ma/login claude1a claude-opus-4-8',
            check_rc=True,
        ).stdout.strip()
        assert out == (
            'CLAUDE_CONFIG_DIR=/opt/ma/login/claude1a claude '
            '--dangerously-skip-permissions'
        )
        # Le modèle N'EST PAS dans la commande : il passe par /model (slash).
        assert 'opus' not in out

    def test_codex_command_carries_model_and_billing_locks(self):
        """La commande codex porte les verrous de facturation (cf.
        tests/test_codex_billing.py) : sans eux, une OPENAI_API_KEY résiduelle
        ferait basculer en facturation au token, sans le dire."""
        out = sh(
            'engine_launch_cmd codex /opt/ma/login codex1a gpt-5.6-sol',
            check_rc=True,
        ).stdout.strip()
        assert out == (
            'env -u OPENAI_API_KEY -u CODEX_API_KEY '
            'CODEX_HOME=/opt/ma/login/codex1a codex '
            '--dangerously-bypass-approvals-and-sandbox '
            '--no-alt-screen '
            '-c forced_login_method=chatgpt'
        )

    def test_codex_runs_without_alternate_screen_claude_unchanged(self):
        """Relevé codex-cli 0.170.0 (mx81, 2026-11-22) : en écran alternatif,
        Codex redessine tout le pane de 2000 lignes à chaque rafraîchissement
        (codex-main à 100 %). Lancement neuf ET reprise portent l'option ;
        Claude Code, déjà en mode ligne, ne la reçoit pas."""
        uid = '01a1ee90-0ade-7080-a9e8-c8d162faed86'
        fresh = sh('engine_launch_cmd codex /opt/ma/login codex1a gpt-6.2-astra',
                   check_rc=True).stdout.strip()
        resume = sh(f'engine_launch_cmd codex /opt/ma/login codex1a gpt-6.2-astra H "" {uid}',
                    check_rc=True).stdout.strip()
        claude = sh('engine_launch_cmd claude /opt/ma/login claude1a claude-opus-5-5',
                    check_rc=True).stdout.strip()
        assert ' --no-alt-screen' in fresh
        assert f' codex resume {uid} ' in resume and ' --no-alt-screen' in resume
        assert 'alt-screen' not in claude

    def test_codex_command_with_effort(self):
        out = sh(
            'engine_launch_cmd codex /opt/ma/login codex1a gpt-5.6-sol H',
            check_rc=True,
        ).stdout.strip()
        assert '--model' not in out

    def test_no_login_means_no_env_prefix(self):
        out = sh('engine_launch_cmd claude /opt/ma/login "" ""', check_rc=True).stdout.strip()
        assert out == 'claude --dangerously-skip-permissions'

    def test_rejects_incompatible_model(self):
        r = sh('engine_launch_cmd claude /opt/ma/login claude1a gpt-5.6-sol')
        assert r.returncode != 0
        assert r.stdout.strip() == ''

    def test_rejects_unknown_engine(self):
        r = sh('engine_launch_cmd gemini /opt/ma/login x claude-opus-4-8')
        assert r.returncode != 0

    @pytest.mark.parametrize('login', ['../../etc', 'a;rm -rf /', 'a b', '$(id)'])
    def test_rejects_injected_login(self, login):
        """Le profil finit dans une commande tmux send-keys : pas d'injection."""
        r = sh(f'engine_launch_cmd claude /opt/ma/login "{login}" ""')
        assert r.returncode != 0, f"login accepté à tort : {login!r}"

    @pytest.mark.parametrize('model', ['claude-x; id', 'claude-x$(id)', 'claude x'])
    def test_rejects_injected_model(self, model):
        r = sh(f'engine_launch_cmd claude /opt/ma/login claude1a "{model}"')
        assert r.returncode != 0, f"modèle accepté à tort : {model!r}"


class TestNoHardcodedClaudeLaunch:
    """Aucun script ne doit plus construire « claude --dangerously-skip-… »
    en dur : la commande vient d'engine_launch_cmd, sinon un agent codex
    lancerait quand même claude."""

    @pytest.mark.parametrize('script', ['scripts/agent.sh', 'scripts/infra.sh'])
    def test_no_inline_claude_bypass_flag(self, script):
        content = open(os.path.join(BASE_DIR, script)).read()
        assert 'claude --dangerously-skip-permissions' not in content, (
            f"{script} construit encore la commande claude en dur"
        )

    @pytest.mark.parametrize('script', ['scripts/agent.sh', 'scripts/infra.sh'])
    def test_uses_engine_launch_cmd(self, script):
        content = open(os.path.join(BASE_DIR, script)).read()
        assert 'engine_launch_cmd' in content or 'build_launch_cmd' in content

    def test_agent_sh_exports_agent_cli_to_bridge(self):
        """Le bridge choisit ses marqueurs via AGENT_CLI — s'il ne le reçoit
        pas, un agent codex serait parsé avec les marqueurs de Claude Code.
        A8 : le lancement du bridge est factorisé dans start_bridge_window ;
        l'export doit vivre sur ce chemin unique."""
        content = open(AGENT_SH).read()
        window_body = content.split("start_bridge_window() {", 1)[1]
        window_body = window_body.split("\n}", 1)[0]
        assert "AGENT_CLI='$CLI'" in window_body, (
            "AGENT_CLI doit être exporté par start_bridge_window (chemin "
            "unique de lancement du bridge)"
        )

    def test_infra_sh_exports_agent_cli_to_bridge(self):
        assert 'AGENT_CLI=' in open(INFRA_SH).read()


# tmux factice, défini APRÈS le source de engines.sh : le pane est un fichier,
# `send-keys -l` accumule la saisie et Enter l'exécute comme le TUI relevé.
# sleep est neutralisé : seule la logique de engine_apply_model_effort est
# testée, pas ses attentes.
FAKE_CLAUDE_TUI = r'''
tmux() {
    local cmd="$1" literal=0 arg=""; shift
    case "$cmd" in
        capture-pane) cat "$FAKE_PANE" ;;
        send-keys)
            while [ $# -gt 0 ]; do
                case "$1" in
                    -t) shift ;;
                    -l) literal=1 ;;
                    *)  arg="$1" ;;
                esac
                shift
            done
            if [ "$literal" = 1 ]; then printf '%s' "$arg" >> "$FAKE_TYPED"
            elif [ "$arg" = "C-u" ]; then : > "$FAKE_TYPED"
            elif [ "$arg" = "Enter" ]; then
                fake_submit "$(cat "$FAKE_TYPED")"; : > "$FAKE_TYPED"
            fi ;;
    esac
}
fake_submit() {
    printf '❯ %s\n' "$1" >> "$FAKE_PANE"
    case "$1" in
        "/model $FAKE_REFUSED_MODEL")
            printf "  ⎿  Mythos 5.2 isn't available for your account yet. Run /model to pick another model.\n" >> "$FAKE_PANE" ;;
        "/model "*)
            printf '  ⎿  Set model to %s and saved as your default for new sessions\n' "${1#/model }" >> "$FAKE_PANE" ;;
        "/effort "*)
            printf '  ⎿  Set effort level to %s (this session only)\n' "${1#/effort }" >> "$FAKE_PANE" ;;
    esac
}
sleep() { :; }
'''

OLD_REFUSAL = ("❯ /model claude-mythos-5-2\n"
               "  ⎿  Mythos 5.2 isn't available for your account yet. "
               "Run /model to pick another model.\n")


class TestClaudeModelRefusedByAccount:
    """Relevé Claude Code 2.1.334 (mx9, 2026-12-05) : sur un compte sans accès,
    `/model claude-mythos-5-2` affiche « Mythos 5.2 isn't available for your
    account yet. Run /model to pick another model. » et garde l'ancien modèle.
    engine_apply_model_effort doit le signaler (rc 1 + stderr) sans renoncer à
    l'effort, et sans confondre avec une ancienne ligne du scrollback."""

    def _apply(self, tmp_path, model, effort, refused="", scrollback=""):
        pane = tmp_path / "pane.txt"
        pane.write_text(scrollback)
        typed = tmp_path / "typed.txt"
        typed.write_text("")
        env = dict(os.environ, FAKE_PANE=str(pane), FAKE_TYPED=str(typed),
                   FAKE_REFUSED_MODEL=refused)
        r = subprocess.run(
            ['bash', '-c',
             f'source "{ENGINES_SH}"\n{FAKE_CLAUDE_TUI}\n'
             'engine_apply_model_effort agent-300 claude "$1" "$2"',
             '_', model, effort],
            capture_output=True, text=True, timeout=15, env=env)
        return r, pane.read_text()

    def test_refused_model_is_reported_and_effort_still_applied(self, tmp_path):
        r, pane = self._apply(tmp_path, "claude-mythos-5-2", "MAX",
                              refused="claude-mythos-5-2")
        assert r.returncode == 1
        assert "/model claude-mythos-5-2 refusé" in r.stderr
        assert "non confirmé" not in r.stderr
        assert "Set effort level to max" in pane

    def test_accepted_model_returns_zero(self, tmp_path):
        r, pane = self._apply(tmp_path, "claude-opus-5-5", "H")
        assert r.returncode == 0, r.stderr
        assert r.stderr == ""
        assert "Set model to claude-opus-5-5" in pane
        assert "Set effort level to high" in pane

    def test_old_refusal_in_scrollback_does_not_fail_an_accepted_model(self, tmp_path):
        r, _pane = self._apply(tmp_path, "claude-opus-5-5", "H",
                               scrollback=OLD_REFUSAL)
        assert r.returncode == 0, r.stderr
        assert "refusé" not in r.stderr

    def test_second_refusal_of_the_same_model_is_reported_again(self, tmp_path):
        r, pane = self._apply(tmp_path, "claude-mythos-5-2", "H",
                              refused="claude-mythos-5-2", scrollback=OLD_REFUSAL)
        assert r.returncode == 1
        assert "/model claude-mythos-5-2 refusé" in r.stderr
        assert pane.count("isn't available for your account yet") == 2

    def test_effort_only_change_ignores_old_refusal(self, tmp_path):
        """Modèle vide (seul l'effort change, cas du dashboard) : aucun /model
        n'est envoyé et une ancienne ligne de refus ne compte pas."""
        r, pane = self._apply(tmp_path, "", "X", scrollback=OLD_REFUSAL)
        assert r.returncode == 0, r.stderr
        assert "❯ /model" not in pane.replace(OLD_REFUSAL, "")
        assert "Set effort level to xhigh" in pane

    def test_unconfirmed_effort_still_fails_without_blaming_the_model(self, tmp_path):
        """Le comportement d'avant la garde est conservé : un /effort jamais
        confirmé rend 1, avec son propre message."""
        r, _pane = self._apply(tmp_path, "claude-opus-5-5", "H", scrollback="")
        assert r.returncode == 0
        env = dict(os.environ, FAKE_PANE=str(tmp_path / "pane.txt"),
                   FAKE_TYPED=str(tmp_path / "typed.txt"), FAKE_REFUSED_MODEL="")
        mute = FAKE_CLAUDE_TUI.replace(
            '"/effort "*)', '"/effort-jamais-confirme "*)')
        r = subprocess.run(
            ['bash', '-c',
             f'source "{ENGINES_SH}"\n{mute}\n'
             'engine_apply_model_effort agent-300 claude claude-opus-5-5 H'],
            capture_output=True, text=True, timeout=15, env=env)
        assert r.returncode == 1
        assert "/effort high non confirmé" in r.stderr
        assert "refusé" not in r.stderr
