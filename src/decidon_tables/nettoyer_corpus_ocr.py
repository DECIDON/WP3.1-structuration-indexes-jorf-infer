#!/usr/bin/env python3
"""
Produit le **corpus d'inférence** : tout le texte OCR des tables, débarrassé des artefacts.

Entrée  : les trois racines OCR (`ocr_chandra2_tables`, `ocr_chandra2`, `ocr_chandra2_gt_nel`),
          un dossier par page, `<ark>/<folio>/<folio>.md`.
Sortie  : `ocr_tables_propre/<ark>/<folio>/<folio>.md` — **même arborescence que les racines
          d'origine**, pour que tous les consommateurs (`build_tables_tree.py`,
          `detect_pages_hors_index.py`, `qc_pages_manquantes.py`, `build_ls_tasks.py`) n'aient
          qu'un nom de racine à changer, pas leur façon d'ouvrir un fichier.

⚠️ **L'OCR d'origine n'est JAMAIS réécrit.** C'est la sortie brute du modèle, elle vaut archive :
si la règle de nettoyage change, on la rejoue depuis la source au lieu de re-OCRiser 3 086 pages.
D'où un arbre de sortie distinct — et un seul, pour ne pas rouvrir le problème des racines
multiples qui a déjà coûté cher ici (§9.8).

⚠️ **Le nettoyage est mutualisé avec `normaliser_annotations_tables.py`** via `nettoyage_tables.py`
(motifs N1-N4 : description d'image, entête courant, paragraphe NOTA, colonne parasite). Les deux
chemins DOIVENT couper aux mêmes caractères : le gold annoté et les prédictions des règles vivent
dans le même repère d'offsets, et un écart d'un seul caractère fausserait toute comparaison.

  python3 scripts/nettoyer_corpus_ocr.py --sortie ocr_tables_propre

Tables matières/sujets (2026-09-21) :
  python3 scripts/nettoyer_corpus_ocr.py --racines ocr_chandra2_matieres \
      --colonnes ocr_chandra2_colonnes_matieres --verdicts qc_matieres_verdicts.csv \
      --supprimees "" --troncatures _diag_matieres/troncatures_matieres.csv --fantomes _diag_matieres/fantomes_matieres.csv \
      --doublons "" --sans-parasites \
      --sans-entetes --entete-courant --sortie ocr_tables_propre_matieres --rapport nettoyage_corpus_ocr_matieres.csv
  (`troncatures_matieres.csv` : boucles d'OCR vérifiées sur le scan, propres aux matières — 2026-11-02, 1933 f0229 ;
   `fantomes_matieres.csv` : paragraphes inventés par l'OCR, vérifiés sur le scan — 2026-11-02, 1937 f0288)
"""
import argparse
import collections
import csv
import os
import re
import sys

from .nettoyage_tables import (zones_a_retirer, appliquer, finaliser, charger_troncatures,
                              charger_fantomes)

RACINES = ["ocr_chandra2_tables", "ocr_chandra2", "ocr_chandra2_gt_nel"]

# ⚠️ Racine PRIORITAIRE — les pages ré-OCRisées COLONNE PAR COLONNE (§9.51). Quand le VLM part en
# boucle de compteur sur une page entière, il rejoue la MÊME boucle à l'identique au réessai : la
# page entière est un cul-de-sac. Découpée en colonnes, chaque génération est courte et la boucle
# ne s'amorce plus (20 colonnes sur 21 propres du premier coup).
# Contenu : `<ark>/<folio>/<folio>c<N>.md`, un fichier par colonne, à concaténer **dans l'ordre des
# noms** — qui EST l'ordre de lecture de la page (colonne 1 → 2 → 3, et `c3a1 < c3a2 < c3b` pour
# une colonne elle-même redécoupée). C'est une SOURCE au même titre que l'OCR brut : elle ne se
# régénère pas depuis l'archive, elle s'y ajoute.
RACINE_COLONNES = "ocr_chandra2_colonnes"


