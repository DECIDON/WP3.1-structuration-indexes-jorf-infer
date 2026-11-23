#!/usr/bin/env python3
"""
QC du corpus OCRisé — deux contrôles complémentaires :

  (a) DOUBLONS de folios  — deux pages voisines dont le contenu se recouvre : la double-page a
      été rephotographiée. Détecté par **Jaccard d'ensembles** (vedettes + tokens), jamais par
      Levenshtein — trop sensible au bruit OCR. Marge mesurée sur le lot 1 : doublons 0,932-1,000
      contre 0,222 au maximum pour les 6 868 autres paires intra-volume.

  (b) I8 — CONTINUITÉ ALPHABÉTIQUE inter-pages. C'est **le détecteur de page MANQUANTE** : dans un
      index alphabétique, la dernière vedette de la page N doit précéder (ou égaler) la première
      de la page N+1. Une rupture signale soit une page absente, soit une page numérisée à la
      place d'une autre, soit une segmentation fautive.

⚠️ **EXCEPTIONS OBLIGATOIRES pour I8.** Trois causes produisent des ruptures parfaitement
LÉGITIMES, et sans elles on cherche un bug là où il n'y en a pas :
  1. les **folios en 404 permanent** chez Gallica (`--gaps`, cf. §9.8 : `bpt6k2095605j` f125·f126
     et `bpt6k6438616d` f166·f167) — la page suivante repart plus loin dans l'alphabet ;
  2. le **changement de section** dans un même volume (la section Sénat succède à la section
     Chambre) → l'alphabet **redémarre à A**. On segmente donc par (ark, section), pas par ark ;
  3. les **pages liminaires** sans vedette (titre, table chronologique) — écartées faute de
     vedette exploitable.

⚠️ La collation d'époque **n'est pas l'ordre ASCII** (`Aix (Ville d')` avant `Aix (Etablissem.)`).
On normalise donc agressivement (minuscules, accents retirés, ponctuation retirée) et on ne
signale qu'une rupture **franche** : les 3 premiers caractères doivent reculer, un simple
désordre local ne compte pas. C'est la leçon de l'invariant I1, dont la variante brute flaguait
13,8 % des vedettes contre 5,5 % pour la variante singleton.

Usage :
  python3 scripts/qc_pages_manquantes.py --ocr-root ocr_chandra2_tables \
      --csv 4GOLD_tables_noms_COMPLET.csv --output qc_pages.json
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import unicodedata
from collections import defaultdict
from pathlib import Path

ARK_RE = re.compile(r"ark:/12148/([^/?#]+)/f(\d+)")

# Folios que Gallica ne sert pas (404 permanents, vérifiés depuis deux IP le 2026-08-12).
GAPS_DEFAUT = {("bpt6k2095605j", 125), ("bpt6k2095605j", 126),
               ("bpt6k6438616d", 166), ("bpt6k6438616d", 167)}

# Vedette = titre en tête de paragraphe. Elle est POLYMORPHE (§9.5bis) : gras, italique, titre
# markdown, ou texte clair quand l'OCR a perdu la graisse. On les couvre toutes.
VEDETTE_RES = [
    re.compile(r"^\*\*([^*]{2,80})\*\*"),          # **gras**  = vedette (niveau 1)
    re.compile(r"^#{3,6}\s+(.{2,80}?)\s*$"),       # #### titre = vedette
]
# ⚠️ L'ITALIQUE EST UNE SOUS-ENTRÉE (niveau 2), PAS une vedette — cf. la spécification de
# structure. Sous « Budget » viennent « Instruction publique », « Beaux-arts », « Cultes »… qui
# s'ordonnent DANS l'entrée et pas dans la page : les compter comme vedettes fabrique des reculs
# alphabétiques imaginaires (mesuré le 2026-08-12 : 216 flags → 45 en les excluant).
# Exception, la même qu'au §9.5bis : sur une page SANS gras, l'italique EST la vedette.
VEDETTE_ITAL = re.compile(r"^\*([^*]{2,80})\*")
# ⚠️ REPLI « texte clair », à n'employer QUE sur une page dépourvue de tout balisage. Chandra a
# perdu la graisse sur 13 pages connues (§8.5-6) et il faut bien y lire les vedettes — mais
# appliquée partout, cette regex avale les paragraphes de CONTINUATION (« Parle dans la discussion
# de la proposition… », « M. Chevalier… ») et les prend pour des vedettes. Mesuré le 2026-08-12 :
# c'est la 2ᵉ cause de faux positifs d'I8 (268 flags → 45 en la réservant aux pages sans balisage).
# D'où la règle du §9.5bis : **la décision se prend PAR PAGE**, jamais globalement.
VEDETTE_CLAIR = re.compile(r"^([A-ZÀ-Ÿ][^—\n]{1,60}?)\s*[—.]")
MIN_VEDETTES_BALISEES = 3


def norm(s: str) -> str:
    """Normalisation de collation : minuscules, sans accents, sans ponctuation."""
    s = unicodedata.normalize("NFD", s or "")
    s = "".join(c for c in s if unicodedata.category(c) != "Mn")
    s = re.sub(r"[^a-z0-9 ]+", " ", s.lower())
    return re.sub(r"\s+", " ", s).strip()


def vedettes(text: str) -> list[str]:
    paras = [p.strip() for p in text.split("\n") if len(p.strip()) >= 3]
    out = []
    for p in paras:
        for rx in VEDETTE_RES:
            m = rx.match(p)
            if m:
                v = norm(m.group(1))
                # un titre d'1-2 caractères est un SÉPARATEUR DE LETTRE (`## B`), pas une vedette
                if len(v) > 2:
                    out.append(v)
                break
    if len(out) >= MIN_VEDETTES_BALISEES:
        return out
    # Page sans gras exploitable → l'italique redevient la vedette, puis le texte clair
    # (les 13 pages à graisse perdue). Repli en cascade, décidé PAR PAGE.
    for rx in (VEDETTE_ITAL, VEDETTE_CLAIR):
        repli = []
        for p in paras:
            m = rx.match(p)
            if m:
                v = norm(m.group(1))
                if len(v) > 2:
                    repli.append(v)
        if len(repli) > len(out):
            out = repli
        if len(out) >= MIN_VEDETTES_BALISEES:
            break
    return out


def tokens(text: str) -> set[str]:
    return {t for t in norm(text).split() if len(t) > 3}


def jaccard(a: set, b: set) -> float:
    return len(a & b) / len(a | b) if (a or b) else 0.0


def sections(csv_path: Path) -> dict:
    """{ark: [(f_first, f_last, assembly, year, type)]} — la SECTION, pas l'ark (§9.8)."""
    import csv as _csv
    out = defaultdict(list)
    for r in _csv.DictReader(csv_path.open(encoding="utf-8")):
        if (r.get("to_scrap") or "").strip().lower() != "yes":
            continue
        m1, m2 = ARK_RE.search(r["first_folio_url"]), ARK_RE.search(r["last_folio_url"])
        if not m1 or not m2:
            continue
        out[m1.group(1)].append((int(m1.group(2)), int(m2.group(2)),
                                 r["assembly"].strip(), str(r["year"]).strip(), r["type"].strip()))
    for v in out.values():
        v.sort()
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ocr-root", type=Path, nargs="+", required=True)
    ap.add_argument("--csv", type=Path, required=True)
    ap.add_argument("--output", type=Path, default=None)
    ap.add_argument("--jaccard-min", type=float, default=0.60,
                    help="seuil de doublon (défaut 0.60 ; doublons connus ≥0.93, non-doublons ≤0.23)")
    ap.add_argument("--fenetre", type=int, default=3,
                    help="nb de pages suivantes comparées pour les doublons (défaut 3). ⚠️ >1 est "
                         "OBLIGATOIRE : les doublons connus sont à Δ=2 (double-page "
                         "rephotographiée), une comparaison des seules pages consécutives ne peut "
                         "structurellement pas les voir — bug vécu le 2026-08-12, 0 doublon "
                         "trouvé sur un corpus qui en contient 7.")
    a = ap.parse_args()

    secs = sections(a.csv)

    # ── lecture : {(ark, section): [(folio, vedettes, tokens)]} ───────────────────────────
    pages: dict = defaultdict(list)
    n_lus = n_sans_section = 0
    for root in a.ocr_root:
        if not root.is_dir():
            print(f"  !! racine absente : {root}", file=sys.stderr)
            continue
        for md in sorted(root.glob("*/f*/f*.md")):
            if md.stat().st_size == 0:
                continue
            ark = md.parent.parent.name
            folio = int(re.sub(r"\D", "", md.parent.name) or 0)
            sec = next((s for s in secs.get(ark, []) if s[0] <= folio <= s[1]), None)
            if sec is None:
                n_sans_section += 1
                continue
            txt = md.read_text(encoding="utf-8", errors="replace")
            key = (ark, sec[0], sec[1])
            if any(p[0] == folio for p in pages[key]):
                continue                       # même folio vu dans deux racines
            pages[key].append((folio, vedettes(txt), tokens(txt)))
            n_lus += 1
    for v in pages.values():
        v.sort()
    print(f"{n_lus} pages lues · {len(pages)} sections · {n_sans_section} hors section")

    doublons, ruptures = [], []
    for (ark, f1, f2), pp in sorted(pages.items()):
        meta = next(s for s in secs[ark] if s[0] == f1)
        # ── (a) doublons — FENÊTRE, pas seulement la page suivante ────────────────────────
        for i in range(len(pp)):
            for j in range(i + 1, min(i + 1 + a.fenetre, len(pp))):
                fa, va, ta = pp[i]
                fb, vb, tb = pp[j]
                jv = jaccard(set(va), set(vb))
                jt = jaccard(ta, tb)
                if va and vb and jv >= a.jaccard_min and jt >= a.jaccard_min:
                    doublons.append({"ark": ark, "section": f"f{f1}-f{f2}", "folios": [fa, fb],
                                     "delta": fb - fa,
                                     "jaccard_vedettes": round(jv, 3), "jaccard_tokens": round(jt, 3),
                                     "annee": meta[3], "assemblee": meta[2]})

        # ── (b) I8 : continuité alphabétique ─────────────────────────────────────────────
        for i in range(len(pp) - 1):
            fa, va, _ = pp[i]
            fb, vb, _ = pp[i + 1]
            if len(va) < 2 or len(vb) < 2:
                continue                                   # trop peu de vedettes : non concluant
            if fb != fa + 1:
                continue                                   # trou (404 ou autre) : hors I8
            # ⚠️ CLÉ DE COLLATION SANS ESPACES. La collation d'époque ignore l'espace de la
            # particule : « La Forge » se classe à « Laforge », donc APRÈS « Ladoucette ». En
            # ASCII l'espace vaut moins que toute lettre, donc « la forge » < « ladoucette » et on
            # signale une rupture qui n'existe pas. Mesuré le 2026-08-12 : c'est la cause
            # DOMINANTE des faux positifs (322 flags → 45 en retirant les espaces).
            key = lambda s: s.replace(" ", "")
            # Bornes ROBUSTES : une seule vedette mal extraite (bruit OCR) ne doit pas décider.
            fin = max(key(v) for v in va[-2:])
            deb = min(key(v) for v in vb[:2])
            if deb[:3] >= fin[:3]:
                continue                                   # continuité : rien à signaler
            # ⚠️ REDÉMARRAGE DE SÉRIE — une section contient PLUSIEURS séries alphabétiques
            # (« Sénateurs » puis « Matières », ou une série par législature). Un Z→A y est
            # parfaitement légitime et représente l'écrasante majorité des reculs (mesuré :
            # 299 flags bruts, dont ~9 sur 10 sont des redémarrages).
            if fin[:1] >= "m" and deb[:1] <= "c":
                continue
            ruptures.append({"ark": ark, "section": f"f{f1}-f{f2}",
                             "folio_avant": fa, "folio_apres": fb,
                             "derniere_vedette": fin[:40], "premiere_vedette": deb[:40],
                             "annee": meta[3], "assemblee": meta[2], "type": meta[4]})

    print(f"\n(a) DOUBLONS de folios : {len(doublons)}")
    for d in doublons[:15]:
        print(f"   {d['ark']} {d['annee']} {d['assemblee']:<10} f{d['folios'][0]:04d}/f{d['folios'][1]:04d}"
              f"  vedettes={d['jaccard_vedettes']} tokens={d['jaccard_tokens']}")
    print(f"\n(b) I8 — RUPTURES alphabétiques (page manquante ?) : {len(ruptures)}")
    for r in ruptures[:20]:
        print(f"   {r['ark']} {r['annee']} {r['assemblee']:<10} f{r['folio_avant']:04d}→f{r['folio_apres']:04d}"
              f"  « {r['derniere_vedette']} » → « {r['premiere_vedette']} »")
    if len(ruptures) > 20:
        print(f"   … et {len(ruptures) - 20} autres (voir le JSON)")

    if a.output:
        a.output.write_text(json.dumps(
            {"n_pages": n_lus, "n_sections": len(pages),
             "gaps_404": sorted(f"{k}/f{v}" for k, v in GAPS_DEFAUT),
             "doublons": doublons, "ruptures_I8": ruptures},
            ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"\n→ {a.output}")


if __name__ == "__main__":
    main()
