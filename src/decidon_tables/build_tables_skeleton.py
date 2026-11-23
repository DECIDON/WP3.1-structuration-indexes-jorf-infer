#!/usr/bin/env python3
"""Squelette des JSON arborés — étape 1/3, **sans aucune entrée** (elles viendront du NER).

    OCR propre ─→ [1] SQUELETTE (ici) ─→ [2] remplissage par le NER ─→ [3] post-édition

Ce script produit les **conteneurs** : une section de table, ses pages, et la couche
**PARAGRAPHE** avec, pour chaque paragraphe, la *zone de tête candidate* — la chaîne que le NER
devra typer. Il ne décide de rien : `entrees` est vide et chaque tête porte `type_ner: null`.

Pourquoi cette couche, et pas un fichier vide : c'est exactement la **surface de jointure** avec
la forge règles. Une entrée = un paragraphe dont la tête est typée `PER` ou `MAT` (décision
Mathieu 2026-08-12). Le paragraphe donne la POSITION, le NER donne le TYPE — c'est la mesure de
§8.4 (« PER et MAT sont typographiquement identiques ») transposée en plomberie.

⚠️ L'UNITÉ EST LA **SECTION**, JAMAIS L'ARK. Mesuré ici : **58 ARKs sur 59** contiennent à la fois
la section Chambre et la section Sénat du même volume annuel. Un arbre par ARK concaténerait deux
index alphabétiques indépendants en un seul flux : métadonnées de la section majoritaire plaquées
sur toute le volume, rupture alphabétique au raccord, et fusion de la dernière entrée de l'une
avec la première de l'autre. C'est le piège (ark, PLAGE DE FOLIOS) du §9.8, qui a déjà frappé deux
scripts de ce repo.

⚠️ **La clé de jointure avec le NER est PAGE-LOCALE** (`folio` + offsets dans la page), jamais
l'offset dans le flux de section. Conséquence voulue : rebâtir le squelette après un changement
d'exclusion (verdicts de `pages_hors_index.csv`) décale les offsets de section mais **n'invalide
aucune sortie du NER**. Les offsets de section ne servent qu'à la lecture continue.

⚠️ Le flux de section est reconstruit par les consommateurs (`"\\n\\n".join(pages)`) et **non
stocké** : 35,3 M caractères ne sont pas à dupliquer. Le champ `sha1_flux` permet à tout
consommateur de vérifier qu'il a rebâti exactement le même texte.

  python3 scripts/build_tables_skeleton.py --ocr-root ocr_tables_propre \\
      --csv 4GOLD_tables_noms_COMPLET.csv --output-dir trees_tables
"""
from __future__ import annotations

import argparse
import bisect
import csv
import hashlib
import json
import re
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path

# ── Rendus de la vedette : QUATRE, pas un (mesuré §9.5bis sur 23 332 §) ──────────────────────
RE_PARA = re.compile(r"[^\n][^\n]*(?:\n(?!\s*\n)[^\n]*)*")
RE_TITRE = re.compile(r"^(#{1,6})[ \t]*([^\n]*)")
RE_GRAS = re.compile(r"^\*\*(.+?)\*\*", re.S)
RE_ITAL = re.compile(r"^\*(?!\*)(.+?)\*", re.S)
# vedette dont l'OCR a perdu le gras (§8.5-6) : « Armez. — Parle : … »
RE_CLAIR = re.compile(r"^([A-ZÉÈÀÇÂÎÔÜ][^.\n]{1,60})\.\s*(?:—|V(?:oy)?\.)")
# ⚠️ Variante à CADRATIN DE TÊTE : sur une page où le gras a entièrement disparu, l'OCR rend
# chaque entrée « — Caoutchouche. — Dép. d'un proj. … » — le tiret précède la vedette. Sans
# cette variante, AUCUNE tête n'est vue et toute la page est absorbée en continuation par la
# dernière entrée de la page précédente (vécu : `bpt6k20956029/f0139`, 50 entrées perdues).
# ⚠️ Réservée aux pages SANS AUCUN gras : sur les pages qui en ont, ce motif attraperait
# **1,58 % des continuations** (425 sur 26 939) et fabriquerait autant de fausses vedettes.
RE_CLAIR_TIRET = re.compile(r"^[—\-]\s*([A-ZÉÈÀÇÂÎÔÜ][^.\n]{1,60})\.\s*(?:—|V(?:oy)?\.)")
# ⚠️ **Lettre de section COLLÉE à la vedette** — `QQuestions.`, `IImpositions locales
# extraordinaires.` : Chandra soude le séparateur de lettre (§9.5bis) au libellé de rubrique qui
# le suit, et rend le tout **en texte nu**. Le paragraphe échappe alors à tout : pas de markup
# (ni gras, ni titre), rien derrière la tête donc `RE_CLAIR` ne mord pas, et le NER se tait — il
# tombe en continuation, et **toutes les rubriques de la page deviennent des entrées de premier
# niveau** au lieu d'être ses sous-entrées (vécu `bpt6k2095586n/f0162`, 54 entrées orphelines).
# C'est le même mode d'échec que §9.41, mais avec une PREUVE dans la donnée : aucun mot français
# ne commence par une lettre doublée, donc le doublement signe le collage. Mesuré sur les 3 079
# pages : **6 occurrences, 0 ambiguïté** (5 × `QQuestions.`, 1 × `IImpositions…`) — assez net
# pour une règle, là où §9.41 devait passer par un CSV faute de signal.
RE_LETTRE_COLLEE = re.compile(r"^([A-ZÉÈÀÇÂÎÔÜ])\1([a-zéèêàâîôûç][^.\n]{0,60}\.)\s*$")

