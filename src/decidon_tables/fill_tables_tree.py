#!/usr/bin/env python3
"""Remplissage des JSON arborés — étape 2/3 : le squelette + le NER → l'arbre.

    OCR propre ─→ [1] squelette ─→ [2] REMPLISSAGE (ici) ─→ [3] post-édition

    volume/section
    └── entrée        vedette typée PER|MAT + qualité(FCT) | renvoi
        └── sous-entrée   italique · MAJUSCULES · « Chambre./Sénat. » · « Nᵉ législature »
            └── item          ouvert par `—`
                └── segment       fermé par `.`  (⚠️ 29,5 % des points sont des abréviations)
                    └── unité         fermée par `;`

**Une entrée = un paragraphe dont la tête est typée PER ou MAT** (décision Mathieu 2026-08-12).
Le paragraphe donne la POSITION, le NER donne le TYPE.

⚠️ **Le SILENCE du NER est une information, pas un trou** — c'est ce qui sépare l'entrée de la
sous-entrée. Les règles ont appris la convention « les sous-entrées ne s'annotent pas » (§9.12),
donc elles se taisent dessus. Mesuré sur les 2 726 pages jamais vues (2026-08-13) :

    tête en gras            61 946 → typée à 97,8 %      = entrée
    tête en clair           3 746  → typée à 98,1 %      = entrée (gras perdu par l'OCR)
    tête en italique        1 795  → typée à  0,0 %      = sous-entrée
    « Chambre./Sénat. » ital  841  → typée à  0,0 %      = sous-entrée
    « Chambre./Sénat. » GRAS 2 295 → typée à 100 %   ⚠️  = sous-entrée MALGRÉ le type

La dernière ligne est le seul cas où le silence ne suffit pas : dans les volumes « chambre et
sénat », l'index est par matière et chaque matière est scindée par assemblée, en gras. Sans le
drapeau `tete_assemblee` du squelette → 2 295 entrées fantômes de premier niveau.

⚠️ **Les sources d'entités sont TROIS, et leur union est déjà disjointe** : la forge n'a rien
inféré sur les 50 pages ex-gold (A) et n'a inféré que PAG/DOC sur les 296 pages annotées (B).
Donc `entités = gold(page) ∪ NER(page)` sans arbitrage — et le script VÉRIFIE cette disjonction
au lieu de la supposer, parce que si elle tombait, on empilerait deux vérités sur la même page.

  python3 scripts/fill_tables_tree.py --squelettes trees_tables --sortie arbres_tables \\
      --ner <…>_OUTPUT/entities.jsonl --gold annotations_normalisees.json
"""
from __future__ import annotations

import argparse
import ast
import csv
import json
import re
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path

# ── Abréviations : les `.` qui NE ferment PAS un segment (29,5 % des points du corpus) ────────
ABBREV = {
    "discuss", "proj", "Doc", "propos", "Dép", "dép", "M", "MM", "rapp", "fr", "déclarat",
    "adopt", "délib", "délibérat", "art", "chap", "N", "n", "no", "nos", "min", "minist",
    "gén", "publ", "extraord", "suppl", "supplément", "commiss", "modificat", "instruct",
    "crimin", "marit", "milit", "obligat", "prim", "réclamat", "consid", "considérat",
    "élect", "électr", "concern", "relat", "port", "tend", "autoris", "ouvert", "créd",
    "exerc", "dépens", "recett", "budg", "sess", "extr", "ord", "ann", "vol", "p", "pp",
    "col", "id", "ibid", "etc", "St", "Ste", "S", "A", "C", "D", "V", "Voy", "inamov",
    "divis", "suiv", "Gouvern", "étrang", "interpell", "Interpell", "prés", "vice-prés",
}
RE_MOT_AVANT_POINT = re.compile(r"([A-Za-zÀ-ÿ]+)\.$")
RE_RENVOI = re.compile(r"—?\s*V(?:oy)?\.\s*", re.I)
RE_CIBLE_RENVOI = re.compile(r"\*([^*\n]{2,80}?)\*")
RE_PLAGE = re.compile(r"^(\d{1,5})\s+à\s+(\d{1,5})$")
RE_ELLIPSE = re.compile(r"^\s*[—\-]?\s*=")

# Sous-entrée reconnue sans le NER : en plus de l'italique et de « Chambre./Sénat. », les
# divisions mesurées au §9.12 (M6) — capitales de section, `9ᵉ législature`, `1ʳᵉ section`.
RE_DIVISION = re.compile(r"^\s*\d{1,2}\s*(?:<sup>)?(?:e|er|re|ᵉ|ʳᵉ)?\s*(?:</sup>)?\s*"
                         r"(?:législature|session|section)\b", re.I)

# ── Divisions par LÉGISLATURE, en ligne dans le flux d'items ──────────────────────────────────
# `RE_DIVISION` ci-dessus ne voit la législature que lorsqu'elle est la TÊTE typographique d'un
# paragraphe. Dans certains volumes elle vit **en ligne**, sans aucun relief :
#     **Abrami (Léon).** — 15<sup>e</sup> législature. — Donne sa démission de député, p. 26.
#     **Audiffret-Pasquier** (duc d'). — 15<sup>e</sup> législature. — Parle …, p. 856.
#     16<sup>e</sup> législature. — Est admis, p. 4290. — Parle …
# Les deux critères automatiques du §9.28 la ratent tous les deux : sous une vedette **PER**, un
# libellé qui n'ouvre pas de paragraphe est traité comme un ACTE (c'est la règle qui écarte
# `Elu sénateur.`, `Préside la séance.` — 3 158 candidats), et à juste titre : une personne a des
# actes, pas des rubriques. La législature est l'exception, et elle n'est reconnaissable qu'à son
# LEXIQUE. D'où une règle nommée, **portée par un CSV** plutôt que par une heuristique.
# ⚠️ Le libellé est parfois **EN GRAS** — 33 cas sur 415 dans la Chambre 1928, sans que rien
# ne les distingue des autres : c'est l'OCR qui rend inégalement une typographie uniforme. Sans
# tolérance au markup, ces 33-là restaient des items au milieu de leurs 382 sœurs devenues des
# divisions. Les étoiles sont HORS du groupe capturant, comme le cadratin et le point final :
# le libellé stocké reste `14<sup>e</sup> législature`.
# ⚠️ L'ordinal s'écrit aussi avec un SIGNE DEGRÉ : `12° législature` (l'OCR rend l'exposant
# `12ᵉ` par un `°`). Mesuré sur tout le corpus : 42 occurrences, dans 2 ARKs seulement
# (`bpt6k6355876r` 40, `bpt6k6478547q` 2) — trop peu pour une ligne de CSV par cas, et sans
# ambiguïté possible (aucun autre sens à « N° législature »). D'où `[eo°º]` plutôt qu'une liste.
RE_LEG_LABEL = re.compile(r"^\s*[—\-]?\s*\*{0,2}\s*(\d{1,2}\s*(?:<sup>)?[eo°º](?:</sup>)?\s*"
                          r"l[ée]gislature)\s*\.?\s*\*{0,2}\s*$", re.I)
# ⚠️ Coupure supplémentaire : quand le libellé ouvre un paragraphe SANS cadratin, `couper_items`
# n'a rien où couper et il reste collé à la FIN de l'item précédent (`… p. 856.\n\n16ᵉ
# législature.`) — 125 cas sur cette seule section. Même mécanique que `chaine_numerotee`.
RE_LEG_CUT = re.compile(r"\n\n[ \t]*(?=\*{0,2}\d{1,2}\s*(?:<sup>)?[eo°º](?:</sup>)?\s*"
                        r"l[ée]gislature\s*\.)", re.I)

FICHIER_FAUX_ENTETES = "faux_entetes.csv"


def charger_faux_entetes(chemin: str = FICHIER_FAUX_ENTETES) -> dict:
    """→ `{(section_id, folio): [début de tête à NE PAS traiter comme un en-tête]}`.

    Un paragraphe listé ici est forcé en **continuation** : ni entrée, ni sous-entrée.

    ⚠️ Motif : une énumération INTERNE au texte d'une entrée (`1ᵒ … 2ᵒ … 3ᵒ …`), que Chandra rend
    en paragraphes **italiques**. Le squelette lit toute tête italique comme une division
    (§9.13), donc elle coupe l'entrée — et tout ce qui suit tombe dans une sous-entrée, **où
    l'extraction numérotée ne tourne pas** (elle est réservée aux entrées, pour ne pas ouvrir un
    3ᵉ étage). Vécu sur `Interpellations.` (1902 chambre, f0161-f0163) : les n° 1 à 37 sortaient
    en sous-entrées, les n° **38 à 74** restaient des items à plat, leur numéro collé à la fin de
    l'item précédent — exactement le défaut que §9.31 avait réglé au niveau de l'entrée.

    ⚠️ **Liste explicite, pas règle générale.** Le critère tentant — « une tête italique trop
    longue pour être un libellé » — sortirait **417 têtes dans 36 sections**, jamais ouvertes :
    ce serait trancher en masse sur la foi d'un seuil. Même méthode que `troncatures_ocr.csv` :
    le détecteur trie, l'humain tranche sur le scan, le CSV rend la décision rejouable.
    L'ancre est un **texte**, pas un index de paragraphe, pour survivre au renettoyage de l'OCR ;
    introuvable, elle est **signalée**, jamais ignorée en silence.
    """
    p = Path(chemin)
    out: dict = {}
    if not p.exists():
        return out
    with p.open(encoding="utf-8") as f:
        for r in csv.DictReader(f):
            out.setdefault((r["section_id"], r["folio"]), []).append(r["debut"])
    return out


FICHIER_ENTETES_MANQUANTS = "entetes_manquants.csv"


def charger_entetes_manquants(chemin: str = FICHIER_ENTETES_MANQUANTS) -> dict:
    """→ `{(section_id, folio): [{'texte', 'type'}]}` — le SYMÉTRIQUE de `charger_faux_entetes`.

    Un paragraphe qui commence par ce texte devient une **ENTRÉE**, de force, du type déclaré.

    ⚠️ Motif : une rubrique **seule dans son paragraphe et en texte clair** (gras perdu par
    l'OCR). Aucun détecteur ne l'attrape — `RE_CLAIR` exige un `—` ou un `V.` derrière la tête,
    et il n'y a rien derrière ; le repli `RE_CLAIR_TIRET` est réservé aux pages **sans aucun
    gras** (§9.24), or la page en a. Le NER se tait aussi, la forge règles ayant appris que les
    sous-entrées ne s'annotent pas. Résultat : la rubrique tombe en **continuation** de l'entrée
    précédente, qui absorbe toutes ses sous-entrées. Vécu sur `Interpellations.` (1900 chambre,
    f0199), avalée par `Intérêt légal` avec ses **53 sous-entrées**.

    ⚠️ **Le type est DÉCLARÉ, pas deviné** : sans lui l'entrée naîtrait à `type: null` (§9.24) et
    le relecteur devrait re-trancher ce qu'il vient déjà de trancher en écrivant la ligne.
    """
    p = Path(chemin)
    out: dict = {}
    if not p.exists():
        return out
    with p.open(encoding="utf-8") as f:
        for r in csv.DictReader(f):
            out.setdefault((r["section_id"], r["folio"]), []).append(
                {"texte": r["texte"], "type": r["type"] or None})
    return out


FICHIER_LEGISLATURES = "divisions_legislature.csv"


def charger_sections_legislature(chemin: str = FICHIER_LEGISLATURES) -> set[str]:
    """→ les `section_id` où « Nᵉ législature » en ligne vaut SOUS-ENTRÉE.

    ⚠️ **Liste explicite, et c'est délibéré — même méthode que `troncatures_ocr.csv` et
    `pages_hors_index.csv` : le détecteur trie, l'humain tranche, le CSV rend la décision
    rejouable.** Le motif existe dans **10 sections** (2 484 libellés en ligne + 951 collés),
    et il n'est pas homogène : 7 volumes le portent massivement, `bpt6k2095608s` a **4 libellés
    en ligne pour 145 collés** (l'inverse des autres, donc une mise en page différente à
    regarder), et deux sections n'en ont qu'**un seul** — un député isolé scindé par
    législature, où ouvrir un étage de sous-entrée pour une entrée sur des milliers n'a rien
    d'évident. Généraliser d'office trancherait pour 9 volumes que personne n'a ouverts et
    réécrirait des pages déjà relues. Ajouter une ligne ici suffit à étendre la règle.
    """
    p = Path(chemin)
    if not p.exists():
        return set()
    with p.open(encoding="utf-8") as f:
        return {r["section_id"] for r in csv.DictReader(f) if r.get("section_id")}


RE_RENVOI_VEDETTE = re.compile(r"(?<![\w.])(?:V\.|Voy\.|Voir)\s")


RE_PAGE_NUE = re.compile(r"\s*\bp\.\s*\d")


def tete_a_renvoi(txt: str, d0: int, fin: int, page_ents: list, prec: str) -> tuple[str, int] | None:
    """Tables matières : une TÊTE qui porte un renvoi n'est pas une tête (décision Mathieu
    2026-09-29). Le gras de § entier (`**Commission du commerce : proclamation de M. Paul
    Aubriot, p. 1470.**`) ou l'empan `MAT` qui court jusqu'au tiret mettaient le renvoi DANS la
    vedette ou le libellé, qui n'en gardent que le texte : 135 `p. N` muets sur 85 têtes.
    → `("suite", _)` quand le § précédent s'arrête en pleine phrase (`… (Pas-de-**` ⏎⏎
    `**Calais), du canton de Vimy…, p. 1832.**`) : c'est sa continuation ;
    → `("coupe", k)` sinon : la tête s'arrête au premier séparateur (`:`, `;`, fin du gras,
    cadratin) avant le renvoi, à défaut juste avant lui ; le reste devient le corps.
    Renvoi = `PAG`/`DOC`/`NUM` du NER, ou `p. N` sur le texte. `None` si la tête n'en porte pas."""
    # ⚠️ Un `PAG` NU de la forge n'est pas un renvoi ici : dans une vedette ce sont des années
    # ou des numéros (`Budget de 1907, 1908, 1909.`, `Art. 17, 18, 19.`) ; et `3 p. 100` est un
    # pourcentage (`Rentes 3 1/2 p. 100.`).
    debuts = [e["start"] for e in page_ents
              if (e["label"] in ("DOC", "NUM") or RE_PAGE_NUE.match(e["text"]))
              and d0 <= e["start"] < fin]
    debuts += [m.start() for m in RE_PAGE_NUE.finditer(txt, d0, fin)]
    debuts = [x for x in debuts if not re.search(r"\d\s*$", txt[max(0, x - 4):x])]
    if not debuts:
        return None
    r = min(debuts)
    seps = [i for i in (txt.find(c, d0 + 1, r) for c in (":", ";", "**", "\u2014", "\u2013"))
            if i > d0]
    k = min(seps) if seps else r
    # Suite : le § précédent finit en pleine phrase, ET la tête n'a pas de séparateur avant son
    # renvoi ou reprend en minuscule après lui (`**Chambre des députés,** demandant…, p. 9`).
    # Les deux à la fois : un titre `COMMISSIONS` sans point précède de vraies têtes.
    apres = txt[k:r].lstrip(" :;*_\u2014\u2013")[:1]
    if re.search(r"[a-zà-ÿ,(\-]$", re.sub(r"[*_\s]+$", "", prec)) \
            and (not seps or apres.islower()):
        return "suite", r
    while k > d0 and txt[k - 1] in " ,;(*":
        k -= 1
    return ("coupe", k) if txt[d0:k].strip(" *_") else None

FICHIER_CADRATIN = "vedettes_cadratin.csv"


def charger_folios_cadratin(chemin: str = FICHIER_CADRATIN) -> dict[tuple[str, str], set[str]]:
    """→ les `(section_id, folio)` où la vedette **s'arrête au premier cadratin**, chacun avec
    l'ensemble (souvent vide) des têtes qui, sur ce folio, **gardent** leur cadratin.

    ⚠️ **6ᵉ rendu du débordement de gras**, et le plus destructeur : sur ces pages l'OCR met le
    **paragraphe ENTIER** en gras, item compris — `**Lundis de Pâques … — Voy. Loi n° 9.**`. La
    vedette courant jusqu'à la fin du gras (§9.14), elle avale toute l'entrée : sur les 799
    entrées visées, **623 n'ont AUCUN item** et les renvois de la queue ne sont rattachés à
    rien — **2 330 PAG/DOC muets**, invisibles à I3 (« renvoi hors plage ») comme à I5
    (« entrée sans aucun renvoi »), puisque l'entrée en a d'autres par ailleurs.

    ⚠️ **Le cadratin est le délimiteur d'item** (§5.3) : une vedette n'en contient jamais. La
    règle serait donc vraie PARTOUT — le motif vise 1 453 entrées dans 44 sections. Elle n'est
    appliquée qu'aux **folios portant un signalement**, conformément à la règle « on ne corrige
    que les folios signalés » : globale, elle réécrirait des pages relues que personne n'a
    rouvertes. Les entrées restantes sont un **signalement**, pas un chantier — cf. §12.

    ⚠️ **Colonne `exceptions`** (têtes séparées par `|`, texte AVANT le cadratin) : un folio
    n'est pas toujours homogène. `**Nantes (Ville de) (Frais…). — Surtaxe sur l'alcool.**` est
    une vedette COMPOSÉE de l'imprimé (le cadratin y sépare deux volets d'une même rubrique),
    et elle voisine avec de vrais `X. — V. Y` dont la queue est un renvoi. Le discriminant est
    **sémantique** — `V.`/`Voy.` = renvoi, donc item ; un sous-titre = vedette — donc il ne se
    calcule pas : il se déclare, entrée par entrée, comme tout verdict humain de ce chantier.
    Colonne absente ou vide ⇒ le folio entier est coupé, comportement d'origine.
    """
    p = Path(chemin)
    if not p.exists():
        return {}
    out: dict[tuple[str, str], set[str]] = {}
    with p.open(encoding="utf-8") as f:
        for r in csv.DictReader(f):
            if not (r.get("section_id") and r.get("folio")):
                continue
            out[(r["section_id"], r["folio"])] = {
                x.strip() for x in (r.get("exceptions") or "").split("|") if x.strip()}
    return out


