"""Extracteur DÉTERMINISTE (règles/regex) pour les **TABLES NOMINATIVES** — labels PER, MAT, FCT.

Corpus = GT `TABLES` (51 pages, `project-24-…_TABLES.json`), texte = `.md` natif Chandra 2
(markup `**gras**` / `*ital*` conservé). Cible = la GT **MERGED** (`LOC` + `ORG` + `MAT` → `MAT`),
seule configuration où le typage se réduit à « **PER vs MAT** » (décision Mathieu, cf. 11e/12e jets
GLiNER-bi `TABLES-MERGED`). Le mode non fusionné reste disponible (`merge=False`) mais n'est PAS
la cible : les règles n'y séparent pas LOC/ORG/MAT.

Rien n'est appris ici : lexiques fermés + automate de segmentation. Aucun modèle, aucun poids.

════════════════════════════════════════════════════════════════════════════════════════════
FORMES OBSERVÉES DANS LE GOLD (mesuré sur les 51 pages — c'est ce que les règles exploitent)
════════════════════════════════════════════════════════════════════════════════════════════

**F1 — Tout PER/MAT est une VEDETTE, en tête de paragraphe.**
    PER 799/799 · LOC 89/89 · ORG 223/223 · MAT 302/331 (les 29 restants sont en corps de
    paragraphe = hors de portée d'une règle de vedette). Une table nominative est un index :
    chaque paragraphe s'ouvre sur son entrée, en gras, suivie d'un point puis d'un cadratin.

        **Allain-Targé**, député de la Seine, ministre des finances. — Parle dans la discuss. …
        **Contrat d'association**. — Adopt., après déclaration de l'urgence, d'un proj. de loi …

**F2 — Le gras localise, il ne type pas.** PER et MAT sont typographiquement IDENTIQUES
    (`**Lefébure.**` vs `**Automobiles.**`). Le gras donne donc les FRONTIÈRES gratuitement ;
    tout le travail de la règle est le TYPAGE.
    ⚠️ Chandra a PERDU le gras sur 13 pages → 3,9 % des vedettes
    sont en texte clair : d'où le repli `VEDETTE_PLAIN` ci-dessous, sinon on perd ces pages.

**F3 — `table_type == "noms"` ⇒ PER, sans exception** (446 vedettes / 21 pages, 0 MAT).
    Le typage n'est réellement en jeu que sur les 30 pages `noms et matières` (353 PER / 614 MAT).
    C'est une métadonnée de corpus (`data.meta.table_type`, issue du CSV de scraping), disponible
    en production — mais EXOGÈNE au texte : la variante `notype` la désactive pour mesurer son
    apport réel.

**F4 — Le prédicat qui suit le cadratin type l'entrée** (lexique fermé, mesuré) :
        Parle 389 PER / 0 MAT · Est 108/0 · Dépose 33/0 · Son 31/0 · Demande 30/1 · Prend 14/0
        Dépôt 9/160 · Dép. 5/65 · Projet 0/30 · Transmission 0/12 · Reprise 0/9
    Un verbe à sujet humain ⇒ PER ; un nom d'acte parlementaire ⇒ MAT.

**F5 — Un renvoi `— V. *…*` / `— Voy. *…*` ⇒ MAT** (234 MAT / 8 PER = 96,7 %).

**F6 — Une apposition de fonction ⇒ PER** (97 PER / 0 MAT : précision 100 %).
    C'est aussi la source des FCT.

**F7 — FCT : 256/257 dans la ZONE VEDETTE, tous avant le premier cadratin.** Le vocabulaire est
    un lexique fermé de ~20 têtes : ministre 68 · député 65 · sénateur 48 · commissaire 18 ·
    directeur 17 · sous-secrét(aire) 15 · président 5 · garde 4 · inamovible 4 · conseiller 3 …

**F8 — La position du FCT vis-à-vis du GRAS est ARBITRAIRE, sa DÉLIMITATION ne l'est pas.**
    (C'était l'inquiétude de Mathieu — elle est fondée sur la typographie, infondée sur le gold.)
    Les quatre dispositions coexistent :
        `**Allain-Targé**, député de la Seine, …`          FCT hors du gras
        `**Catusse, directeur des contributions …**`        FCT dans le gras
        `**Chautemps** (Camille), *ministre de l'intérieur*` FCT en italique
        `**Bourgeois** (député de la Vendée)`               FCT entre parenthèses
    → la règle IGNORE `*` et `(` `)` et se fie au LEXIQUE. Ce qui tranche l'inclusion dans PER
    d'une parenthèse, c'est son premier mot, et là c'est parfaitement déterministe (mesuré) :
        INCLUSE dans PER : prénoms (Paul 21, Louis 14, Jules 11 …), `de`, `le`, `comte`,
                           `marquis`, `général` 5, `vice-amiral` …
        EXCLUE (= FCT)   : `député` 44, `sénateur` 14, `inamovible` 4 — et RIEN d'autre.
    Autrement dit : une fonction CIVILE entre parenthèses sort du PER, un grade MILITAIRE ou un
    titre de noblesse y reste. D'où les deux lexiques distincts `FCT_HEADS` / `FCT_PAREN_HEADS`.

**F9 — Frontières.** Le gold est en forme « entité nue » (D15) : bords rognés de `* . , ; : = « »`
    + parenthèse enveloppante, mais markup INTERNE conservé (`Cloué** (le vice-amiral)`, 204 spans
    à 2,2 %). On réplique donc `normalize_borders` de `make_tables.py` VERBATIM (voir plus bas) —
    sans ça, chaque prédiction rate le HIPE-strict d'un caractère.

════════════════════════════════════════════════════════════════════════════════════════════
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field, replace

# ══════════════════════════════════════════════════════════════════════════════════════════
# §1. Normalisation des bords — COPIE VERBATIM de NER_label-studio/make_tables.py (D2/D15/D16).
#     Le gold a été produit par ces fonctions ; les appliquer aux prédictions garantit que
#     l'écart mesuré est un écart de DÉCISION, pas un écart de convention de rognage.
# ══════════════════════════════════════════════════════════════════════════════════════════
WHITESPACE = {" ", "\t", "\n"}
PUNCT = {".", ",", ";", ":", "=", "«", "»"}
STARS = {"*"}
BORDER_BARE = WHITESPACE | PUNCT | STARS
NEVER_REMOVED = {"(", ")", "-", "'", "’"}
assert not (BORDER_BARE & NEVER_REMOVED)


def trim_span(full_text, start, end, remove=BORDER_BARE):
    ns, ne = start, end
    while ns < ne and full_text[ns] in remove:
        ns += 1
    while ne > ns and full_text[ne - 1] in remove:
        ne -= 1
    return (start, end) if ns >= ne else (ns, ne)


def wraps_whole_span(txt):
    if not (txt.startswith("(") and txt.endswith(")")):
        return False
    depth = 0
    for i, ch in enumerate(txt):
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i == len(txt) - 1
    return False


def strip_wrapping_parens(full_text, start, end, remove=BORDER_BARE):
    s, e = start, end
    for _ in range(4):
        if not wraps_whole_span(full_text[s:e]):
            break
        ns, ne = trim_span(full_text, s + 1, e - 1, remove)
        if ns >= ne:
            break
        s, e = ns, ne
    return s, e


def resolve_orphan_paren(full_text, start, end, remove=BORDER_BARE):
    s, e = start, end
    for _ in range(4):
        txt = full_text[s:e]
        no, nc = txt.count("("), txt.count(")")
        if no == nc:
            break
        if nc > no and txt.endswith(")"):
            s, e = trim_span(full_text, s, e - 1, remove)
            continue
        if no > nc and txt.startswith("("):
            s, e = trim_span(full_text, s + 1, e, remove)
            continue
        break
    return (start, end) if s >= e else (s, e)


def normalize_borders(full_text, start, end, remove=BORDER_BARE):
    """Enchaîne trim / parenthèse enveloppante / orpheline jusqu'à point fixe (make_tables.py)."""
    s, e = trim_span(full_text, start, end, remove)
    for _ in range(4):
        before = (s, e)
        s, e = strip_wrapping_parens(full_text, s, e, remove)
        s, e = resolve_orphan_paren(full_text, s, e, remove)
        s, e = trim_span(full_text, s, e, remove)
        if (s, e) == before:
            break
    return s, e


# ══════════════════════════════════════════════════════════════════════════════════════════
# §2. Lexiques FERMÉS (aucun n'est appris : ce sont les têtes lexicales relevées dans le gold,
#     toutes de fréquence ≥ 1, plus quelques variantes orthographiques évidentes de l'époque).
# ══════════════════════════════════════════════════════════════════════════════════════════

