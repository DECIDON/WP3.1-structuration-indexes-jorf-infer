"""Point d'entrée `decidon-tables <commande> [options]`.

Chaque commande d'étape transmet ses options telles quelles au module qui fait le travail :
`decidon-tables <commande> --help` les liste.
"""
from __future__ import annotations

import importlib
import sys

from . import __version__

# commande → (module, description). L'ordre est celui de la chaîne.
COMMANDES = {
    "run": ("chaine:run", "chaîne complète : OCR brut → livrable (voir README)"),
    "compare": ("chaine:compare", "compare deux livrables au caractère (hors date et version)"),
    "fetch": ("acquisition.scrape_folios_iiif", "télécharge les folios des tables par l'API IIIF de Gallica [acquisition]"),
    "columns": ("acquisition.decouper_colonnes:cli", "découpe une page en trois colonnes (avant un ré-OCR) [acquisition]"),
    "ocr": ("acquisition.ocr_chandra:main", "OCR des images par le CLI chandra, en client poli d'un serveur vLLM"),
    "qc-loops": ("qc.detect_ocr_loops", "contrôle : boucles d'hallucination, compteurs emballés, pages blanches"),
    "qc-missing": ("qc.qc_pages_manquantes", "contrôle : doublons de folio et pages manquantes"),
    "qc-out-of-index": ("qc.detect_pages_hors_index", "contrôle : pages qui ne sont pas de l'index"),
    "clean": ("nettoyer_corpus_ocr", "1. nettoyage de l'OCR brut"),
    "ner": ("ner.infer_tables_corpus", "2. entités par règles (PER, MAT, FCT, PAG, DOC, NUM)"),
    "skeleton": ("build_tables_skeleton", "3. squelette : tables → pages → paragraphes"),
    "build": ("fill_tables_tree", "4. arbre : entrées → sous-entrées → items → phrases → renvois"),
    "check": ("check_arbres_invariants", "5. invariants des arbres"),
    "export": ("exporter_v2", "6. export au format decidon_tables_v2 (relecture rejouée)"),
}


def aide() -> str:
    largeur = max(map(len, COMMANDES))
    lignes = [f"decidon-tables {__version__} — tables des débats parlementaires du Journal officiel",
              "", "usage : decidon-tables <commande> [options]   (decidon-tables <commande> --help)", "",
              "commandes :"]
    lignes += [f"  {c:<{largeur}}  {d}" for c, (_, d) in COMMANDES.items()]
    return "\n".join(lignes)


def main() -> None:
    argv = sys.argv[1:]
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(aide())
        return
    if argv[0] in ("-V", "--version"):
        print(__version__)
        return
    cmd, reste = argv[0], argv[1:]
    if cmd not in COMMANDES:
        raise SystemExit(f"commande inconnue : {cmd}\n\n{aide()}")
    cible = COMMANDES[cmd][0]
    module, _, fonction = cible.partition(":")
    try:
        mod = importlib.import_module(f"decidon_tables.{module}")
    except ImportError as err:
        raise SystemExit(f"{cmd} : dépendance manquante ({err.name}). "
                         "Installer les extras : uv sync --extra acquisition") from err
    f = getattr(mod, fonction or "main")
    sys.argv = [f"decidon-tables {cmd}", *reste]      # chaque module lit ses options dans sys.argv
    f()