class Ruban:
    """Texte d'un nœud recousu depuis plusieurs paragraphes, parfois de plusieurs PAGES.

    ⚠️ 70 % des pages commencent par la continuation de l'entrée de la page précédente : une
    entrée n'est PAS incluse dans une page. Le ruban porte donc la correspondance
    `offset dans le nœud → (folio, offset dans la page)`, seule coordonnée stable — c'est elle
    qui reste valide quand le squelette est rebâti (§9.13).
    """

    def __init__(self, textes: dict[str, str]) -> None:
        self.textes = textes
        self.texte = ""
        # (début ruban, fin ruban, folio, début page, fin page)
        self.frag: list[tuple[int, int, str, int, int]] = []

    def ajouter(self, folio: str, deb: int, fin: int, coupe: bool = False) -> int:
        """⚠️ Deux § consécutifs d'une même page sont recousus par le texte RÉEL du disque
        (séparateur compris), pas par un `\\n` de convention : sinon un item à cheval sur la
        coupure ne retomberait plus au caractère (mesuré : 1 248 items sur 19 570).

        `coupe` (tables matières) : ouvre un NOUVEAU fragment même sur la même page — sans quoi
        le recollage « depuis la fin du fragment précédent » réinjecterait le texte sauté
        (la tête `Chambre.` qu'on vient justement d'ôter du corps). → offset ruban du début."""
        if not coupe and self.frag and self.frag[-1][2] == folio and deb >= self.frag[-1][4]:
            d0, f0, fo, dp, fp = self.frag[-1]
            ajout = self.textes[folio][fp:fin]
            self.texte += ajout
            self.frag[-1] = (d0, f0 + len(ajout), fo, dp, fin)
            return f0 + (deb - fp)
        if self.texte:
            self.texte += "\n\n"
        d = len(self.texte)
        t = self.textes[folio][deb:fin]
        self.texte += t
        self.frag.append((d, d + len(t), folio, deb, fin))
        return d

    def vers_ruban(self, folio: str, pos_page: int) -> int | None:
        for d, _, fo, dp, fp in self.frag:
            if fo == folio and dp <= pos_page < fp:
                return d + (pos_page - dp)
        return None

    def empans(self, a: int, b: int) -> list[dict]:
        out = []
        for d, f, folio, dp, _ in self.frag:
            if a < f and b > d:
                out.append({"folio": folio,
                            "debut_page": dp + max(a, d) - d,
                            "fin_page": dp + min(b, f) - d})
        return out or [{"folio": self.frag[-1][2], "debut_page": self.frag[-1][4],
                        "fin_page": self.frag[-1][4]}]


def coordonnees(ruban: Ruban, a: int, b: int) -> dict:
    """`folio`/`debut_page`/`fin_page` = le PREMIER empan (le cas courant, 93,6 %).

    ⚠️ `empans` n'apparaît que si le nœud traverse une page : une entrée n'est pas incluse dans
    une page (70 % des pages s'ouvrent sur une continuation). Un consommateur qui ignore
    `empans` lit alors un fragment tronqué, jamais un fragment faux.
    """
    sp = ruban.empans(a, b)
    d = dict(sp[0])
    if len(sp) > 1:
        d["empans"] = sp
    return d


# ── Découpe interne d'un nœud ─────────────────────────────────────────────────────────────────
def couper_unites(texte: str, base: int) -> list[tuple[int, int]]:
    """`;` → unités. Respecte la profondeur de parenthèses, bornée à 3 : 98 § du corpus ont des
    parenthèses déséquilibrées et feraient sinon dériver la profondeur jusqu'à la fin du nœud."""
    out, prof, deb = [], 0, 0
    for i, c in enumerate(texte):
        if c == "(":
            prof = min(prof + 1, 3)
        elif c == ")":
            prof = max(0, prof - 1)
        elif c == ";" and prof == 0:
            out.append((base + deb, base + i + 1))
            deb = i + 1
    if deb < len(texte):
        out.append((base + deb, base + len(texte)))
    return [(a, b) for a, b in out if texte[a - base:b - base].strip()]


def couper_segments(texte: str, base: int, initiales: bool = False) -> list[tuple[int, int]]:
    """`.` → segments, en sautant les abréviations.

    `initiales` (tables matières) : pas de coupe après une INITIALE de prénom — `M. André-J.-L.
    Breton` était coupé en trois (signalé par Mathieu, 2026-09-29). Réservé aux matières : le
    chantier noms est relu et gelé, ses segments ne bougent plus."""
    out, deb = [], 0
    for m in re.finditer(r"\.(?=\s|$)", texte):
        i = m.start()
        if initiales and re.search(r"(?:^|[\s.\-])[A-ZÀ-Ý]$", texte[max(0, i - 2):i]):
            continue
        w = RE_MOT_AVANT_POINT.search(texte[max(0, i - 18):i + 1])
        if w and w.group(1) in ABBREV:
            continue
        suite = texte[i + 1:i + 4].lstrip()
        if suite and not (suite[0].isupper() or suite[0] in "—=*#"):
            continue
        out.append((base + deb, base + i + 1))
        deb = i + 1
    if deb < len(texte):
        out.append((base + deb, base + len(texte)))
    return [(a, b) for a, b in out if texte[a - base:b - base].strip()]


def couper_items(texte: str, base: int, cuts_sup: tuple = (),
                 parentheses: bool = False) -> list[tuple[int, int]]:
    """`—` → items. ⚠️ `=` n'ouvre PAS d'item : c'est un OPÉRATEUR d'ellipse, toujours collé à
    un délimiteur (`— =` 5876 · `; =` 2201 · `. =` 451 · nu 14). En faire un étage créerait des
    niveaux fantômes ; il est porté par le booléen `ellipse` + `tete_heritee`.

    `cuts_sup` = coupures supplémentaires (offsets ruban) — seules les étiquettes numérotées
    en usent (`chaine_numerotee`) : sans elles le `2.` d'un `\\n\\n2. — Sur …` reste collé à la
    FIN de l'item précédent, où il est lu comme un numéro de page."""
    cuts = [m.start() for m in re.finditer("—", texte)]
    if parentheses:
        # Tables matières (décision Mathieu 2026-09-29) : jamais de coupe DANS une parenthèse
        # fermée dans le même § — `(Doc. parl. n° 120. — 12ᵉ législ.)` donnait un item
        # `— 12ᵉ législ.).` et laissait le document sans sa législature (146 cas, 1919).
        def dedans(c: int) -> bool:
            d = texte.rfind("\n\n", 0, c) + 1
            f = texte.find("\n\n", c)
            f = len(texte) if f < 0 else f
            if texte.rfind("(", d, c) <= texte.rfind(")", d, c):
                return False                      # aucune parenthèse ouverte avant la coupe
            ferme = texte.find(")", c, min(f, c + 150))
            rouvre = texte.find("(", c, f)
            return ferme >= 0 and (rouvre < 0 or ferme < rouvre)
        cuts = [c for c in cuts if not dedans(c)]
    cuts += [c - base for c in cuts_sup]
    bornes = [0] + sorted(cuts) + [len(texte)]
    return [(base + a, base + b) for a, b in zip(bornes[:-1], bornes[1:])
            if texte[a:b].strip()]


RE_ART_SEUL = re.compile(r"[\s—–*_]*Art(?:icle)?s?\.?\s*(?:\d|1<sup>|premier|unique|[IVXL]+\b)")
RE_ACTE_RENVOI = re.compile(r"\b[pP]\.\s*\d|\bpages?\s+\d|Doc(?:ument)?\.?\s|n°\s*\d")
RE_TITRE_LOI = re.compile(r"[\s—–*_]*TITRE\s+[IVXL]+\b")


def recoller_articles(texte: str, bornes: list[tuple[int, int]], cnt: Counter) -> list:
    """Tables matières (décision Mathieu 2026-09-29) : `— Art. 2. — Adoption, p. 397.` —
    l'article est l'OBJET de l'acte qui le suit, le cadratin l'en détachait en un item sans renvoi
    (704 cas sur 779). On recolle au suivant quand il est dans le même §, porte un renvoi et
    n'ouvre pas lui-même sur un `Art.` — ce qui laisse intacts les SOMMAIRES de loi de finances
    (`Art. 11. Emission… — Art. 12. Réparation…`, aucune page)."""
    out, i = [], 0
    while i < len(bornes):
        a, b = bornes[i]
        if i + 1 < len(bornes):
            a2, b2 = bornes[i + 1]
            t, t2 = texte[a:b], texte[a2:b2]
            # ⚠️ Pas même un simple saut de ligne entre les deux : il annonce une tête
            # d'assemblée (`Art. 42. — …  ⏎ Chambre. — Adoption`), qu'il ne faut pas avaler.
            if RE_ART_SEUL.match(t) and not RE_ACTE_RENVOI.search(t) and "\n" not in texte[a:a2] \
                    and RE_ACTE_RENVOI.search(t2) and not RE_ART_SEUL.match(t2):
                out.append((a, b2))
                cnt["articles_recolles"] += 1
                i += 2
                continue
            # ⚠️ Même chose pour un TITRE de loi en ligne (`— TITRE V (nouveau). — REVENUS DES
            # CRÉANCES, DÉPÔTS ET CAUTIONNEMENTS.`, 1917 f0148, f0158 ; 9 cas) : son intitulé en
            # capitales n'est pas un acte. Un seul item, pas une sous-entrée (décision Mathieu
            # 2026-10-12 : les titres sont en ligne dans les actes de chaque assemblée).
            mot = re.match(r"[\s—–*_]*([^\W\d_]+)", t2)
            if RE_TITRE_LOI.match(t) and not RE_ACTE_RENVOI.search(t) \
                    and "\n" not in texte[a:a2] and mot and mot.group(1).isupper() \
                    and len(mot.group(1)) >= 3:
                out.append((a, b2))
                cnt["titres_loi_recolles"] += 1
                i += 2
                continue
        out.append((a, b))
        i += 1
    return out


# ⚠️ Étiquette de sous-entrée NUMÉROTÉE : `\n\n2. — Sur …`, ou `— 1. — Sur …` en ligne dans le
# § de la vedette (la 1ʳᵉ y vit toujours, comme les libellés en ligne du §9.28).
RE_NUM_LABEL = re.compile(r"(?:\A[ \t]*(—)[ \t]*|\n\n[ \t]*)(\d{1,3})[ \t]*\.[ \t]*(?=—)")


def chaine_numerotee(corps: str, base: int, matieres: bool = False) -> dict[int, int]:
    """→ `{offset ruban du début de l'item étiquette : numéro}`, vide si le motif n'est pas une
    vraie numérotation.

    Les rubriques `Interpellations.` / `Questions.` / `Questions orales.` numérotent leurs
    sous-entrées `1.`, `2.`, `3.`… Le motif de surface est ambigu : un paragraphe peut aussi
    s'ouvrir sur le **numéro de page** qui terminait la phrase précédente (`827. — Parle dans la
    discussion…`). **C'est la SUITE qui tranche**, pas le candidat isolé — même leçon que la
    répétition des libellés en ligne (§9.26).

    Règle mesurée sur les 2 094 candidats du corpus : chaîne **croissante**, **démarrant à 1 ou
    2** (la 1ʳᵉ étiquette est souvent absorbée par le gras de la vedette), **≥ 3 membres** →
    **40 entrées, 1 568 sous-entrées**, toutes sous une vedette MAT de rubrique numérotée, 0 faux
    positif à l'œil. Les 73 candidats rejetés sont des numéros de page sous une vedette PER.
    ⚠️ La variante « ≥3 pas de +1 strict, n'importe où » a été **essayée et écartée** : elle
    gagne 2 entrées (`Armée.` 7-8-9) et en fabrique une fausse — trois pages consécutives citées
    par un député (`Boisneuf` 73-74-75) sont indiscernables d'une numérotation.
    """
    cands = []
    for m in RE_NUM_LABEL.finditer(corps):
        cands.append((base + (m.start(1) if m.group(1) else m.start(2)), int(m.group(2))))
    if matieres:
        return _chaine_longue(cands)
    chaine: list[tuple[int, int]] = []
    for pos, n in cands:
        if not chaine:
            if n <= 2:
                chaine = [(pos, n)]
        elif n > chaine[-1][1]:
            chaine.append((pos, n))
    return dict(chaine) if len(chaine) >= 3 else {}


def _chaine_longue(cands: list[tuple[int, int]]) -> dict[int, int]:
    """Tables matières : la PLUS LONGUE suite croissante démarrant à 1 ou 2, + numéros mal lus.

    ⚠️ La suite gloutonne de `chaine_numerotee` se laisse capturer par un numéro mal lu : 1929
    `Interpellations (Chambre).` (f0243) imprime 16, 17, 18, 19, 20… que l'OCR rend 16, 47, 48, 49,
    20… — la glouton prenait 47-49 et sautait 20 à 49, collés en fin d'item avec un faux `PAG`
    (signalé par Mathieu le 2026-10-06). La plus longue suite les reprend ; puis un candidat écarté
    qui, à UN chiffre près, vaut exactement « précédent + 1 » et reste sous le suivant est rendu à
    la suite AVEC le numéro corrigé (47 → 17). Sans la correction, il resterait collé à l'item.
    """
    n = len(cands)
    long_, prec = [0] * n, [-1] * n
    for i, (_, v) in enumerate(cands):
        if v <= 2:
            long_[i] = 1
        for j in range(i):
            if long_[j] and cands[j][1] < v and long_[j] + 1 > long_[i]:
                long_[i], prec[i] = long_[j] + 1, j
    if not n or max(long_) < 3:
        return {}
    i = max(range(n), key=lambda k: (long_[k], -k))
    garde = []
    while i >= 0:
        garde.append(i)
        i = prec[i]
    garde.reverse()
    pris = set(garde)
    chaine = [cands[k] for k in garde]
    out: list[tuple[int, int]] = []
    rang = {k: r for r, k in enumerate(garde)}
    # ⚠️ Le PREMIER chiffre mal lu sur toute une SÉRIE : passé 100, l'OCR rend parfois `110, 111…`
    # en `410, 411…` jusqu'au bout de la rubrique (5 sections, `Interpellations (Chambre).`, toujours
    # au changement de page ; 1923 f0213 signalé par Mathieu le 2026-11-01). La suite reste croissante,
    # donc la plus longue la garde telle quelle. Un saut que répare le seul 1ᵉʳ chiffre en tombant à
    # 3 près de « précédent + 1 » décale toute la série consécutive qui suit (`108, 109.` groupés
    # précèdent `410` en 1924).
    decal, brut_prec = 0, None
    for k, (pos, v) in enumerate(cands):
        if k in pris:
            if decal and brut_prec is not None and v == brut_prec + 1:
                brut_prec = v
                out.append((pos, v - decal))
                continue
            decal, brut_prec = 0, v
            if out and v != out[-1][1] + 1:
                p, s_v = out[-1][1], str(v)
                for c in "123456789":
                    w = int(c + s_v[1:])
                    if len(s_v) > 1 and c != s_v[0] and p < w <= p + 3:
                        decal = v - w
                        break
            out.append((pos, v - decal))
            continue
        if not out:
            continue
        attendu = out[-1][1] + 1
        suivant = next((chaine[rang[x]][1] for x in garde if x > k), None)
        s_v, s_a = str(v), str(attendu)
        # `<= 1` : un numéro JUSTE peut tomber hors de la plus longue suite quand la série d'avant
        # avait son 1ᵉʳ chiffre mal lu (1927 : `409…462` puis `163…174` lus justes la page d'après).
        if len(s_v) == len(s_a) and sum(a != b for a, b in zip(s_v, s_a)) <= 1 \
                and (suivant is None or attendu < suivant):
            out.append((pos, attendu))
    return dict(out)


def extraire_sous_entrees_numerotees(items: list[dict]) -> tuple[list[dict], list[dict]]:
    """Sort les sous-entrées NUMÉROTÉES du flux d'items (`— 1. — Sur les motifs …`).

    ⚠️ Les refs de l'item-étiquette sont **abandonnées avec lui** : `2` n'est pas un renvoi de
    page, et le reporter comme tel est précisément ce qu'il fallait faire cesser.
    """
    marques = [(i, it["numero"]) for i, it in enumerate(items) if it.get("numero")]
    if not marques:
        return items, []
    sous, bornes = [], [i for i, _ in marques] + [len(items)]
    for (i, n), fin in zip(marques, bornes[1:]):
        sous.append({"label": f"{n}.", "numero": n, "rendu": "numerotee", "assemblee": False,
                     "inline": True, "folio": items[i]["folio"],
                     "debut_page": items[i]["debut_page"], "fin_page": items[i]["fin_page"],
                     "items": items[i + 1:fin], "paragraphes": []})
    return items[:marques[0][0]], sous


def extraire_sous_entrees_legislature(items: list[dict]) -> tuple[list[dict], list[dict]]:
    """Sort les divisions par LÉGISLATURE du flux d'items (`— 15ᵉ législature. — Donne …`).

    Structure identique aux numérotées : l'item-étiquette disparaît et emporte les items qui le
    suivent jusqu'à l'étiquette d'après. Ce qui précède la première reste sur l'entrée.

    ⚠️ Actif **seulement** sur les sections listées dans `divisions_legislature.csv` — la
    reconnaissance est lexicale, donc sans garde-fou mesurable ailleurs (cf.
    `charger_sections_legislature`).
    """
    marques = [(i, m.group(1).strip()) for i, it in enumerate(items)
               if (m := RE_LEG_LABEL.match(it["texte"]))]
    if not marques:
        return items, []
    sous, bornes = [], [i for i, _ in marques] + [len(items)]
    for (i, label), fin in zip(marques, bornes[1:]):
        sous.append({"label": label, "rendu": "legislature", "assemblee": False, "inline": True,
                     "folio": items[i]["folio"], "debut_page": items[i]["debut_page"],
                     "fin_page": items[i]["fin_page"], "items": items[i + 1:fin],
                     "paragraphes": []})
    return items[:marques[0][0]], sous