# F7 — têtes de FONCTION acceptées dans une apposition (quel que soit le markup autour).
FCT_HEADS = (
    r"ministres?|députés?|deputés?|sénateurs?|senateurs?|commissaires?|directeurs?|"
    r"sous-secr[ée]t(?:aire)?s?\.?|secrétaires?|présidents?|présid\.|prés\.|vice-présidents?|"
    r"garde des sceaux|inamovible|conseillers?|rapporteurs?|doyen|gouverneurs?|préfets?|"
    r"ambassadeurs?|chargé|sous-chef|chef de|général de division|maires?|questeurs?"
)

# F8 — sous-ensemble CIVIL : seules ces têtes font SORTIR une parenthèse du PER.
#      (Mesuré : député 44, sénateur 14, inamovible 4 — et rien d'autre. Les grades militaires
#       et titres nobiliaires entre parenthèses restent DANS le PER.)
FCT_PAREN_HEADS = (
    r"députés?|deputés?|sénateurs?|senateurs?|inamovible|ministres?|commissaires?|"
    r"sous-secr[ée]t(?:aire)?s?\.?|directeurs?"
)

# ── §2ter — CONVENTIONS DU GOLD NORMALISÉ (357 pages, 2026-08-13). Additif : tout ce qui suit
#    n'est actif que sous les interrupteurs de `TablesConfig` introduits pour la variante `norm`.
#    Les variantes livrées avant restent BYTE-IDENTIQUES.
#
# N1 — FCT = ce que la personne EST, jamais l'ÉVÉNEMENT par lequel elle l'est devenue.
#      Mesuré : 0 FCT gold ne commence par `élu`/`réélu`/`nommé`, et 20 FCT prédits débordaient
#      sur `, élu par l'arrondissem. de …` / `,** est nommé commissaire du Gouvernement, 518`.
#      → la virgule SÉPARE aussi quand un verbe d'événement suit (le segment produit n'a pas de
#        tête de fonction, il n'est donc pas émis).
FCT_EVENT = (r"(?:est\s+|a\s+été\s+)?(?:élu|elu|réélu|reélu|nommé|nommée|proclamé|décédé|admis|"
             r"remplacé|démissionn\w*|invalidé|réintégré)")
RE_FCT_EVENT = re.compile(rf"^\**\s*{FCT_EVENT}\b", re.I)

# N2 — une parenthèse à tête de fonction ne SORT du PER que si elle porte un COMPLÉMENT.
#      Mesuré sur le gold normalisé : `(député du Nord)` 44 + `(sénateur de la Somme)` 14 → FCT ;
#      `(Inamovible)` 45 + `(député)` 5 → ABSORBÉS dans le PER (désambiguïsation, cf. convention
#      « PER absorbe la parenthèse »). 103 cas sur 105 suivent la présence/absence de complément.
def _paren_has_complement(para: str, i: int) -> bool:
    """`para[i]` est un `(` : son contenu porte-t-il plus que la seule tête de fonction ?"""
    depth = 0
    for j in range(i, len(para)):
        if para[j] == "(":
            depth += 1
        elif para[j] == ")":
            depth -= 1
            if depth == 0:
                return len(_strip_markup(para[i + 1:j]).split()) > 1
    return len(_strip_markup(para[i + 1:]).split()) > 1

# N3 — têtes de fonction ABRÉGÉES / manquantes relevées dans le gold normalisé (43 FCT non
#      couverts par `FCT_HEADS`, dominés par `dép. de la Seine` et les fonctions administratives).
FCT_HEADS_EXT = (
    FCT_HEADS + r"|dép\.|dépt\.|députe|membres? de|chefs? d[eu]|administrateurs?|maîtres? des|"
    r"médecins? d[eu]|contrôleurs?|inspecteurs?|cadi|génér\.|gouv\.|vice-amiral|amiral|colonel|"
    r"lieutenant|capitaine|trésorier|receveur|procureur|avocat général|premier président|"
    r"sous-chefs? d[eu]|faisant fonctions?|greffier|archiviste|bibliothécaire"
)

# N4 — TÉMOIN MINUSCULE. Un noyau de vedette dont le premier mot s'écrit aussi en MINUSCULE
#      ailleurs dans le corpus est un nom COMMUN (donc MAT) ; un patronyme n'apparaît jamais en
#      minuscule. Mesuré sur les 357 pages : témoin ⇒ MAT 1457 / PER 176 ; pas de témoin ⇒
#      PER 5171 / MAT 996. Seul, c'est un signal moyen ; en DERNIER étage de la cascade (là où
#      la version précédente retombait sur la morphologie, précision 0,143) il est décisif.
#      ⚠️ Dérivé du TEXTE du corpus, jamais du gold — donc disponible au déploiement et neutre
#      vis-à-vis du LOVO (aucune étiquette n'entre dans sa construction).
LOWER_WITNESS: set[str] | None = None
_RE_WORD = re.compile(r"[A-Za-zÀ-ÿ][\wÀ-ÿ'’\-]+")


def build_witness(texts, min_n: int = 3) -> set[str]:
    """Vocabulaire des mots vus en MINUSCULE au moins `min_n` fois dans `texts`."""
    from collections import Counter
    c = Counter()
    for t in texts:
        for w in _RE_WORD.findall(t):
            if w[0].islower():
                c[w.lower()] += 1
    return {w for w, n in c.items() if n >= min_n}


def set_witness(witness) -> None:
    """Injecte le témoin (appelé par `evaluate_tables_rules.py` / `infer_tables.py`)."""
    global LOWER_WITNESS
    LOWER_WITNESS = set(witness) if witness is not None else None


def _has_witness(core: str) -> bool | None:
    """True/False si le 1er mot du noyau a/n'a pas de témoin minuscule ; None si pas de témoin
    chargé (⇒ l'étage est neutre, la cascade se comporte comme avant)."""
    if LOWER_WITNESS is None:
        return None
    m = _RE_WORD.match(_strip_markup(core))
    return None if not m else m.group(0).lower() in LOWER_WITNESS

# F4 — prédicats à sujet HUMAIN (le verbe du paragraphe) ⇒ PER.
PRED_PER = (
    r"parle|parlé|est|sont|dépose|déposent|déposé|demande|demandent|son|sa|ses|prend|prennent|"
    r"répond|répondent|donne|donnent|interpelle|interpellent|lit|présente|présentent|obtient|"
    r"incident|rapp\.|dépôts|décès|remercie|annonce|proteste|adresse|signale|renouvelle|"
    r"fait |soutient|retire|monte|préside|assiste|s'excuse|excuse|nommé|élu|admis|proclamé"
)

# F4 — actes parlementaires (noms) ⇒ MAT.
PRED_MAT = (
    r"dépôt|dép\.|projet|proposition|propos\.|proj\.|transmission|reprise|adopt\.|adoption|"
    r"discuss\.|discussion|présentat\.|présentation|décl\.|déclaration|rapport de|pétition|"
    r"nouvelle|suite|prise en|communication de|lecture d|renvoi|1<sup>re|2<sup>e|3<sup>e|"
    r"délib\.|délibération|urgence|scrutin|vote|question|interpell"
)

# F5 — renvoi de type « V. *Autre entrée* » ⇒ MAT.
RE_VREF = re.compile(r"^\**\s*(?:V\.|Voy\.|Voir)\s", re.I)

# Mots-outils français : leur présence en tête de vedette dit « syntagme nominal commun » ⇒ MAT.
# (Complément de F4 pour les entrées sans prédicat exploitable.)
MAT_FUNCTION_WORDS = re.compile(
    r"^(?:les?|la|des|du|de la|de l'|aux?|un|une|d')\s", re.I
)

RE_FCT_HEAD = re.compile(rf"^\W*(?:{FCT_HEADS})\b", re.I)
RE_FCT_HEAD_EXT = re.compile(rf"^\W*(?:{FCT_HEADS_EXT})", re.I)   # N3 (`dép.` : pas de `\b` final)
RE_FCT_PAREN = re.compile(rf"^\(\s*\**\s*(?:{FCT_PAREN_HEADS})\b", re.I)
RE_PRED_PER = re.compile(rf"^\**\s*(?:{PRED_PER})\b", re.I)
RE_PRED_MAT = re.compile(rf"^\**\s*(?:{PRED_MAT})", re.I)

# Une ligne de « lettrine » (`A`, `B`, `— C —`) ou un titre courant en capitales : pas une vedette.
# Les 2 assemblées et leurs organes : 176 vedettes gold (toutes ORG → MAT après fusion) contre
# 1 seule PER. Liste LITTÉRALE et fermée — c'est le seul « gazetteer » du module, et il tient en
# une ligne parce que ces tables n'indexent que deux institutions.
RE_INSTITUTION = re.compile(
    r"^(?:la |le |l')?(?:chambre(?: des députés)?|sénat|assemblée nationale|congrès|"
    r"bureau (?:du sénat|de la chambre))$", re.I)

RE_LETTRINE = re.compile(r"^[\s—\-*]*[A-ZÀ-Þ]{1,3}[\s—\-*.]*$")
RE_ALLCAPS = re.compile(r"^[^a-zà-ÿ]{12,}$")