# ⚠️ Page entière, Chandra étiquette l'entête courant `Page-Header` et le md le jette ; sur une
# COLONNE découpée, il n'a plus le contexte et l'écrit en tête (`Année 1938`, `## TRAVAUX
# PARLEMENTAIRES`, `## 10 BASES NAVALES`, `## TABLES DU JOURNAL OFFICIEL`) — un `##` que le
# builder lit ensuite comme une rubrique. Tables matières (2026-09-21) : 4 colonnes sur 9, et
# 3 pages entières (`## 40 POLICE DU ROULAGE`, `42 VÉRIFICATION DE POUVOIRS`).
RE_ENTETE_COLONNE = re.compile(
    r"#*\s*(?:\d{1,4}\s*[-–—]?\s+[A-ZÀ-Ý][A-ZÀ-Ý0-9 ,'’().-]*|[A-ZÀ-Ý][A-ZÀ-Ý0-9 ,'’().-]*\s+\d{1,4}"
    r"|Ann[ée]e \d{4}|TABLES? DU JOURNAL OFFICIEL|TRAVAUX PARLEMENTAIRES)")


# Titre courant ISOLÉ au milieu d'une page (haut d'une colonne) : 34 dans les tables matières ;
# `TABLE DES TRAVAUX PARLEMENTAIRES` coupait la vérification des pouvoirs 1914 en deux. Au 1ᵉʳ §
# d'une page c'est le titre du volume : on le laisse.
# ⚠️ Et la SIGNATURE de l'imprimeur en pied de 1ʳᵉ page de cahier (`TRAVAUX PARLEMENTAIRES. — 1.
# — VIII.`, 11 pages) : l'OCR la place au milieu du texte, où elle devenait une vedette et ses
# numéros deux items (`— 1.`, `— VIII.`), signalés par Mathieu le 2026-09-29.
RE_TITRE_COURANT = re.compile(r"#*\s*(?:TABLES? DES TRAVAUX PARLEMENTAIRES|TABLES? DU JOURNAL "
                              r"OFFICIEL|TRAVAUX PARLEMENTAIRES)\.?"
                              r"(?:\s*[—–-]\s*[0-9IVXL]{1,5}[.,]?)*")


def retirer_titres_courants(t):
    ps = t.split("\n\n")
    return "\n\n".join(p for i, p in enumerate(ps)
                        if i == 0 or not RE_TITRE_COURANT.fullmatch(p.strip()))


def retirer_entete_colonne(t, colonne=False):
    """Ôte le 1ᵉʳ paragraphe d'une colonne s'il n'est QUE l'entête courant (une ligne courte)."""
    tete, _, reste = t.partition("\n\n")
    # ⚠️ …ou, dans un fichier de COLONNE seulement, le TITRE COURANT complet (`## TABLE DES
    # TRAVAUX PARLEMENTAIRES`, haut de la colonne 2 de 1913 f0121 ré-OCRisée le 2026-10-06 : il
    # ouvrait une fausse sous-rubrique). Sur une page entière, c'est le titre du volume : gardé.
    if len(tete) <= 60 and (RE_ENTETE_COLONNE.fullmatch(tete.strip())
                            or (colonne and RE_TITRE_COURANT.fullmatch(tete.strip()))):
        return reste.strip()
    return t


# Note de PIED de page imprimée à cheval sur les colonnes (1920 : « Voir au début de cette table la
# note concernant les pages 3145 à 3414… »). Découpée en colonnes, Chandra n'en garde qu'un débris en
# fin de colonne 1 (`…la note mentaires de la Chambre des députés par`, f0190 ré-OCRisée le
# 2026-10-19), qui coupait `(Doc. parl.` / `n° 1836)` et faisait perdre le renvoi. Sur une page
# entière la note est complète et reste dans le texte (8 pages de 1920) : on n'y touche pas.
RE_NOTE_PIED = re.compile(r"Voir au début de cette table la note\b.{0,160}", re.S)