def extraire_qualification(items: list[dict], vedette: str) -> tuple[list[dict], dict | None]:
    """Sort la ZONE DE QUALIFICATION — ce qui suit la vedette AVANT le premier cadratin.

    `**Bernard (commandant)**, commissaire du Gouvernement. — Parle : …` : la fonction n'est pas
    un acte, c'est une apposition au nom. Elle devenait pourtant l'item n° 0, avant même le
    premier `—`.
    ⚠️ **Mais « tout ce qui précède le premier cadratin » serait FAUX** : sur les 3 173 entrées
    concernées, **21,7 % sont de vrais actes** sans tiret d'ouverture (`Armée. ▸ Suite de la
    discussion du projet de loi…, 1946`). Le discriminant mesuré est double — la zone est une
    qualification si elle est **grammaticalement collée** (elle s'ouvre par `,;(*`, ou la vedette
    finit par une virgule) **ET** qu'elle ne porte **aucun renvoi** : 78,3 % des cas. Un renvoi
    signe un acte (`, est nommé commissaire du Gouvernement, 737` en est un, pas une qualité).
    """
    if not items:
        return items, None
    it = items[0]
    t = it["texte"].strip()
    if t.startswith("—"):
        return items, None
    if it["refs"] or any(sg["refs"] for sg in it["segments"]):
        return items, None
    if t[:1] in ",;(*" or vedette.rstrip().endswith(","):
        return items[1:], it
    return items, None


RE_LIBELLE_ITAL = re.compile(r"^\s*[—\-]?\s*\*(?!\*)([^*\n]{2,46})\*\s*\.?\s*$")


# ⚠️ Marqueurs d'ACTE (mêmes que l'invariant I10) : sans eux, le motif attrape aussi des items
# dont le numéro n'a pas été capté (`— Rapp. au nom de la commission.`, `— Chap. 14.`).
RE_ACTE_LIB = re.compile(
    r"\b(adopt|adoption|rejet|dép|dépôt|rapp|amend|parle|retrait|chap|art\.|nommé|présente"
    r"|incident|propos|renvoi|discuss|lecture|urgence|ordre du jour|demande|suite de"
    r"|prise en considér|scrutin|vote|décès|[ée]lu|r[ée][ée]lu|interpell|question)", re.I)


def extraire_sous_entrees_inline(items: list[dict], textes: dict | None = None,
                                 entree: dict | None = None) -> tuple[list[dict], list[dict]]:
    """Sort les SOUS-ENTRÉES en ligne du flux d'items (motif « Crédits. — *Agriculture.* — … »).

    ⚠️ **Uniquement l'ITALIQUE, et c'est un choix mesuré.** Le libellé de sous-entrée en ligne se
    reconnaît à trois traits : court, aucun renvoi, suivi d'un item qui en porte. Ces trois-là
    sortent **16 301 candidats** dont un échantillon manuel montre qu'**environ un tiers** sont
    de vrais libellés — le reste est du contenu dont le numéro n'a pas été capté (`Demande
    l'urgence.`, `Son décès.`, `Rejet, même page.`) ou un renvoi `V. *X*`. Automatiser à 36 % de
    précision fabriquerait ~1 400 fausses sous-entrées : pire que de ne rien faire.
    Avec l'italique en plus, il en reste **469**, propres (`*Marine.*`, `*Justice.*`,
    `*Service pénitentiaire.*`). Le reste est laissé en items et se promeut **à la main** dans le
    viewer (op `sous_entree_item`).

    ⚠️ **SECOND critère, ajouté le 2026-08-13 : l'item OUVRE UN PARAGRAPHE.** C'est le
    discriminant que je déclarais introuvable — proposé par Mathieu (« court, en tête de
    paragraphe, entre deux cadratins »), puis mesuré sur les 4 438 candidats du corpus :

      en tête de §  754  → `Grande-Bretagne.` `Hollande.` (sous *Conventions commerciales*),
                           `Chaux et pierres calcaires.` (*Douanes.*), `Bernay à Corneilles.`
                           (*Chemins de fer.*), `Saint-Benoit.` (*Cantons et communes.*)
      en milieu    3 684  → `Elu sénateur.` `Réélu le 21 août.` `Préside la séance.`
                           `Obtient un congé le 23 juillet.` — des ACTES, donc des items

    La séparation est franche, et elle ne contredit pas le §9.19 (« nouveau § ⇒ sous-entrée »,
    réfuté) : ce n'est pas la rupture de paragraphe qui signe le libellé, c'est sa CONJONCTION
    avec « court, sans renvoi, suivi d'un item qui en porte ». Prise seule, chacune des deux
    conditions est du bruit ; ensemble elles sont fiables.
    """
    def ouvre_paragraphe(it: dict) -> bool:
        t = (textes or {}).get(it.get("folio") or "")
        d = it.get("debut_page")
        if not t or d is None:
            return False
        return d == 0 or not t[:d].strip() or t[:d].rstrip(" \t").endswith("\n\n")

    def dans_para_vedette(it: dict) -> bool:
        """⚠️ **La PREMIÈRE sous-entrée vit dans le § de la vedette** (§9.5bis) —
        `**Crédits.** — V. *Maroc*. — Affaires étrangères. — Dép. …` : elle n'ouvre donc aucun
        paragraphe et le critère positionnel la rate par construction. On l'accepte, mais
        **seulement sous une vedette MAT** : mesuré, ce même motif sort 3 158 candidats sous une
        vedette PER, et ce sont des ACTES (`Elu sénateur.`, `Réélu aux élect. gén.`,
        `Préside la séance.`) — une personne n'a pas de rubriques, elle a des actes. Sous MAT il
        en reste 232, propres (`Admission temporaire`, `Tutelle`, `Condamnation Durand`,
        `Ministère de l'Agriculture`).
        """
        if not entree or entree.get("type") != "MAT":
            return False
        t = (textes or {}).get(it.get("folio") or "")
        d, dv = it.get("debut_page"), entree.get("debut_page")
        if not t or d is None or dv is None or it.get("folio") != entree.get("folio"):
            return False
        return "\n\n" not in t[dv:d]

    marques = []
    for i, it in enumerate(items):
        if it["refs"] or any(s["refs"] for s in it["segments"]) or it["renvoi"]:
            continue
        # ⚠️ L'item suivant peut être COUPÉ PAR LA FIN DE PAGE, donc privé de son numéro :
        # exiger une référence ratait 16 libellés, tous vrais (`— Colonies.` en bas de f0146,
        # suivi de 435 caractères sans numéro). Un développement long vaut référence.
        suivant = (i + 1 < len(items)
                   and (items[i + 1]["refs"] or items[i + 1]["renvoi"]
                        or any(s["refs"] for s in items[i + 1]["segments"])
                        or len(items[i + 1]["texte"]) >= 80))
        if not suivant:
            continue
        m = RE_LIBELLE_ITAL.match(it["texte"])
        if m:
            marques.append((i, m.group(1).strip()))
            continue
        lab = re.sub(r"^\s*[—\-]\s*|\s*\.\s*$", "", it["texte"]).strip("* ")
        if (len(it["texte"]) <= 70 and not it.get("ellipse")
                and len(re.sub(r"[^A-Za-zÀ-ÿ]", "", lab)) >= 3   # écarte « 1. », « 9^e^ »
                and not RE_ACTE_LIB.search(it["texte"])
                and (ouvre_paragraphe(it) or dans_para_vedette(it))):
            marques.append((i, lab))
    if not marques:
        return items, []
    sous, bornes = [], [i for i, _ in marques] + [len(items)]
    for (i, label), fin in zip(marques, bornes[1:]):
        sous.append({"label": label, "rendu": "inline", "assemblee": False, "inline": True,
                     "folio": items[i]["folio"], "debut_page": items[i]["debut_page"],
                     "fin_page": items[i]["fin_page"], "items": items[i + 1:fin],
                     "paragraphes": []})
    return items[:marques[0][0]], sous


RE_PRED_DEUXPOINTS = re.compile(r"^([^:;.\n]{1,40}):")
RE_PRED_MOT = re.compile(r"^([A-Za-zÀ-ÿ][\w'’·-]*\.?)(?=\s|$)")


def predicat(texte: str) -> str | None:
    """Le PRÉDICAT d'un item : ce qu'un `=` ultérieur reprend, et rien de plus.

    ⚠️ Ce n'était d'abord « les 3 premiers mots » (formule de Mathieu) — trop long dès que le
    prédicat est court : `— Parle : fixation de la date…` puis `— = discuss. des interpell.…`
    donnait « Parle : **fixation** », alors que `fixation` est déjà l'OBJET du premier item et
    que le `=` lui en substitue un autre. Le partage s'arrête au prédicat.
    Mesuré sur 26 216 ellipses : **92,8 %** des items gouvernants portent un **deux-points**
    (`Parle : …`) — c'est lui la frontière. Sinon, le premier mot fait office de prédicat
    (`Dép.`, `Adopt.`, `Demande`). Et quand l'item gouvernant est lui-même un fragment sans
    prédicat (`(Affaires étrangères), p. 2400…`, 5,3 %), il n'y a **rien à hériter** → `None`,
    plutôt qu'un morceau de phrase pris au hasard.
    """
    corps = re.sub(r"^\s*[—\-]?\s*=?\s*", "", texte)
    m = RE_PRED_DEUXPOINTS.match(corps)
    if m:
        return m.group(1).strip() + " :"
    m = RE_PRED_MOT.match(corps)
    return m.group(1) if m else None


def tete_a_heriter(tete: str | None, texte: str) -> str | None:
    """Tête héritée, **amputée des mots que le `=` répète déjà**.

    ⚠️ Sans ce rognage, `— Parle : discuss. …` suivi de `— = discuss. des propos. …` se
    reconstruit en « Parle : discuss. **discuss.** des propos. » — le `=` ne remplace pas
    toujours *tout* le début de l'item gouvernant, il n'en élide que la partie absente.
    Mesuré : **41,4 % des 109 972 ellipses** répètent 1 à 3 mots de la tête captée.
    Si la répétition couvre toute la tête, il n'y a rien à hériter → `None`.
    """
    if not tete:
        return None
    th = tete.split()
    sm = re.sub(r"^\s*[—\-]?\s*=\s*", "", texte).split()
    for k in range(min(len(th), len(sm)), 0, -1):
        if [w.lower() for w in th[-k:]] == [w.lower() for w in sm[:k]]:
            th = th[:-k]
            break
    return " ".join(th) or None


def refs_de(entites: list[dict], ruban: Ruban, a: int, b: int) -> list[dict]:
    out = []
    for e in entites:
        if e["label"] not in ("PAG", "DOC"):
            continue
        p = e.get("_ruban")
        if p is None or not (a <= p < b):
            continue
        # ⚠️ Le numéro n'est PAS toujours nu dans l'empan du NER. Exiger `isdigit()` laissait
        # **21,1 % des renvois sans valeur** : `p. 3571` (22,6 % des manquants), `55 et 56`,
        # et `V. *Interpellations* : nos 98, 103, 133, 134` — un empan qui couvre TOUT le
        # renvoi et vaut donc plusieurs documents. On lit tous les entiers du texte.
        brut = e["text"].strip()
        m = RE_PLAGE.match(brut)
        nums = [int(x) for x in re.findall(r"\d{1,5}", brut)]
        ref = {"brut": e["text"],
               "valeur": int(m.group(1)) if m else (nums[0] if nums else None),
               "valeur_fin": int(m.group(2)) if m else None,
               "type": e["label"], "source": e.get("_source"),
               **coordonnees(ruban, p, p + (e["end"] - e["start"])),
               "seance": None}
        if not m and len(nums) > 1:
            ref["valeurs"] = nums          # un seul empan, plusieurs cibles
        if not nums:
            # 6 cas sur 566 126 : le NER a typé PAG/DOC un fragment sans aucun chiffre
            # (`député de la Savoie`). On le garde et on le DIT, on ne l'invente pas.
            ref["sans_numero"] = True
        out.append(ref)
    return sorted(out, key=lambda r: (r["folio"], r["debut_page"]))


def entites_de(entites: list[dict], labels: tuple, a: int, b: int) -> list[dict]:
    return [e for e in entites if e["label"] in labels
            and e.get("_ruban") is not None and a <= e["_ruban"] < b]


def mapper(ruban: Ruban, entites: list[dict], folio: str, deb: int, fin: int) -> list[dict]:
    """Entités d'UN fragment, projetées dans le ruban.

    ⚠️ Borner au fragment est indispensable : un nœud recoud plusieurs paragraphes d'une même
    page, et sans cette borne chaque ajout re-projetait toutes les entités de la page déjà
    placées — 1 263 086 refs au lieu de 563 861, soit un renvoi compté jusqu'à trois fois.
    """
    out = []
    for e in entites:
        if not (deb <= e["start"] < fin):
            continue
        c = dict(e)
        c["_ruban"] = ruban.vers_ruban(folio, e["start"])
        if c["_ruban"] is not None:
            out.append(c)
    return out


def construire_noeud(ruban: Ruban, entites: list[dict], debut: int,
                     leg: bool = False,
                     assemblees: list | None = None,
                     par_paragraphe: bool = False) -> tuple[list[dict], dict]:
    """→ (items, compteurs). `debut` = offset ruban où commence le corps du nœud.

    `leg` = la section divise ses entrées par législature (`divisions_legislature.csv`) : il faut
    alors couper aussi devant un `\\n\\nNᵉ législature.`, qui n'ouvre aucun cadratin.

    `assemblees` (tables matières seulement, sinon `None` et l'item reste inchangé) : liste
    `(offset ruban, "chambre"|"sénat")` des têtes d'assemblée ôtées du corps ; chaque item prend
    celle qui le précède — `None` s'il n'en a aucune (`Budget de 1926. — V. …`).
    """
    corps = ruban.texte[debut:]
    items, tete, cnt = [], None, Counter()
    legislatures: list[tuple[int, int, int]] = []
    num = chaine_numerotee(corps, debut, matieres=assemblees is not None)
    sup = set(num)
    if assemblees is not None:
        # ⚠️ Têtes d'assemblée après un SIMPLE saut de ligne, dans le paragraphe (7 953 sur 121
        # pages où Chandra a rendu des lignes et non des §) : coupure devant la tête, sinon
        # `*Sénat.*` reste collé à la fin de l'item précédent, qui passe pour sénatorial.
        for m in list(RE_ASS_LIGNE.finditer(corps)) + list(RE_ASS_LIGNE_SANS_TIRET.finditer(corps)):
            sup.add(debut + m.start())
            assemblees.append((debut + m.end(),
                               "sénat" if m.group(1).lower().startswith("s") else "chambre",
                               m.group(2)))
        assemblees.sort()
        # Repère de LÉGISLATURE en ligne (décision Mathieu 2026-09-29) : `… (Doc. parl. n° 5783).
        # — 14ᵉ législature. — Nouvelle transmission…, p. 1913 (Doc. parl. n° 72).` Années
        # électorales seulement (1914, 1919, 1928, 1932, 1936 : 225 repères) ; ce qui le SUIT dans
        # son § appartient à la nouvelle législature — les numéros de document y repartent de 1
        # (183 cas sur 185). → attribut `legislature` des items suivants, jusqu'à la fin du §.
        # Hors parenthèse seulement : `(Doc. parl. n° 120. — 12ᵉ législ.)` qualifie un document.
        for m in RE_LEG_REPERE.finditer(corps):
            d = corps.rfind("\n\n", 0, m.start()) + 1
            if corps.rfind("(", d, m.start()) > corps.rfind(")", d, m.start()):
                continue
            f = corps.find("\n\n", m.end())
            legislatures.append((debut + m.start(), debut + (len(corps) if f < 0 else f),
                                 int(m.group(1))))
        # ⚠️ Un § qui n'est qu'une liste de RENVOIS se termine à sa fin : le § suivant, même
        # sans cadratin, ouvre un autre item (`— V. Crédits (Finances). — Liqueurs.**` puis
        # `Dépôt d'un projet de loi…, p. 10` : un seul item, renvoi ET acte — signalé par
        # Mathieu le 2026-09-29). Le § doit être complet (point final), sinon on couperait une
        # cible à cheval sur deux lignes.
        for m in re.finditer(r"\n\n", corps):
            d = corps.rfind("\n\n", 0, m.start())
            para = corps[d + 2 if d >= 0 else 0:m.start()]
            if re.match(r"[\s*_]*[—–]\s*\*?\s*(?:V|Voy)\.\s", para) \
                    and not RE_ACTE_PAGE.search(para) \
                    and re.search(r"\.[*_\s]*$", para) and corps[m.end():].strip():
                sup.add(debut + m.end())
    if leg:
        sup |= {debut + m.end() for m in RE_LEG_CUT.finditer(corps)}
    if par_paragraphe:
        # Vérification de pouvoirs, régime B : UN item par circonscription (son § entier),
        # sinon `Belley.` et ses deux actes deviendraient trois items sans lien.
        coupes = [0] + [m.end() for m in re.finditer(r"\n\n", corps)] + [len(corps)]
        bornes_items = [(debut + x, debut + y) for x, y in zip(coupes, coupes[1:])
                        if corps[x:y].strip()]
    else:
        bornes_items = couper_items(corps, debut, tuple(sorted(sup)),
                                    parentheses=assemblees is not None)
        if assemblees is not None:
            bornes_items = recoller_articles(ruban.texte, bornes_items, cnt)
    for a, b in bornes_items:
        brut = ruban.texte[a:b]
        if assemblees is not None and RE_TETE_SEULE.fullmatch(brut):
            continue          # la tête elle-même : portée par l'attribut, pas un item
        # ⚠️ …y compris après un cadratin : `TARASCON. — *Chambre.* — Dépôt du projet de loi,
        # p. 24.` donnait un item `— *Chambre.*` (683, surtout 1914-1918 et 1938-1939) et ses
        # actes restaient sans assemblée. La tête devient l'attribut des items qui la suivent.
        # ⚠️ Et une LETTRE de section en clair (`C` seul entre deux §, 46 cas) n'est pas un item :
        # elle devenait même un maillon de renvoi, de cible `C`.
        if assemblees is not None and re.fullmatch(r"[\s*_#]*[A-Z]{1,2}\.?[\s*_#]*", brut):
            cnt["lettres_en_item"] += 1
            continue
        if legislatures and RE_LEG_SEUL.fullmatch(brut):
            cnt["reperes_legislature"] += 1
            continue
        m_seule = RE_TETE_TIRET.fullmatch(brut) if assemblees is not None else None
        if m_seule:
            assemblees.append((a, "sénat" if m_seule.group(1).lower().startswith("s")
                               else "chambre", m_seule.group(2)))
            assemblees.sort()
            cnt["tetes_assemblee_item"] += 1
            continue
        ellipse = bool(RE_ELLIPSE.match(brut))
        if ellipse:
            # ⚠️ Un item `=` peut porter SON PROPRE prédicat (`— = Parle : fixat. de la
            # discussion…`) : il n'élide alors rien, et c'est LUI qui gouverne les `=` suivants.
            # Sans ça, la chaîne restait accrochée au dernier item sans `=` et les items
            # suivants héritaient d'un prédicat périmé (`Demande` au lieu de `Parle :`).
            propre = predicat(re.sub(r"^\s*[—\-]?\s*=\s*", "", brut))
            if propre and propre.endswith(":"):
                tete, heritee = propre, None
            else:
                heritee = tete_a_heriter(tete, brut)
            sans_gouvernant = tete is None
        else:
            heritee, sans_gouvernant = None, False
            tete = predicat(brut) or tete
        # ⚠️ L'ellipse `=` vit à TROIS niveaux, pas seulement en tête d'item : `— =` 5876 ·
        # `; =` 2201 · `. =` 451 (§9.5bis). Ne la détecter qu'en tête d'item perd 31 % des `=`,
        # donc 31 % des prédicats hérités — or c'est tout l'intérêt de l'opérateur.
        # La tête à hériter est celle de l'item GOUVERNANT (« Parle : … », puis `; = …`).
        tete_item = heritee if ellipse else predicat(brut)
        segs = []
        for sa, sb in couper_segments(brut, a, initiales=assemblees is not None):
            st = ruban.texte[sa:sb]
            unites = []
            for ua, ub in couper_unites(st, sa):
                ut = ruban.texte[ua:ub]
                eu = bool(RE_ELLIPSE.match(ut))
                unites.append({"texte": ut.strip(), **coordonnees(ruban, ua, ub),
                               "ellipse": eu,
                               "tete_heritee": tete_a_heriter(tete_item, ut) if eu else None,
                               "refs": refs_de(entites, ruban, ua, ub)})
            es = bool(RE_ELLIPSE.match(st))
            segs.append({
                "texte": st.strip(), **coordonnees(ruban, sa, sb),
                "ellipse": es, "tete_heritee": tete_a_heriter(tete_item, st) if es else None,
                "refs": refs_de(entites, ruban, sa, sb),
                "unites": unites if len(unites) > 1 else [],
            })
        # On n'expose un étage QUE s'il subdivise réellement. ⚠️ Un item d'un seul segment mais
        # de plusieurs unités doit quand même les porter : les replier faisait disparaître les
        # unités de tout item d'une seule phrase — le cas le plus courant.
        if len(segs) == 1 and not segs[0]["unites"]:
            segs = []
        renvoi = RE_RENVOI.search(brut)
        cibles = [c.group(1).strip(" .") for c in RE_CIBLE_RENVOI.finditer(brut[renvoi.end():])] \
            if renvoi else []
        it = {
            "texte": brut.strip(), **coordonnees(ruban, a, b),
            "ellipse": ellipse, "tete_heritee": heritee,
            "sans_gouvernant": sans_gouvernant,
            "renvoi": bool(renvoi), "cibles_renvoi": cibles,
            "refs": refs_de(entites, ruban, a, b),
            "personnes": [{"texte": e["text"], "source": e.get("_source"),
                           **coordonnees(ruban, e["_ruban"], e["_ruban"] + e["end"] - e["start"])}
                          for e in entites_de(entites, ("PER",), a, b)],
            "fonctions": [{"texte": e["text"], "source": e.get("_source"),
                           **coordonnees(ruban, e["_ruban"], e["_ruban"] + e["end"] - e["start"])}
                          for e in entites_de(entites, ("FCT",), a, b)],
            "segments": segs,
        }
        if a in num:
            it["numero"] = num[a]
        if assemblees is not None:
            it["legislature"] = next((n for d, f, n in reversed(legislatures) if d <= a < f), None)
            m_ass = next((x for x in reversed(assemblees) if x[0] <= a), None)
            it["assemblee"] = m_ass[1] if m_ass else None
            if m_ass and m_ass[2]:
                it["assemblee_precision"] = m_ass[2].strip()
        items.append(it)
        cnt["items"] += 1
        cnt["ellipses"] += ellipse
        cnt["ellipses_orphelines"] += sans_gouvernant
        cnt["segments"] += len(segs)
        cnt["unites"] += sum(len(s["unites"]) for s in segs)
        cnt["ellipses"] += sum(u["ellipse"] for s in segs for u in s["unites"])
        cnt["ellipses"] += sum(s["ellipse"] for s in segs)
        cnt["ellipses_sans_tete"] += sum(
            1 for s in segs for u in [s] + s["unites"] if u["ellipse"] and not u["tete_heritee"])
        cnt["refs"] += len(it["refs"])
    return items, cnt


