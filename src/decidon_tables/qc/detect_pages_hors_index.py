#!/usr/bin/env python3
"""
Détecte, sur TOUT le corpus OCRisé, les pages qui ne sont pas des pages d'index alphabétique —
donc celles que le builder d'arbre ne doit pas parser et que l'annotation doit sauter :
liminaires (page de titre + table CHRONOLOGIQUE des séances), pages blanches, pages de garde à
tampon, planches, sections d'un autre type, et index rendus en grille `<table>`.

⚠️ **Sort des CANDIDATS, pas un verdict.** Le tri est automatique, la décision est manuelle : les
pages retenues sont recopiées (md + scan) sous `--aside` pour vérification à l'œil, et c'est
seulement après cette passe que la suppression est faite. Motif : les quatre causes ci-dessus ne
se distinguent pas de façon fiable au texte seul, et une page **mixte** existe (entête de volume
puis démarrage de l'index sur la même page, ex. `bpt6k20955998/f0167`) — l'écarter en bloc
perdrait un vrai début d'index.

Les deux signaux, calibrés sur les cas connus (2026-08-12) :

  1. **densité de vedettes** = têtes de paragraphe typographiques / nombre de paragraphes.
     Une page d'index en a beaucoup ; un liminaire n'en a quasi pas (`bpt6k20955805/f0129` :
     1 tête pour 29 §). Seuil 0.15.
  2. **monotonie alphabétique** des vedettes de la page = longueur de la plus longue sous-suite
     non décroissante / nombre de vedettes. Un index est trié (mesuré 0.86 à 1.00 sur 8 pages
     d'index de volumes différents) ; une chronologique ne l'est pas (`f0130` : 0.35). Seuil 0.6,
     appliqué seulement à partir de 6 vedettes — en dessous le rapport n'a pas de sens.

⚠️ **La vedette est POLYMORPHE** (§9.5bis) : gras, `####`, ou texte clair quand l'OCR a perdu le
gras. Le repli plein-texte ne s'applique QUE si la page n'a aucun markup — sinon les paragraphes
de continuation d'une page d'index fabriquent de fausses vedettes et la monotonie s'effondre
(mesuré : `bpt6k6478547q/f0246`, vraie page d'index, tombe de 0.88 à 0.53). Les titres d'1-2
lettres sont exclus : ce sont les séparateurs de lettre, pas des vedettes.

  python3 scripts/detect_pages_hors_index.py --aside _pages_hors_index
"""
import argparse
import bisect
import csv
import os
import re
import shutil
import statistics
import unicodedata

RACINES_OCR: list[str] = []   # --ocr-root : OCR NETTOYÉ (sortie de `decidon-tables clean`)
RACINES_IMG: list[str] = []   # --img-root : images, pour `--aside`

RE_GRAS = re.compile(r"\*\*(.+?)\*\*", re.S)
RE_TITRE = re.compile(r"#{3,6}\s*(.+)")
RE_CLAIR = re.compile(r"([^\n]{2,45}?)\s*(?:\.\s*[—-]|\s—\s)")
RE_IMG = re.compile(r"!\[[^\]]*\]\([^)]*\)")

# ⚠️ Seuil de monotonie calibré à 0.4, PAS 0.6 (2026-08-12). À 0.6 le détecteur rendait 60 pages
# dont l'immense majorité sont de vraies pages d'index : une entrée peut porter des sous-entrées
# **non triées** (`Budget des dépenses. — Agriculture. / Marine. / Justice. / Guerre.`) ou une
# page d'ouverture de section peut commencer par deux lignes de titre (`TABLE DES NOMS`,
# `ANNÉE 1919`) — dans les deux cas l'ordre alphabétique est cassé sans que la page cesse d'être
# un index. Mesuré : les vraies pages d'index flaguées se tassent entre 0.46 et 0.59, les vraies
# tables chronologiques tombent à 0.35. Le seuil se place dans ce creux.
SEUIL_MONO = 0.4


def cle_collation(s: str) -> str:
    """Clé de tri insensible aux accents, à la casse et à la ponctuation (12 premières lettres)."""
    s = unicodedata.normalize("NFD", s).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z]", "", s)[:12]