VERDICTS_EXCLUANTS = ("ecarter", "a_part", "supprim")

# ⚠️ MESURÉ ICI (2026-08-12) — dans les volumes déclarés « chambre et sénat », une tête en gras
# valant exactement « Chambre. » ou « Sénat. » n'est PAS une vedette mais une SOUS-ENTRÉE : le
# volume indexe par matière, et chaque matière est scindée par assemblée. Elles pèsent 2 443
# têtes (3,4 % du gras), dont 2 431 sur les deux seules sections concernées — 49 % et 63 % de
# leur gras. Les compter comme vedettes effondre la monotonie alphabétique de la section
# (0,49 et 0,51 ; 0,77 et 0,69 une fois retirées, le reste étant des collisions de clé).
# ⚠️ Conséquence pour le remplissage : en schéma MERGED (LOC+ORG+MAT → MAT), le NER typera
# « Chambre. » en MAT — sans ce drapeau, 2 443 entrées fantômes de premier niveau.
RE_TETE_ASSEMBLEE = re.compile(r"^(chambre|senat)$")

# ⚠️ **Vedettes SOUDÉES** — `**Intérêt légal. — V. Taux.****Intérêts de l'agriculture. — V.
# Questions.****Interpellations.**` : Chandra colle plusieurs vedettes en gras dans UN paragraphe,
# sans le moindre séparateur. `RE_GRAS` étant non gourmand, seule la PREMIÈRE est vue ; les autres
# disparaissent dans le corps de la première, et tout ce qui suit (ici 38 interpellations en
# italique) s'accroche à la mauvaise entrée.
# La signature est mécanique et sans ambiguïté : `****` = fermeture immédiatement suivie d'une
# ouverture. On coupe **au milieu des quatre étoiles** — chaque fragment redevient un `**…**`
# bien formé, que le détecteur de tête traite sans cas particulier, et les offsets restent ceux
# du `.md` (on ne réécrit rien, on découpe).
# Mesuré sur les 3 079 pages : **32 soudures, 7 pages** — dont 6 sont une lettre d'alphabet collée
# (`**U****Unions civiques.`), d'où le lookahead sur la capitale plutôt qu'un point obligatoire.
RE_SOUDURE = re.compile(r"\*\*\*\*(?=[A-ZÉÈÀÇÂÎÔÜ])")
# Une capitale ISOLÉE en gras est un séparateur d'alphabet, jamais une vedette : 84 dans le
# corpus, toutes des lettres de section (`C`, `E`, `J`, `K`…). Sans cette règle, `J` (1885 sénat,
# f0143) ouvrait une entrée qui avalait ses 17 voisines — le résidu déjà noté au §9.26.
RE_UNE_LETTRE = re.compile(r"^[A-ZÉÈÀÇÂÎÔÜ]$")

# ⚠️ Rubrique SANS RELIEF : un paragraphe nu — ni gras, ni italique, ni titre — que l'imprimeur
# a composé en CAPITALES (`OCTROIS.`, `INTERPELLATIONS`) ou en casse normale suivie d'un point
# (`Vérification de pouvoirs.`). Hors de portée de `RE_CLAIR` (qui exige un `—` ou un `V.`
# DERRIÈRE la tête, or il n'y a rien derrière) et de `RE_CLAIR_TIRET` (réservé aux pages sans
# aucun gras) : le paragraphe tombait en continuation, et toutes les rubriques-filles qui le
# suivent devenaient des entrées de premier niveau.
RE_CAPS_NU = re.compile(r"^[^*#<>\n]{3,70}$")
# Les faux positifs nomment la PUBLICATION, pas une matière — un titre de volume qui démarre en
# plein milieu d'une page.
RE_CAPS_TITRE = re.compile(r"TABLE DES|[ÉE]BATS PARLEMENTAIRES|DOCUMENTS PARLEMENTAIRES"
                           r"|CHAMBRE (DES|LES) D[ÉE]PUT[ÉE]S")