# ══════════════════════════════════════════════════════════════════════════════════════════
# §3. Configuration (table externe — aucune constante de décision en dur)
# ══════════════════════════════════════════════════════════════════════════════════════════
@dataclass
class TablesConfig:
    """Interrupteurs de variante. Aucun n'est un paramètre CONTINU ajusté sur les données :
    ce sont des choix de conception, activés/désactivés pour mesurer leur apport (ablation)."""

    merge_loc_org: bool = True      # LOC + ORG + MAT → MAT (la cible)
    use_table_type: bool = True     # F3 — `noms` ⇒ tout PER (métadonnée de corpus, exogène)
    use_predicate: bool = True      # F4 — prédicat après le cadratin
    use_vref: bool = True           # F5 — renvoi « V. *…* » ⇒ MAT
    use_fct_apposition: bool = True  # F6 — une apposition de fonction ⇒ PER
    emit_fct: bool = True           # produire les spans FCT
    emit_head: bool = True          # produire les spans PER/MAT
    plain_vedette: bool = True      # F2 — repli sur les pages où Chandra a perdu le gras

    # ── §7 — RÉFÉRENCES (PAG / DOC). `emit_ref=False` par DÉFAUT : les variantes PER/MAT/FCT
    #    livrées avant le 2026-08-11 restent BYTE-IDENTIQUES.
    emit_ref: bool = False          # produire les spans PAG/DOC
    doc_parl: bool = True           # R1 — cadre `(Doc. parl. n° N)`
    doc_renvoi: bool = True         # R2 — renvoi `V. *Questions écrites*, n° N`
    doc_ital: bool = True           # R3 — même cadre SANS le `V.` de tête
    enum_ban: bool = True           # R5 — zone d'énumération `articles 36, 37, 38` interdite

    # ── §2ter — conventions du gold NORMALISÉ (357 pages). Tous `False`/`"off"` par DÉFAUT :
    #    les variantes livrées avant le 2026-08-13 restent byte-identiques.
    fct_heads_ext: bool = False     # N3 — têtes de fonction abrégées (`dép.`, `chef du`, …)
    fct_stop_event: bool = False    # N1 — couper avant `élu par…` / `est nommé…`
    paren_complement: bool = False  # N2 — parenthèse SANS complément ⇒ reste dans le PER
    witness: str = "off"            # N4 — témoin minuscule : off | fallback | strong
    no_italic_vedette: bool = False  # N5 — sous-entrées en italique : jamais annotées
    page_start_guard: bool = False  # N6 — pas de vedette « repli » au 1er § d'une page
    zone_close_ext: bool = False    # N7 — `=` et `Voy.` ferment aussi la zone vedette
    # N3bis — `sénateur inamov., ministre …` : traiter le point suivi d'une virgule comme une
    # ABRÉVIATION (et non comme la fin de la zone vedette) récupère 16 FCT de chaînes à trois
    # appositions, mais allonge ailleurs des zones qui devaient s'arrêter : MESURÉ −0,0021 de
    # micro sur le gold normalisé. Gardé disponible, DÉSACTIVÉ dans `norm`.
    abbrev_dot: bool = False

    # ── §2quater — tables « MATIÈRES/SUJETS » (gold relecture 26 p., 2026-09-29). Tous `False`
    #    par DÉFAUT : les variantes livrées avant restent byte-identiques. Les trois interrupteurs
    #    `mat_*` et `renvoi_num_ban` / `doc_parl_ext` ne jouent QUE sur une page matières hors
    #    « assemblée nationale » (cf. `is_matieres_page`) ; ailleurs la variante retombe sur ses
    #    autres interrupteurs (`mat5` ≡ `norm5` sur les tables de noms et sur les 4 tables AN).
    matieres: bool = False          # M1 — toute vedette ⇒ MAT, jamais PER ni FCT
    mat_muettes: bool = True        # M2 — vedettes muettes : italique en tête de §, titre `###`
    renvoi_num_ban: bool = False    # M4 — `n° N` hors cadre `Doc. parl.` : ni DOC ni PAG
    emit_num: bool = False          # M5 — `n° N` d'une cible de renvoi ⇒ NUM (un empan/numéro)
    doc_inline: bool = False        # M4ter — `projet de loi n° 870`, `(n° 316)` ⇒ DOC
    doc_parl_ext: bool = False      # M4bis — variantes du cadre DOC (`n<sup>o</sup>`, `Document n°`)
    drop_empty: bool = False        # M6 — jamais d'empan fait de seuls caractères de bord (`**`)
    # M7 — renvoi de page EXPLICITE (`p. N`, `page N`, `pages N`) hors position d'item. Joue sur
    #      TOUTE page `matières/sujets`, y compris les 4 tables AN (hors `_MATIERES_FIELDS`) ;
    #      jamais sur une table de noms (`mat6` ≡ `mat5` sur les golds TABLES).
    pag_ext: bool = False

    labels: tuple[str, ...] = ("PER", "MAT", "FCT")

    name: str = "default"
    notes: str = ""


# ══════════════════════════════════════════════════════════════════════════════════════════
# §2bis. RÉFÉRENCES — `PAG` (page) et `DOC` (document parlementaire).      [ajouté 2026-08-11]
#
# Les notes de travail posaient que « PAG est un nombre nu, indiscernable d'un millésime SANS
# MODÈLE ». MESURÉ sur le gold, cette prémisse est fausse — mais pas pour la raison qu'on
# croyait. Les trois constats qui fondent ces règles :
#
# **R0 — le marqueur explicite est effectivement inutilisable** (la prémisse avait raison sur ce
#     point) : 98,4 % des PAG et 97,6 % des DOC n'ont ni `p.` ni `n°` ni `Doc.` collé devant.
#     Et la VALEUR ne sépare rien : les DOC vont de 1 à 7569 et recouvrent toute la plage des
#     PAG → aucun seuil numérique n'est possible, et on n'en pose aucun.
#
# **R1 — mais la POSITION sépare tout.** Un renvoi de pagination est un ITEM DE LISTE : il est
#     délimité à gauche par `,` `;` `(` `:` ou un début de ligne, et à droite par `,` `;` `.`
#     `)` `(` `—` `=` ou une fin de ligne. Ce seul critère, sans aucun lexique, donne déjà
#     P=0,944 R=0,951 sur les 7326 PAG. Les 3195 nombres NON annotés (29 % des 11032 tokens
#     numériques de la page) sont écartés par cette position seule dans leur immense majorité :
#     un millésime vit à l'intérieur d'un syntagme (`du 31 décembre 1907`), pas en position
#     d'item. C'est ça qui rend le millésime discernable — le contexte de PONCTUATION, pas la
#     valeur. Résiduel mesuré : 11 millésimes plausibles restent (0,15 % des prédictions).
#
# **R2 — `DOC` a deux cadres syntaxiques fermés**, et rien d'autre (292 empans) :
#         `(Doc. parl. n° 1893)`                    239 occurrences — cadre parenthétique
#         `V. *Questions écrites*, n° 36`            37 — renvoi vers un autre index
#     ⚠️ L'empan gold du renvoi commence au `V.`, PAS au titre — même quand un autre renvoi
#     s'intercale (`V. *Armée.* — *Interpellations (Chambre),* n° 47` est UN seul DOC).
#     ⚠️ `n°` SINGULIER ⇒ un seul numéro dans le cadre, les suivants de la liste sont des DOC
#     SÉPARÉS (`n° 17, 19` → 2 empans) ; `nos` PLURIEL ⇒ toute la liste dans un seul empan
#     (`nos 14, 67, 75` → 1 empan). Le gold est cohérent là-dessus, c'est donc une règle.
#     DOC ne vit que dans 3 volumes sur 17 (1912, 1916, 1924) — et les deux cadres n'apparaissent
#     JAMAIS dans les 14 autres : aucun faux positif cross-volume à craindre.
#
# **R3 — le seul vrai piège est l'ÉNUMÉRATION À TÊTE NON PAGINALE** : `articles 36, 37, 38 et
#     39`, `Nos 43, 44, 45, 46…`. Écarter la tête ne suffit pas — seul le PREMIER numéro touche
#     la tête, les suivants sont en position d'item parfaite. Il faut donc bannir la ZONE
#     entière. À elle seule cette règle vaut +0,018 de micro (0,969 → 0,987), et sans elle un
#     unique volume (1924) produit 274 faux positifs pour 192 PAG gold.
#     ⚠️ Tête au PLURIEL uniquement : `l'art. 13, 1091` est un article SUIVI d'une page, pas une
#        liste d'articles. La marque du pluriel est ce qui distingue les deux (mesuré).
#
# **R4 — frontières** : mêmes `normalize_borders` que le reste du module (F9). Le `p.` de tête
#     est DANS l'empan quand il est présent (`p. 1210`), les plages aussi (`p. 47 à 51`).
# ══════════════════════════════════════════════════════════════════════════════════════════
_NUM = r"\d+"
_RANGE = rf"(?:\s*(?:à|et|-|–)\s*(?:{_NUM}|suiv(?:ants?)?\.?))?"