def vedettes(texte: str):
    """→ (liste de vedettes, origine). Repli plein-texte SEULEMENT sur une page sans markup."""
    paras = [p.strip() for p in texte.split("\n\n") if p.strip()]
    typo = []
    for p in paras:
        m = RE_GRAS.match(p) or RE_TITRE.match(p)
        if m:
            h = m.group(1).strip()
            if len(re.sub(r"[^A-Za-zÀ-ÿ]", "", h)) > 1:   # exclut les séparateurs de lettre « A »
                typo.append(h)
    if typo:
        return paras, typo, "typo"
    return paras, [m.group(1) for p in paras if (m := RE_CLAIR.match(p))], "clair"


def sans_sous_entrees(cles):
    """Retire les SOUS-ENTRÉES, qui ne sont pas classées alphabétiquement dans la page.

    ⚠️ Sans ce filtre le détecteur est inutilisable : mesuré le 2026-08-12, il flaguait 108 pages
    dont l'écrasante majorité sont de vraies pages d'index. Deux formes, vues sur des volumes
    différents (§9.5bis) :
      · le découpage par assemblée — `**Chambre.** / **Sénat.**` répétés à chaque entrée
        (`bpt6k6478547q/f0176` : 71 « vedettes » dont la moitié sont ces deux mots) ;
      · le découpage numéroté — `Interpellations. — No 1. / No 2. / No 3.`
        (`bpt6k2095608s/f0087`).
    Les deux cassent l'ordre alphabétique **à l'intérieur** d'une entrée parfaitement bien classée.
    """
    freq = {}
    for c in cles:
        freq[c] = freq.get(c, 0) + 1
    return [c for c in cles if freq[c] < 3 and not re.match(r"^(no|n)\d|^\d", c)]


def monotonie(cles):
    """Part de la plus longue sous-suite non décroissante. None si trop peu de vedettes."""
    if len(cles) < 6:
        return None
    tails = []
    for k in cles:
        i = bisect.bisect_right(tails, k)
        if i == len(tails):
            tails.append(k)
        else:
            tails[i] = k
    return round(len(tails) / len(cles), 2)


def classe(texte, n_paras, n_ved, dens, mono, med_ved, p_num):
    if texte is None:
        return "vide", "aucun .md, ou .md de 0 octet"
    if len(texte.strip()) < 400:
        return "quasi_vide", f"{len(texte.strip())} caractères"
    part_img = sum(len(m.group(0)) for m in RE_IMG.finditer(texte)) / max(len(texte), 1)
    if part_img > 0.4:
        return "image_seule", f"{part_img:.0%} du texte est une description d'image"
    if "<table" in texte:
        return "grille", "index rendu en <table> — le builder ne sait pas le lire"
    if p_num >= 0.4:
        return "numerotee", f"{p_num:.0%} des § ouverts par un numéro — documents / questions écrites"
    if n_paras and dens < 0.15:
        return "sans_vedette", f"{n_ved} vedette(s) pour {n_paras} §"
    # Une vedette d'index est un syntagme court (médiane mesurée 6-23 car. sur 8 volumes) ; une
    # « vedette » longue est en réalité un début de phrase narrative — donc une table
    # chronologique dont chaque § commence en gras (`bpt6k20955805/f0130` : médiane 148 car.).
    if n_ved >= 4 and med_ved > 45:
        return "vedettes_longues", f"vedettes de {med_ved} car. en médiane — prose, pas un index"
    if mono is not None and mono < SEUIL_MONO:
        return "non_alphabetique", f"monotonie {mono} sur {n_ved} vedettes"
    return "ok", ""


def part_numerotee(paras):
    """Part des § ouverts par un NUMÉRO (`158 — Projet de loi…`, `5. — *Sur…*`, `1443. — …`).

    Signature des sections d'un AUTRE type que l'index alphabétique — documents parlementaires
    numérotés, questions écrites — qui cohabitent dans les mêmes volumes et dont les plages du CSV
    débordent parfois. Elles ont de vraies « vedettes » courtes et bien ordonnées : ni la densité
    ni la monotonie ne les voient, seul le numéro de tête les distingue.
    """
    if not paras:
        return 0
    n = sum(1 for p in paras if re.match(r"^\**\d{1,4}\s*\.?\s*[—–-]", p))
    return n / len(paras)


def index_images():
    """(ark, folio) → chemin du PNG. Les arbres d'images ont DEUX dispositions coexistantes :
    `images_tables_full/<assemblée>/<année>/<ark>/fNNNN.png` (rangement §9.8) et le plat
    `images/<ark>/fNNNN.png` des deux premiers lots — d'où un parcours, pas un motif."""
    idx = {}
    for racine in RACINES_IMG:
        for base, _, fichiers in os.walk(racine) if os.path.isdir(racine) else []:
            for f in fichiers:
                if re.fullmatch(r"f\d{4}\.png", f):
                    idx.setdefault((os.path.basename(base), f[:-4]), os.path.join(base, f))
    return idx