# ⚠️ Le BLOC-TITRE d'ouverture de volume, écarté du seul cas NON sandwiché (cf. la 2ᵉ passe).
# `SÉNATEURS` **nu** est une vraie rubrique (suffrage, 1922) ; c'est `SÉNATEURSA`, avec la lettre
# de section soudée, qui est un titre — d'où le `[A-Z]` obligatoire là et optionnel ailleurs.
RE_CAPS_BLOC = re.compile(
    r"^(ANN[ÉE]E \d{4}|TABLE ANALYTIQUE[A-Z]?|S[ÉE]NATEURS[A-Z]|D[ÉE]PUT[ÉE]S[A-Z]?"
    r"|MINISTRES,.*|PROJETS, RAPPORTS ET PROPOSITIONS DE LOI[A-Z]?|S[ÉE]NAT\W{0,3})$")
# La lettre de section soudée en tête (`QQUESTIONS`) — variante tout-capitales de
# `RE_LETTRE_COLLEE`, qui exige une minuscule après la lettre doublée et ne mord donc pas ici.
RE_CAPS_DOUBLEE = re.compile(r"^([A-ZÉÈÀÇÂÎÔÜ])\1(?=[A-ZÉÈÀÇÂÎÔÜ]{2})")


# Un LIBELLÉ qui se termine par un renvoi est un ITEM, pas une rubrique (§9.23 : « un renvoi
# signe un acte »). ⚠️ « contient un chiffre » serait trop fort et rejetterait `Budget de 1913.`
# ou `Exercice 1887.` : c'est la FORME du renvoi qu'on reconnaît, pas la présence d'un nombre.
RE_REF_LIBELLE = re.compile(r"[,;]\s*(p\.\s*)?\d|n[°o]\s*\d")


def tete_nue(para: str) -> str | None:
    """Rubrique composée SANS relief : `"caps"`, `"casse"`, ou None. (Contenu seul, contexte à part.)

    Deux compositions pour un même geste d'imprimeur — donner un titre de rubrique sans gras :
    les CAPITALES (`OCTROIS.`, `INTERPELLATIONS`) et la casse normale suivie d'un point
    (`Vérification de pouvoirs.`, `Assistance médicale gratuite.`). Toutes deux sont hors de
    portée de `RE_CLAIR` (qui exige un `—` ou un `V.` **derrière** la tête, or il n'y a rien
    derrière) et de `RE_CLAIR_TIRET` (réservé aux pages sans aucun gras, §9.24).

    ⚠️ **Ne rien exiger de la ponctuation finale du côté CAPITALES.** Une première version
    refusait les têtes se terminant par un point — exactement le cas d'une vedette (`OCTROIS.`,
    `Abattoirs.`) : la condition était à l'envers et laissait passer `INTERPELLATIONS` en ratant
    `OCTROIS.` Côté casse normale le point est au contraire **requis** : c'est lui qui distingue
    un libellé d'un fragment de prose en continuation.
    ⚠️ Et le `—` n'est interdit **que** du côté casse normale : `CHEMINS DE FER. — CONTRATS DE
    TRAVAIL` est une vraie rubrique en capitales.
    """
    s = para.strip()
    if not RE_CAPS_NU.match(s) or not s[:1].isupper():
        return None
    lettres = [c for c in s if c.isalpha()]
    if len(lettres) < 3:
        return None
    if all(c.isupper() for c in lettres):
        return None if RE_CAPS_TITRE.search(s) else "caps"
    if not s.endswith(".") or "—" in s or ";" in s or RE_REF_LIBELLE.search(s):
        return None
    return "casse"


def fragments(para: str, dp: int) -> list[tuple[str, int, bool]]:
    """Découpe un paragraphe aux soudures `****` → [(texte, offset page, issu d'une soudure)].

    Le drapeau ne vaut que pour les fragments 2..n : le premier est le paragraphe d'origine.
    """
    if not para.startswith("**"):
        return [(para, dp, False)]
    bornes = [0] + [m.start() + 2 for m in RE_SOUDURE.finditer(para)] + [len(para)]
    return [(para[a:b], dp + a, i > 0)
            for i, (a, b) in enumerate(zip(bornes, bornes[1:]))]