# R2 — cadre parenthétique `Doc. parl. [n°] N [et annexe]` (tolère `Doc. parl., n° 44`).
RE_DOC_PARL = re.compile(
    rf"Doc(?:ument)?s?\.?\s*parl(?:ement\w*)?\.?\s*[,;]?\s*(?:n[°ºo]s?\.?)?\s*{_NUM}"
    rf"(?:\s*et\s+annexes?)?", re.I)
# R2 — renvoi `V. … Questions|Interpellations … n°/nos N[, M…]` (l'empan part du `V.`).
RE_DOC_RENVOI = re.compile(
    rf"V(?:oy)?\.[^\n]{{0,90}}?(?:Questions?|Interpellations?)[^\n]{{0,40}}?"
    rf"(n[°ºo]s|n[°ºo])\.?\s*({_NUM}(?:\s*,\s*{_NUM})*)", re.I)
# R2 — même cadre en item de liste, SANS le `V.` de tête (`— *Questions orales (Sénat),* n° 1`).
RE_DOC_ITAL = re.compile(
    rf"(?:Questions?|Interpellations?)[^\n]{{0,40}}?(n[°ºo]s|n[°ºo])\.?\s*"
    rf"({_NUM}(?:\s*,\s*{_NUM})*)", re.I)

# R1 — candidat PAG : nombre en POSITION D'ITEM (le `p.` de tête et la plage sont dans l'empan).
RE_REF_CAND = re.compile(
    rf"(?:(?<=[,;(:])|(?<=^)|(?<=\n))\s*\**\s*(p{{1,2}}\.\s*)?({_NUM}){_RANGE}", re.M)
RE_REF_RIGHT = re.compile(r"^\s*\**\s*(?:[,;.)(\[\]—–=]|$)")
# tête collée à gauche qui disqualifie le nombre (article, chapitre, numéro, pétition).
RE_REF_LEFT_BAD = re.compile(
    r"(?:\b(?:art|chap|tit|liv|sect|pétition|petition)\w*\.?|§|n[°ºo]s?\.?)\s*\**\s*$", re.I)
RE_REF_SUP = re.compile(r"^\s*(?:<sup>|\^)")     # `1<sup>re</sup>` : un ordinal, pas une page
# R3 — zone d'énumération à tête PLURIELLE : interdite sur toute sa longueur.
RE_REF_ENUM_BAN = re.compile(
    rf"\b(?:art(?:icle)?s|arts\.|chap(?:itre)?s|tit(?:re)?s|liv(?:re)?s|sect(?:ion)?s|"
    rf"pétitions|petitions|n[°ºo]s)\.?\s*{_NUM}(?:\s*\**\s*(?:,|;|et)\s*\**\s*{_NUM})*", re.I)


def _doc_num_list(start_num: int, nums: str, plural: bool):
    """Découpe la liste de numéros d'un cadre DOC (R2) : `n° 17, 19` → (fin du 1er, [span de 19])
    si SINGULIER ; `nos 14, 67, 75` → (fin du dernier, []) si PLURIEL."""
    ms = list(re.finditer(_NUM, nums))
    if plural:
        return ms[-1].end(), []
    return ms[0].end(), [(start_num + m.start(), start_num + m.end()) for m in ms[1:]]


# ── §2quater — M4 : dans les tables MATIÈRES, le `n° N` qui suit une cible de renvoi
#    (`V. *Interpellations (Chambre)*, n° 11`, `*Budget de 1914 : Loi de finances*, n° 63`) est le
#    numéro de la sous-entrée DANS la rubrique cible : ni un document, ni une page ⇒ classe `NUM`
#    (M5, gold v2). DOC = le numéro d'IMPRESSION : cadre `Doc. parl. n° N` + `doc_inline` (M4ter). Le cadre gagne ses variantes relevées sur les 1 716 pages :
#    `n<sup>o</sup>` 179, `Document n° N` 6 700 (1937-1939, DOC dans le gold v2), `Doc. n° N` 4.
_NO = r"n(?:[°ºo]s?|<sup>os?</sup>)\.?"
RE_DOC_PARL_EXT = re.compile(
    rf"Doc(?:ument)?s?\.?\s*(?:parl(?:ement\w*)?\.?\s*[,;]?\s*(?:{_NO})?|[,;]?\s*{_NO})\s*{_NUM}"
    rf"(?:\s*et\s+annexes?)?", re.I)
# Toute liste `n° N[, M][ et P]` hors d'un cadre DOC : zone bannie au PAG.
RE_RENVOI_NUM = re.compile(
    rf"\b{_NO}\s*\**\s*{_NUM}(?:\s*\**\s*(?:,|et)\s*\**\s*{_NUM})*",
    re.I)


# M5 — marque de renvoi : un `V.` gouverne toute la liste de son § (règle du builder, §13). Le
#      cadratin n'est pas obligatoire (`**Politique du Gouvernement.** V. *Interpellations…*`).
RE_VMARK = re.compile(r"(?:^|[—.*:;])[ \t]*\**[ \t]*(?:V|Voy|Voir)\.\s", re.M)
# M4ter — numéro d'IMPRESSION cité dans la phrase : `projet de loi n° 870`, `rapport
#      supplémentaire n° 1937`, ou seul entre parenthèses `(n° 316)`.
RE_DOC_INLINE_LEFT = re.compile(
    r"(?:\b(?:projets?|propositions?)\s+de\s+(?:loi|résolution)|\brapports?(?:\s+supplémentaires?)?"
    r"|\bavis|\()\s*$", re.I)


def _para_start(text: str, i: int) -> int:
    """Début du § qui contient `i`. Un saut de ligne précédé de deux blancs (`  \\n`, retour
    DOUX du markdown Chandra) ne ferme pas le § (`V. *In-  \\nterpellations (Sénat)*, n° 7`)."""
    j = i
    while True:
        k = text.rfind("\n", 0, j)
        if k < 0:
            return 0
        if not text[max(0, k - 2):k] == "  ":
            return k + 1
        j = k


def _extract_num_inline(text: str, frames, cfg: TablesConfig) -> list[Span]:
    """M5 / M4ter — les listes `n° N` hors cadre `Doc. parl.` : NUM après un `V.` du même §, DOC
    si un nom de document (ou une parenthèse seule) les précède, RIEN sinon (pétitions…)."""
    out: list[Span] = []
    for m in RE_RENVOI_NUM.finditer(text):
        if any(m.start() < b and m.end() > a for a, b in frames):
            continue
        line = text[_para_start(text, m.start()):m.start()]
        vm = None
        for vm in RE_VMARK.finditer(line):
            pass
        # Un renvoi ne contient JAMAIS de page ni de document : un `p. N` / `Doc.` entre le `V.` et
        # la liste veut dire que le `V.` gouvernait un AUTRE item (page rendue d'un bloc, 1917 f0164).
        if cfg.emit_num and vm and not re.search(r"\bp\.\s*\d|\bDoc", line[vm.end():]):
            nums = re.finditer(_NUM, m.group(0)[re.match(_NO, m.group(0), re.I).end():])
            off = m.start() + re.match(_NO, m.group(0), re.I).end()
            out += [("NUM", off + n.start(), off + n.end()) for n in nums]
        elif cfg.doc_inline and not re.match(r"n(?:[°ºo]s|<sup>os)", m.group(0), re.I):
            left = RE_DOC_INLINE_LEFT.search(line)
            end = m.start() + re.search(_NUM, m.group(0)).end()
            # la parenthèse seule ne vaut que si elle se referme juste après : `(n° 316)`
            if left and (not left.group(0).endswith("(") or text[end:end + 1] == ")"):
                out.append(("DOC", m.start(), end))
    return out


def _extract_doc(text: str, cfg: TablesConfig):
    """(spans DOC, cadres consommés). Les cadres servent aussi à protéger leurs numéros du
    candidat PAG : un `n° 1893` dans un `Doc. parl.` n'est jamais une page."""
    out: list[Span] = []
    frames: list[tuple[int, int]] = []
    if cfg.doc_parl:
        for m in (RE_DOC_PARL_EXT if cfg.doc_parl_ext else RE_DOC_PARL).finditer(text):
            out.append(("DOC", m.start(), m.end()))
            frames.append((m.start(), m.end()))
    if cfg.renvoi_num_ban:                  # M4 — aucun DOC hors du cadre `Doc. parl.`
        return out + _extract_num_inline(text, frames, cfg), frames
    for enabled, rx in ((cfg.doc_renvoi, RE_DOC_RENVOI), (cfg.doc_ital, RE_DOC_ITAL)):
        if not enabled:
            continue
        for m in rx.finditer(text):
            if any(m.start() < b and m.end() > a for a, b in frames):
                continue
            off, extra = _doc_num_list(m.start(2), m.group(2),
                                       plural=m.group(1).lower().endswith("s"))
            out.append(("DOC", m.start(), m.start(2) + off))
            out += [("DOC", a, b) for a, b in extra]
            frames.append((m.start(), m.end()))
    return out, frames