def main():
    ap = argparse.ArgumentParser(prog="decidon-tables qc-out-of-index", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--aside", help="dossier où recopier les pages retenues (md + scan)")
    ap.add_argument("--output", required=True,
                    help="CSV des candidates (ne pas viser config/…/pages_hors_index.csv : ce sont les verdicts)")
    ap.add_argument("--ocr-root", nargs="+", required=True, help="racine(s) OCR nettoyé")
    ap.add_argument("--img-root", nargs="+", default=[], help="racine(s) d'images, pour --aside")
    a = ap.parse_args()
    global RACINES_OCR, RACINES_IMG
    if a.ocr_root:
        RACINES_OCR = a.ocr_root
    if a.img_root:
        RACINES_IMG = a.img_root

    pages = {}
    for racine in RACINES_OCR:
        if not os.path.isdir(racine):
            continue
        for ark in sorted(os.listdir(racine)):
            d = os.path.join(racine, ark)
            if not os.path.isdir(d):
                continue
            for folio in sorted(os.listdir(d)):
                if re.fullmatch(r"f\d{4}", folio):
                    pages.setdefault((ark, folio), os.path.join(d, folio))

    lignes = []
    for (ark, folio), d in sorted(pages.items()):
        md = os.path.join(d, f"{folio}.md")
        texte = open(md, encoding="utf-8").read() if os.path.exists(md) and os.path.getsize(md) else None
        if texte is None:
            lignes.append([ark, folio, "vide", 0, 0, "", "", 0, "aucun .md, ou .md de 0 octet"])
            continue
        paras, ved, src = vedettes(texte)
        cles = [c for c in (cle_collation(v) for v in ved) if len(c) >= 2]
        dens = len(ved) / len(paras) if paras else 0
        mono = monotonie(sans_sous_entrees(cles))
        med_ved = round(statistics.median(len(v) for v in ved)) if ved else 0
        cat, motif = classe(texte, len(paras), len(ved), dens, mono, med_ved, part_numerotee(paras))
        lignes.append([ark, folio, cat, len(paras), len(ved), src, mono if mono is not None else "", med_ved, motif])

    susp = [l for l in lignes if l[2] != "ok"]
    with open(a.output, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["ark", "folio", "categorie", "n_paragraphes", "n_vedettes", "source_vedettes",
                    "monotonie", "long_med_vedette", "motif", "verdict_manuel"])
        for l in susp:
            w.writerow(l + [""])

    par_cat = {}
    for l in susp:
        par_cat[l[2]] = par_cat.get(l[2], 0) + 1
    print(f"{len(lignes)} pages examinées · {len(susp)} candidates ({len(susp)/len(lignes):.1%})")
    for c, n in sorted(par_cat.items(), key=lambda x: -x[1]):
        print(f"   {c:18} {n:4}")
    print(f"→ {a.output}  (colonne `verdict_manuel` à remplir : ecarter / garder)")

    if a.aside:
        os.makedirs(a.aside, exist_ok=True)
        imgs = index_images()
        n_img = 0
        manquantes = []
        for ark, folio, cat, *_ in susp:
            dst = os.path.join(a.aside, cat)
            os.makedirs(dst, exist_ok=True)
            for racine in RACINES_OCR:
                p = f"{racine}/{ark}/{folio}/{folio}.md"
                if os.path.exists(p) and os.path.getsize(p):
                    shutil.copy2(p, os.path.join(dst, f"{ark}_{folio}.md"))
                    break
            src_img = imgs.get((ark, folio))
            if src_img:
                shutil.copy2(src_img, os.path.join(dst, f"{ark}_{folio}.png"))
                n_img += 1
            else:
                manquantes.append(f"{ark}/{folio}")
        print(f"→ {a.aside}/  ({len(susp)} pages, dont {n_img} avec leur scan)")
        if manquantes:
            liste = os.path.join(a.aside, "scans_absents.txt")
            print(f"   ⚠️ {len(manquantes)} scans absents des --img-root")
            with open(liste, "w") as f:
                f.write("\n".join(manquantes) + "\n")
            print(f"   → {liste}")


if __name__ == "__main__":
    main()