# ── Tables « matières/sujets » ───────────────────────────────────────────────────
# Un niveau de plus que chez les noms : matière → SOUS-RUBRIQUE → `Chambre.`/`Sénat.` → items.
# La tête d'assemblée devient un attribut de l'item (décision Mathieu 2026-09-21) ; la sous-entrée
# est libérée pour la sous-rubrique. Actif seulement quand `type_table` commence par « matières ».
RE_SR_ART = re.compile(r"^[\s*_#]*(?:Art(?:icle)?s?|Chap(?:itre)?|Titre|Section)\.?\s*"
                       r"(?:\d|[IVXLC]+\b|unique|premier)")
RE_ART_LISTE = re.compile(r"[\s*_#]*Art(?:icle)?s?\.?\s*\d+(?:er|<sup>er</sup>)?(?:\s*(?:bis|ter))?"
                          r"(?:\s*(?:,|et|à)\s*\d+(?:\s*(?:bis|ter))?)+[\s*_]*\.?")
# ⚠️ Sauf `— *V. Budget de 1918.*` : un RENVOI en italique, pas un titre (3 signalés, 2026-09-29).
RE_SR_TIRET_ITAL = re.compile(r"^\s*[—–]\s*\*(?!\*)(?!\s*(?:V|Voy)\.\s)")
RE_SR_ETOILE = re.compile(r"^\\\*")  # `\*` en tête de § (109 § sur 16 pages)
RE_NUM_TETE = re.compile(r"[\s*_]*[Nn](?:°s?|os?|<sup>os?</sup>)\.?\s*\d")
RE_SR_TIRET_ITAL_NUM = re.compile(r"^\s*[—–]\s*\*[^*\n]{2,80}\*[^—\n]{0,25}?"
                                  r"[Nn](?:°s?|os?|<sup>os?</sup>)\.?\s*\d")
RE_ASS_EN_LIGNE = re.compile(r"\n[ \t]*[*_]{0,2}\s*(?:(?:Chambre|S[ée]nat)\b|Chambres(?=[\s*_.]*[—–-]))")
RE_ASS_LIGNE = re.compile(r"(?<!\n)\n(?!\n)[ \t]*[*_]{0,2}\s*(Chambres?|S[ée]nat)\s*[*_]{0,2}\s*"
                          r"(?:\(((?:art|article)[^)]*)\))?\s*\.?[*_]{0,2}"
                          r"\s*\.?[*_]{0,2}[ \t]*(?=[—–-])")
# …et SANS cadratin derrière la tête, point obligatoire (`  \n*Senat.* Dépôt du projet de loi`,
# 1913 f0146 rendue en lignes) : la tête restait collée à l'acte de l'autre assemblée.
RE_ASS_LIGNE_SANS_TIRET = re.compile(r"(?<!\n)\n(?!\n)[ \t]*[*_]{0,2}\s*(Chambres?|S[ée]nat)"
                                     r"[*_]{0,2}\.[*_]{0,2}[ \t]+()(?=[A-ZÉ][a-zé])")
RE_LEG_REPERE = re.compile(r"[—–]\s*(\d{1,2})\s*(?:<sup>)?\s*(?:e|ᵉ|°)\s*(?:</sup>)?\s*"
                           r"législ(?:ature|\.)?")
RE_LEG_SEUL = re.compile(r"\s*" + RE_LEG_REPERE.pattern + r"[\s.:*_]*")
RE_TETE_TIRET = re.compile(r"[\s—–*_]*(Chambres?|S[ée]nat)\s*(?:\(((?:art|article)[^)]*)\))?"
                           r"[\s*_.]*", re.I)
RE_TETE_SEULE = re.compile(r"[\s*_]*(?:Chambres?|S[ée]nat)\s*\.?[\s*_.]*")
# ⚠️ `Chambres.` = faute d'OCR pour `Chambre.` (6 têtes, 1921-1934 ; signalé 1929 f0214) : lue
# comme une entrée, elle emportait son item hors de sa rubrique.
# `Chambre (art. 24). —` : 659 têtes dans les lois de finances — la parenthèse est la PRÉCISION
# (l'article dans le texte de cette assemblée), gardée dans `assemblee_precision`.
RE_SENAT_RENVOI = re.compile(r"[*_#\s]*(S[ée]nat)\.?[*_]*\s*[—–]\s*\*?\s*(?:V|Voy)\.")
RE_RUBRIQUE_NUM = re.compile(r"(?:Interpellations|Questions(?: orales| écrites)?) \((?:Chambre|S[ée]nat)\)\.")
RE_TETE_ASS = re.compile(r"^[\s*_#]*(Chambres?|S[ée]nat)\s*[*_]*\s*(?:\(((?:art|article)[^)]*)\))?"
                         r"\s*[.*_]*\s*[.—–-]", re.I)


# ── « Vérification de pouvoirs » : matière → [division] → DÉPARTEMENT → items ────────────────────
# Deux régimes : (A) un § par département, tête italique ou grasse suivie de ses actes
# (`*Ain.* — Rapport de M. X; admission de M. Y, p. 4.`) ; (B) renouvellement général (1936) :
# `I. — Elections générales.` → `*Ain.*` seul → un § par CIRCONSCRIPTION (`Belley. — Rapport…`).
# ⚠️ L'ordre alphabétique ne borne pas le bloc (`Vienne`, `Vosges` viennent après
# `Vérification`) : le département se reconnaît au LEXIQUE, tolérant aux fautes d'OCR (`Calcedos`).
RE_VP = re.compile(r"(?i)^[\s*_#]*v[ée]rifications?\s+des?\s+pouvoirs")
RE_VP_DIVISION = re.compile(r"^[\s*_#]*(?:[IVX]+\.\s*[—–-]|S[ÉE]NAT\b|CHAMBRE\b|Colonies\b|COLONIES\b)")
DEPARTEMENTS = """Ain Aisne Allier Alpes-Basses Alpes-Hautes Alpes-Maritimes Ardèche Ardennes Ariège
Aube Aude Aveyron Bouches-du-Rhône Calvados Cantal Charente Charente-Inférieure Cher Corrèze Corse
Côte-d'Or Côtes-du-Nord Creuse Dordogne Doubs Drôme Eure Eure-et-Loir Finistère Gard Garonne-Haute
Gers Gironde Hérault Ille-et-Vilaine Indre Indre-et-Loire Isère Jura Landes Loir-et-Cher Loire
Loire-Haute Loire-Inférieure Loiret Lot Lot-et-Garonne Lozère Maine-et-Loire Manche Marne
Marne-Haute Mayenne Meurthe-et-Moselle Meuse Morbihan Moselle Nièvre Nord Oise Orne Pas-de-Calais
Puy-de-Dôme Pyrénées-Basses Pyrénées-Hautes Pyrénées-Orientales Rhin-Bas Rhin-Haut Rhône Saône-Haute
Saône-et-Loire Sarthe Savoie Savoie-Haute Seine Seine-Inférieure Seine-et-Marne Seine-et-Oise
Sèvres-Deux Somme Tarn Tarn-et-Garonne Var Vaucluse Vendée Vienne Vienne-Haute Vosges Yonne
Belfort Alger Oran Constantine Algérie Guadeloupe Martinique Réunion Guyane Sénégal Inde
Cochinchine""".split()
# Mots de parenthèse qui FONT partie du nom (`Rhin (Haut-)`) ; tout autre contenu entre
# parenthèses est un complément (`Corse (arrondissement de Corte)`, `Seine (2ᵉ circ.)`).
QUALIFICATIFS = {"haut", "haute", "hautes", "hauts", "bas", "basse", "basses", "deux", "inferieure",
                 "orientales", "maritimes"}


def _mots(t: str) -> set:
    t = unicodedata.normalize("NFKD", re.sub(r"<[^>]+>", "", t)).encode("ascii", "ignore").decode()
    return {m for m in re.findall(r"[a-z]+", t.lower())
            if m not in ("de", "du", "des", "et", "le", "la", "territoire", "francaise")}


_DEP_MOTS = [_mots(d) for d in DEPARTEMENTS]


def est_departement(tete: str, flou: bool = True) -> bool:
    """`Alpes (Hautes-)`, `Hautes-Alpes`, `Rhin (Haut-) (Territoire de Belfort)`, `Calcedos`.

    ⚠️ Égalité des mots, pas inclusion : `Châlons-sur-Marne` et `Arcis-sur-Aube` sont des
    CIRCONSCRIPTIONS, que l'inclusion prenait pour la Marne et l'Aube (le bloc 1936 se cassait).
    """
    hors = re.sub(r"\([^)]*\)", " ", tete)
    dedans = " ".join(re.findall(r"\(([^)]*)\)", tete))
    m = _mots(hors) | (_mots(dedans) & QUALIFICATIFS)
    m = {"haut" if x == "hauts" else x for x in m}
    if not m or len(m) > 4:
        return False
    if m in _DEP_MOTS:
        return True
    if not flou:
        return False
    import difflib
    # une seule faute d'OCR tolérée, sur UN mot (`Calcedos`, `Vienna (Haute)`)
    for d in _DEP_MOTS:
        if len(d) == len(m) and len(m - d) == 1 and difflib.SequenceMatcher(
                None, next(iter(m - d)), next(iter(d - m))).ratio() >= 0.75:
            return True
    return False


def cle_tri(t: str) -> str:
    """Clé alphabétique grossière d'une vedette (texte avant la parenthèse, sans markup ni
    accents) — le même principe que le noyau de l'invariant I1."""
    t = re.sub(r"<[^>]+>|[*_#]", "", t).split("(")[0]
    t = unicodedata.normalize("NFKD", t).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z]", "", t)


def cle_assemblee(t: str) -> str:
    return unicodedata.normalize("NFKD", t).encode("ascii", "ignore").decode().lower().strip(" .*_")


def sous_rubrique(pa: dict, brut: str, paras: list, ip: int, textes: dict,
                  page_ents: list, vedette: str = "") -> tuple[str, int] | None:
    """→ `(genre, fin du libellé dans le §)` si le paragraphe ouvre une SOUS-RUBRIQUE.

    ⚠️ Le squelette range ces paragraphes en CONTINUATION (`Art. 39. — *Droits de diplôme…*`,
    `— *Avoirs en dépôt…*`, `SEL`) : sans cette détection, `Art. 39.` restait collé à la fin de
    l'item précédent et les items de l'article se mêlaient à ceux du précédent.
    Le GRAS n'est une sous-rubrique que sous la forme `Art. N` (`**Art. 15.**` sous `Budget de
    1920`) ; ailleurs c'est la vedette, typée par le NER.
    Genre `vedette` = ce n'est PAS une sous-rubrique mais une vedette que le NER laisse muette :
    ⚠️ un titre markdown (`#### Elevage français.`, 3 308 cas — `####` = vedette, §5.1) ou une
    ligne en clair qui PROLONGE l'ordre alphabétique (`Chambres médicales.` → `Chasse.`, 663).
    Sans ce genre, la 1ʳᵉ passe en faisait 4 477 sous-rubriques de la vedette précédente.
    """
    t = brut.strip()
    if not t or t == "---":
        return None
    # `NUM` (forge `mat5`) : le numéro d'une subdivision visée par un renvoi EST un renvoi — sans
    # lui, `— *Interpellations (Chambre),* nos 16, 25` n'avait plus de refs et devenait un libellé.
    debuts_refs = [e["start"] - pa["debut_page"] for e in page_ents
                   if e["label"] in ("PAG", "DOC", "NUM")
                   and pa["debut_page"] <= e["start"] < pa["fin_page"]]
    a_refs = bool(debuts_refs)
    decal = len(brut) - len(brut.lstrip())
    m_ass = RE_ASS_EN_LIGNE.search(brut)
    fin_sans_refs = m_ass.start() if m_ass else len(brut.rstrip())
    premiere = t.split("\n")[0].strip().strip("#*_ .")
    lettres = re.sub(r"<[^>]+>|[^A-Za-zÀ-ÿ]", "", premiere)
    # ⚠️ Une liste de numéros de renvoi n'ouvre jamais de rubrique, même quand l'OCR l'a coupée
    # de sa cible par un saut de § (`*Interpellations (Chambre)*` ⏎⏎ `nos 18, 27.`), ni quand la
    # cible vient en `— *titre*` dans un § à part (`— *Interpellations (Chambre),* nos 16, 25`) :
    # c'est la suite du renvoi du § précédent. La forge `norm5` y mettait un `DOC`, qui suffisait
    # à écarter ces § ; `mat5` n'y met plus rien (son `NUM` exige le `V.` dans le même §).
    if RE_NUM_TETE.match(t) or RE_SR_TIRET_ITAL_NUM.match(t):
        return None
    # ⚠️ Article AJOUTÉ à la loi de finances, marqué d'une étoile (`\* *Exemption de
    # l'enregistrement…*.`, 1936-1940) : c'est un article comme les `Art. N` qui l'entourent, donc
    # une sous-rubrique. Sans numéro, il passait pour une ligne en clair qui « prolonge l'ordre
    # alphabétique » et devenait une VEDETTE muette qui emportait les articles suivants
    # (12 entrées, Mathieu 2026-10-01). Le libellé s'arrête au 1ᵉʳ cadratin s'il porte des actes.
    if RE_SR_ETOILE.match(t):
        if not a_refs:
            return "article", fin_sans_refs
        tirets = [m.start() for m in re.finditer("—", brut) if brut[:m.start()].strip()]
        k = tirets[0] if tirets and tirets[0] < min(debuts_refs) else None
        if k and m_ass and k > fin_sans_refs:
            k = fin_sans_refs
        return ("article", k) if k else None
    # ⚠️ Les numéros d'une LISTE d'articles (`Art. 4, 5, 6. — *Paiement…*`) sont lus `PAG` par
    # `mat6` (sauf le 1ᵉʳ) : le § passait pour un acte, `Art. 4, 5, 6.` se collait à l'item
    # précédent avec 2 faux renvois et l'article disparaissait (Mathieu 2026-11-01, Budget de
    # 1922). Un renvoi DANS le numéro d'article n'en est pas un.
    m_liste = RE_ART_LISTE.match(brut) if RE_SR_ART.match(t) else None
    if m_liste:
        debuts_refs = [x for x in debuts_refs if x >= m_liste.end()]
        a_refs = bool(debuts_refs)
    if RE_SR_ART.match(t) or (RE_SR_TIRET_ITAL.match(t) and pa["rendu"] != "gras"):
        genre = "article" if RE_SR_ART.match(t) else "titre"
        if not a_refs:
            return genre, fin_sans_refs
        # Le § porte aussi des actes : le libellé s'arrête au cadratin qui suit le titre…
        tirets = [m.start() for m in re.finditer("—", brut)]
        tirets = [x for x in tirets if brut[:x].strip()]      # ignore le tiret d'ouverture
        k = tirets[1] if genre == "article" and len(tirets) > 1 else \
            tirets[0] if genre == "titre" and tirets else None
        # …⚠️ et JAMAIS après un renvoi : `Art. 23 et 24. Adoption, p. 2548. — Art. 25…` ou
        # `— *Art. 34*, p. 448 ; …` mettaient leurs renvois dans le libellé, qui n'en garde que le
        # texte — 66 renvois perdus à la 1ʳᵉ passe. On se replie alors sur le titre seul : la
        # fin de l'italique, ou le point qui clôt le numéro d'article.
        premier = min(debuts_refs)
        if k is None or k > premier:
            if genre == "titre":
                o = brut.find("*")
                f = brut.find("*", o + 1)
                k = f + 1 if 0 <= o < f < premier else None
            else:
                m = re.match(r"[\s*_#]*(?:Art(?:icle)?s?|Chap(?:itre)?|Titre|Section)\.?"
                             r"\s*[^.—]*?\.", brut)
                k = m.end() if m and m.end() < premier else None
        # ⚠️ …et jamais au-delà d'une tête d'assemblée EN LIGNE : `Art. 42. — Institution…  ⏎
        # Chambre. — Adoption, p. 3660.` — le 2ᵉ cadratin est celui de `Chambre.`, que le libellé
        # avalait ; son item perdait alors l'attribut `assemblee` (celui du Sénat le gardait).
        if k and m_ass and k > fin_sans_refs:
            k = fin_sans_refs
        return (genre, k) if k else None
    if pa["rendu"] == "gras":
        return None
    # ⚠️ Un titre en CAPITALES peut avoir plusieurs parties : `LITIGES. — TRAVAUX PUBLICS`,
    # `ÉTABLISSEMENTS DE LUXE. — PROPAGANDE TOURISTIQUE. — PUBLICITÉ…` (1918-1922). Le cadratin
    # n'y ouvre pas d'acte : si TOUTES les lettres sont en capitales et qu'il n'y a aucun renvoi,
    # c'est un seul libellé. Sans ça, 52 de ces titres devenaient des vedettes muettes (et la 2ᵉ
    # partie un item), 14 autres un libellé coupé à la 1ʳᵉ partie.
    tout = re.sub(r"<[^>]+>|[^A-Za-zÀ-ÿ]", "", t)
    if len(lettres) >= 3 and lettres.isupper() and "\n" not in t and len(t) <= 110 \
            and ("—" not in t or (tout.isupper() and not a_refs)):
        return "capitales", decal + len(t)
    if pa["rendu"] == "titre" and pa["tete"] and len(pa["tete"]["texte"]) > 2:
        return "vedette", 0
    # libellé court, sans renvoi, suivi d'une tête d'assemblée
    if a_refs or RE_RENVOI_VEDETTE.search(t) or len(t) > 200 or t.startswith("—"):
        return None
    for q in paras[ip + 1:ip + 3]:
        tq = textes[q["folio"]][q["debut_page"]:q["fin_page"]].strip()
        if tq == "---":
            continue
        # ⚠️ Même vedette muette quand le § suivant n'est que son RENVOI : `Arsenaux et
        # établissements de la marine.` puis `— V. Interpellations (Chambre), nos 27, 30.` —
        # la ligne en clair était avalée par l'item de renvoi de la vedette précédente.
        if re.match(r"[—–]\s*\*?\s*(?:V|Voy)\.\s", tq) and pa["rendu"] in ("clair", "aucun") \
                and vedette and t.endswith(".") and len(t) <= 120 and "\n" not in t:
            from .check_arbres_invariants import noyau_matieres
            if noyau_matieres(t) >= noyau_matieres(vedette):
                return "vedette", 0
        if q.get("tete_assemblee") or RE_TETE_ASS.match(tq):
            if pa["rendu"] in ("clair", "aucun") and vedette \
                    and cle_tri(t) >= cle_tri(vedette):
                return "vedette", 0
            return "libelle", fin_sans_refs
        break
    return None