# ── Pages où un SAUT DE LIGNE vaut une rupture de paragraphe ───────────────────────────────────
# ⚠️ Chandra rend parfois toute une page en 2-3 gros paragraphes, les entrées n'étant séparées que
# par un saut de ligne DUR (`  \n`). Les têtes ne sont alors JAMAIS en début de paragraphe, donc
# aucune n'est vue : sur `bpt6k2095600g/f0172`, les 20 départements disparaissent et
# `Alpes (Basses-)` avale 119 items (signalé en relecture).
# Le motif est **rarissime — 2 pages sur 3 079, 45 étiquettes** — et surtout AMBIGU DE NIVEAU : sur
# f0137 ce sont des VEDETTES, sur f0172 des SOUS-ENTRÉES. Aucune règle ne tranche ça toute seule →
# liste explicite, même méthode que `troncatures_ocr.csv` et `pages_hors_index.csv`.
FICHIER_LIGNES = "lignes_en_paragraphes.csv"
RE_LIGNE_TETE = re.compile(r"\n ?(?=[A-ZÉÈÀÇÂÎÔÜ][^.\n]{1,45}\.\s+—\s)")
# ⚠️ Variante `gras` du même accident, un cran plus loin : la page a perdu jusqu'au saut de LIGNE,
# et les têtes sont soudées bout à bout sans le moindre séparateur (`… n° 111.**Candidatures
# électorales.**`). `RE_SOUDURE` n'en voit qu'une partie — elle exige `****`, or l'ouverture suit
# souvent la fermeture d'un ITALIQUE (`*Enquête parlementaire.***Calamités publiques.**`). Le
# discriminant est l'ABSENCE D'ESPACE avant l'ouverture : un gras de corps d'entrée en a toujours
# un (`— **Rapp. de petit**, 653`, §5.1). L'étoile qui précède est ADMISE — c'est le cas le plus
# fréquent — et couper devant les deux dernières étoiles laisse un italique bien fermé d'un côté,
# un gras bien ouvert de l'autre ; sur un `****` résiduel, c'est exactement la coupe de
# `RE_SOUDURE`. Mesuré sur les 3 079 pages : **9 pages, 89 soudures**, dont 60 sur la seule
# `bpt6k6478547q/f0190` — d'où la liste explicite plutôt qu'une règle générale.
RE_GRAS_SOUDE = re.compile(r"(?<=[^\s])\*\*(?=[A-ZÉÈÀÇÂÎÔÜ])")
# Variante `article` (tables matières) : une LOI DE FINANCES rendue en lignes, dont les articles
# `**Art. 78.** — …` (gras ou non) ne sont pas en tête de paragraphe — `RE_LIGNE_TETE` ne voit pas
# une étiquette qui commence par des étoiles. On ne coupe QUE devant `Art. N` : les titres d'article
# non numérotés (amendements disjoints) restent dans l'article qui précède (1920 f0202, 2026-10-20).
RE_LIGNE_ARTICLE = re.compile(r"\n ?(?=\*{0,2}Art\. \d)")


def charger_lignes_paragraphes(racine: Path = Path(".")) -> dict[tuple[str, str], str]:
    """→ {(ark, folio): mode}. `mode` vaut `ligne` (défaut) ou `gras` (cf. `RE_GRAS_SOUDE`)."""
    p = racine / FICHIER_LIGNES
    if not p.exists():
        return {}
    with p.open(encoding="utf-8") as f:
        return {(r["ark"], r["folio"]): (r.get("mode") or "ligne").strip() or "ligne"
                for r in csv.DictReader(f)}


def couper_lignes(morceaux: list[tuple[str, int, bool]],
                  mode: str = "ligne") -> list[tuple[str, int, bool]]:
    """Redécoupe chaque morceau là où la page a perdu sa frontière de paragraphe.

    `ligne` : aux sauts de ligne qui précèdent une étiquette `Xxx. — `.
    `gras`  : devant chaque ouverture de gras SOUDÉE au texte qui la précède.
    `article` : aux sauts de ligne qui précèdent `Art. N` (cf. `RE_LIGNE_ARTICLE`).
    """
    out = []
    for para, dp, soudee in morceaux:
        if mode == "gras":
            # ⚠️ La coupe tombe AVANT les deux étoiles (`m.start()`), pas après : chaque fragment
            # doit rester un `**…**` bien formé, sans quoi `tete_candidate` ne le reconnaît plus
            # et l'entrée est perdue en silence. Même principe que la coupe au milieu des quatre
            # étoiles de `RE_SOUDURE` — les offsets restent ceux du `.md`.
            bornes = [0] + [m.start() for m in RE_GRAS_SOUDE.finditer(para)] + [len(para)]
        elif mode == "article":
            bornes = [0] + [m.end() for m in RE_LIGNE_ARTICLE.finditer(para)] + [len(para)]
        else:
            bornes = [0] + [m.end() for m in RE_LIGNE_TETE.finditer(para)] + [len(para)]
        for i, (a, b) in enumerate(zip(bornes, bornes[1:])):
            if para[a:b].strip():
                # ⚠️ En mode `gras`, les fragments 2..n SONT des vedettes dessoudées, au même
                # titre que celles de `RE_SOUDURE` : ils doivent porter le drapeau, sinon le
                # remplissage les laisse en SOUS-ENTRÉE faute d'empan NER (§5.2 — la forge exige
                # « gras en tête de paragraphe », or pour l'OCR il n'y avait qu'un paragraphe).
                # Mesuré sur f0190 : 18 vedettes retrouvées contre 1 sans le drapeau.
                marque = (soudee or i > 0) if mode == "gras" else (soudee and i == 0)
                out.append((para[a:b], dp + a, marque))
    return out


def cle_alpha(s: str) -> str:
    """Clé de collation : sans accent, sans casse, sans markup — pour la continuité I8."""
    s = re.sub(r"^[*#\s]+", "", s).strip()
    s = "".join(c for c in unicodedata.normalize("NFD", s) if unicodedata.category(c) != "Mn")
    return re.sub(r"[^a-z]", "", s.lower())