# ── §2quinquies — M7 : renvoi de page EXPLICITE (tables matières, 2026-09-29, `mat6`). Le candidat
#    PAG exige une position d'item (R1) ; mais quand le marqueur `p.`/`page` est ÉCRIT, la position
#    n'a plus rien à discriminer : `adoption p. 989`, `*Aéronautique.* p. 5548`, `Discussion, page
#    1926`, `pages 34, 238` (le 1ᵉʳ numéro), `p. 589: examen`, `p. 5217 bis`. Mesuré sur les 1 716
#    pages : 477 `p. N` sans virgule devant, ~200 `page(s) N`, tous hors de portée de R1.
#    Seuls pièges, tous deux relevés sur le corpus :
#    - le POURCENTAGE `3 p. 100`, `3 1/2 p. 100`, `55 centimes p. 100`, `(p. 100 or …)` : `p. 100`
#      (ou `p. 400`, sa lecture OCR : 4 cas) avec un nombre / `centimes` devant ou un mot derrière.
#      ⚠️ Un nombre devant ne suffit PAS : `loi du 16 octobre 1919 p. 43`, `n° 50 et 54 p. 2395`,
#      `l'article 98 p. 4146` sont des pages (9 cas, tous ≠ 100) ;
#    - le NOTA `la note concernant les pages 3145 à 3144` (bpt6k6438616d) : un renvoi n'a jamais
#      d'article devant (`les pages`), un nota si ;
#    - `Doc. parl. p. N`, cf. `RE_PAG_DOCPARL_LEFT`.
RE_PAG_EXPLICIT = re.compile(rf"\b(?:pp?\.|pages?\b)\s*({_NUM}){_RANGE}", re.I)
RE_PAG_PERCENT_LEFT = re.compile(r"(?:\d|\bcentimes?|\bcents?)\s*\**\s*$", re.I)
RE_PAG_ARTICLE_LEFT = re.compile(r"\b(?:les|des|aux|la|le|l'|l’|de|à)\s*$", re.I)
# `(Doc. parl. p. 2877)` : 6 cas, 1913-1936. Pas une page : la suite des numéros (`(Doc. parl. p.
# 2877)` puis `Rapport (Doc. parl. 2907)`, 1917 f0127) dit un numéro d'impression dont le `n°` a été
# lu `p.` par l'OCR. Laissé SANS type (ni PAG ni DOC) : décision renvoyée au builder.
RE_PAG_DOCPARL_LEFT = re.compile(r"\bDoc(?:ument)?s?\.?\s*parl(?:ement\w*)?\.?\s*$", re.I)


def _extract_pag_explicit(text: str, frames, bans, taken) -> list[Span]:
    out: list[Span] = []
    for m in RE_PAG_EXPLICIT.finditer(text):
        s, e = m.start(), m.end()
        left = text[max(0, s - 26):s]
        word = m.group(0)[:4].lower() == "page"
        if ((not word and m.group(1) in ("100", "400")                    # `3 p. 100`,
                 and (RE_PAG_PERCENT_LEFT.search(left)                     # `5 p. 400` (OCR),
                      or re.match(r"\s+[a-zà-ÿ]", text[e:e + 3])))         # `(p. 100 or 1909`
                or (word and RE_PAG_ARTICLE_LEFT.search(left))             # `les pages 3145`
                or RE_PAG_DOCPARL_LEFT.search(left)                        # `Doc. parl. p. 303`
                or RE_REF_SUP.match(text[e:e + 6])
                or any(s < b and e > a for a, b in frames)
                or any(s < b and e > a for a, b in bans)
                or any(s < b and e > a for a, b in taken)):                # déjà un PAG (R1)
            continue
        out.append(("PAG", s, e))
    return out


def _extract_pag(text: str, frames, cfg: TablesConfig) -> list[Span]:
    bans = [(m.start(), m.end()) for m in RE_REF_ENUM_BAN.finditer(text)] if cfg.enum_ban else []
    if cfg.renvoi_num_ban:                  # M4 — liste de numéros de renvoi hors cadre DOC
        bans += [(m.start(), m.end()) for m in RE_RENVOI_NUM.finditer(text)
                 if not any(m.start() < b and m.end() > a for a, b in frames)]
    out: list[Span] = []
    for m in RE_REF_CAND.finditer(text):
        s = m.start(1) if m.group(1) else m.start(2)
        e = m.end()
        left = text[max(0, s - 26):s]
        if (not RE_REF_RIGHT.match(text[e:e + 8])          # pas en position d'item
                or RE_REF_SUP.match(text[e:e + 6])         # ordinal `1<sup>re</sup>`
                or RE_REF_LEFT_BAD.search(left)            # `art. 14`, `n° 2`
                or re.search(r"\d[,.]$", left)             # chaîne `24,816,523` (PAS d'espace)
                or any(s < b and e > a for a, b in frames)  # déjà dans un cadre DOC
                or any(s < b and e > a for a, b in bans)):  # zone d'énumération (R3)
            continue
        out.append(("PAG", s, e))
    if cfg.pag_ext:                         # M7 — `p. N` / `page N` hors position d'item
        out += _extract_pag_explicit(text, frames, bans, [(a, b) for _, a, b in out])
    return out


def extract_refs(text: str, cfg: TablesConfig) -> list[Span]:
    """Spans PAG/DOC d'une page. Offsets caractère GLOBAUX, frontières normalisées (F9)."""
    doc, frames = _extract_doc(text, cfg)
    return doc + _extract_pag(text, frames, cfg)


# ══════════════════════════════════════════════════════════════════════════════════════════
# §4. Segmentation
# ══════════════════════════════════════════════════════════════════════════════════════════
Span = tuple[str, int, int]


def iter_paragraphs(text: str):
    """(start, end, texte) de chaque ligne non vide. Le `.md` Chandra sépare les § par `\\n\\n`ature
    → une ligne non vide == un paragraphe."""
    pos = 0
    for chunk in text.split("\n"):
        if chunk.strip():
            yield pos, pos + len(chunk), chunk
        pos += len(chunk) + 1


def _dot_ends_zone(para: str, i: int, cfg: TablesConfig | None = None) -> bool:
    """Le `.` en position `i` clôt-il la zone vedette, ou est-ce une ABRÉVIATION d'époque ?

    Ces tables abrègent partout (`sous-secrét. d'Etat`, `ministre de l'instruct. publique`,
    `présid. du conseil`) : couper à chaque `.` tronquait 18 FCT sur 257. Critère mesuré : un
    point de FIN est suivi d'un cadratin, d'un `*`, de la fin de ligne, ou d'un mot CAPITALISÉ ;
    un point d'ABRÉVIATION est suivi d'un mot en minuscule."""
    # `M. Floquet`, `MM. Clamageran`, `J. Dupuy` : civilité/initiale suivie d'un nom capitalisé —
    # le point y est une abréviation malgré la majuscule qui suit.
    if re.search(r"(?:^|[\s(*])(?:MM?|M[a-z]{1,3}|[A-ZÀ-Þ])$", para[:i]):
        return False
    rest = para[i + 1:]
    if rest[:1] == "," and cfg is not None and cfg.abbrev_dot:
        # N3bis — `sénateur inamov., ministre des affaires étrangères` : un point suivi d'une
        # VIRGULE est une abréviation au milieu d'une chaîne d'appositions, jamais une fin de
        # zone (16 FCT gold perdus sans ça, tous dans des chaînes de 3 fonctions).
        return False
    if rest == "" or rest[0] in "*\t":
        return True
    m = re.match(r"\s+(\S)", rest)
    if not m:
        return True
    nxt = m.group(1)
    if nxt in "—-–":
        return True
    return nxt.isupper() or nxt in "*«"


def _comma_splits(para: str, i: int, cfg: TablesConfig | None = None) -> bool:
    """La virgule en position `i` sépare-t-elle deux appositions, ou coupe-t-elle un groupe
    nominal ? `ministre du commerce, de l'industrie, des postes` = UNE fonction (le gold la garde
    entière) ; `député de la Seine, ministre des finances` = DEUX. Critère : une nouvelle
    apposition commence par une TÊTE DE FONCTION, une continuation par une préposition.

    N1 — sous `fct_stop_event`, un VERBE D'ÉVÉNEMENT coupe aussi (`, élu par l'arrondissem. de…`,
    `,** est nommé commissaire du Gouvernement`) : le segment ouvert n'a pas de tête de fonction,
    il n'est donc pas émis — c'est exactement la convention « FCT = ce que la personne EST »."""
    rest = _strip_markup(para[i + 1:].lstrip())
    if cfg is not None and cfg.fct_stop_event and RE_FCT_EVENT.match(rest):
        return True
    head_re = RE_FCT_HEAD_EXT if (cfg is not None and cfg.fct_heads_ext) else RE_FCT_HEAD
    return bool(head_re.match(rest))