# ── Tables matières : renvois en chaîne, promotion des vedettes en italique (2026-09-29) ──
RE_RENVOI_TETE = re.compile(r"^[\s—–*_(]*(?:V|Voy|Voir)\.?\s")
RE_ACTE_PAGE = re.compile(r"\bp\.\s*\d|Doc\.\s*parl|même page", re.I)
RE_DOC_PARL = re.compile(r"^[\s(*_]*(?:Doc|Impr|Annexe)", re.I)
# Renvoi SANS `V.` vers une rubrique numérotée : `— Interpellations (Chambre), n° 1, 62, 97.`
# (34 items) — la cible et la liste suffisent, l'imprimé omet le `V.`.
RE_RENVOI_SANS_V = re.compile(r"^[\s—–*_]*(?:Interpellations?|Questions?\s+(?:orales?|écrites?))"
                              r"\b[^—\n]{0,40}?[Nn](?:°s?|os?|<sup>os?</sup>)\.?\s*\d")
# `V.` en milieu d'item (`— Discussion : V. Interpellation n° 10.`) : les numéros qui le suivent.
RE_V_INTERNE = re.compile(r"\b(?:V|Voy)\.\s")
RE_AVANT_DOC = re.compile(r"(?:Doc\.?\s*(?:parl\.?)?|Document,?)\s*$", re.I)


def _sans_refs(noeud: dict, garder) -> int:
    """Retire récursivement (item → segments → unités) les refs que `garder` refuse."""
    n = len(noeud["refs"])
    noeud["refs"] = [r for r in noeud["refs"] if garder(r)]
    n -= len(noeud["refs"])
    for sg in noeud.get("segments", []):
        n += _sans_refs(sg, garder)
    for u in noeud.get("unites", []):
        n += _sans_refs(u, garder)
    return n


# `n° 11`, `nos 11, 17`, `n<sup>os</sup> 57, 71`, `Questions écrites : 1297` — les numéros d'une
# subdivision de la rubrique visée par un renvoi.
RE_NUM_RENVOI = re.compile(r"(?:\b[Nn](?:°s?|os?|<sup>os?</sup>)\.?|:)\s*"
                           r"(\d+(?:\s*(?:,|et|à)\s*\d+)*)")


def _ajouter_ref(noeud: dict, ref: dict) -> None:
    """Range un renvoi dans le nœud ET dans le segment / l'unité qui le contiennent (ROLL-UP §4 :
    `item.refs` = union exacte des refs des descendants)."""
    noeud["refs"].append(ref)
    noeud["refs"].sort(key=lambda r: (r["folio"], r["debut_page"]))
    for sg in noeud.get("segments", []) + noeud.get("unites", []):
        if sg["folio"] == ref["folio"] and sg["debut_page"] <= ref["debut_page"] < sg["fin_page"]:
            _ajouter_ref(sg, ref)
            break


def refs_num(it: dict, textes: dict, cnt: Counter, debut: int = -1) -> None:
    """Type `NUM` (décision Mathieu, 2026-09-29) : le `n° N` qui suit une cible de renvoi est le
    numéro d'une SUBDIVISION de la rubrique visée (l'interpellation n° 11, la question écrite
    n° 804, la loi n° 44) — ni une page (PAG), ni un document (DOC). Un `NUM` par numéro, à sa
    position exacte dans la page : l'empan `DOC` de la forge commençait au `V.` et couvrait
    parfois plusieurs renvois, d'où des numéros rangés sur le mauvais item."""
    listes = [(sp["folio"], m) for sp in it.get("empans") or [it]
              for m in RE_NUM_RENVOI.finditer(textes[sp["folio"]], sp["debut_page"], sp["fin_page"])]
    # ⚠️ La forge type aussi `PAG` des numéros nus DANS la liste (`n<sup>os</sup> 21, 28, 42`) :
    # retirés ici, rendus en `NUM` ci-dessous (116 dans les tables matières).
    cnt["refs_PAG_vers_NUM"] += _sans_refs(it, lambda r: not (r["type"] == "PAG" and any(
        fo == r["folio"] and m.start(1) <= r["debut_page"] < m.end(1) for fo, m in listes)))
    pris = {(r["folio"], r["debut_page"]) for r in it["refs"]}
    for sp in it.get("empans") or [it]:
        md = textes[sp["folio"]]
        for m in RE_NUM_RENVOI.finditer(md, sp["debut_page"], sp["fin_page"]):
            # `(V. Edition des lois et décrets, p. 5781) (Doc. parl. n° 4755)` : un document.
            if RE_AVANT_DOC.search(md[max(0, m.start() - 25):m.start()]):
                continue
            for n in re.finditer(r"\d+", m.group(1)):
                d = m.start(1) + n.start()
                if (sp["folio"], d) in pris or d >= sp["fin_page"] \
                        or (sp["folio"] == it["folio"] and d < debut):
                    continue
                _ajouter_ref(it, {"brut": n.group(), "valeur": int(n.group()), "valeur_fin": None,
                                  "type": "NUM", "source": "regle", "folio": sp["folio"],
                                  "debut_page": d, "fin_page": d + len(n.group()),
                                  "seance": None})
                cnt["refs_NUM"] += 1


def renvois_matieres(items: list[dict], textes: dict, cnt: Counter) -> list[dict]:
    """Tables matières : un `V.` gouverne TOUTE la liste qui le suit dans son paragraphe.

    `**Accidents de travail.** — V. *Assurances…*. — *Budget de 1920* (loi de finances). —
    *Mutilés du travail*.` : l'imprimé ne répète pas le `V.`, le builder coupe au cadratin, et
    seul le 1ᵉʳ item était un renvoi — le dernier devenait même une SOUS-ENTRÉE en ligne (court,
    sans renvoi, suivi d'actes). 91 signalements de Mathieu le 2026-09-29, tous de cette famille.
    Un maillon de la chaîne : même paragraphe que le renvoi précédent, et aucun acte (ni `p. N`,
    ni `Doc. parl.`) dans son 1ᵉʳ paragraphe.
    ⚠️ **Le `n° N` qui suit une cible est le numéro de la sous-entrée DANS la rubrique cible**
    (`*Budget de 1914 : Loi de finances*, n° 63` = l'article 63 de cette rubrique, f0117 ;
    `*Interpellations (Chambre)*, n° 11` = la 11ᵉ interpellation) : pas un document
    parlementaire. La forge les type `DOC` (4 900 empans, souvent à cheval sur plusieurs
    renvois, d'où des numéros rangés sur le mauvais item) → retirés des refs, remplacés par un
    renvoi de type `NUM` par numéro (`refs_num`), et gardés dans `numeros_renvoi`.
    """
    from .exporter_arbres import analyser_renvois
    prec = None
    for it in items:
        # ⚠️ Un MOT COUPÉ entre deux § (`— *Inter-*` ⏎⏎ `*pellations (Chambre): n° 41.*`, 1914
        # f0134) n'est qu'un saut de ligne : la cible se lit sur les deux morceaux, et la chaîne
        # du `V.` continue après lui.
        joint = re.sub(r"(?<=[a-zà-ÿ])-([*_]*)\n\n(?=[*_]*[a-zà-ÿ])", r"-\1\n", it["texte"])
        tete = joint.split("\n\n")[0]
        # ⚠️ Un TITRE de loi n'est jamais un renvoi : le `V.` de `— TITRE V. — IMPÔT SUR LES
        # REVENUS…` est un chiffre romain, pas « voir » (I13 « renvoi sans cible », 1917).
        if RE_TITRE_LOI.match(tete):
            if it.get("renvoi"):
                cnt["titres_loi_pas_renvois"] += 1
                it["renvoi"], it["cibles_renvoi"] = False, []
                if "numeros_renvoi" in it:
                    it["numeros_renvoi"] = []
            prec = None
            continue
        maillon = False
        if not RE_RENVOI_TETE.match(tete) and prec is not None \
                and it["folio"] == prec["folio"] and it["debut_page"] >= prec["fin_page"] \
                and "\n\n" not in textes[it["folio"]][prec["fin_page"]:it["debut_page"]] \
                and not RE_ACTE_PAGE.search(tete) and len(tete) <= 160 and not it["ellipse"]:
            maillon = True
            cnt["renvois_en_chaine"] += 1
        sans_v = bool(RE_RENVOI_SANS_V.match(tete)) and not RE_ACTE_PAGE.search(tete)
        if sans_v and not RE_RENVOI_TETE.match(tete) and not maillon:
            cnt["renvois_sans_V"] += 1
        if RE_RENVOI_TETE.match(tete) or maillon or sans_v:
            corps = re.sub(r"^[\s—–*_(]*", "", tete)
            _, it["cibles_renvoi"], it["numeros_renvoi"] = analyser_renvois(
                corps if RE_RENVOI_TETE.match(tete) else "V. " + corps, matieres=True)
            it["renvoi"] = True
            cnt["refs_numeros_renvoi"] += _sans_refs(
                it, lambda r: r["type"] != "DOC" or RE_DOC_PARL.match(r["brut"]))
            refs_num(it, textes, cnt)
            prec = it if "\n\n" not in joint else None
        else:
            if it["renvoi"]:
                _, it["cibles_renvoi"], it["numeros_renvoi"] = analyser_renvois(it["texte"],
                                                                                 matieres=True)
                mv = RE_V_INTERNE.search(it["texte"])
                if mv and not it.get("empans"):
                    refs_num(it, textes, cnt, it["debut_page"] + mv.start())
            prec = None
    return items


RE_ASS_PARENTHESE = re.compile(r"\((Chambre|S[ée]nat)\b")
RE_ASS_RUBRIQUE = re.compile(r"[\s*_]*(Chambre des députés|S[ée]nat|Députés|Sénateurs)[\s*_.]*")
RE_ASS_FIN_LABEL = re.compile(r"(?:^|[\s.—–])(Chambre|S[ée]nat)[\s*_.]*$")


def assemblee_nommee(entrees: list[dict], cnt: Counter) -> None:
    """Tables matières : l'item sans tête `Chambre.`/`Sénat.` prend l'assemblée que NOMME sa
    rubrique (décision Mathieu 2026-09-29) — `Interpellations (Chambre).`, `Questions orales
    (Sénat).`, `Députés.`, `Sénateurs.`, `Chambre des députés.` (8 000 items sans assemblée), ou
    le libellé de sa sous-entrée quand il FINIT par l'assemblée (`BARNAS. Chambre.`). Jamais sur
    un simple mot (`Chambres d'agriculture`), et jamais par-dessus une tête explicite."""
    def lire(t: str, rubrique: bool) -> str | None:
        m = RE_ASS_PARENTHESE.search(t) or RE_ASS_RUBRIQUE.fullmatch(t) or \
            (None if rubrique else RE_ASS_FIN_LABEL.search(t))
        if not m:
            return None
        return "sénat" if m.group(1).lower().startswith(("s", "sé")) and "put" not in m.group(1) \
            else "chambre"
    for e in entrees:
        a_e = lire(e.get("vedette_corrigee") or e["vedette"], True)
        for s in [None] + e["sous_entrees"]:
            a_s = lire(s["label"], False) if s is not None else None
            for it in (e["items"] if s is None else s["items"]):
                a = a_s or a_e
                if a and it.get("assemblee") is None:
                    it["assemblee"] = a
                    cnt["assemblee_nommee"] += 1


RE_LIBELLE_NUMERO = re.compile(r"[\s*_]*(?:N[°o]s?\.?\s*)?\d+\s*\.?[\s*_]*")
# (un titre coupé en deux § par l'OCR, `*… (Légion d'honneur et*` ⏎⏎ `*médaille militaire).*`, 1933,
# compte pour un : cf. `titre_coupe` dans la boucle des paragraphes)
RE_TITRE_ITALIQUE = re.compile(r"[—–\s]*\*[^*]+\*(?:\n\n\*[^*]+\*)?[.\s]*")


# Année d'élection → législature qui s'ouvre (Chambre des députés, IIIᵉ République).
DEBUT_LEGISLATURE = [(1906, 9), (1910, 10), (1914, 11), (1919, 12), (1924, 13), (1928, 14),
                     (1932, 15), (1936, 16)]


def legislatures_plausibles(entrees: list[dict], annee, cnt: Counter) -> None:
    """Le numéro de législature est lu par l'OCR (`4ᵉ` pour `14ᵉ`, `46ᵉ` pour `16ᵉ`, `14ᵉ` pour
    `11ᵉ` en 1914 : 17 items). La table d'une année ne peut citer que la législature SORTANTE
    et celle EN COURS (1914 : 10 et 11 · 1928 : 13 et 14 · 1936 : 15 et 16). Hors de ces deux
    valeurs, on ne devine pas : `None`, et l'alerte I14 le signale."""
    try:
        y = int(annee)
    except (TypeError, ValueError):
        return
    nouvelle = max((n for debut, n in DEBUT_LEGISLATURE if debut <= y), default=None)
    if nouvelle is None:
        return
    for e in entrees:
        for nd in [e] + e["sous_entrees"]:
            for it in nd["items"]:
                n = it.get("legislature")
                if n is not None and n not in (nouvelle - 1, nouvelle):
                    it["legislature"] = None
                    cnt["legislatures_illisibles"] += 1


def titre_dans_libelle(entrees: list[dict], cnt: Counter) -> None:
    """Tables matières : le SUJET d'une interpellation ou d'une question numérotée fait partie de
    son libellé (décision Mathieu 2026-09-29). `61.` ⏎⏎ `— *Cas d'un soldat du 31ᵉ dragons.*` ⏎⏎
    `— Demande d'interpellation…` : le titre en italique, sans renvoi, 1ᵉʳ item d'une sous-entrée
    qui n'est qu'un numéro, rejoint le libellé → `61. — *Cas d'un soldat…*` (2 471 cas). Le
    libellé est alors à cheval sur deux § : `empans` garde les deux positions exactes."""
    for e in entrees:
        for s in e["sous_entrees"]:
            if not s["items"] or not RE_LIBELLE_NUMERO.fullmatch(s["label"]):
                continue
            it = s["items"][0]
            if it["refs"] or it["renvoi"] or not RE_TITRE_ITALIQUE.fullmatch(it["texte"]):
                continue
            pos = lambda n: n.get("empans") or [
                {"folio": n["folio"], "debut_page": n["debut_page"], "fin_page": n["fin_page"]}]
            s["empans"] = pos(s) + pos(it)
            s["label"] = s["label"].rstrip() + " " + it["texte"].strip()
            s["paragraphes"] = s.get("paragraphes", [])
            del s["items"][0]
            cnt["titres_dans_libelle"] += 1
            cnt["items"] -= 1


