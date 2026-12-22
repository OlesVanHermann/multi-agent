"""Verrouillage du manifest d'intégrité (C3) entre hub-release.sh et upgrade.sh.

hub-release.sh génère patch/checksums.sha256 depuis FRAMEWORK_PATHS ;
upgrade.sh contrôle le clone téléchargé avec sa copie MANIFEST_PATHS
(fichiers hors manifest = abandon). Si les deux listes divergent, l'upgrade
avorte à tort — ou pire, applique du contenu non vérifié.
"""
import os
import re
import shlex
import subprocess

import pytest

BASE = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
HUB_RELEASE = os.path.join(BASE, "patch", "hub-release.sh")
UPGRADE = os.path.join(BASE, "patch", "upgrade.sh")


def bash_array(script_path, name):
    """Extrait le contenu d'un array bash NAME=( ... ) (multi-lignes)."""
    with open(script_path, encoding="utf-8") as f:
        content = f.read()
    match = re.search(re.escape(name) + r"=\(([^)]*)\)", content, re.S)
    assert match, f"array {name} introuvable dans {script_path}"
    return shlex.split(match.group(1))


@pytest.fixture(scope="module")
def framework_paths():
    return bash_array(HUB_RELEASE, "FRAMEWORK_PATHS")


@pytest.fixture(scope="module")
def manifest_paths():
    return bash_array(UPGRADE, "MANIFEST_PATHS")


class TestMiroir:
    def test_listes_identiques(self, framework_paths, manifest_paths):
        assert framework_paths == manifest_paths, (
            "FRAMEWORK_PATHS (hub-release.sh) et MANIFEST_PATHS (upgrade.sh) "
            "doivent rester des miroirs exacts — modifier les deux ensemble"
        )

    def test_chemins_v3_presents(self, framework_paths):
        assert "bench" in framework_paths
        assert "login/*/settings.json" in framework_paths