def _segment_vedette_zone(para: str, cfg: TablesConfig | None = None) -> tuple[list[tuple[int, int]], int]:
    """Découpe la ZONE VEDETTE en segments (offsets RELATIFS au paragraphe).

    La zone s'arrête au premier cadratin `—` de profondeur 0 (F7 : aucun FCT au-delà), au premier
    `;` (fin d'entrée), ou au premier `.` de FIN (cf. `_dot_ends_zone`). À l'intérieur, on coupe
    sur `,` / ` et ` devant une tête de fonction, et devant une parenthèse de fonction civile (F8).

    Le suivi de profondeur est ce qui empêche de couper dans `Angle-Beaumanoir (marquis de l')
    (Côtes-du-Nord)`. ⚠️ Exception : DANS une parenthèse de fonction (`(sénateur inamovible,
    Président de l'Assemblée nationale)`) la virgule sépare bien deux fonctions → on y coupe aussi.
    """
    segs, depth, start = [], 0, 0
    in_fct_paren = False
    mat = cfg is not None and cfg.matieres   # M1 — une matière n'a pas d'apposition de fonction
    i, n = 0, len(para)
    end = n
    while i < n:
        ch = para[i]
        if ch == "(":
            if (depth == 0 and not mat and RE_FCT_PAREN.match(para[i:])
                    and not (cfg is not None and cfg.paren_complement
                             and not _paren_has_complement(para, i))):
                if i > start:
                    segs.append((start, i))
                start = i + 1          # le contenu, pas la parenthèse
                in_fct_paren = True
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
            if depth == 0 and in_fct_paren:
                segs.append((start, i))
                start, end = i + 1, i + 1
                in_fct_paren = False
        elif depth == 0 or (in_fct_paren and depth == 1):
            if ch == "—":
                segs.append((start, i))
                end = i
                break
            if ch == ";":
                segs.append((start, i))
                end = i + 1
                break
            if ch == "," and not mat and _comma_splits(para, i, cfg):
                segs.append((start, i))
                start = i + 1
            elif ch == "." and depth == 0 and _dot_ends_zone(para, i, cfg):
                segs.append((start, i))
                end = i + 1
                break
            elif (ch == " " and not mat and para[i:i + 4].lower() == " et "
                  and _comma_splits(para, i + 3, cfg)):
                # « ministre des affaires étrangères et président du conseil » = DEUX fonctions.
                segs.append((start, i))
                start = i + 4
                i += 3
        i += 1
    else:
        segs.append((start, n))
    return [(s, e) for s, e in segs if e > s], end


def _para_offset(para: str, min_level: int = 4) -> int:
    """Décalage du début RÉEL de la vedette : Chandra rend certaines vedettes en TITRE markdown
    (`#### Médecins militaires.`) — 29 MAT du gold, tous manqués sans ça.
    M2 — tables matières : la 1ʳᵉ vedette d'une section peut être en `###` (`### Abandon de
    famille.`, 1927) ⇒ `min_level=3` ; les `###` en CAPITALES (titre courant) sont écartés par
    `_is_vedette_paragraph`."""
    m = re.match(rf"^\s*(#{{{min_level},6}})\s*", para)   # niveau ≥ 4 par défaut : mesuré,
    return m.end() if m else 0            # `#`/`##`/`###` n'y portent jamais de vedette.


def _is_vedette_paragraph(body: str, cfg: TablesConfig, heading: bool = False,
                          first: bool = False) -> bool:
    """Un paragraphe ouvre-t-il une entrée d'index ? (`body` = paragraphe sans son `####`)"""
    p = body.strip()
    if not p or RE_LETTRINE.match(p) or RE_ALLCAPS.match(p):
        return False
    if p[0] in "—=-–":                       # continuation d'une entrée précédente
        return False
    if cfg.matieres:
        return _is_matiere_vedette(p, cfg, heading, first)
    if re.match(r"^\**\s*\d", p):            # « 14<sup>e</sup> législature » : jamais une vedette
        return False
    bold = p.startswith("**") or heading
    if RE_PRED_MAT.match(p) and not (cfg.zone_close_ext and bold):
        # « Discuss. du proj. de loi… » : c'est un PRÉDICAT, donc la suite d'une entrée, pas son
        # ouverture. ⚠️ N7 : en GRAS c'est bel et bien une vedette (`**Dépôts de pétitions.** —`,
        # `**Déclaration du Gouvernement,** lue par…`) — 9 MAT gold manqués sans cette exception.
        return False
    if heading:                              # `#### X.` : Chandra n'en fait que pour les vedettes
        # N6 — un heading en CAPITALES ou un intertitre de division (`#### ANNÉE 1913`) n'est pas
        # une entrée d'index mais une division de la table (convention « sous-entrées »).
        return not (cfg.page_start_guard
                    and re.match(r"^\**\s*(?:ANNÉE|ANNEE|SESSION|SESS\.|TABLE|TITRE)\b", p, re.I))
    if p.startswith("**"):
        return True
    if p.startswith("*"):
        # Italique SIMPLE : vedette (`*Chambre.* — Dépôt…`) seulement si un prédicat suit ;
        # sinon c'est un item de liste de renvois (`*Valenciennes.*`, `*Bar-le-Duc*; *Briey*…`).
        # N5 — le gold normalisé n'annote AUCUNE sous-entrée en italique (`*Agriculture.*`,
        # `*Zanzibar.*`) : sous `no_italic_vedette`, la branche est fermée.
        return (not cfg.no_italic_vedette) and "—" in p
    if not cfg.plain_vedette:
        return False
    # N6 — le 1er § d'une page est le plus souvent la FIN de l'entrée commencée page précédente
    #      (`M. Margaine concluant à l'invalidat. de cette élection, 1173. — …`). Sans gras ni
    #      heading, on ne peut pas l'authentifier : mesuré, le repli y produit surtout du bruit.
    if first and cfg.page_start_guard:
        return False
    # F2 — repli « gras perdu » : Majuscule initiale + un `. —` dans les 90 premiers caractères.
    return bool(re.match(r"^[A-ZÀ-Þ]", p)) and bool(re.search(r"\.\s*—", p[:90]))


# ── §2quater — tables MATIÈRES/SUJETS. Dans ces tables le GRAS marque aussi les sous-rubriques
#    et les têtes d'assemblée ; ce qui distingue la vedette d'ENTRÉE, c'est ce qu'elle n'est PAS.
# M3 — tête d'assemblée (attribut de l'item, pas une entité) : `**Chambre.**`, `*Sénat*.`,
#      `Chambre (art. 24).`, `Sénat, p. 12`. ⚠️ Sauf si un RENVOI suit (`**Sénat.** — V.
#      *Vérification de pouvoirs*.`, 8 cas sur le corpus) : là c'est une vraie vedette.
RE_MAT_ASSEMBLY = re.compile(
    r"^\**\s*(?:Chambre|S[ée]nat)\s*\**\s*(?:\((?:art|arts|article)\b[^)]*\)\s*\**\s*)?(?:[.,:;]|$)")
# M2bis — sous-rubrique : `Art. 1<sup>er</sup>`, `Articles 3 et 4`, `Art. unique`.
RE_MAT_ARTICLE = re.compile(r"^(?:Art(?:icle)?s?\.?)\s*(?:\d|unique|premier|1<sup>)", re.I)


def _is_matiere_vedette(p: str, cfg: TablesConfig, heading: bool, first: bool) -> bool:
    """M1-M3 — un paragraphe ouvre-t-il une ENTRÉE de table matières ? (`p` sans son `###`)"""
    bare = _strip_markup(p)
    if not bare or bare[0] in "—=-–":            # `**— BEURRE DE CACAO.**`, `— *titre*`
        return False
    if RE_MAT_ASSEMBLY.match(p):                 # M3 — tête `Chambre.` / `Sénat.`
        rest = re.sub(r"^[^.,:;]*[.,:;]?\**\s*", "", bare, count=1)
        return bool(re.match(r"^[—–-]\s*\**\s*(?:V\.|Voy\.|Voir)\s", rest))
    if RE_MAT_ARTICLE.match(bare):               # sous-rubrique `Art. N`
        return False
    head = re.split(r"[.—]", re.sub(r"<[^>]+>", "", bare), maxsplit=1)[0]
    if not re.search(r"[a-zà-ÿ]", head):          # CAPITALES nues : sous-rubrique / titre courant
        return False
    if not re.match(r"^[A-ZÀ-Þ]", bare):         # `**objet de…**` : suite de la page précédente
        return False
    if heading or p.startswith("**"):
        return True
    if p.startswith("*"):                        # M2 — vedette muette en ITALIQUE (1914, 1919, 1936)
        return cfg.mat_muettes
    if not cfg.plain_vedette or (first and cfg.page_start_guard):
        return False
    if RE_PRED_MAT.match(p):                     # en clair, un prédicat reste une continuation
        return False
    return bool(re.search(r"\.\s*—", p[:90]))