def libelle_coupe_page(entrees: list[dict], cnt: Counter) -> None:
    """Tables matières : un libellé d'article COUPÉ PAR LA FIN DE PAGE (Mathieu, 2026-10-01).
    `Art. 144. — Attribution au fonds de majoration géré par la caisse générale de garantie, à`
    clôt f0244, et f0245 s'ouvre sur `concurrence de trois millions de francs, …` suivi de
    `*Chambre* (art. 112).` : la règle « libellé court sans renvoi avant une tête d'assemblée »
    en faisait une 2ᵉ sous-entrée, la 1ʳᵉ restant VIDE. Critère conjoint (3 cas sur le corpus,
    tous de cette forme) : la sous-entrée précédente n'a aucun item, elle est sur une AUTRE page,
    son libellé ne finit pas par une ponctuation forte, et le suivant reprend en minuscule. Les
    deux morceaux deviennent un seul libellé, `empans` garde les deux positions exactes."""
    pos = lambda n: n.get("empans") or [
        {"folio": n["folio"], "debut_page": n["debut_page"], "fin_page": n["fin_page"]}]
    for e in entrees:
        ses, k = e["sous_entrees"], 1
        while k < len(ses):
            a, b = ses[k - 1], ses[k]
            suite = re.sub(r"^[\s*_#]+", "", b.get("label") or "")
            # (…ou dans la MÊME page quand le libellé finit sur un mot coupé : `… unions de so-*`
            # / `*ciétés coopératives…*`, 1921 f0221)
            coupe_mot = re.search(r"[a-zéèàç]-[*_]*\s*$", a.get("label") or "")
            if not a["items"] and (a.get("folio") != b.get("folio") or coupe_mot) \
                    and suite[:1].islower() \
                    and not re.search(r"[.:;!?)]\W*$", a.get("label") or ""):
                a["empans"] = pos(a) + pos(b)
                a["label"] = a["label"].rstrip() + " " + b["label"].strip()
                a["items"] = b["items"]
                a["paragraphes"] = a.get("paragraphes", []) + b.get("paragraphes", [])
                del ses[k]
                cnt["libelles_coupes_page"] += 1
                cnt["sous_entrees"] -= 1
                continue
            k += 1


def promouvoir_italiques(entrees: list[dict], cnt: Counter, textes_section: dict) -> list[dict]:
    """Tables matières : une sous-entrée en ITALIQUE qui s'insère dans l'ordre alphabétique entre
    son hôte et l'entrée suivante est une VEDETTE (le NER se tait sur l'italique, §5.2).

    Des volumes entiers (1914, 1919, 1936) composent leurs vedettes en italique, `*Chambre.*`
    compris : `*Abonnement au timbre.*`, `*Abordage.*`, `*Absinthe.*` s'empilaient en
    sous-entrées de `Abattoirs.` — 30 promotions à la main de Mathieu le 2026-09-29. Les
    sous-entrées qui SUIVENT une promue dans l'hôte la suivent aussi (ordre du texte).
    ⚠️ Mesuré sur les 344 italiques : 260 tombent entre les deux bornes, et l'échantillon n'y
    montre que des vedettes ; hors bornes, ce sont des fragments et des rubriques internes.
    """
    from .check_arbres_invariants import noyau_matieres as cle
    out = []
    for i, e in enumerate(entrees):
        suiv = entrees[i + 1]["vedette"] if i + 1 < len(entrees) else None
        # ⚠️ DEUX clés, et l'une suffit : la clé des invariants matières (sans mots vides) met
        # `Abattoirs de la Villette` après `Abattoirs et tueries…`, comme l'imprimé ; la clé
        # lettre à lettre met `Affaires étrangères` après `Affaire Rochette`, comme l'imprimé
        # aussi (la première singularise et les confond).
        def apres(x: str, y: str) -> bool:
            return cle(x) >= cle(y) or cle_tri(x) >= cle_tri(y)
        garde, promues = [], []
        for s in e["sous_entrees"]:
            lab = s["label"].strip()
            ital = s.get("rendu") == "italique" or (
                s.get("rendu") == "sous_rubrique_libelle" and re.fullmatch(r"\*[^*]+\*\.?", lab))
            if ital and len(cle(lab)) >= 3 and lab.strip("*_ ")[:1].isupper() \
                    and not lab.strip("*_ ").endswith((",", ";", ":")) and len(lab) <= 100 \
                    and apres(lab, e["vedette"]) and (suiv is None or apres(suiv, lab)) \
                    and (not promues or apres(lab, promues[-1]["vedette"])):
                promues.append({
                    "id": None, "vedette": lab.strip("*_ ").strip(), "type": None,
                    "source_type": "vedette_muette", "lettre": e.get("lettre"),
                    "rendu": "italique", "folio": s["folio"], "debut_page": s["debut_page"],
                    "fin_page": s["fin_page"], "qualites": [], "sous_entrees": [],
                    "items": s["items"], "paragraphes": s.get("paragraphes", [])})
                cnt["vedettes_italiques"] += 1
            elif promues:
                promues[-1]["sous_entrees"].append(s)
            else:
                garde.append(s)
        e["sous_entrees"] = garde
        out.append(e)
        out.extend(promues)
    # ⚠️ Renvoi SANS `V.` : `**Administrateurs de l'inscription maritime.** — *Marine
    # marchande.*` — seul contenu du § de la vedette, et la cible est une vedette de la section.
    # Restreint au 1ᵉʳ item : ailleurs une ligne en italique est souvent l'OBJET d'un acte
    # (`— *Budget de l'Algérie.*` sous `Interpellations (Chambre)`), même quand il existe une
    # vedette de ce nom (2 161 candidats sur toute la section, surtout ceux-là).
    cles = {cle(e["vedette"]) for e in out}
    for e in out:
        if not e["items"]:
            continue
        it = e["items"][0]
        m = re.fullmatch(r"[—–\s]*\*?([^*\n]{3,80}?)\*?\s*\.?[\s*]*", it["texte"])
        if m and not it["renvoi"] and not it["refs"] and cle(m.group(1)) in cles \
                and it["folio"] == e["folio"] and "\n\n" not in textes_section[e["folio"]][
                    e["fin_page"]:it["debut_page"]]:
            from .exporter_arbres import analyser_renvois
            _, it["cibles_renvoi"], it["numeros_renvoi"] = analyser_renvois("V. " + m.group(1), matieres=True)
            it["renvoi"] = True
            refs_num(it, textes_section, cnt)
            cnt["renvois_sans_V"] += 1
    if len(out) != len(entrees):
        sid = entrees[0]["id"].split("#")[0]
        for n, e in enumerate(out):
            e["id"] = f"{sid}#{n:05d}"
    return out


# ── Chargement des entités ────────────────────────────────────────────────────────────────────
def charger_ner(chemin: Path) -> dict:
    par_page = defaultdict(list)
    for ligne in chemin.open(encoding="utf-8"):
        e = json.loads(ligne)
        e["_source"] = "ner"
        par_page[(e["ark_id"], e["folio_id"])].append(e)
    return par_page