class TestCouverture:
    """Tout ce qu'upgrade.sh applique doit être couvert par le manifest."""

    def test_framework_dirs_couverts(self, manifest_paths):
        for entry in bash_array(UPGRADE, "FRAMEWORK_DIRS"):
            assert entry in manifest_paths, f"{entry} synchronisé mais hors manifest"

    def test_framework_files_couverts(self, manifest_paths):
        for entry in bash_array(UPGRADE, "FRAMEWORK_FILES"):
            assert entry in manifest_paths, f"{entry} copié mais hors manifest"

    def test_prompts_canoniques_couverts(self, manifest_paths):
        canonical = bash_array(UPGRADE, "PROMPTS_CANONICAL")
        assert canonical, "PROMPTS_CANONICAL vide ?"
        for f in canonical:
            assert f"prompts/{f}" in manifest_paths, (
                f"prompts/{f} synchronisé mais hors manifest"
            )

    def test_role_matrix_models_are_distributed(self, manifest_paths):
        """Tout modèle référencé par la matrice de rôles ou les scaffolders
        doit être distribué par l'upgrade ET couvert par le manifest.
        Régression v3.2.13 : fable-5/sonnet-5 référencés par ROLE_DEFAULTS
        mais absents des listes → configure() levait FileNotFoundError au
        milieu des migrations d'une installation existante."""
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "v320_models_manifest",
            os.path.join(BASE, "scripts", "configure-x45-models.py"))
        models_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(models_mod)
        needed = {model for (_s, model, _l, _e)
                  in models_mod.ROLE_DEFAULTS.values()}
        for script in ("scaffold-observers.py", "scaffold-mono-pair.py"):
            source = open(os.path.join(BASE, "scripts", script)).read()
            needed |= set(re.findall(r'"([a-z0-9-]+)\.model"', source))
            needed |= set(re.findall(
                r'--(?:main|contradictor)-model", default="([a-z0-9-]+)"',
                source))
        prompts_files = bash_array(UPGRADE, "PROMPTS_FRAMEWORK_FILES")
        for model in sorted(needed):
            assert f"{model}.model" in prompts_files, (
                f"{model}.model requis par la matrice/scaffolders mais absent "
                "de PROMPTS_FRAMEWORK_FILES (upgrade ne le distribue pas)")
            assert f"prompts/{model}.model" in manifest_paths, (
                f"prompts/{model}.model hors manifest")

    def test_replaced_models_are_retired_and_successor_distributed(self, manifest_paths):
        """Fable 5.1 → Fable 5.2 (2026-11-10) : l'ancien est retiré (modèle et
        advisor), le remplaçant est livré, sinon les liens repointés casseraient."""
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "retire_models", os.path.join(BASE, "patch", "retire-models.py"))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        distributed = set(bash_array(UPGRADE, "PROMPTS_FRAMEWORK_FILES"))
        # + 2026-12-06 (décision opérateur) : successeurs directs.
        assert module.REPLACED_MODELS == {
            "fable-5-1": "fable-5-2",
            "fable-5": "fable-5-2",
            "opus-5": "opus-5-5",
            "sonnet-5": "sonnet-5-5",
            "gpt-6-astra": "gpt-6-2-astra",
            "gpt-5-6-sol": "gpt-6-2-sol",
            "opus-5-5": "opus-5-6",
            "sonnet-5-5": "sonnet-5-6",
        }
        # 2026-12-22 (décision opérateur) : liens repointés vers 5.6, mais les
        # 5.5 restent au catalogue — remplacés sans être retirés.
        kept = {"opus-5-5", "sonnet-5-5"}
        retired = list(module.RETIRED_MODELS)
        for old, new in module.REPLACED_MODELS.items():
            if old in kept:
                assert f"{old}.model" not in retired
                assert f"{old}.advisor" not in retired
                assert f"{old}.model" in distributed
                assert f"{new}.advisor" in distributed
            else:
                assert f"{old}.model" in retired
            assert f"{new}.model" in distributed
            assert f"prompts/{new}.model" in manifest_paths
            if f"{old}.advisor" in retired:
                # le catalogue <nom>.advisor est le dernier lien vers <nom>.model
                assert retired.index(f"{old}.advisor") < retired.index(f"{old}.model")
                assert f"{new}.advisor" in distributed
                assert f"prompts/{new}.advisor" in manifest_paths

    def test_fable_5_2_is_distributed(self, manifest_paths):
        assert "fable-5-2.model" in bash_array(UPGRADE, "PROMPTS_FRAMEWORK_FILES")
        assert "prompts/fable-5-2.model" in manifest_paths
        with open(os.path.join(BASE, "prompts", "fable-5-2.model")) as f:
            assert f.read() == "claude-fable-5-2\n"

    def test_fable_5_2_advisor_is_distributed(self, manifest_paths):
        """Claude Code 2.1.322 accepte `/advisor claude-fable-5-2` (relevé mx30,
        2026-11-10) : l'entrée du catalogue pointe sur fable-5-2.model."""
        assert "fable-5-2.advisor" in bash_array(UPGRADE, "PROMPTS_FRAMEWORK_FILES")
        assert "prompts/fable-5-2.advisor" in manifest_paths
        assert os.readlink(os.path.join(BASE, "prompts", "fable-5-2.advisor")) == "fable-5-2.model"

    def test_mythos_models_are_distributed(self, manifest_paths):
        """Mythos 5.2 et 5.1 (consigne opérateur, 2026-12-05) : modèles seuls,
        aucun advisor livré. Identifiants reconnus par Claude Code 2.1.334
        (relevé mx9 : le TUI les nomme « Mythos 5.2 » et « Mythos 5.1 »)."""
        distributed = bash_array(UPGRADE, "PROMPTS_FRAMEWORK_FILES")
        for name in ("mythos-5-2", "mythos-5-1"):
            assert f"{name}.model" in distributed
            assert f"prompts/{name}.model" in manifest_paths
            with open(os.path.join(BASE, "prompts", f"{name}.model")) as f:
                assert f.read() == f"claude-{name}\n"
            assert f"{name}.advisor" not in distributed
            assert not os.path.lexists(os.path.join(BASE, "prompts", f"{name}.advisor"))

    def test_gpt_6_3_astra_is_distributed(self, manifest_paths):
        """GPT-6.3-Astra (consigne opérateur, 2026-12-12) : ajouté au
        catalogue, gpt-6-2-astra reste. Identifiant relevé sur codex-cli
        0.177.4 (mx9) : « • Model changed to gpt-6.3-astra … »."""
        assert "gpt-6-3-astra.model" in bash_array(UPGRADE, "PROMPTS_FRAMEWORK_FILES")
        assert "prompts/gpt-6-3-astra.model" in manifest_paths
        with open(os.path.join(BASE, "prompts", "gpt-6-3-astra.model")) as f:
            assert f.read() == "gpt-6.3-astra\n"
        assert "gpt-6-2-astra.model" in bash_array(UPGRADE, "PROMPTS_FRAMEWORK_FILES")

    def test_opus_5_5_is_distributed(self, manifest_paths):
        assert "opus-5-5.model" in bash_array(UPGRADE, "PROMPTS_FRAMEWORK_FILES")
        assert "prompts/opus-5-5.model" in manifest_paths

    def test_mythos_5_2_is_distributed(self, manifest_paths):
        # Ajouté le 2026-12-06 (décision opérateur) ; gpt-6-astra retiré.
        assert "mythos-5-2.model" in bash_array(UPGRADE, "PROMPTS_FRAMEWORK_FILES")
        assert "prompts/mythos-5-2.model" in manifest_paths
        with open(os.path.join(BASE, "prompts", "mythos-5-2.model")) as f:
            assert f.read() == "claude-mythos-5-2\n"

    def test_retired_models_are_neither_distributed_nor_shipped(self, manifest_paths):
        """Un modèle retiré ne doit pas être recréé par l'upgrade qui le retire."""
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "retire_models", os.path.join(BASE, "patch", "retire-models.py"))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        distributed = set(bash_array(UPGRADE, "PROMPTS_FRAMEWORK_FILES"))
        for name in module.RETIRED_MODELS:
            assert name not in distributed
            assert f"prompts/{name}" not in manifest_paths
            assert not os.path.lexists(os.path.join(BASE, "prompts", name))

    def test_opus_and_sonnet_5_6_are_distributed(self, manifest_paths):
        """Opus 5.6 et Sonnet 5.6 (consigne opérateur, 2026-12-22) : modèle et
        advisor livrés, les 5.5 restent. Relevé Claude Code 2.1.355 (mx9) :
        bandeaux « Opus 5.6 » / « Sonnet 5.6 », « Advisor set to Opus 5.6 » /
        « Advisor set to Sonnet 5.6 »."""
        distributed = bash_array(UPGRADE, "PROMPTS_FRAMEWORK_FILES")
        for name in ("opus-5-6", "sonnet-5-6"):
            assert f"{name}.model" in distributed
            assert f"{name}.advisor" in distributed
            assert f"prompts/{name}.model" in manifest_paths
            assert f"prompts/{name}.advisor" in manifest_paths
            with open(os.path.join(BASE, "prompts", f"{name}.model")) as f:
                assert f.read() == f"claude-{name}\n"
            assert os.readlink(os.path.join(BASE, "prompts", f"{name}.advisor")) == f"{name}.model"
        for name in ("opus-5-5", "sonnet-5-5"):
            assert f"{name}.model" in distributed
            assert os.path.isfile(os.path.join(BASE, "prompts", f"{name}.model"))

    def test_no_shipped_agent_link_points_at_5_5(self):
        """Les liens d'agents livrés suivent 5.6 ; seules les entrées de
        catalogue <nom>.advisor pointent encore sur un modèle 5.5."""
        prompts = os.path.join(BASE, "prompts")
        stale = []
        for root, dirs, files in os.walk(prompts):
            for name in dirs + files:
                path = os.path.join(root, name)
                if not os.path.islink(path):
                    continue
                if name in ("opus-5-5.advisor", "sonnet-5-5.advisor") and root == prompts:
                    continue
                target = os.path.basename(os.readlink(path))
                if target.startswith(("opus-5-5.", "sonnet-5-5.")):
                    stale.append(os.path.relpath(path, prompts))
        assert stale == []

    def test_default_model_is_opus_5_6(self, manifest_paths):
        # Décision opérateur 2026-12-22 : défaut global opus-5-6 (opus-5-5
        # conservé au catalogue) ; gpt-6-1-* retirés du catalogue.
        assert os.path.normpath(os.readlink(os.path.join(BASE, "prompts", "default.model"))) == "opus-5-6.model"
        assert "opus-5-5.model" in bash_array(UPGRADE, "PROMPTS_FRAMEWORK_FILES")
        for name in ("gpt-6-1-sol.model", "gpt-6-1-terra.model"):
            assert name not in bash_array(UPGRADE, "PROMPTS_FRAMEWORK_FILES")
            assert f"prompts/{name}" not in manifest_paths

    def test_codex_0170_models_are_distributed(self, manifest_paths):
        # Picker codex-cli 0.170.0 (relevé mx81, 2026-11-18) : identifiants
        # du cache Codex (models_cache.json), un fichier par modèle.
        expected = {"gpt-6-2-sol.model": "gpt-6.2-sol", "gpt-6-2-astra.model": "gpt-6.2-astra"}  # gpt-6-sol/luna et gpt-6-1-* retirés 2026-12-06
        distributed = bash_array(UPGRADE, "PROMPTS_FRAMEWORK_FILES")
        for name, model_id in expected.items():
            assert name in distributed
            assert f"prompts/{name}" in manifest_paths
            with open(os.path.join(BASE, "prompts", name), encoding="utf-8") as f:
                assert f.read() == f"{model_id}\n"

    def test_upgrade_never_rewrites_existing_agent_assignments(self):
        """Règle opérateur 2026-07-28 : la matrice ne s'applique qu'à la
        création. La passe réelle de l'upgrade ne doit plus exécuter
        configure-x45-models en mode application sur les triangles en place."""
        content = open(UPGRADE, encoding="utf-8").read()
        for line in content.splitlines():
            if "MODEL_CONFIGURATOR" in line and "--all" in line:
                assert "--check" in line, (
                    "configure-x45-models --all sans --check dans upgrade.sh : "
                    "réécrirait les .model/.login/.effort d'agents existants")



class TestPathspecs:
    """Les pathspecs du manifest doivent matcher des fichiers trackés."""

    def test_chaque_pathspec_matche(self, framework_paths):
        for spec in framework_paths:
            out = subprocess.run(
                ["git", "-C", BASE, "ls-files", "--", spec],
                capture_output=True,
                text=True,
                check=True,
            ).stdout
            assert out.strip(), f"pathspec '{spec}' ne matche aucun fichier tracké"

    def test_glob_login_matche_les_8_profils(self):
        out = subprocess.run(
            ["git", "-C", BASE, "ls-files", "--", "login/*/settings.json"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.splitlines()
        assert len(out) == 8, f"attendu 8 settings.json de profils, trouvé {len(out)}"

    def test_reference_deny_dans_le_manifest(self):
        # La référence utilisée par la fusion deny doit être un fichier vérifié
        assert os.path.isfile(os.path.join(BASE, "login", "claude1a", "settings.json"))
