"""`decidon-tables run` : la chaîne complète, de l'OCR brut au livrable ; `compare` : deux livrables.

Étapes, pour chaque famille de tables (noms, puis matières) :

1. `clean`    nettoyage de l'OCR brut (retraits rejouables, lus dans `config/`) ;
2. `ner`      entités par règles — ou, par défaut, les sorties NER des entrées, celles du livrable ;
3. `skeleton` découpage des tables en pages et paragraphes ;
4. `build`    reconstruction de l'arbre (entrées, sous-entrées, items, phrases, renvois) ;
5. `check`    invariants (ce qui casse est listé dans `flags.csv`) ;

puis `export` des deux familles au format `decidon_tables_v2`, en rejouant les journaux de la
relecture humaine (ou des journaux vides avec `--sans-corrections` : arbre automatique).

Chaque étape tourne dans son propre processus, comme une commande lancée à la main.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

from . import __version__
from . import disposition as DP


COMMANDE = {"nettoyer_corpus_ocr": "clean", "ner.infer_tables_corpus": "ner",
            "build_tables_skeleton": "skeleton", "fill_tables_tree": "build",
            "check_arbres_invariants": "check"}


def _etape(module: str, args: list) -> None:
    args = [str(x) for x in args]
    cmd = [sys.executable, "-m", f"decidon_tables.{module}", *args]
    vue = " ".join(f'"{x}"' if (not x or " " in x) else x for x in args)
    print(f"\n$ decidon-tables {COMMANDE[module]} {vue}", flush=True)
    subprocess.run(cmd, check=True)


def _exige(*chemins: Path) -> None:
    manque = [str(p) for p in chemins if p is not None and not Path(p).exists()]
    if manque:
        raise SystemExit("introuvable :\n  " + "\n  ".join(manque))


def nettoyer(genre: str, e: dict, c: dict, w: dict) -> None:
    args = ["--racines", *e["ocr_racines"], "--colonnes", e["ocr_colonnes"],
            "--troncatures", c["troncatures"],
            "--sortie", w["propre"], "--rapport", w["rapport_nettoyage"]]
    if genre == "noms":
        args += ["--supprimees", c["supprimees"], "--doublons", c["doublons"]]
    else:
        args += ["--supprimees", "", "--doublons", "", "--verdicts", c["verdicts"],
                 "--fantomes", c["fantomes"], "--sans-parasites", "--sans-entetes", "--entete-courant"]
    _etape("nettoyer_corpus_ocr", args)


def reconnaitre(genre: str, e: dict, c: dict, w: dict) -> Path:
    args = ["--corpus", w["propre"], "--sections-csv", c["perimetre"],
            "--variant", DP.VARIANTE_NER[genre], "--output-dir", w["ner"]]
    if genre == "noms":
        args += ["--gold", e["gold"], "--skip-csv", c["hors_index"]]
    _etape("ner.infer_tables_corpus", args)
    return w["ner"] / "entities.jsonl"


def squeletter(genre: str, c: dict, w: dict) -> None:
    _etape("build_tables_skeleton", [
        "--ocr-root", w["propre"], "--csv", c["perimetre"], "--racine", c["racine_squelette"],
        "--output-dir", w["squelettes"], "--rapport", w["rapport_squelettes"]])


def construire(genre: str, e: dict, c: dict, w: dict, ner: Path) -> None:
    _etape("fill_tables_tree", [
        "--squelettes", w["squelettes"], "--ner", ner, "--gold", e["gold"],
        "--ocr-root", w["propre"],
        "--legislatures", c["legislatures"], "--faux-entetes", c["faux_entetes"],
        "--entetes-manquants", c["entetes_manquants"], "--vedettes-cadratin", c["vedettes_cadratin"],
        "--sortie", w["arbres"], "--rapport", w["rapport_arbres"]])


def verifier(w: dict) -> None:
    _etape("check_arbres_invariants", ["--arbres", w["arbres"], "--sortie", w["flags"]])


def journaux_vides(genre: str, w: dict) -> Path:
    """Un journal vide par table : l'exporteur ne livre une table des matières que si elle a un
    journal (l'annexe vide de 1925 reste dehors, comme dans le livrable)."""
    d = w["journaux_vides"]
    d.mkdir(parents=True, exist_ok=True)
    for p in sorted(w["arbres"].glob("*.json")):
        if genre == "noms" or json.loads(p.read_text(encoding="utf-8")).get("entrees"):
            (d / f"{p.stem}.jsonl").touch()
    return d


def run(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="decidon-tables run", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--entrees", type=Path, required=True,
                    help="archive d'entrées extraite (ocr/, ner/, gold/, corrections/)")
    ap.add_argument("--travail", type=Path, required=True, help="dossier de travail (créé, doit être neuf)")
    ap.add_argument("--sortie", type=Path, required=True, help="dossier du livrable (créé, doit être neuf)")
    ap.add_argument("--config", type=Path, default=DP.CONFIG,
                    help="CSV de décision humaine (défaut : ceux du paquet)")
    ap.add_argument("--ner", choices=["entrees", "relancer"], default="entrees",
                    help="`entrees` (défaut) : sorties NER livrées, pour reproduire le livrable ; "
                         "`relancer` : refaire le NER par règles (identifiants des entités neufs)")
    ap.add_argument("--sans-corrections", action="store_true",
                    help="ne pas rejouer la relecture humaine : livre l'arbre AUTOMATIQUE")
    ap.add_argument("--horodatage", default=None, help="valeur de export.date ; défaut : maintenant")
    ap.add_argument("--readmes", type=Path, default=None, help="README1.md / README2.md à joindre")
    a = ap.parse_args(argv)

    for d in (a.travail, a.sortie):
        if d.exists() and any(d.iterdir()):
            raise SystemExit(f"{d} existe et n'est pas vide : rien ne s'écrase")
    labels_entrees = {}
    if a.ner == "entrees":
        lab = DP.entrees(a.entrees, "noms")["ner_labels"]
        _exige(lab)
        labels_entrees = json.loads(lab.read_text(encoding="utf-8"))

    ner, labels, corrections = {}, {}, {}
    for genre in DP.GENRES:
        e, c, w = DP.entrees(a.entrees, genre), DP.config(genre, a.config), DP.travail(a.travail, genre)
        _exige(*e["ocr_racines"], e["gold"], *(v for k, v in c.items() if k != "dossier"))
        print(f"\n══════ tables « {genre} » ══════", flush=True)
        nettoyer(genre, e, c, w)
        if a.ner == "relancer":
            ner[genre] = reconnaitre(genre, e, c, w)
            labels[genre] = (f"decidon-tables@{__version__} règles, variante {DP.VARIANTE_NER[genre]}"
                             + (" + gold Label Studio" if genre == "noms" else ""))
        else:
            _exige(e["ner"])
            ner[genre], labels[genre] = e["ner"], labels_entrees[DP.DOSSIER[genre]]
        squeletter(genre, c, w)
        construire(genre, e, c, w, ner[genre])
        verifier(w)
        if a.sans_corrections:
            corrections[genre] = journaux_vides(genre, w)
        else:
            _exige(e["corrections"])
            corrections[genre] = e["corrections"]

    print("\n══════ export ══════", flush=True)
    from .exporter_v2 import main as exporter
    args = ["--entrees", a.entrees, "--travail", a.travail, "--sortie", a.sortie, "--config", a.config,
            "--ner-noms", ner["noms"], "--ner-matieres", ner["matieres"],
            "--label-ner-noms", labels["noms"], "--label-ner-matieres", labels["matieres"],
            "--corrections-noms", corrections["noms"], "--corrections-matieres", corrections["matieres"]]
    if a.horodatage:
        args += ["--horodatage", a.horodatage]
    if a.readmes:
        args += ["--readmes", a.readmes]
    if a.sortie.exists():
        a.sortie.rmdir()              # vide (vérifié plus haut) : l'exporteur veut le créer
    exporter([str(x) for x in args])


# ── compare ───────────────────────────────────────────────────────────────────────────────────
_VOLATILS = ("date", "code")


def _tete_normalisee(b: bytes, ignorer: tuple[str, ...]) -> bytes:
    """Neutralise `export.date` / `export.code` (et ce qu'on demande d'ignorer) dans l'en-tête."""
    i = b.find(b'"table":')
    tete, reste = (b[:i], b[i:]) if i > 0 else (b, b"")
    for k in ignorer:
        tete = re.sub(rb'("' + k.encode() + rb'": )"[^"]*"', rb'\1"*"', tete, count=1)
    return tete + reste


def compare(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(
        prog="decidon-tables compare",
        description="Compare deux livrables fichier par fichier, au caractère, en ignorant "
                    "export.date et export.code (horodatage et version du code).")
    ap.add_argument("reference", type=Path)
    ap.add_argument("candidat", type=Path)
    ap.add_argument("--ignorer", nargs="*", default=[],
                    help="autres champs de `export` à ignorer (ex. : ner)")
    a = ap.parse_args(argv)
    ignorer = _VOLATILS + tuple(a.ignorer)
    noms_ref = {p.relative_to(a.reference) for p in a.reference.rglob("*")
                if p.is_file() and p.suffix in (".json", ".csv")}
    noms_cand = {p.relative_to(a.candidat) for p in a.candidat.rglob("*")
                 if p.is_file() and p.suffix in (".json", ".csv")}
    ecarts = 0
    for p in sorted(noms_ref - noms_cand):
        print(f"absent du candidat : {p}"); ecarts += 1
    for p in sorted(noms_cand - noms_ref):
        print(f"absent de la référence : {p}"); ecarts += 1
    communs = sorted(noms_ref & noms_cand)
    for p in communs:
        x, y = (a.reference / p).read_bytes(), (a.candidat / p).read_bytes()
        if p.suffix == ".json":
            x, y = _tete_normalisee(x, ignorer), _tete_normalisee(y, ignorer)
        if x != y:
            print(f"DIFFÉRENT : {p}"); ecarts += 1
    print(f"{len(communs)} fichiers comparés, {ecarts} écart(s) "
          f"(ignorés : export.{', export.'.join(ignorer)})")
    raise SystemExit(1 if ecarts else 0)