def _zone_is_closed(para: str, zone_end: int, cfg: TablesConfig | None = None) -> bool:
    """La zone vedette est-elle suivie d'un PRÉDICAT (cadratin) ou est-ce la fin du paragraphe ?

    C'est le garde-fou contre les LISTES DE RENVOIS en italique — `*Barcelonnette*; *Bar-le-Duc*;
    *Bezancourt*; …` — qui sont la continuation d'un `— V. *…*` de la ligne précédente et
    contiennent des dizaines de noms propres NON annotés (89 faux positifs sans ce test)."""
    rest = para[zone_end:].strip(" *.\t")
    if rest == "" or rest[0] in "—-–":
        return True
    # N7 — deux autres prédicats de l'index ferment tout aussi bien la zone : le `=` de reprise
    #      (`**Marine marchande.** = 1<sup>re</sup> délibération…`) et le renvoi sans cadratin
    #      (`**Armée coloniale**. Voy. Loi n° 76.`). 14 MAT gold manqués sans ça.
    return bool(cfg is not None and cfg.zone_close_ext
                and (rest[0] == "=" or RE_VREF.match(rest)))


# ══════════════════════════════════════════════════════════════════════════════════════════
# §5. Typage PER vs MAT
# ══════════════════════════════════════════════════════════════════════════════════════════
def _strip_markup(s: str) -> str:
    return re.sub(r"\*+", "", s).strip()


