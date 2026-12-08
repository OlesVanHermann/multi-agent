#!/usr/bin/env python3
"""
clean_up_removed.py - Supprime les entrées de removed/ plus vieilles que 6h
Usage: python3 scripts/clean_up_removed.py [--hours N]

removed/ est le seul « annuler » du projet : rm est interdit, tout y est
déplacé. La purge est donc bornée (audit 2026-12-05, S10) :

  - --hours a un plancher (MIN_HOURS). 0, une valeur négative ou non finie
    vidaient toute l'archive d'un coup ;
  - l'âge d'une entrée se compte depuis son ARRIVÉE dans removed/. mv conserve
    la date de modification : un répertoire vieux de trois jours, déplacé il y
    a une minute, paraissait vieux de trois jours. On retient la plus récente
    des dates de modification et de changement d'inode (posée par le
    renommage) ;
  - aucun lien symbolique n'est suivi : removed/ doit être un vrai répertoire,
    et d'une entrée qui est un lien, seul le lien est retiré ;
  - chaque chemin supprimé est résolu et doit rester sous removed/.
"""

import os
import sys
import math
import stat
import shutil
import argparse
import time
from datetime import datetime, timedelta
from pathlib import Path

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REMOVED_DIR = os.path.join(BASE, "removed")

# Plancher de --hours, sans option pour passer dessous : vider removed/ est
# une décision d'opérateur, pas un argument de ligne de commande.
MIN_HOURS = 1.0


class PurgeRefused(Exception):
    """La purge sortirait de removed/ ou suivrait un lien : rien n'est touché."""


def hours_arg(text):
    """Type argparse de --hours : nombre fini, au moins MIN_HOURS."""
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"nombre attendu, reçu {text!r}")
    # « not (value >= MIN) » et non « value < MIN » : NaN échoue aux deux
    # comparaisons et passerait la seconde.
    if not (value >= MIN_HOURS) or math.isinf(value):
        raise argparse.ArgumentTypeError(
            f"{text!r} refusé : minimum {MIN_HOURS:g} h (removed/ est la seule "
            "corbeille du projet, une valeur plus basse la viderait)")
    return value


def removed_root(removed_dir):
    """Chemin réel de removed/. Lève PurgeRefused si ce n'est pas un vrai
    répertoire : un lien symbolique enverrait la purge dans sa cible."""
    st = os.lstat(removed_dir)
    if stat.S_ISLNK(st.st_mode):
        raise PurgeRefused(f"{removed_dir} est un lien symbolique")
    if not stat.S_ISDIR(st.st_mode):
        raise PurgeRefused(f"{removed_dir} n'est pas un répertoire")
    return Path(removed_dir).resolve()


def human_size(path):
    """Taille en octets, sans suivre aucun lien symbolique."""
    try:
        st = os.lstat(path)
    except OSError:
        return 0
    if not stat.S_ISDIR(st.st_mode):
        return st.st_size
    total = 0
    for dirpath, dirnames, filenames in os.walk(path):
        for f in filenames:
            fp = os.path.join(dirpath, f)
            try:
                total += os.lstat(fp).st_size
            except OSError:
                pass
    return total


def fmt_size(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def fmt_age(since, now=None):
    delta = timedelta(seconds=(time.time() if now is None else now) - since)
    h, rem = divmod(int(delta.total_seconds()), 3600)
    m = rem // 60
    if h >= 24:
        return f"{h // 24}j {h % 24}h"
    return f"{h}h{m:02d}m"


def collect_old_entries(removed_dir, max_age_hours, now=None):
    """Entrées de premier niveau arrivées depuis plus de max_age_hours.

    `now` (secondes) remplace l'horloge : la date de changement d'inode ne
    s'antidate pas, les tests avancent donc l'horloge plutôt que les fichiers.
    """
    cutoff = (time.time() if now is None else now) - max_age_hours * 3600
    entries = []
    try:
        names = sorted(os.listdir(removed_dir))
    except FileNotFoundError:
        return entries
    for name in names:
        path = os.path.join(removed_dir, name)
        try:
            st = os.lstat(path)
        except OSError:
            continue
        since = max(st.st_mtime, st.st_ctime)
        if since < cutoff:
            entries.append({
                "name": name,
                "path": path,
                "since": since,
                "is_dir": stat.S_ISDIR(st.st_mode),
                "is_link": stat.S_ISLNK(st.st_mode),
                "size": human_size(path),
            })
    return entries


def purge_entry(root, name):
    """Supprime UNE entrée de premier niveau de `root` (chemin réel de
    removed/), sans jamais en sortir ni suivre un lien."""
    if name in ("", ".", "..") or Path(name).name != name:
        raise PurgeRefused(f"nom d'entrée refusé : {name!r}")
    path = root / name
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode):
        os.unlink(path)              # le lien lui-même, jamais sa cible
        return
    resolved = path.resolve()
    if resolved == root or not resolved.is_relative_to(root):
        raise PurgeRefused(f"{name!r} sort de {root}")
    if stat.S_ISDIR(st.st_mode):
        shutil.rmtree(path)          # ne suit pas les liens qu'il contient
    else:
        os.remove(path)


def main(argv=None, now=None):
    parser = argparse.ArgumentParser(description="Nettoyer removed/ des entrées obsolètes")
    parser.add_argument("--hours", type=hours_arg, default=6.0,
                        help=f"Age minimum en heures (défaut: 6, minimum: {MIN_HOURS:g})")
    args = parser.parse_args(argv)

    if not os.path.lexists(REMOVED_DIR):
        print(f"Répertoire absent : {REMOVED_DIR}")
        sys.exit(0)
    try:
        root = removed_root(REMOVED_DIR)
    except PurgeRefused as ex:
        print(f"REFUS : {ex} — rien n'est supprimé.", file=sys.stderr)
        sys.exit(1)

    entries = collect_old_entries(str(root), args.hours, now)

    if not entries:
        print(f"Rien à nettoyer (aucune entrée > {args.hours}h dans removed/).")
        sys.exit(0)

    total_size = sum(e["size"] for e in entries)
    print(f"{len(entries)} entrée(s) > {args.hours}h ({fmt_size(total_size)}) :")

    deleted = 0
    freed = 0
    errors = 0
    for e in entries:
        kind = "LINK" if e["is_link"] else ("DIR " if e["is_dir"] else "FILE")
        try:
            purge_entry(root, e["name"])
            print(f"  OK  {kind}  {fmt_age(e['since'], now)}  {fmt_size(e['size']):>9}  {e['name']}")
            deleted += 1
            freed += e["size"]
        except Exception as ex:
            print(f"  ERR {kind}  {e['name']} : {ex}")
            errors += 1

    print(f"{deleted} suppression(s), {fmt_size(freed)} libérés"
          + (f", {errors} erreur(s)" if errors else "") + ".")


if __name__ == "__main__":
    main()