def tete_candidate(para: str, page_sans_gras: bool = False) -> tuple[str, int, int] | None:
    """→ (rendu, début, fin) de la zone de tête **dans le paragraphe**, ou None.

    C'est une zone CANDIDATE : le NER dira si elle est PER, MAT, ou rien du tout. On ne coupe
    pas ici entre vedette et sous-entrée — l'italique est les deux selon le contexte (§9.5bis)
    et trancher sans le type serait deviner.
    """
    m = RE_TITRE.match(para)
    if m:
        return "titre", m.start(2), m.end(2)
    m = RE_GRAS.match(para)
    if m:
        return "gras", m.start(1), m.end(1)
    m = RE_ITAL.match(para)
    if m:
        return "italique", m.start(1), m.end(1)
    m = RE_CLAIR.match(para)
    if m:
        return "clair", m.start(1), m.end(1)
    # La tête est le libellé SEUL : la 2ᵉ capitale lui appartient, la 1ʳᵉ est le séparateur de
    # lettre. On coupe donc à `start(2) - 1` — l'empan reste vérifiable au caractère sur le
    # `.md`, et la lettre parasite ne pollue pas la clé de collation.
    m = RE_LETTRE_COLLEE.match(para)
    if m:
        return "lettre_collee", m.start(2) - 1, m.end(2)
    if page_sans_gras:
        m = RE_CLAIR_TIRET.match(para)
        if m:
            return "clair", m.start(1), m.end(1)
    return None


def monotonie(cles: list[str]) -> float:
    """Part des têtes appartenant à la plus longue sous-suite non décroissante (patience sort).

    ⚠️ Indicateur, jamais verdict : la collation d'époque n'est pas ASCII (`Aix (Ville d')`
    avant `Aix (Etablissement…)`) et la clé écrase la ponctuation, donc des quasi-doublons se
    croisent. Médiane du corpus : 0,94.
    """
    t: list[str] = []
    for x in cles:
        i = bisect.bisect_right(t, x)
        if i == len(t):
            t.append(x)
        else:
            t[i] = x
    return round(len(t) / max(len(cles), 1), 3)


def decouper_alphabets(suite: list[tuple[str, str]], gain_min: float = 0.08) -> list[str]:
    """→ folios où l'alphabet REDÉMARRE. Un volume annuel peut enchaîner plusieurs index dans
    une même section déclarée : `bpt6k2095600g` porte la 7ᵉ puis la 8ᵉ législature (rupture
    annoncée par le titre « HUITIÈME LÉGISLATURE ») puis un index par département — monotonie
    0,578 d'un bloc, 0,917 une fois coupé. On DÉTECTE et on SIGNALE ; on ne scinde pas la
    section, car le périmètre déclaré (le CSV) reste l'autorité sur l'assemblée et le type.
    """
    coupes: list[str] = []
    for _ in range(3):
        bornes = [None] + sorted({f for f, _ in suite})
        cle_actuelle = sorted(set(coupes))
        blocs_actuels = _blocs(suite, cle_actuelle)
        base = sum(monotonie(b) * len(b) for b in blocs_actuels) / max(len(suite), 1)
        best, best_f = base, None
        for f in bornes[1:]:
            if f in coupes:
                continue
            blocs = _blocs(suite, sorted(set(coupes + [f])))
            if any(len(b) < 20 for b in blocs):
                continue
            sc = sum(monotonie(b) * len(b) for b in blocs) / max(len(suite), 1)
            if sc > best:
                best, best_f = sc, f
        if best_f is None or best - base < gain_min:
            break
        coupes.append(best_f)
    return sorted(coupes)


def _blocs(suite: list[tuple[str, str]], coupes: list[str]) -> list[list[str]]:
    restantes = set(coupes)          # une coupe s'ouvre UNE fois, au 1ᵉʳ paragraphe de son folio
    out: list[list[str]] = [[]]
    for f, k in suite:
        if f in restantes:
            restantes.discard(f)
            if out[-1]:
                out.append([])
        out[-1].append(k)
    return [b for b in out if b]


def charger_sections(chemin: Path) -> list[dict]:
    out = []
    for r in lire_csv(chemin):
        try:
            ark = r["first_folio_url"].split("/12148/")[1].split("/")[0]
            f1 = int(r["first_folio_url"].split("/f")[-1].split(".")[0])
            f2 = int(r["last_folio_url"].split("/f")[-1].split(".")[0])
        except (IndexError, KeyError, ValueError):
            continue
        out.append({"ark": ark, "folio_premier": f1, "folio_dernier": f2,
                    "annee": r["year"].strip(), "assemblee": r["assembly"].strip(),
                    "type_table": r["type"].strip()})
    return sorted(out, key=lambda s: (s["ark"], s["folio_premier"]))