def charger_gold(chemin: Path) -> dict:
    par_page = defaultdict(list)
    for t in json.load(chemin.open(encoding="utf-8")):
        m = t["data"]["meta"]
        m = ast.literal_eval(m) if isinstance(m, str) else m
        for a in t.get("annotations") or []:
            for r in a["result"]:
                if r.get("type") != "labels":
                    continue
                v = r["value"]
                par_page[(m["ark_id"], m["folio_id"])].append(
                    {"label": v["labels"][0], "start": v["start"], "end": v["end"],
                     "text": v["text"], "_source": "gold"})
    return par_page


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--squelettes", type=Path, default=Path("trees_tables"))
    ap.add_argument("--sortie", type=Path, default=Path("arbres_tables"))
    ap.add_argument("--ner", type=Path, required=True)
    # Autre corpus (tables matières/sujets) : la racine du texte doit être celle du squelette,
    # sinon on lirait le `.md` d'une autre racine au même (ark, folio). Défaut inchangé.
    ap.add_argument("--ocr-root", type=Path, default=Path("ocr_tables_propre"))
    ap.add_argument("--gold", type=Path, default=Path("annotations_normalisees.json"))
    ap.add_argument("--rapport", type=Path, default=Path("arbres_tables_recap.csv"))
    ap.add_argument("--legislatures", default=FICHIER_LEGISLATURES,
                    help="CSV des sections où « Nᵉ législature » en ligne vaut sous-entrée")
    ap.add_argument("--faux-entetes", default=FICHIER_FAUX_ENTETES,
                    help="CSV des têtes de paragraphe à forcer en continuation")
    ap.add_argument("--entetes-manquants", default=FICHIER_ENTETES_MANQUANTS,
                    help="CSV des paragraphes à forcer en entrée (tête non détectée)")
    ap.add_argument("--vedettes-cadratin", default=FICHIER_CADRATIN,
                    help="CSV des folios où la vedette s'arrête au premier cadratin")
    a = ap.parse_args()

    ner, gold = charger_ner(a.ner), charger_gold(a.gold)
    sections_leg = charger_sections_legislature(a.legislatures)
    faux = charger_faux_entetes(a.faux_entetes)
    manquants = charger_entetes_manquants(a.entetes_manquants)
    cadratins = charger_folios_cadratin(a.vedettes_cadratin)

    # ⚠️ On VÉRIFIE la disjonction gold/NER au lieu de la supposer (cf. en-tête).
    collisions = 0
    for k in set(gold) & set(ner):
        lg = {e["label"] for e in gold[k]}
        ln = {e["label"] for e in ner[k]}
        collisions += len(lg & ln)
    if collisions:
        print(f"⚠️  {collisions} label(s) présents des DEUX côtés sur une même page — "
              f"l'union empilerait deux vérités. Arrêt.")
        raise SystemExit(1)

    a.sortie.mkdir(parents=True, exist_ok=True)
    lignes, tot = [], Counter()

    for chemin in sorted(a.squelettes.glob("*.json")):
        vol = json.loads(chemin.read_text(encoding="utf-8"))
        textes = {p["folio"]: (a.ocr_root / vol["ark"] / p["folio"]
                               / f"{p['folio']}.md").read_text(encoding="utf-8")
                  for p in vol["pages"]}
        paras = {p["id"]: p for p in vol["paragraphes"]}

        entrees, cnt = [], Counter()
        leg_actif = vol["section_id"] in sections_leg
        vus_faux: set = set()
        vus_manquants: set = set()
        courante = courante_sous = None
        lettre = None
        ruban = None

        def fermer() -> None:
            """Ferme le nœud ouvert : c'est SEULEMENT ici qu'on découpe, une fois le ruban
            complet — une entrée peut courir sur plusieurs paragraphes et plusieurs pages."""
            for noeud, rub, dep, ents in a_fermer:
                items, c = construire_noeud(rub, ents, dep, leg_actif,
                                            noeud.pop("_assemblees", []) if matieres else None,
                                            noeud.pop("_par_paragraphe", False))
                if matieres:
                    items = renvois_matieres(items, textes, cnt)
                # Les sous-entrées en ligne ne se sortent que d'une ENTRÉE : le schéma est à
                # deux étages (entrée ⊃ sous-entrée), en promouvoir depuis une sous-entrée en
                # créerait un troisième que rien dans le corpus ne justifie.
                if "vedette" in noeud:
                    items, qual = extraire_qualification(items, noeud["vedette"])
                    if qual is not None:
                        noeud["qualification"] = {k: qual[k] for k in
                                                  ("texte", "folio", "debut_page", "fin_page")}
                        cnt["qualifications"] += 1
                    # ⚠️ Les numérotées d'ABORD : elles structurent toute l'entrée (`1.` à `159.`
                    # sous `Interpellations.`). Chercher ensuite un libellé en ligne dans les
                    # items de tête restants est sans objet, et le tenter sur les items d'une
                    # sous-entrée créerait un 3ᵉ étage.
                    # ⚠️ La législature d'abord, pour la même raison que les numérotées : elle
                    # structure TOUTE l'entrée. Chercher ensuite un libellé en ligne dans les
                    # items de tête restants est sans objet.
                    leg = []
                    if leg_actif:
                        items, leg = extraire_sous_entrees_legislature(items)
                    if leg:
                        num = sous = []
                    else:
                        items, num = extraire_sous_entrees_numerotees(items)
                        if num:
                            sous = []
                        else:
                            avant = items
                            items, sous = extraire_sous_entrees_inline(items, textes, noeud)
                            # ⚠️ Tables matières : des libellés en ligne qui se RÉPÈTENT ne
                            # divisent pas l'entrée, ils balisent les actes de chaque assemblée
                            # (`Budget de 1918.` : `**Sénat.** — … — *Affaires étrangères.* —
                            # Discussion…`, mêmes ministères à chaque navette ; 91 libellés, 28
                            # distincts). Décision Mathieu (Budget de 1914, 2026-10-12) : pas de
                            # sous-entrée de ministère, le libellé reste un item à sa place.
                            # 11 entrées `Budget de …` (1918-1935) ; la `12ᵉ LÉGISLATURE` de
                            # 1919 (2 doublons) n'est pas touchée.
                            vus = Counter(s["label"].strip(" .*").lower() for s in sous)
                            if matieres and sum(n > 1 for n in vus.values()) >= 3:
                                items, sous = avant, []
                                cnt["inline_repetes_annules"] += 1
                    noeud["sous_entrees"] = leg + num + sous + noeud["sous_entrees"]
                    cnt["sous_entrees"] += len(sous) + len(num) + len(leg)
                    cnt["sous_entrees_inline"] += len(sous)
                    cnt["sous_entrees_numerotees"] += len(num)
                    cnt["sous_entrees_legislature"] += len(leg)
                noeud["items"] = items
                for k, v in c.items():
                    cnt[k] += v
                # ⚠️ `construire_noeud` compte AVANT extraction de la qualification et des
                # sous-entrées en ligne ; sans ce rattrapage le récap annonce 243 209 items
                # là où l'arbre en porte 240 255.
                cnt["items"] -= c["items"] - len(items) - sum(
                    len(x["items"]) for x in noeud.get("sous_entrees", []) if x.get("inline"))

        a_fermer: list = []
        matieres = vol.get("type_table", "").startswith("matières")
        tous_paras = vol["paragraphes"]
        par_id = {p["id"]: p for p in tous_paras}
        vp_actif = False

        for ip, pa in enumerate(tous_paras):
            folio, txt = pa["folio"], textes[pa["folio"]]
            brut = txt[pa["debut_page"]:pa["fin_page"]]
            role = pa["role_a_priori"]
            vedette_muette = False

            # ⚠️ Tables matières : la TÊTE d'une page peut être la SUITE de la précédente, que
            # l'OCR a mise en gras ou en italique (`**objet de compléter les articles 96…**`,
            # `**Israël.** p. 4118` = « M. Alexandre / Israël »). 11 cas, tous des suites :
            # page précédente coupée sans ponctuation finale ET tête en minuscule ou non suivie
            # d'un cadratin. Signalé par Mathieu le 2026-09-29 (« attention aux vedettes non
            # terminées en fin de page »).
            if matieres and role == "candidat" and pa["tete"] and ip \
                    and tous_paras[ip - 1]["folio"] != folio:
                fin_prec = re.sub(r"[*_\s]+$", "", textes[tous_paras[ip - 1]["folio"]])
                apres = txt[pa["tete"]["fin_page"]:pa["fin_page"]].lstrip("*_ ")[:3]
                # (…ou page finie sur un MOT-OUTIL, quelle que soit la tête : `1. — *Proposition de
                # loi relative aux retraites des*` / `**Ouvriers mineurs.** — Question…`, 1914
                # f0144-f0145 ; 11 cas, seule exception une tête d'assemblée). Tête suivie d'un
                # CADRATIN seulement : un § entièrement en gras (`**Scrutin, après modification du
                # titre…**`, 1929 f0211) est déjà corrigé à la main sur une page relue.
                outil = re.search(r"\b(?:de|des|du|la|le|les|aux|au|à|et|en|par|pour|sur|dans|"
                                  r"avec|un|une|entre|contre|ou)$", fin_prec, re.I) \
                    and not pa["tete_assemblee"] and re.match(r"[—–]", apres or "")
                if not re.search(r"[.!?»)]$", fin_prec) and (
                        pa["tete"]["texte"].strip("*_# ")[:1].islower() or outil
                        or (apres and not re.match(r"[—–.,(]", apres))):
                    role = "continuation"
                    pa = {**pa, "role_a_priori": "continuation"}
                    cnt["suites_de_page"] += 1
            # ⚠️ …et dans la page : un MOT COUPÉ en fin de § (`— *Inter-*` / `*pellations
            # (Chambre): n° 41.*`, 1914 f0134 ; 7 cas) — la suite en italique minuscule passait
            # pour un libellé de sous-entrée. Sauf si le § coupé EST un libellé encore vide
            # (`Art. 176. — *… unions de so-*` / `*ciétés coopératives…*`, 1921 f0221) : c'est
            # `libelle_coupe_page` qui recolle alors les deux morceaux du libellé.
            if matieres and role == "candidat" and pa["tete"] and ip \
                    and pa["tete"]["texte"].strip("*_# ")[:1].islower():
                q = tous_paras[ip - 1]
                lib_vide = courante_sous is not None \
                    and courante_sous.get("paragraphes") == [q.get("id")] \
                    and courante_sous.get("folio") == q["folio"] \
                    and courante_sous.get("fin_page", 0) >= q["fin_page"] - 3
                qt = textes[q["folio"]][q["debut_page"]:q["fin_page"]]
                # (…ou un titre NUMÉROTÉ coupé entre deux mots : `25. — *… (Légion d'honneur et*`
                # / `*médaille militaire).* — Demande…`, 1933 f0263, f0265 ; seuls cas du corpus)
                titre_coupe = re.fullmatch(r"\s*\d{1,3}\s*\.\s*—\s*\*[^*—]+\*\s*", qt) \
                    and re.search(r"[a-zéèàç,]\s*\*\s*$", qt)
                if not lib_vide and (re.search(r"[a-zéèàç]-[*_]*\s*$", qt) or titre_coupe):
                    role = "continuation"
                    pa = {**pa, "role_a_priori": "continuation", "mot_coupe": True}
                    cnt["mots_coupes"] += 1
            # ⚠️ …et un INTERTITRE de législature au milieu d'une rubrique numérotée (`96. — …` /
            # `## 12ᵉ LÉGISLATURE` / `97. — …`, 1919 f0224, `Interpellations (Chambre).` ; seul cas
            # du corpus, signalé par Mathieu le 2026-11-01) : vedette muette, il ouvrait une entrée
            # où la série 97-113, ne démarrant pas à 1, n'était plus lue. Suite de l'entrée en
            # cours : la série continue ; l'intertitre devient sous-entrée par patch (`↳`).
            if matieres and courante is not None and courante_sous is None \
                    and re.fullmatch(r"#+\s*\d{1,2}\s*(?:<sup>)?[eè](?:</sup>)?\s+LÉGISLATURE\.?",
                                     brut.strip()) \
                    and sum(bool(re.match(r"\s*\d{1,3}\s*\.\s*—",
                                          textes[par_id[x]["folio"]][par_id[x]["debut_page"]:
                                                                     par_id[x]["fin_page"]]))
                            for x in courante.get("paragraphes", [])) >= 3:
                role = "continuation"
                pa = {**pa, "role_a_priori": "continuation", "tete": None}
                cnt["intertitres_legislature"] += 1
            if matieres and role != "lettre":
                page_ents = gold.get((vol["ark"], folio), []) + ner.get((vol["ark"], folio), [])
                # ⚠️ La RUBRIQUE `Sénat.` n'est pas une tête d'assemblée : seule dans son § et
                # suivie d'une division en capitales (`**Sénat.**` | `### BUDGET`, `[BUREAU]`),
                # c'est la vedette des services du Sénat. Lue comme tête, elle disparaissait et
                # ses BUDGET/BUREAU/COMMISSIONS tombaient sous la vedette d'avant (`Semences
                # agricoles.`, `Sel.` : 16 sections). Le même `Sénat.` répété sous sa propre
                # rubrique (1937 f0290, avant `[BUREAU]`) reste une tête, vide.
                # ⚠️ …et de même quand `Sénat.` ne porte qu'un RENVOI (`**Sénat.** — V.
                # *Incompatibilités parlementaires*.` puis `BUDGET` : 1929 f0263, 6 cas) : la
                # rubrique ouvre sur son renvoi, qui devient son 1ᵉʳ item. La division qui suit
                # peut ouvrir sur un cadratin (`— **BUREAU.** — …`, 1913 f0150).
                seule = RE_TETE_SEULE.fullmatch(brut.strip().lstrip("#").strip())
                renvoi_seul = RE_SENAT_RENVOI.match(brut.strip())
                if pa["tete"] and (seule or renvoi_seul) \
                        and cle_assemblee((brut if seule else renvoi_seul.group(1))
                                          .strip("*_#. \n")) == "senat":
                    suiv = next((q for q in tous_paras[ip + 1:ip + 3]
                                 if textes[q["folio"]][q["debut_page"]:q["fin_page"]].strip()
                                 not in ("", "---")), None)
                    tq = textes[suiv["folio"]][suiv["debut_page"]:suiv["fin_page"]].strip() \
                        if suiv else ""
                    deja = courante is not None and \
                        cle_assemblee(courante.get("vedette", "").strip("*_#. ")) == "senat"
                    if re.match(r"[#*\[\s]*[A-ZÉÈÀ]{3,}\b" if seule
                                else r"(?:[—–]\s*)?[#*\[\s]*[A-ZÉÈÀ]{3,}\b", tq) and not deja:
                        pa = {**pa, "tete_assemblee": False, "role_a_priori": "candidat",
                              "rubrique_senat": True}
                        t = pa["tete"]
                        if textes[pa["folio"]][t["fin_page"]:t["fin_page"] + 1] == ".":
                            pa["tete"] = {**t, "texte": t["texte"] + ".",
                                          "fin_page": t["fin_page"] + 1}
                        role = "candidat"
                        cnt["rubriques_senat"] += 1
                # ⚠️ Rubrique NUMÉROTÉE en clair, seule dans son § (`Interpellations (Chambre).`,
                # 1923 f0233, 1928 f0248, 1938 f0273) : ni gras ni contexte de capitales, le
                # squelette en fait une continuation, et la série `1.`, `2.`… de la Chambre
                # tombait dans celle du Sénat (signalé par Mathieu le 2026-10-06, 1929 f0243).
                # Libellé exact + § suivant qui ouvre la série (`1. —`) : c'est la vedette.
                m_rub = RE_RUBRIQUE_NUM.fullmatch(brut.strip()) if not pa["tete"] else None
                if m_rub:
                    # (1938 f0273 : un intertitre `1er MINISTÈRE CAMILLE CHAUTEMPS` s'intercale)
                    suivs = [textes[q["folio"]][q["debut_page"]:q["fin_page"]].strip()
                             for q in tous_paras[ip + 1:ip + 4]]
                    if any(re.match(r"[*_]*1\s*\.\s*[—–]", tq) for tq in suivs):
                        d0 = pa["debut_page"] + len(brut) - len(brut.lstrip())
                        pa = {**pa, "tete": {"texte": brut.strip(), "debut_page": d0,
                                             "fin_page": d0 + len(brut.strip())},
                              "role_a_priori": "candidat", "rubrique_senat": True}
                        role = "candidat"
                        cnt["rubriques_numerotees_clair"] += 1
                # ── TÊTE D'ASSEMBLÉE → attribut des items, plus une sous-entrée (§13)
                # ⚠️ Reconnue aussi sur le TEXTE : en gras de paragraphe entier
                # (`**Chambre. — Lecture… p. 783.**`), la tête du squelette est tout le § et le
                # drapeau `tete_assemblee` reste faux — elle devenait une vedette `Chambre.`.
                m_tete = None if pa.get("rubrique_senat") else RE_TETE_ASS.match(brut)
                precision = m_tete.group(2) if m_tete else None
                if m_tete and (precision or not (pa["tete"] and pa["tete_assemblee"])):
                    fin_t = m_tete.end(2) + 1 if precision else m_tete.end(1)
                    pa = {**pa, "tete": {"texte": m_tete.group(1) + ".",
                                         "debut_page": pa["debut_page"] + m_tete.start(1),
                                         "fin_page": pa["debut_page"] + fin_t},
                          "tete_assemblee": True}
                    cnt["tetes_assemblee_texte"] += 1
                if pa["tete"] and pa["tete_assemblee"]:
                    cible = courante_sous if courante_sous is not None else courante
                    if cible is None:
                        cnt["orphelins"] += 1
                        continue
                    d = pa["tete"]["fin_page"]
                    while d < pa["fin_page"] and txt[d] in "*_.  ":
                        d += 1
                    lab = "sénat" if cle_assemblee(pa["tete"]["texte"]) == "senat" else "chambre"
                    for noeud, r, dep, ents in a_fermer:
                        if noeud is cible:
                            pos = r.ajouter(folio, d, pa["fin_page"], coupe=True)
                            noeud.setdefault("_assemblees", []).append(
                                (pos, lab, precision.strip() if precision else None))
                            ents.extend(mapper(r, page_ents, folio, d, pa["fin_page"]))
                            break
                    cible["paragraphes"].append(pa["id"])
                    cnt["tetes_assemblee"] += 1
                    continue
                # ── VÉRIFICATION DE POUVOIRS (cf. RE_VP) : départements → sous-entrées
                t_nu = re.sub(r"[*_#]", "", brut).strip()
                if RE_VP.match(t_nu):
                    vp_actif = True          # le § lui-même suit le chemin normal (entrée ou
                    cnt["blocs_vp"] += 1     # sous-rubrique en capitales)…
                    # …sauf s'il n'est pas en capitales et qu'une division y est SOUDÉE
                    # (`**Vérification de pouvoirs.****SÉNAT**`, 3 volumes) : le NER ne le type
                    # pas, et les départements se rangeaient sous la vedette précédente (`Verdon.`).
                    m_vp = RE_VP.search(brut)
                    reste = brut[m_vp.end():]
                    m_div = re.match(r"[\s.*_]*(S[ÉE]NAT|CHAMBRE)[\s.*_]*$", reste)
                    seul = re.fullmatch(r"[\s.*_]*", reste)
                    typee_vp = any(e["label"] in ("PER", "MAT") and pa["debut_page"] <= e["start"]
                                   < pa["fin_page"] for e in page_ents)
                    if (m_div or (seul and not typee_vp)) and not t_nu.isupper():
                        d0 = pa["debut_page"] + len(brut) - len(brut.lstrip("*_# "))
                        f0 = pa["debut_page"] + m_vp.end()
                        r = Ruban(textes)
                        r.ajouter(folio, f0, f0)
                        courante = {
                            "id": f"{vol['section_id']}#{len(entrees):05d}",
                            "vedette": txt[d0:f0].strip("*_ ").strip() + ".",
                            "type": None, "source_type": "vedette_muette", "lettre": lettre,
                            "rendu": pa["rendu"], "folio": folio,
                            "debut_page": d0, "fin_page": f0, "qualites": [],
                            "sous_entrees": [], "items": [], "paragraphes": [pa["id"]]}
                        entrees.append(courante)
                        a_fermer.append((courante, r, 0, []))
                        cnt["entrees"] += 1
                        cnt["entrees_SANS_TYPE"] += 1
                        courante_sous = None
                        if not m_div:
                            continue
                        r2 = Ruban(textes)
                        dd = pa["debut_page"] + m_vp.end() + m_div.start(1)
                        r2.ajouter(folio, dd + len(m_div.group(1)), dd + len(m_div.group(1)))
                        courante_sous = {"label": m_div.group(1), "rendu": "vp_division",
                                         "assemblee": False, "folio": folio, "debut_page": dd,
                                         "fin_page": dd + len(m_div.group(1)), "items": [],
                                         "paragraphes": []}
                        courante["sous_entrees"].append(courante_sous)
                        a_fermer.append((courante_sous, r2, 0, []))
                        cnt["sous_entrees"] += 1
                        continue
                elif vp_actif and courante is not None:
                    tete_vp = re.split(r"\s[—–]\s|\.\s*[—–]", t_nu, maxsplit=1)[0].strip(" .")
                    a_refs = any(e["label"] in ("PAG", "DOC", "NUM")
                                 and pa["debut_page"] <= e["start"] < pa["fin_page"]
                                 for e in page_ents)
                    division_vp = (bool(RE_VP_DIVISION.match(t_nu)) and len(t_nu) <= 60) or (
                        # intertitre en italique (`*Renouvellement de la série sortante.*`, 1933)
                        pa["rendu"] == "italique" and not a_refs and len(t_nu) <= 80
                        and not est_departement(tete_vp))
                    # ⚠️ Un département n'est jamais en CLAIR : les circonscriptions du régime B le
                    # sont (`Belley.`), et la tolérance aux fautes rapprochait `Corte` de `Corse`.
                    en_regime_b = courante_sous is not None and courante_sous.get("_par_paragraphe")
                    # en clair, un département n'est admis qu'hors régime B (`II. — Elections
                    # partielles` de 1936 : `Calvados. — Rapport…`) — dans le régime B, un nom
                    # en clair est une circonscription.
                    # ⚠️ En régime B, correspondance EXACTE pour un § À RENVOIS : la tolérance aux
                    # fautes prend `Corte`, `Melle`, `Sartène` (circonscriptions) pour des
                    # départements. Un titre sans renvoi, lui, reste tolérant (`#### Canal.` = Cantal).
                    dep_vp = (pa["rendu"] not in ("clair", "aucun") or tete_vp.isupper()
                              or (a_refs and not en_regime_b)) \
                        and est_departement(tete_vp, flou=not (en_regime_b and a_refs))
                    if not dep_vp and not division_vp and courante_sous is not None \
                            and courante_sous["rendu"] == "vp_departement" \
                            and re.match(r"(?:Admission|Rapport|Rapp\.|Dépôt|Election|Validation|"
                                         r"Invalidation|Ajournement)\b", t_nu):
                        # suite des actes du département, que l'OCR a mise en gras (1919)
                        for noeud, r, dep, ents in a_fermer:
                            if noeud is courante_sous:
                                r.ajouter(folio, pa["debut_page"], pa["fin_page"], coupe=True)
                                ents.extend(mapper(r, page_ents, folio, pa["debut_page"],
                                                   pa["fin_page"]))
                                break
                        courante_sous["paragraphes"].append(pa["id"])
                        cnt["vp_suites"] += 1
                        continue
                    if dep_vp or division_vp:
                        m_fin = re.search(r"\s[—–]\s", brut) if a_refs else None
                        fin_lab = pa["debut_page"] + (m_fin.start() if m_fin
                                                      else len(brut.rstrip()))
                        d = fin_lab
                        while d < pa["fin_page"] and txt[d] in "*_.  ":
                            d += 1
                        r = Ruban(textes)
                        r.ajouter(folio, d, pa["fin_page"])
                        courante_sous = {
                            "label": txt[pa["debut_page"]:fin_lab].strip().strip("#*_ ").strip(),
                            "rendu": "vp_division" if division_vp else "vp_departement",
                            "assemblee": False, "folio": folio,
                            "debut_page": pa["debut_page"], "fin_page": fin_lab,
                            "items": [], "paragraphes": [pa["id"]],
                            # régime B : département SEUL → ses circonscriptions, un § chacune
                            "_par_paragraphe": not a_refs and not division_vp,
                        }
                        courante["sous_entrees"].append(courante_sous)
                        a_fermer.append((courante_sous, r, 0,
                                         mapper(r, page_ents, folio, d, pa["fin_page"])))
                        cnt["sous_entrees"] += 1
                        cnt["vp_" + ("division" if division_vp else "departement")] += 1
                        continue
                    # ⚠️ Pas de renvoi exigé : `Saint-Girons. — Voir la *Table… de 1915*` est une
                    # circonscription sans numéro, qui fermait le bloc 1914 au 47ᵉ item.
                    # ⚠️ Et la circonscription peut être en GRAS (1914 : `**Belley.** — Rapp. …`) :
                    # c'est alors son renvoi qui la distingue de la vedette qui clôt le bloc.
                    if courante_sous is not None and courante_sous.get("_par_paragraphe") \
                            and (a_refs or pa["rendu"] not in ("gras", "titre")):
                        for noeud, r, dep, ents in a_fermer:
                            if noeud is courante_sous:
                                r.ajouter(folio, pa["debut_page"], pa["fin_page"], coupe=True)
                                ents.extend(mapper(r, page_ents, folio, pa["debut_page"],
                                                   pa["fin_page"]))
                                break
                        courante_sous["paragraphes"].append(pa["id"])
                        cnt["vp_circonscriptions"] += 1
                        continue
                    if pa["rendu"] in ("gras", "titre") or (pa["tete"] and not a_refs):
                        vp_actif = False     # 1ʳᵉ vedette qui n'est pas un département
                        cnt["vp_fin_de_bloc"] += 1
                # ── SOUS-RUBRIQUE (Art. N, — *titre*, CAPITALES, libellé court avant une tête
                # d'assemblée) → sous-entrée de l'entrée courante
                # (pas pour la suite d'un mot coupé : `*pellations (Chambre): n° 41.*` passait
                # pour un libellé court suivi d'une tête)
                sr = sous_rubrique(pa, brut, tous_paras, ip, textes, page_ents,
                                   courante["vedette"]) \
                    if courante is not None and not pa.get("mot_coupe") else None
                # (ni un `— *titre*` non numéroté DANS une rubrique numérotée : c'est un sujet du
                # numéro en cours — `58. — *Opérations militaires.*` puis `— *Fonctionnement du
                # service de santé…*`, 1917 f0153 —, en sous-rubrique il coupait la chaîne et
                # avalait `59.` à `139.`, signalé par Mathieu le 2026-10-12)
                if sr and sr[0] == "titre" and matieres and courante_sous is None \
                        and RE_SR_TIRET_ITAL.match(brut) and sum(
                            bool(re.match(r"\s*\d{1,3}\s*\.\s*—",
                                          textes[par_id[x]["folio"]][par_id[x]["debut_page"]:
                                                                     par_id[x]["fin_page"]]))
                            for x in courante.get("paragraphes", [])) >= 3:
                    sr = None
                    cnt["titres_dans_numerotee"] += 1
                # ⚠️ La 1ʳᵉ vedette d'une section ne PROLONGE rien : `### Abandon de famille.`
                # (1927 f0183), titre non typé par le NER, restait sans entrée — elle et ses
                # `Chambre.`/`Sénat.` partaient en orphelins (signalé par Mathieu, 2026-09-29).
                if courante is None and role == "candidat" and pa["rendu"] == "titre" \
                        and pa["tete"] and len(pa["tete"]["texte"]) > 2 \
                        and not pa["tete"]["texte"].isupper():
                    sr = ("vedette", 0)
                if sr and sr[0] == "vedette":
                    # vedette muette pour le NER : on la force en ENTRÉE (type laissé au NER)
                    t0 = brut.strip().split("\n")[0]
                    d = pa["debut_page"] + brut.find(t0)
                    lib = re.match(r"[#\s]*", t0).end()
                    fin = d + len(t0.rstrip())
                    m = re.search(r"\s[—–]\s", t0)
                    if m:
                        fin = d + m.start()
                    pa = {**pa, "role_a_priori": "candidat",
                          "tete": {"texte": t0[lib:fin - d].strip(), "debut_page": d + lib,
                                   "fin_page": fin}}
                    role, vedette_muette = "candidat", True
                    cnt["vedettes_muettes"] += 1
                    sr = None
                if sr:
                    genre, fin_lab = sr
                    fin_lab += pa["debut_page"]
                    d = fin_lab
                    while d < pa["fin_page"] and txt[d] in "*_.  ":
                        d += 1
                    r = Ruban(textes)
                    r.ajouter(folio, d, pa["fin_page"])
                    courante_sous = {
                        "label": txt[pa["debut_page"]:fin_lab].strip().lstrip("#").strip(),
                        "rendu": "sous_rubrique_" + genre, "assemblee": False,
                        "folio": folio, "debut_page": pa["debut_page"], "fin_page": fin_lab,
                        "items": [], "paragraphes": [pa["id"]],
                    }
                    courante["sous_entrees"].append(courante_sous)
                    a_fermer.append((courante_sous, r, 0,
                                     mapper(r, page_ents, folio, d, pa["fin_page"])))
                    cnt["sous_entrees"] += 1
                    cnt["sous_rubriques_" + genre] += 1
                    continue

            # ⚠️ Faux en-tête : énumération interne rendue en paragraphe italique (§9.40). On le
            # force en CONTINUATION — sinon il coupe l'entrée et emporte toute sa suite.
            if pa["tete"] and role == "candidat":
                for deb in faux.get((vol["section_id"], folio), []):
                    if pa["tete"]["texte"].startswith(deb):
                        role, vus_faux = "suite", vus_faux | {(folio, deb)}
                        cnt["faux_entetes"] += 1
                        break

            # ⚠️ En-tête MANQUANT : le symétrique — une rubrique que rien n'a détectée, et qui
            # tombait en continuation de l'entrée précédente avec toutes ses sous-entrées.
            forcee = None
            for m in manquants.get((vol["section_id"], folio), []):
                if brut.startswith(m["texte"]) and role != "lettre":
                    d = pa["debut_page"]
                    pa = {**pa, "rendu": "clair", "role_a_priori": "candidat",
                          "tete": {"texte": m["texte"], "debut_page": d,
                                   "fin_page": d + len(m["texte"])}}
                    role, forcee = "candidat", m["type"]
                    vus_manquants.add((folio, m["texte"]))
                    cnt["entetes_forces"] += 1
                    break

            if role == "lettre":
                lettre = pa["tete"]["texte"]
                cnt["lettres"] += 1
                continue

            # ⚠️ PAGE ENTIÈREMENT SANS TYPE — 99 des 239 pages sans gras n'ont AUCUN empan
            # PER/MAT du NER : la forge règles y a échoué pour la même raison que le squelette
            # (sa règle de vedette s'appuie sur le gras). Sans garde-fou, toutes leurs têtes
            # tombent en sous-entrées et la page entière est absorbée par l'entrée précédente.
            # On préfère une entrée au TYPE INCONNU à une hiérarchie fausse : la structure est
            # ce que l'arbre doit porter, le type se corrige d'un clic ou d'une ré-inférence.
            page_muette = not any(
                x["label"] in ("PER", "MAT")
                for x in gold.get((vol["ark"], folio), []) + ner.get((vol["ark"], folio), []))
            typee = None
            if pa["tete"]:
                for e in gold.get((vol["ark"], folio), []) + ner.get((vol["ark"], folio), []):
                    if e["label"] in ("PER", "MAT") and \
                            e["start"] < pa["tete"]["fin_page"] and e["end"] > pa["tete"]["debut_page"]:
                        typee = e
                        break

            division = bool(pa["tete"]) and (
                pa["tete_assemblee"] or pa["rendu"] == "italique"
                or RE_DIVISION.match(pa["tete"]["texte"])
                # ⚠️ Les CAPITALES DE SECTION (M6, §9.12) sont une division — mais elles viennent
                # AVEC leur markup (`**MARINE.**`). Une rubrique en capitales NUES n'en a aucun :
                # c'est le seul relief dont l'imprimeur dispose, donc c'est une vedette. Sans
                # cette exception le drapeau `caps_nu` est détecté puis annulé ici même.
                # ⚠️ `forcee is None` pour la même raison, en plus fort : une tête déclarée dans
                # `entetes_manquants.csv` est un VERDICT HUMAIN sur le niveau. La rejuger ici
                # annulait la ligne de CSV en silence — `GROUPES` et `RÈGLEMENT` (1924, f0192)
                # étaient bien forcés, puis reversés en sous-entrée parce qu'ils sont en
                # capitales, et l'écran ne changeait pas.
                or (pa["tete"]["texte"].isupper() and len(pa["tete"]["texte"]) > 2
                    and not pa.get("tete_nue") and forcee is None))

            # ── Tête qui porte un renvoi (matières) : suite du § précédent, ou tête coupée
            coupe_renvoi = None
            if matieres and role == "candidat" and pa["tete"] \
                    and vol["assemblee"] != "assemblée nationale":
                prec = tous_paras[ip - 1] if ip else None
                tr = tete_a_renvoi(
                    txt, pa["tete"]["debut_page"],
                    max(pa["tete"]["fin_page"], typee["end"] if typee else 0),
                    gold.get((vol["ark"], folio), []) + ner.get((vol["ark"], folio), []),
                    textes[prec["folio"]][prec["debut_page"]:prec["fin_page"]] if prec else "")
                if tr and tr[0] == "suite":
                    role = "continuation"
                    cnt["tetes_a_renvoi_suites"] += 1
                elif tr:
                    coupe_renvoi = tr[1]

            # ── nouvelle ENTRÉE
            # ⚠️ Une tête `lettre_collee` (`QQuestions.`) ouvre une ENTRÉE même si le NER se tait :
            # la lettre de section soudée au libellé PROUVE que c'est une tête de rubrique, et le
            # silence du NER n'est ici que la conséquence de l'absence de gras (§9.14), pas un
            # verdict de niveau. Sans cette exception, la tête est bien détectée mais retombe en
            # SOUS-ENTRÉE — et les rubriques qui la suivent restent des entrées de premier niveau,
            # c'est-à-dire le défaut qu'on voulait corriger (`bpt6k2095586n/f0162`, 54 orphelines).
            if (forcee is not None
                    or typee is not None
                    or pa.get("lettre_collee")
                    # ⚠️ Même raison pour une vedette DÉSOUDÉE : le `****` prouve qu'elle était
                    # en gras, et le silence du NER n'est ici que le reflet de son propre
                    # échec — sa règle de vedette exige « gras EN TÊTE DE PARAGRAPHE », or pour
                    # l'OCR ces trois vedettes n'en formaient qu'un. Sans cette exception, elles
                    # redeviennent des sous-entrées de leur voisine de gauche, ce qu'on vient
                    # précisément de défaire.
                    or pa.get("soudee")
                    # ⚠️ Et même raison pour les capitales nues : le NER ne les annote pas
                    # (aucune de nos 177 n'est typée), son silence ne dit donc rien du niveau.
                    or pa.get("tete_nue")
                    or pa.get("rubrique_senat")
                    or vedette_muette
                    or (page_muette and pa["rendu"] in ("gras", "clair"))) \
                    and (not division or vedette_muette) and role == "candidat":
                # ⚠️ La VEDETTE va jusqu'à la fin de l'empan du NER, pas à la fin du gras.
                # `**Harcourt** (Comte d')` : la parenthèse de désambiguïsation est HORS du
                # gras, mais la forge l'inclut (convention « PER absorbe la parenthèse accolée
                # au nom », §9.12). En s'arrêtant au gras, on la laissait tomber dans le corps,
                # où elle devenait un ITEM fantôme `(Comte d').` — mesuré sur **8 284 entrées
                # (13,2 %)**. La typographie LOCALISE, l'empan du NER DÉLIMITE.
                fin_vedette = max(pa["tete"]["fin_page"],
                                  typee["end"] if typee else pa["tete"]["fin_page"])
                # ⚠️ …**mais jamais au-delà du premier CADRATIN**, sur les folios déclarés dans
                # `vedettes_cadratin.csv`. Le cadratin délimite l'item (§5.3) : la vedette qui
                # le franchit a avalé le corps de son entrée. On coupe sur le TEXTE de la page,
                # pas sur l'empan, et seulement si un libellé subsiste devant — sur les pages
                # où l'OCR fabrique un cadratin de TÊTE (`RE_CLAIR_TIRET`, §9.24), couper au
                # premier laisserait une vedette vide.
                if (vol["section_id"], folio) in cadratins or matieres:
                    d0 = pa["tete"]["debut_page"]
                    k = min((i for i in (txt.find(c, d0, fin_vedette)
                                         for c in ("\u2014", "\u2013")) if i >= 0),
                            default=-1)
                    # ⚠️ …et **le renvoi coupe aussi**, car le cadratin manque une fois sur
                    # deux. `Brard. V. Alfred Brard.`, `Enregistrement. V. Assurances.` : même
                    # débordement, même remède, mais l'OCR (ou l'imprimé) n'a mis aucun tiret —
                    # 20 entrées signalées sur 10 folios, dont 10 que le relecteur a rangées
                    # sous « après le tiret cadratin » alors qu'il n'y en a pas.
                    # ⚠️ La coupe remonte devant la PARENTHÈSE ouvrante quand le renvoi y est
                    # enfermé (`Chabert (V. Charles Chabert).`) : couper au marqueur laisserait
                    # une vedette finissant par `(`.
                    m = RE_RENVOI_VEDETTE.search(txt, d0, fin_vedette)
                    if m:
                        j = m.start()
                        while j > d0 and txt[j - 1] in " (,;":
                            j -= 1
                        if k < 0 or j < k:
                            k = j
                    tete_nue = txt[pa["tete"]["debut_page"]:k].strip() if k >= 0 else ""
                    if k >= 0 and tete_nue \
                            and tete_nue not in cadratins.get((vol["section_id"], folio), set()):
                        fin_vedette = k
                if coupe_renvoi is not None and txt[coupe_renvoi:fin_vedette].strip(" *_."):
                    fin_vedette = coupe_renvoi
                    cnt["tetes_a_renvoi_coupees"] += 1
                else:
                    coupe_renvoi = None
                debut_corps = fin_vedette
                while debut_corps < pa["fin_page"] and txt[debut_corps] in (
                        "*.  :;," if coupe_renvoi is not None else "*.  "):
                    debut_corps += 1
                r = Ruban(textes)
                r.ajouter(folio, debut_corps, pa["fin_page"])
                courante = {
                    "id": f"{vol['section_id']}#{len(entrees):05d}",
                    "vedette": txt[pa["tete"]["debut_page"]:fin_vedette].strip(),
                    "type": (typee["label"] if typee else None) or forcee,
                    # ⚠️ `capitales` se distingue de `typographie` : les deux arrivent sans type,
                    # mais pour des raisons opposées — l'une parce que la page n'a AUCUN gras et
                    # que la forge y a échoué (niveau incertain, §9.24), l'autre parce que le NER
                    # n'annote jamais une rubrique en capitales alors que la page est saine
                    # (niveau SÛR). Un flag doit nommer la relation qui casse (§9.23).
                    "source_type": ("manuel" if forcee and not typee
                                    else typee.get("_source") if typee
                                    else "vedette_muette" if vedette_muette or pa.get("rubrique_senat")
                                    else "tete_nue" if pa.get("tete_nue") else "typographie"),
                    "lettre": lettre,
                    "rendu": pa["rendu"], "folio": folio,
                    "debut_page": pa["tete"]["debut_page"], "fin_page": fin_vedette,
                    "qualites": [], "sous_entrees": [], "items": [],
                    "paragraphes": [pa["id"]],
                }
                page_ents = (gold.get((vol["ark"], folio), [])
                             + ner.get((vol["ark"], folio), []))
                ents = mapper(r, page_ents, folio, debut_corps, pa["fin_page"])
                courante["qualites"] = [
                    {"texte": e["text"], "source": e.get("_source"), "folio": folio,
                     "debut_page": e["start"], "fin_page": e["end"]}
                    for e in page_ents if e["label"] == "FCT"
                    and pa["debut_page"] <= e["start"] < min(pa["fin_page"], debut_corps + 160)]
                entrees.append(courante)
                courante_sous = None
                a_fermer.append((courante, r, 0, ents))
                cnt["entrees"] += 1
                cnt["entrees_" + (typee["label"] if typee else "SANS_TYPE")] += 1
                continue

            # ── SOUS-ENTRÉE (division typographique, ou tête que le NER laisse muette)
            if role == "candidat" and courante is not None and (division or typee is None):
                fin_label = pa["tete"]["fin_page"]
                if coupe_renvoi is not None and txt[coupe_renvoi:fin_label].strip(" *_."):
                    fin_label = coupe_renvoi
                    cnt["tetes_a_renvoi_coupees"] += 1
                else:
                    coupe_renvoi = None
                debut_corps = fin_label
                while debut_corps < pa["fin_page"] and txt[debut_corps] in (
                        "*.  :;," if coupe_renvoi is not None else "*.  "):
                    debut_corps += 1
                r = Ruban(textes)
                r.ajouter(folio, debut_corps, pa["fin_page"])
                ents = mapper(r, gold.get((vol["ark"], folio), [])
                              + ner.get((vol["ark"], folio), []),
                              folio, debut_corps, pa["fin_page"])
                courante_sous = {
                    "label": (txt[pa["tete"]["debut_page"]:fin_label].strip(" *_")
                              if fin_label != pa["tete"]["fin_page"] else pa["tete"]["texte"]),
                    "rendu": pa["rendu"],
                    "assemblee": pa["tete_assemblee"], "folio": folio,
                    "debut_page": pa["tete"]["debut_page"], "fin_page": fin_label,
                    "items": [], "paragraphes": [pa["id"]],
                }
                courante["sous_entrees"].append(courante_sous)
                a_fermer.append((courante_sous, r, 0, ents))
                cnt["sous_entrees"] += 1
                cnt["sous_entrees_assemblee"] += pa["tete_assemblee"]
                continue

            # ── CONTINUATION → rattachée au nœud ouvert (sous-entrée si elle existe)
            cible = courante_sous if courante_sous is not None else courante
            if cible is None:
                cnt["orphelins"] += 1
                continue
            for noeud, r, dep, ents in a_fermer:
                if noeud is cible:
                    r.ajouter(folio, pa["debut_page"], pa["fin_page"])
                    ents.extend(mapper(r, gold.get((vol["ark"], folio), [])
                                       + ner.get((vol["ark"], folio), []),
                                       folio, pa["debut_page"], pa["fin_page"]))
                    break
            cible["paragraphes"].append(pa["id"])
            cnt["continuations"] += 1

        fermer()
        if matieres and entrees:
            n0 = len(entrees)
            entrees = promouvoir_italiques(entrees, cnt, textes)
            cnt["entrees"] += len(entrees) - n0
            cnt["sous_entrees"] -= len(entrees) - n0
            # Type par défaut (décision Mathieu 2026-09-29) : une table de matières n'a que des
            # matières, SAUF les 4 tables « assemblée nationale » (bureau, candidats). Les vedettes
            # que le NER laisse muettes (titres, lignes en clair, pages sans gras) sont donc `MAT`.
            # `source_type` garde la trace : `typographie` = niveau encore incertain (I9).
            if vol["assemblee"] != "assemblée nationale":
                for e in entrees:
                    if e["type"] is None:
                        e["type"] = "MAT"
                        cnt["entrees_MAT_par_defaut"] += 1
            assemblee_nommee(entrees, cnt)
            legislatures_plausibles(entrees, vol["annee"], cnt)
            titre_dans_libelle(entrees, cnt)
            libelle_coupe_page(entrees, cnt)

        # ⚠️ Une ancre qui ne s'applique plus se DIT. Silencieuse, elle laisserait croire la
        # coupure neutralisée alors que le faux en-tête coupe toujours l'entrée en deux.
        for (sec, fo), debs in faux.items():
            if sec == vol["section_id"]:
                for d in debs:
                    if (fo, d) not in vus_faux:
                        print(f"   ⚠️ faux en-tête introuvable : {sec}/{fo} « {d[:40]} » "
                              f"— ligne à réexaminer")
        for (sec, fo), ms in manquants.items():
            if sec == vol["section_id"]:
                for m in ms:
                    if (fo, m["texte"]) not in vus_manquants:
                        print(f"   ⚠️ en-tête manquant introuvable : {sec}/{fo} "
                              f"« {m['texte'][:40]} » — ligne à réexaminer")

        vol["statut"] = "rempli"
        vol["entrees"] = entrees
        vol["sources_entites"] = {"ner": str(a.ner), "gold": str(a.gold)}
        vol["stats_arbre"] = dict(sorted(cnt.items()))
        del vol["a_remplir"]
        (a.sortie / chemin.name).write_text(json.dumps(vol, ensure_ascii=False, indent=1),
                                            encoding="utf-8")
        lignes.append([vol["section_id"], vol["annee"], vol["assemblee"], vol["type_table"],
                       vol["n_pages"], cnt["entrees"], cnt["entrees_PER"], cnt["entrees_MAT"],
                       cnt["sous_entrees"], cnt["items"], cnt["segments"], cnt["unites"],
                       cnt["refs"], cnt["ellipses"], cnt["ellipses_orphelines"],
                       cnt["orphelins"], vol["qc"]["monotonie"]])
        for k, v in cnt.items():
            tot[k] += v
        tot["sections"] += 1
        tot["pages"] += vol["n_pages"]

    with a.rapport.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["section_id", "annee", "assemblee", "type_table", "pages", "entrees",
                    "entrees_PER", "entrees_MAT", "sous_entrees", "items", "segments", "unites",
                    "refs", "ellipses", "ellipses_orphelines", "orphelins", "monotonie"])
        w.writerows(lignes)

    print(f"{tot['sections']} sections · {tot['pages']} pages → {a.sortie}/")
    print(f"   entrées          : {tot['entrees']:7d}   "
          f"(PER {tot['entrees_PER']} · MAT {tot['entrees_MAT']})")
    print(f"   sous-entrées     : {tot['sous_entrees']:7d}   "
          f"(dont assemblée {tot['sous_entrees_assemblee']} · en ligne "
          f"{tot['sous_entrees_inline']} · numérotées {tot['sous_entrees_numerotees']}"
          f" · législature {tot['sous_entrees_legislature']})")
    if tot["tetes_assemblee"]:
        print(f"   matières         : {tot['tetes_assemblee']} têtes d'assemblée → attribut d'item · "
              f"sous-rubriques " + " · ".join(f"{k[15:]} {v}" for k, v in sorted(tot.items())
                                               if k.startswith("sous_rubriques_")))
    print(f"   items            : {tot['items']:7d}")
    print(f"   segments         : {tot['segments']:7d}")
    print(f"   unités           : {tot['unites']:7d}")
    print(f"   renvois (refs)   : {tot['refs']:7d}")
    print(f"   ellipses `=`     : {tot['ellipses']:7d}   "
          f"(orphelines {tot['ellipses_orphelines']})")
    print(f"   continuations    : {tot['continuations']:7d}")
    print(f"   ⚠️ § orphelins   : {tot['orphelins']:7d}   (aucune entrée ouverte)")
    print(f"→ {a.rapport}")


if __name__ == "__main__":
    main()