def retirer_pied_colonne(t):
    """Ôte le dernier paragraphe d'une colonne s'il n'est QU'un débris de la note de pied de page."""
    debut, sep, pied = t.rpartition("\n\n")
    return debut.strip() if sep and RE_NOTE_PIED.fullmatch(pied.strip()) else t


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--sortie", default="ocr_tables_propre")
    ap.add_argument("--rapport", default="nettoyage_corpus_ocr.csv")
    ap.add_argument("--supprimees", default="pages_supprimees.csv")
    ap.add_argument("--troncatures", default="troncatures_ocr.csv")
    ap.add_argument("--doublons", default="doublons_exclusion.csv")
    ap.add_argument("--fantomes", default="",
                    help="CSV ark,folio,paragraphe : paragraphes inventés par l'OCR (N6, matières)")
    # Autre corpus (tables matières/sujets, 2026-09-21). Sans ces options : comportement des
    # tables noms, inchangé. ⚠️ Pour un autre corpus, passer aussi `--supprimees ""
    # --troncatures "" --doublons ""` : ces CSV sont les décisions du chantier noms.
    ap.add_argument("--racines", nargs="+", help="racine(s) OCR brutes à la place de RACINES")
    ap.add_argument("--colonnes", help="racine du ré-OCR par colonnes à la place de RACINE_COLONNES")
    ap.add_argument("--verdicts", help="CSV de QC (ark,folio_debut,folio_fin,…,action) : "
                    "les plages `action=ecarter` sortent du corpus")
    ap.add_argument("--sans-parasites", action="store_true",
                    help="ne pas appliquer N4/N4b (colonne parasite), cf. nettoyage_tables")
    ap.add_argument("--sans-entetes", action="store_true",
                    help="ne pas appliquer N2 (entête courant), cf. nettoyage_tables")
    ap.add_argument("--entete-courant", action="store_true",
                    help="retirer l'entête courant resté en 1ᵉʳ § d'une page ou d'une colonne")
    a = ap.parse_args()
    racines = a.racines or RACINES
    racine_colonnes = a.colonnes or RACINE_COLONNES

    # ⚠️ Les pages écartées à la main (`pages_hors_index.csv` → verdict `ecarter`) sont
    # SUPPRIMÉES du corpus, pas déplacées. Sans cette exclusion, régénérer le corpus depuis
    # `ocr_chandra2_BRUT_ARCHIVE.tar.gz` les ressusciterait en silence — la suppression doit
    # être une RÈGLE rejouable, pas un geste ponctuel dont la trace vit dans un shell.
    exclues = set()
    if os.path.exists(a.supprimees):
        for r in csv.DictReader(open(a.supprimees, encoding="utf-8")):
            exclues.add((r["ark"], r["folio"]))
    # ⚠️ Les 24 folios DOUBLONS vivaient dans un second CSV que ce script ne lisait pas : ils
    # n'étaient hors du corpus que parce que leurs dossiers avaient été effacés à la main. Une
    # régénération depuis l'archive les aurait tous ressuscités — le défaut même que la note
    # ci-dessus dénonce, par l'autre porte. Toute exclusion doit être rejouable, où qu'elle vive.
    if os.path.exists(a.doublons):
        for r in csv.DictReader(open(a.doublons, encoding="utf-8")):
            exclues.add((r["ark"], "f%04d" % int(r["folio_ecarte"])))
    if a.verdicts:
        for r in csv.DictReader(open(a.verdicts, encoding="utf-8")):
            if r["action"] == "ecarter":
                for n in range(int(r["folio_debut"]), int(r["folio_fin"]) + 1):
                    exclues.add((r["ark"], "f%04d" % n))

    # Les pages ré-OCRisées par colonnes gagnent sur la sortie page-entière (qui boucle).
    colonnes = {}
    if os.path.isdir(racine_colonnes):
        for ark in sorted(os.listdir(racine_colonnes)):
            d = os.path.join(racine_colonnes, ark)
            if not os.path.isdir(d):
                continue
            for folio in sorted(os.listdir(d)):
                if not re.fullmatch(r"f\d{4}", folio) or (ark, folio) in exclues:
                    continue
                bouts = sorted(x for x in os.listdir(os.path.join(d, folio)) if x.endswith(".md"))
                if bouts:
                    colonnes[(ark, folio)] = [os.path.join(d, folio, b) for b in bouts]

    pages = {}
    for racine in racines:
        if not os.path.isdir(racine):
            continue
        for ark in sorted(os.listdir(racine)):
            d = os.path.join(racine, ark)
            if not os.path.isdir(d):
                continue
            for folio in sorted(os.listdir(d)):
                if re.fullmatch(r"f\d{4}", folio) and (ark, folio) not in exclues:
                    p = os.path.join(d, folio, f"{folio}.md")
                    if os.path.exists(p) and os.path.getsize(p):
                        pages.setdefault((ark, folio), p)

    # ⚠️ Sans les racines brutes (elles ne vivent que dans `ocr_chandra2_BRUT_ARCHIVE.tar.gz`,
    # §9.12), ce script écrivait 0 page et ÉCRASAIT son rapport — la sortie annonçait
    # tranquillement « 0 pages écrites ». On s'arrête avant d'avoir rien fait.
    if not pages:
        raise SystemExit("aucune page en entrée : extraire d'abord "
                         "ocr_chandra2_BRUT_ARCHIVE.tar.gz et pointer les racines "
                         f"{racines} (rien n'a été écrit)")

    troncatures = charger_troncatures(a.troncatures)
    fantomes = charger_fantomes(a.fantomes)
    vues = set()

    compte = collections.Counter()
    lignes = []
    for (ark, folio), src in sorted(pages.items()):
        if (ark, folio) in colonnes:
            bouts = [open(b, encoding="utf-8").read().strip() for b in colonnes[(ark, folio)]]
            if a.entete_courant:
                bouts = [retirer_pied_colonne(retirer_entete_colonne(t, colonne=True))
                         for t in bouts]
            txt = "\n\n".join(bouts)
            compte["colonnes"] += 1
        else:
            txt = open(src, encoding="utf-8").read()
            if a.entete_courant:
                # page entière : Chandra jette d'ordinaire l'entête (`Page-Header`), mais pas
                # toujours — `42 VÉRIFICATION DE POUVOIRS` (1914 f0150) cassait la rubrique.
                txt = retirer_titres_courants(retirer_entete_colonne(txt.strip())) + "\n"
        ancre = troncatures.get((ark, folio))
        fant = fantomes.get((ark, folio), [])
        zones = zones_a_retirer(txt, ancre, parasites=not a.sans_parasites,
                                entetes=not a.sans_entetes, fantomes=fant)
        if fant:
            vues.add((ark, folio))
            n_f = sum(1 for _, _, k in zones if "fantome" in k)
            if n_f != len(fant):
                print(f"   ⚠️ paragraphe fantôme introuvable : {ark}/{folio} ({n_f}/{len(fant)})")
        if ancre:
            vues.add((ark, folio))
            # ⚠️ Une troncature qui ne s'applique plus se DIT. Silencieuse, elle laisserait
            # croire la page nettoyée alors que la boucle y est intacte.
            if not any(k == "boucle" for _, _, k in zones):
                print(f"   ⚠️ ancre introuvable : {ark}/{folio} — ligne à réexaminer")
        propre = appliquer(txt, zones) if zones else txt
        propre = finaliser(propre)     # ⚠️ mutualisée : le normaliseur d'annotations l'applique
        #                                aussi, en décalant les empans (cf. nettoyage_tables)
        d = os.path.join(a.sortie, ark, folio)
        os.makedirs(d, exist_ok=True)
        open(os.path.join(d, f"{folio}.md"), "w", encoding="utf-8").write(propre)
        compte["pages"] += 1
        if zones:
            compte["pages_nettoyees"] += 1
            for _, _, k in zones:
                compte[k.split("+")[0]] += 1
            lignes.append([ark, folio, len(zones), len(txt), len(propre), len(txt) - len(propre),
                           ";".join(sorted({z[2] for z in zones}))])

    with open(a.rapport, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["ark", "folio", "n_zones", "car_avant", "car_apres", "car_retires", "motifs"])
        w.writerows(lignes)

    for k in (set(troncatures) | set(fantomes)) - vues:
        print(f"   ⚠️ page absente du corpus : {k[0]}/{k[1]} — ligne de troncature orpheline")

    print(f"{compte['pages']} pages écrites dans {a.sortie}/")
    print(f"   nettoyées : {compte['pages_nettoyees']}")
    for k in ("image", "entete", "nota", "parasite", "fragments", "boucle", "fantome"):
        print(f"   {k:9} : {compte[k]}")
    print(f"→ {a.rapport}")


if __name__ == "__main__":
    main()