def _deaccent(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", s) if unicodedata.category(c) != "Mn")


def type_vedette(core: str, tail: str, table_type: str | None, has_fct: bool,
                 cfg: TablesConfig) -> tuple[str, str]:
    """Renvoie (label, raison). `tail` = ce qui suit la zone vedette dans le paragraphe.

    Cascade ORDONNÉE, du signal le plus précis au plus faible — chaque étage a été mesuré
    séparément sur le gold (voir l'en-tête du module) ; l'ordre est celui des précisions
    décroissantes, PAS un réglage numérique.
    """
    # (a) Institution : `**Chambre.**` / `**Sénat.**` = 176 vedettes gold (ORG→MAT), 1 PER.
    if RE_INSTITUTION.match(_strip_markup(core)):
        return "MAT", "institution"

    # (b) F3 — table de « noms » : il n'y a pas de matière dans une table de noms (446/446).
    if cfg.use_table_type and table_type == "noms":
        return "PER", "table_type=noms"

    # (c) F6 — une apposition de fonction est le fait d'une personne (97/0).
    if cfg.use_fct_apposition and has_fct:
        return "PER", "apposition FCT"

    # (c bis) N4 « strong » — le témoin minuscule passe AVANT les prédicats : un noyau dont le
    #     premier mot s'écrit aussi en minuscule dans le corpus est un nom commun (`Armée`,
    #     `Douanes`, `Alcools`), et le prédicat d'acte ne suffisait pas à les rattraper ;
    #     symétriquement, un patronyme (`Barthou`, `Lacroix`) n'a jamais de témoin.
    if cfg.witness == "strong":
        w = _has_witness(core)
        if w is True:
            return "MAT", "témoin minuscule"
        if w is False and not MAT_FUNCTION_WORDS.match(_strip_markup(core)) \
                and len(_strip_markup(core).split()) <= 2:
            return "PER", "pas de témoin minuscule"

    # (d) Vedette SANS prédicat (`**Armée.**`, `**Ponts.**`) : mesuré 43 MAT / 0 PER.
    #     Une personne a toujours FAIT quelque chose dans l'index ; une matière peut n'être qu'un
    #     intertitre. C'est le seul étage à 100 % qui ne dépende ni du lexique ni des métadonnées.
    if re.fullmatch(r"[\s*.\-—:]*", tail):
        return "MAT", "aucun prédicat"

    # (e) F5 — renvoi vers une autre entrée d'index (234/8).
    if cfg.use_vref and RE_VREF.match(tail.lstrip(" .*—")):
        return "MAT", "renvoi V."

    # (f) F4 — prédicat.
    if cfg.use_predicate:
        t = tail.lstrip(" .*——")
        if RE_PRED_PER.match(t):
            return "PER", "prédicat humain"
        if RE_PRED_MAT.match(t):
            return "MAT", "prédicat acte"

    # (g) Morphologie du noyau, en dernier recours.
    bare = _strip_markup(core)
    if MAT_FUNCTION_WORDS.match(bare):
        return "MAT", "déterminant en tête"
    # N4 « fallback » — le témoin minuscule remplace le repli morphologique, dont la précision
    # mesurée était de 0,143.
    if cfg.witness == "fallback":
        w = _has_witness(bare)
        if w is True:
            return "MAT", "témoin minuscule"
    # « Capitale + mot minuscule » = syntagme nominal commun (262 MAT / 14 PER).
    # ⚠️ Exception PARTICULE : `Audren de Kerdrel`, `Gaudin de Villaine` — la particule ne compte
    #    que si le mot QUI SUIT est capitalisé (sinon `Marchands de vins` passerait pour un nom).
    #    ⚠️ PAS de re.I ici : il rendrait `[A-ZÀ-Þ]` insensible à la casse et « de la marine »
    #    passerait pour une particule suivie d'un patronyme.
    if re.match(r"^[A-ZÀ-Þ][\w'’\-]*\s+[a-zà-ÿ]", bare) and not re.match(
            r"^[A-ZÀ-Þ][\w'’\-]*\s+(?:[Dd]e|[Dd]u|[Dd]es|[Dd]'|[Ll]e|[Ll]a|[Ll]es|van|von|di)\s*[A-ZÀ-Þ]",
            bare):
        return "MAT", "capitale + minuscule"
    # Un prénom entre parenthèses (`Fleury (Paul)`) ou un patronyme nu ⇒ personne.
    return "PER", "défaut (patronyme nu)"


# ══════════════════════════════════════════════════════════════════════════════════════════
# §6. Extraction
# ══════════════════════════════════════════════════════════════════════════════════════════
@dataclass
class Debug:
    reasons: list = field(default_factory=list)


_MATIERES_FIELDS = ("matieres", "mat_muettes", "renvoi_num_ban", "doc_parl_ext", "emit_num",
                    "doc_inline")


def is_matieres_page(table_type: str | None, assembly: str | None) -> bool:
    """M1 — les règles matières valent pour `matières/sujets` HORS « assemblée nationale » : les
    4 tables AN (bureau, candidats) indexent de vraies personnes et gardent le typage `norm`."""
    return (bool(table_type) and table_type.strip().lower().startswith("matières")
            and (assembly or "").strip().lower() != "assemblée nationale")


def extract_page(text: str, table_type: str | None = None,
                 cfg: TablesConfig | None = None, debug: Debug | None = None,
                 assembly: str | None = None) -> list[Span]:
    """(label, start, end) sur une page. Offsets caractère GLOBAUX dans `text`.

    `assembly` (colonne `assembly` du CSV de sections) ne sert qu'aux variantes `matieres` :
    hors page matières, leurs interrupteurs §2quater retombent à leur défaut."""
    cfg = cfg or TablesConfig()
    if cfg.matieres and not is_matieres_page(table_type, assembly):
        cfg = replace(cfg, **{f: getattr(TablesConfig, f) for f in _MATIERES_FIELDS})
    if cfg.pag_ext and not (table_type or "").strip().lower().startswith("matières"):
        cfg = replace(cfg, pag_ext=False)   # M7 — tables matières (AN comprises) seulement
    out: list[Span] = []

    head_re = RE_FCT_HEAD_EXT if cfg.fct_heads_ext else RE_FCT_HEAD
    for pi, (pstart, _pend, raw) in enumerate(iter_paragraphs(text)):
        off = _para_offset(raw, 3 if cfg.matieres and cfg.mat_muettes else 4)   # `####` sauté
        para, pstart = raw[off:], pstart + off
        if not _is_vedette_paragraph(para, cfg, heading=off > 0, first=pi == 0):
            continue
        segs, zone_end = _segment_vedette_zone(para, cfg)
        if not segs:
            continue

        head_rel = segs[0]
        # Appositions : segments suivants dont la tête est une fonction.
        fct_rels = [] if cfg.matieres else [
            (s, e) for (s, e) in segs[1:] if head_re.match(_strip_markup(para[s:e]))]
        has_fct = bool(fct_rels)

        if not _zone_is_closed(para, zone_end, cfg):
            continue
        tail = para[zone_end:]

        if cfg.emit_head:
            hs, he = normalize_borders(text, pstart + head_rel[0], pstart + head_rel[1])
            if he > hs:
                label, reason = (("MAT", "table matières") if cfg.matieres else
                                 type_vedette(text[hs:he], tail, table_type, has_fct, cfg))
                out.append((label, hs, he))
                if debug is not None:
                    debug.reasons.append((label, text[hs:he], reason))

        if cfg.emit_fct:
            for s, e in fct_rels:
                fs, fe = normalize_borders(text, pstart + s, pstart + e)
                if fe > fs:
                    out.append(("FCT", fs, fe))

    # §2bis — références PAG/DOC. Portée PAGE (pas paragraphe) : une référence vit dans le corps
    # de l'entrée, pas dans sa zone vedette. Désactivé par défaut (`emit_ref=False`).
    if cfg.emit_ref:
        out += extract_refs(text, cfg)

    # Filtre des labels actifs + dédoublonnage exact (une page ne porte jamais 2× le même span).
    seen, final = set(), []
    for lab, s, e in out:
        if lab in ("PAG", "DOC", "NUM"):          # F9 : mêmes frontières que le reste du module
            s, e = normalize_borders(text, s, e)
        if lab not in cfg.labels or (lab, s, e) in seen or e <= s:
            continue
        if cfg.drop_empty and not text[s:e].strip("".join(BORDER_BARE)):
            continue                              # M6 — `**` : trim_span rend l'empan intact
        seen.add((lab, s, e))
        final.append((lab, s, e))
    return sorted(final, key=lambda x: (x[1], x[2]))


# ── Variantes livrées (ablation) ──────────────────────────────────────────────────────────
VARIANTS: dict[str, TablesConfig] = {
    "default": TablesConfig(name="default", notes="cascade complète, GT fusionnée LOC+ORG+MAT→MAT"),
    "notype": TablesConfig(name="notype", use_table_type=False,
                           notes="ablation F3 : sans la métadonnée table_type"),
    "nopred": TablesConfig(name="nopred", use_predicate=False, use_vref=False,
                           notes="ablation F4+F5 : sans les prédicats ni les renvois"),
    "headonly": TablesConfig(name="headonly", emit_fct=False, labels=("PER", "MAT"),
                             notes="PER+MAT seuls (plancher de la vedette)"),
    "fctonly": TablesConfig(name="fctonly", emit_head=False, labels=("FCT",),
                            notes="FCT seul"),

    # ── §2bis — RÉFÉRENCES (périmètre PAG/DOC, disjoint du périmètre PER/MAT/FCT). ───────────
    # ⚠️ Micro PAG/DOC et micro PER/MAT/FCT sont DEUX micro différents : ne jamais les empiler.
    "refs": TablesConfig(name="refs", emit_head=False, emit_fct=False, emit_ref=True,
                         labels=("PAG", "DOC"),
                         notes="cascade complète des références : position d'item + 2 cadres DOC "
                               "+ zone d'énumération bannie"),
    "refs_noenum": TablesConfig(name="refs_noenum", emit_head=False, emit_fct=False,
                                emit_ref=True, enum_ban=False, labels=("PAG", "DOC"),
                                notes="ablation R3 : sans la zone d'énumération à tête plurielle"),
    "refs_noital": TablesConfig(name="refs_noital", emit_head=False, emit_fct=False,
                                emit_ref=True, doc_ital=False, labels=("PAG", "DOC"),
                                notes="ablation R2 : sans le cadre DOC dépourvu de `V.` de tête"),
    "refs_pag": TablesConfig(name="refs_pag", emit_head=False, emit_fct=False, emit_ref=True,
                             labels=("PAG",), notes="PAG seul"),
    "refs_doc": TablesConfig(name="refs_doc", emit_head=False, emit_fct=False, emit_ref=True,
                             labels=("DOC",), notes="DOC seul"),
    # Les 5 labels d'un coup — pour un déploiement, PAS pour un chiffre reporté.
    "all5": TablesConfig(name="all5", emit_ref=True, labels=("PER", "MAT", "FCT", "PAG", "DOC"),
                         notes="PER/MAT/FCT + PAG/DOC — cible de déploiement, micro non reportable"),

    # ── §2ter — gold NORMALISÉ (357 pages, 2026-08-13). `norm` REMPLACE `default` comme variante
    #    de référence du périmètre PER/MAT/FCT ; `norm5` est la cible de DÉPLOIEMENT (5 labels).
    "norm": TablesConfig(name="norm", fct_heads_ext=True, fct_stop_event=True,
                         paren_complement=True, witness="fallback", no_italic_vedette=True,
                         page_start_guard=True, zone_close_ext=True,
                         notes="conventions du gold normalisé : FCT sans l'événement, parenthèse "
                               "nue absorbée dans PER, témoin minuscule, sous-entrées italiques "
                               "écartées, garde de début de page, `=`/`Voy.` ferment la zone"),
    "norm5": TablesConfig(name="norm5", fct_heads_ext=True, fct_stop_event=True,
                          paren_complement=True, witness="fallback", no_italic_vedette=True,
                          page_start_guard=True, zone_close_ext=True, emit_ref=True,
                          labels=("PER", "MAT", "FCT", "PAG", "DOC"),
                          notes="`norm` + références PAG/DOC — cible de déploiement, "
                                "micro non reportable (deux périmètres disjoints)"),
    # ── §2quater — tables MATIÈRES/SUJETS (gold relecture 26 p., 2026-09-29). `mat5` = `norm5`
    #    + les règles matières, actives sur les seules pages `matières/sujets` hors AN. Sur toute
    #    autre page `mat5` ≡ `norm5` (au `drop_empty` près).
    "mat5": TablesConfig(name="mat5", fct_heads_ext=True, fct_stop_event=True,
                         paren_complement=True, witness="fallback", no_italic_vedette=True,
                         page_start_guard=True, zone_close_ext=True, emit_ref=True,
                         matieres=True, renvoi_num_ban=True, doc_parl_ext=True, drop_empty=True,
                         emit_num=True, doc_inline=True,
                         labels=("PER", "MAT", "FCT", "PAG", "DOC", "NUM"),
                         notes="`norm5` + tables matières : toute vedette ⇒ MAT, vedettes muettes "
                               "(italique, `###`), pas de tête Chambre/Sénat, DOC = numéro "
                               "d'impression (`Doc. parl.`, `Document n°`, `projet de loi n°`), "
                               "NUM = numéro de la cible d'un renvoi, pas d'empan vide"),
    # ── §2quinquies — `mat6` = `mat5` + M7 (renvois de page explicites). Aucune autre différence.
    "mat6": TablesConfig(name="mat6", fct_heads_ext=True, fct_stop_event=True,
                         paren_complement=True, witness="fallback", no_italic_vedette=True,
                         page_start_guard=True, zone_close_ext=True, emit_ref=True,
                         matieres=True, renvoi_num_ban=True, doc_parl_ext=True, drop_empty=True,
                         emit_num=True, doc_inline=True, pag_ext=True,
                         labels=("PER", "MAT", "FCT", "PAG", "DOC", "NUM"),
                         notes="`mat5` + renvois de page explicites (`p. N` sans virgule devant, "
                               "`page(s) N`), pourcentages et nota écartés ; tables matières "
                               "seulement, AN comprises"),
    "mat5_nomuettes": TablesConfig(name="mat5_nomuettes", fct_heads_ext=True, fct_stop_event=True,
                                   paren_complement=True, witness="fallback",
                                   no_italic_vedette=True, page_start_guard=True,
                                   zone_close_ext=True, emit_ref=True, matieres=True,
                                   mat_muettes=False, renvoi_num_ban=True, doc_parl_ext=True,
                                   drop_empty=True, emit_num=True, doc_inline=True,
                                   labels=("PER", "MAT", "FCT", "PAG", "DOC", "NUM"),
                                   notes="ablation M2 : sans les vedettes muettes"),
    "mat5_nodocinline": TablesConfig(name="mat5_nodocinline", fct_heads_ext=True,
                                     fct_stop_event=True, paren_complement=True,
                                     witness="fallback", no_italic_vedette=True,
                                     page_start_guard=True, zone_close_ext=True, emit_ref=True,
                                     matieres=True, renvoi_num_ban=True, doc_parl_ext=True,
                                     drop_empty=True, emit_num=True,
                                     labels=("PER", "MAT", "FCT", "PAG", "DOC", "NUM"),
                                     notes="ablation M4ter : DOC = cadres seuls"),
    "norm_refs": TablesConfig(name="norm_refs", emit_head=False, emit_fct=False, emit_ref=True,
                              labels=("PAG", "DOC"),
                              notes="alias de `refs` pour le gold normalisé (les règles de "
                                    "références n'ont pas bougé)"),
}
