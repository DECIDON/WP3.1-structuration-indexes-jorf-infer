"""Disposition des fichiers de la chaîne : configuration livrée, entrées, dossier de travail.

Deux familles de tables, traitées séparément d'un bout à l'autre :

- `noms` : tables des noms et tables des noms et matières (dossier `names/`) ;
- `matieres` : tables des matières (dossier `subjects/`).

**Entrées** (`--entrees`, l'archive de release `decidon-tables-entrees-*.tar.gz` une fois extraite) :

    ocr/names/ocr_chandra2_tables/<ark>/<folio>/<folio>.md     OCR brut (CLI chandra), page entière
    ocr/names/ocr_chandra2/…                                    (trois campagnes, lues DANS CET ORDRE :
    ocr/names/ocr_chandra2_gt_nel/…                              la première qui a la page gagne)
    ocr/names/columns/<ark>/<folio>/<folio>c1.md …              ré-OCR colonne par colonne (prioritaire)
    ocr/subjects/pages/…    ocr/subjects/columns/…
    ner/names.jsonl  ner/subjects.jsonl  ner/labels.json         sorties NER qui ont servi au livrable
    gold/annotations_normalisees.json                           annotation humaine (357 pages de noms)
    corrections/names/<table_id>.jsonl (+ _gel/)                journaux de la relecture humaine
    corrections/subjects/…

**Travail** (`--travail`) : un sous-dossier par famille, `names/` et `subjects/`, avec
`clean/` (OCR nettoyé), `ner/`, `skeletons/`, `trees/` et les rapports CSV de chaque étape.
"""
from __future__ import annotations

from pathlib import Path

CONFIG = Path(__file__).resolve().parent / "config"
GENRES = ("noms", "matieres")
DOSSIER = {"noms": "names", "matieres": "subjects"}

# Réglages du nettoyage de chaque famille : les mêmes pour `clean` et pour l'export, qui rejoue le
# nettoyage page par page afin de lister ce qui a été retiré.
NETTOYAGE = {
    "noms": dict(parasites=True, entetes=True, entete_courant=False),
    "matieres": dict(parasites=False, entetes=False, entete_courant=True),
}
VARIANTE_NER = {"noms": "norm5", "matieres": "mat6"}


def config(genre: str, racine: Path = CONFIG) -> dict[str, Path]:
    """CSV de décision humaine et de périmètre d'une famille (voir le README, section `config/`)."""
    if genre == "noms":
        c = racine / "names"
        return {
            "dossier": c,
            "perimetre": c / "4GOLD_tables_noms_COMPLET.csv",
            "supprimees": c / "pages_supprimees.csv",
            "doublons": c / "doublons_exclusion.csv",
            "troncatures": c / "troncatures_ocr.csv",
            "fantomes": None,
            "verdicts": None,
            "hors_index": c / "pages_hors_index.csv",
            "racine_squelette": c,
            "legislatures": c / "divisions_legislature.csv",
            "faux_entetes": c / "faux_entetes.csv",
            "entetes_manquants": c / "entetes_manquants.csv",
            "vedettes_cadratin": c / "vedettes_cadratin.csv",
        }
    c = racine / "subjects"
    return {
        "dossier": c,
        "perimetre": c / "4GOLD_tables_matieres_sujets.csv",
        "supprimees": None,
        "doublons": None,
        "troncatures": c / "troncatures_matieres.csv",
        "fantomes": c / "fantomes_matieres.csv",
        "verdicts": c / "qc_matieres_verdicts.csv",
        "hors_index": None,
        "racine_squelette": c / "racine_squelette",
        "legislatures": c / "vide_divisions_legislature.csv",
        "faux_entetes": c / "vide_faux_entetes.csv",
        "entetes_manquants": c / "vide_entetes_manquants.csv",
        "vedettes_cadratin": c / "vide_vedettes_cadratin.csv",
    }


def entrees(racine: Path, genre: str) -> dict:
    ocr = racine / "ocr" / DOSSIER[genre]
    if genre == "noms":
        racines = [ocr / "ocr_chandra2_tables", ocr / "ocr_chandra2", ocr / "ocr_chandra2_gt_nel"]
    else:
        racines = [ocr / "pages"]
    return {
        "ocr_racines": racines,
        "ocr_colonnes": ocr / "columns",
        "ner": racine / "ner" / f"{DOSSIER[genre]}.jsonl",
        "ner_labels": racine / "ner" / "labels.json",
        "gold": racine / "gold" / "annotations_normalisees.json",
        "corrections": racine / "corrections" / DOSSIER[genre],
    }


def travail(racine: Path, genre: str) -> dict[str, Path]:
    w = racine / DOSSIER[genre]
    return {
        "dossier": w,
        "propre": w / "clean",
        "rapport_nettoyage": w / "clean_report.csv",
        "ner": w / "ner",
        "squelettes": w / "skeletons",
        "rapport_squelettes": w / "skeletons_report.csv",
        "arbres": w / "trees",
        "rapport_arbres": w / "trees_report.csv",
        "flags": w / "flags.csv",
        "journaux_vides": w / "empty_corrections",
    }