def lire_csv(p: Path) -> list[dict]:
    """⚠️ Ces CSV font l'aller-retour par le tableur de Mathieu, qui les réécrit en `;`
    (locale FR). Deviner le séparateur sur l'en-tête évite un `KeyError` à chaque retour."""
    lignes = p.read_text(encoding="utf-8").splitlines()
    if not lignes:
        return []
    sep = ";" if lignes[0].count(";") > lignes[0].count(",") else ","
    return list(csv.DictReader(lignes, delimiter=sep))


def charger_exclusions(racine: Path) -> tuple[dict, dict]:
    """→ (pages hors index {(ark,folio): ligne}, doublons {(ark,folio): folio gardé})."""
    hors = {}
    p = racine / "pages_hors_index.csv"
    if p.exists():
        for r in lire_csv(p):
            hors[(r["ark"], int(r["folio"][1:]))] = r
    doub = {}
    p = racine / "doublons_exclusion.csv"
    if p.exists():
        for r in lire_csv(p):
            doub[(r["ark"], int(r["folio_ecarte"]))] = int(r["folio_garde"])
    return hors, doub


def construire(sec: dict, fichiers: dict[int, Path], hors: dict, doub: dict,
               lignes_para: dict | None = None) -> dict:
    lignes_para = lignes_para or {}
    ark = sec["ark"]
    attendus = list(range(sec["folio_premier"], sec["folio_dernier"] + 1))

    pages, manquantes, exclues, textes, off = [], [], [], [], 0
    for n in attendus:
        f = fichiers.get(n)
        if f is None:
            motif = ("doublon de f%04d" % doub[(ark, n)]) if (ark, n) in doub else "absent du corpus"
            manquantes.append({"folio": f"f{n:04d}", "motif": motif})
            continue
        h = hors.get((ark, n))
        verdict = (h or {}).get("verdict_manuel", "").strip()
        if verdict and verdict.lower().startswith(VERDICTS_EXCLUANTS):
            exclues.append({"folio": f"f{n:04d}", "verdict": verdict,
                            "categorie": h.get("categorie", "")})
            continue
        txt = f.read_text(encoding="utf-8")
        pages.append({"folio": f"f{n:04d}", "car": len(txt),
                      "debut_flux": off, "fin_flux": off + len(txt),
                      "hors_index": (h or {}).get("categorie") if h else None,
                      "verdict": verdict or None, "n_paragraphes": 0})
        textes.append(txt)
        off += len(txt) + 2

    flux = "\n\n".join(textes)

    paragraphes, stats = [], Counter()
    for pg, txt in zip(pages, textes):
        n_para = 0
        sans_gras = "**" not in txt          # 239 pages du corpus
        pg["sans_gras"] = sans_gras
        morceaux = [f for mp in RE_PARA.finditer(txt)
                    for f in fragments(mp.group(0), mp.start())]
        if (sec["ark"], pg["folio"]) in lignes_para:
            morceaux = couper_lignes(morceaux, lignes_para[(sec["ark"], pg["folio"])])
        i0 = len(paragraphes)
        for para, dp, soudee in morceaux:
            t = tete_candidate(para, sans_gras)
            rendu, tete, collee = ("aucun", None, False)
            if t:
                rendu, a, b = t
                # ⚠️ `lettre_collee` n'est pas un 5ᵉ rendu : c'est du `clair` PROUVÉ. On rend le
                # rendu au vocabulaire existant (les filtres aval testent `gras|titre|clair`) et
                # on garde la preuve dans un drapeau à part — sinon toute liste de rendus déjà
                # écrite ailleurs laisserait ces 6 têtes au bord du chemin.
                collee = rendu == "lettre_collee"
                rendu = "clair" if collee else rendu
                tete = {"debut_page": dp + a, "fin_page": dp + b, "texte": para[a:b].strip()}
            # un titre d'1-2 caractères est un séparateur de LETTRE, jamais une vedette
            # (règle indépendante du niveau `#`, mesurée §9.5bis) — et une capitale ISOLÉE en
            # gras en est un aussi (84 cas, toutes des lettres de section).
            role, asm = "continuation", False
            if tete:
                k = cle_alpha(tete["texte"])
                lettre = ((rendu == "titre" and len(k) <= 2)
                          or (rendu == "gras" and RE_UNE_LETTRE.match(tete["texte"].strip())))
                role = "lettre" if lettre else "candidat"
                asm = bool(RE_TETE_ASSEMBLEE.match(k))
            paragraphes.append({
                "id": f"{pg['folio']}p{n_para:03d}", "folio": pg["folio"],
                "debut_page": dp, "fin_page": dp + len(para),
                "debut_flux": pg["debut_flux"] + dp, "fin_flux": pg["debut_flux"] + dp + len(para),
                "car": len(para), "rendu": rendu, "role_a_priori": role,
                "tete": tete, "tete_assemblee": asm, "type_ner": None, "tiret": "—" in para,
                "lettre_collee": collee, "soudee": soudee and role == "candidat",
                "tete_nue": None,
            })
            stats[rendu] += 1
            stats[role] += 1
            stats["tete_assemblee"] += asm
            n_para += 1
        pg["n_paragraphes"] = n_para

        # ⚠️ **Le contexte fait la preuve, pas le contenu.** Le motif « paragraphe en capitales
        # nues » sort 515 fois et ramasse tout le bloc-titre d'ouverture (`TABLE`, `DES`,
        # `ANNÉE 1939`), qui vit en RUN de lignes de titre. La rubrique, elle, est **adjacente à
        # une tête en gras** — c'est le flux de l'index.
        # Deux régimes, et c'est la force de la preuve qui les sépare :
        #   • **sandwichée** entre deux têtes en gras (181) → admise d'office, aucun titre de
        #     volume ne se trouve dans cette position ;
        #   • **adjacente d'un seul côté** (34) → admise SAUF si elle nomme la publication
        #     (`RE_CAPS_BLOC`, 14 écartés). Ce régime est indispensable : le contenu d'une
        #     rubrique peut être de la prose (`OCTROIS.` → « Projets de loi relatifs à… »), et
        #     une rubrique peut ouvrir une page dont le § précédent est une continuation.
        for k, (para, dp, _) in enumerate(morceaux):
            pa = paragraphes[i0 + k]
            kind = tete_nue(para) if pa["rendu"] == "aucun" else None
            if kind is None:
                continue
            av = k > 0 and morceaux[k - 1][0].startswith("**")
            ap = k + 1 < len(morceaux) and morceaux[k + 1][0].startswith("**")
            if not (av or ap):
                continue
            if not (av and ap) and kind == "caps" and RE_CAPS_BLOC.match(para.strip()):
                continue
            s = para.strip()
            a = para.index(s)
            # lettre de section soudée en tête : elle sort de l'empan, pas de la clé de collation
            a, s = (a + 1, s[1:]) if RE_CAPS_DOUBLEE.match(s) else (a, s)
            pa.update(rendu="clair", role_a_priori="candidat", tete_nue=kind,
                      tete={"debut_page": dp + a, "fin_page": dp + a + len(s), "texte": s})
            stats["aucun"] -= 1
            stats["continuation"] -= 1
            stats["clair"] += 1
            stats["candidat"] += 1
            stats["tete_nue_" + kind] += 1

    # QC alphabétique — sur les têtes de vedette PLAUSIBLES seulement : l'italique est ambigu
    # (vedette ou sous-entrée, §9.5bis) et les têtes d'assemblée sont des sous-entrées.
    suite = [(pa["folio"], cle_alpha(pa["tete"]["texte"])) for pa in paragraphes
             if pa["role_a_priori"] == "candidat" and not pa["tete_assemblee"]
             and pa["rendu"] in ("gras", "titre", "clair") and cle_alpha(pa["tete"]["texte"])]
    coupes = decouper_alphabets(suite) if len(suite) >= 60 else []
    qc = {
        "n_tetes_alphabetiques": len(suite),
        "monotonie": monotonie([k for _, k in suite]),
        "alphabets": [{"debut_folio": (["" ] + coupes)[i] or (pages[0]["folio"] if pages else None),
                       "n_tetes": len(b), "monotonie": monotonie(b)}
                      for i, b in enumerate(_blocs(suite, coupes))],
        "ruptures_alphabet": coupes,
    }

    return {
        "section_id": f"{ark}_f{sec['folio_premier']:04d}-f{sec['folio_dernier']:04d}",
        "ark": ark, "annee": sec["annee"], "assemblee": sec["assemblee"],
        "type_table": sec["type_table"],
        "folio_premier": f"f{sec['folio_premier']:04d}",
        "folio_dernier": f"f{sec['folio_dernier']:04d}",
        "statut": "squelette",
        "source_ocr": "ocr_tables_propre",
        "n_pages_attendues": len(attendus), "n_pages": len(pages),
        "pages_manquantes": manquantes, "pages_exclues": exclues,
        "car_flux": len(flux),
        "sha1_flux": hashlib.sha1(flux.encode("utf-8")).hexdigest(),
        "regle_flux": 'chr(10)*2 .join(pages dans l\'ordre des folios)',
        "qc": qc,
        "stats_paragraphes": dict(sorted(stats.items())),
        "pages": pages, "paragraphes": paragraphes,
        "entrees": [],
        "a_remplir": ["entrees (têtes typées PER/MAT par la forge règles)",
                      "sous-entrees, segments, unites", "refs PAG/DOC", "PER de corps"],
    }


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ocr-root", type=Path, default=Path("ocr_tables_propre"))
    ap.add_argument("--csv", type=Path, default=Path("4GOLD_tables_noms_COMPLET.csv"))
    ap.add_argument("--output-dir", type=Path, default=Path("trees_tables"))
    ap.add_argument("--racine", type=Path, default=Path("."), help="Où lire les CSV d'exclusion.")
    ap.add_argument("--rapport", type=Path, default=Path("tables_sections.csv"))
    a = ap.parse_args()

    sections = charger_sections(a.csv)
    hors, doub = charger_exclusions(a.racine)
    lignes_para = charger_lignes_paragraphes(a.racine)

    dispo: dict[str, dict[int, Path]] = defaultdict(dict)
    for d in a.ocr_root.iterdir():
        if not d.is_dir():
            continue
        for pg in d.iterdir():
            if re.fullmatch(r"f\d{4}", pg.name):
                f = pg / f"{pg.name}.md"
                if f.exists() and f.stat().st_size:
                    dispo[d.name][int(pg.name[1:])] = f

    # ⚠️ Un folio peut appartenir à DEUX sections (bords jointifs : `bpt6k2095583d` f112 est à la
    #    fois la section « assemblée nationale » d'une page et le début de la section « sénat »).
    #    On le laisse dans les deux et on le SIGNALE — l'écraser en silence perdrait une section.
    appartenance = Counter()
    for s in sections:
        for n in range(s["folio_premier"], s["folio_dernier"] + 1):
            appartenance[(s["ark"], n)] += 1
    partages = [k for k, v in appartenance.items() if v > 1]

    a.output_dir.mkdir(parents=True, exist_ok=True)
    lignes, tot = [], Counter()
    for s in sections:
        vol = construire(s, dispo.get(s["ark"], {}), hors, doub, lignes_para)
        (a.output_dir / f"{vol['section_id']}.json").write_text(
            json.dumps(vol, ensure_ascii=False, indent=1), encoding="utf-8")
        st = vol["stats_paragraphes"]
        lignes.append([vol["section_id"], vol["ark"], vol["annee"], vol["assemblee"],
                       vol["type_table"], vol["n_pages_attendues"], vol["n_pages"],
                       len(vol["pages_manquantes"]), len(vol["pages_exclues"]),
                       vol["car_flux"], len(vol["paragraphes"]),
                       st.get("candidat", 0), st.get("continuation", 0), st.get("lettre", 0),
                       st.get("gras", 0), st.get("italique", 0), st.get("titre", 0),
                       st.get("clair", 0), st.get("tete_assemblee", 0),
                       vol["qc"]["monotonie"], len(vol["qc"]["alphabets"]),
                       ";".join(vol["qc"]["ruptures_alphabet"]), vol["sha1_flux"][:12]])
        tot["sections"] += 1
        for k in ("n_pages", "car_flux"):
            tot[k] += vol[k]
        tot["paragraphes"] += len(vol["paragraphes"])
        tot["manquantes"] += len(vol["pages_manquantes"])
        tot["exclues"] += len(vol["pages_exclues"])
        for k, v in st.items():
            tot[k] += v

    with a.rapport.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["section_id", "ark", "annee", "assemblee", "type_table", "pages_attendues",
                    "pages", "manquantes", "exclues", "car", "paragraphes", "candidats",
                    "continuations", "lettres", "gras", "italique", "titre", "clair",
                    "tetes_assemblee", "monotonie", "n_alphabets", "ruptures", "sha1"])
        w.writerows(lignes)

    print(f"{tot['sections']} sections écrites dans {a.output_dir}/")
    print(f"   pages           : {tot['n_pages']}  (manquantes {tot['manquantes']}, "
          f"exclues par verdict {tot['exclues']})")
    print(f"   caractères      : {tot['car_flux']:,}".replace(",", " "))
    print(f"   paragraphes     : {tot['paragraphes']}")
    n = max(tot["paragraphes"], 1)
    print(f"     têtes candidates : {tot['candidat']:6d}  ({tot['candidat']/n:5.1%})")
    print(f"     continuations    : {tot['continuation']:6d}  ({tot['continuation']/n:5.1%})")
    print(f"     lettres          : {tot['lettre']:6d}")
    print("   rendus : " + " · ".join(f"{k} {tot[k]}" for k in
                                      ("gras", "italique", "titre", "clair", "aucun")))
    print(f"     dont têtes d'assemblée (sous-entrées) : {tot['tete_assemblee']}")
    mono = sorted(float(l[19]) for l in lignes if int(l[6]))
    if mono:
        print(f"   monotonie alphabétique : médiane {mono[len(mono) // 2]:.3f}"
              f" · {sum(1 for m in mono if m < 0.80)} section(s) < 0.80 (à vérifier)")
    multi = [l for l in lignes if l[20] > 1]
    if multi:
        print(f"   {len(multi)} section(s) enchaînant plusieurs alphabets : "
              + ", ".join(f"{l[0]}→{l[21]}" for l in multi))
    if partages:
        print(f"⚠️  {len(partages)} folio(s) appartenant à deux sections : "
              + ", ".join(f"{k[0]}/f{k[1]:04d}" for k in partages))
    print(f"→ {a.rapport}")


if __name__ == "__main__":
    main()
