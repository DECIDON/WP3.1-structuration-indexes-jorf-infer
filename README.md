# decidon-tables — structuring the tables of the *Journal officiel* (1880-1939)

*English version first; the French version follows below. / Version anglaise d'abord ; la version française suit.*

Code of the chain that turns the OCR transcription of the **annual tables of the parliamentary
debates** of the *Journal officiel* (Chamber of Deputies and Senate, 1880-1939, digitised by the
BnF in Gallica) into **structured indexes**: for each person or each subject, their parliamentary
acts and the references to the pages of the record of the debates.

The dataset produced by this chain is published on Zenodo: *DECIDON — Tables annuelles des débats
parlementaires du Journal officiel (1880–1939) : transcriptions OCR structurées, Chandra v2*
(*TODO: DOI*). Its format (`decidon_tables_v2`) is described there.

**DECIDON** project, funded by the French National Research Agency (ANR-25-CE38-4063).

## Installation

Python 3.10 or later. The chain only uses the **standard library**; only the acquisition commands
(`fetch`, `columns`) need `requests` and `Pillow`.

```bash
git clone https://github.com/DECIDON/WP3.1-Nominal-tables-extraction-pipeline
cd WP3.1-Nominal-tables-extraction-pipeline
uv sync                         # or: uv sync --extra acquisition
uv run decidon-tables --help
```

Without `uv`: `python -m venv .venv && .venv/bin/pip install -e .` (or `-e ".[acquisition]"`), then
`.venv/bin/decidon-tables --help`.

## Reproducing the published dataset

The inputs of the chain are attached to the release, as an asset:
**`decidon-tables-entrees-261116.tar.gz`** (raw OCR of the 4,789 pages, outputs of the entity
recognition, human reference annotation, logs of the human review).

```bash
tar -xzf decidon-tables-entrees-261116.tar.gz
uv run decidon-tables run \
    --entrees decidon-tables-entrees-261116 \
    --travail travail \
    --sortie 261116-tables-chandrav2
```

About 5 minutes on a laptop, on a single core. `--sortie` receives the 153 JSON files (`names/`,
`names_and_subjects/`, `subjects/`) and `index.csv`. To check that you get exactly the published
files:

```bash
uv run decidon-tables compare <folder downloaded from Zenodo> 261116-tables-chandrav2
# 154 fichiers comparés, 0 écart(s) (ignorés : export.date, export.code)
```

The comparison is character for character; only the export date and the code version, which change
at each run, are ignored.

Two variants:

| option | effect |
|---|---|
| `--sans-corrections` | does not replay the human review: delivers the **automatic tree**, as the rules build it |
| `--ner relancer` | redoes the entity recognition instead of reusing that of the inputs (see *Limitations*) |

## The chain

```
Gallica images ──fetch──► Chandra OCR ──ocr──► checks (qc-*) ──► human verdicts (config/)
                                                                         │
   ┌─────────────────────────────────────────────────────────────────────┘
   ▼
 1 clean ──► 2 ner ──► 3 skeleton ──► 4 build ──► 5 check ──► human review ──► 6 export
 (cleaned OCR) (entities) (paragraphs) (tree)     (flags)     (logs replayed)   (JSON v2)
```

Two families of tables go through the chain separately: the **names** and **names and subjects**
tables (`names`, settings in `config/names/`) and the **subjects** tables, 1913-1939 (`subjects`,
`config/subjects/`).

1. **`clean` — cleaning.** Removes from the OCR what is not in the print: image descriptions,
   running headers, head-of-volume notes, pieces of the column of the neighbouring page, page ends
   where the OCR looped, invented paragraphs. Every removal is **replayable**: discarded pages and
   removed passages are read from CSV files in `config/`, each decided on the scan. Pages re-OCRed
   column by column (`<folio>c1.md`, `c2.md`…) replace the whole page.
2. **`ner` — rule-based entities**, without any trained model: persons (`PER`), subjects (`MAT`),
   functions (`FCT`), references to the pages of the record (`PAG`), to parliamentary documents
   (`DOC`) and to subdivisions of another entry (`NUM`). Each entity is a position in the page. On
   the 357 pages annotated by hand, the human annotation prevails.
3. **`skeleton` — skeleton.** Splits each table into pages, then into paragraphs. Decides nothing.
4. **`build` — tree.** **Typography locates** a heading (bold, italics, title, capitals) and **the
   entity span delimits and types it**; when the NER is silent on a bold header, it is a
   sub-entry, not an entry. The builder then rebuilds the acts (separated by the em dash `—`), the
   ellipsis `=` ("same predicate as above"), the sentences, the clauses and the references. In the
   subjects tables, the `Chambre.` / `Sénat.` header becomes the assembly of the act, and the
   sub-entries are the printed divisions of the subject (articles, ministries, interpellation
   numbers, départements…).
5. **`check` — invariants.** Lists what breaks (alphabetical order, out-of-range references, empty
   entry, duplicate heading, continuity between pages…) in `flags.csv`. This is the review order.
6. **`export` — deliverable.** Replays the logs of the human review on the tree, then writes the
   `decidon_tables_v2` format: raw OCR, blocks, removals, entities and reviewed tree, one JSON file
   per table. The `uuid`s of the tree nodes and of the blocks are **deterministic** (UUID v5),
   hence stable from one export to the next.

`decidon-tables run` chains 1 to 6. Each step can also be run on its own; its options are listed by
`decidon-tables <command> --help`, and `run` prints the commands it executes.

### Acquisition (upstream of `clean`)

Outside reproduction: these commands redo the images and the OCR, which the asset spares you.

```bash
# images: Gallica IIIF Image API, 4 requests/minute, greyscale, long side 3,600 px
uv run decidon-tables fetch --csv src/decidon_tables/config/names/4GOLD_tables_noms_COMPLET.csv \
    --image-root images
# OCR: `chandra` CLI (chandra-ocr package) against a vLLM server serving datalab-to/chandra-ocr-2
uv run decidon-tables ocr --images images --sortie ocr --endpoint http://localhost:8000
# badly read page: split into three columns, then OCR each column
uv run decidon-tables columns images/…/f0121.png colonnes/<ark>/f0121
```

`ocr` is a **polite** client: it sends at most `--npar` requests at a time (2 by default) and waits,
before each page, until the server has neither a queue nor traffic from another user. It resumes
where it stopped, and gives up on a page after three empty outputs: the CLI can exit successfully
on an empty `.md`.

### OCR checks

They **list suspicious pages** and correct nothing: each case is decided on the scan, and the
decision is written into a CSV file of `config/` that `clean`, `skeleton` or `build` read back.

| command | detects |
|---|---|
| `qc-loops` | hallucination loops (repeated segment or header), runaway counters, blank pages |
| `qc-missing` | duplicate folios (Gallica sometimes serves the same page twice), missing pages (alphabetical break) |
| `qc-out-of-index` | pages that are not part of the index: preliminary pages, chronological tables, plates, grids |

## The inputs (`--entrees`)

```
decidon-tables-entrees-261116/
├── ocr/
│   ├── names/
│   │   ├── ocr_chandra2_tables/<ark>/<folio>/<folio>.md (+ _metadata.json)
│   │   ├── ocr_chandra2/…            three OCR campaigns, read in this order:
│   │   ├── ocr_chandra2_gt_nel/…     the first one that has the page wins
│   │   └── columns/<ark>/<folio>/<folio>c1.md …     re-OCR by columns, takes precedence
│   └── subjects/
│       ├── pages/…
│       └── columns/…
├── ner/
│   ├── names.jsonl  subjects.jsonl  outputs of `ner` used for the deliverable
│   └── labels.json                  their description (field export.ner)
├── gold/annotations_normalisees.json   human annotation of 357 pages of names tables
│                                       (Label Studio export, identity fields removed)
└── corrections/
    ├── names/<table_id>.jsonl, _gel/<table_id>/<folio>.json
    └── subjects/…
```

The OCR is the **raw** output of the `chandra` CLI (native markdown, unconverted): typography (bold,
italics) is what carries the structure of the index.

**The review logs** (`corrections/`) contain the 17,738 operations of the human review of the 4,789
pages: one operation per line (`retyper`, `fusionner`, `promouvoir`, `scinder_item`…), anchored on
an entry by its rank **and** its expected heading; an operation whose anchor no longer finds its
heading is quarantined rather than applied elsewhere. `_gel/` keeps the state of each validated page
("a validated page no longer moves"). The engine that replays them is `patches_arbres.py`; the
review tool itself (a web viewer) is not published. The field `qui: script` marks operations
written by script rather than in the viewer.

## `config/`: the human decisions

| file | read by | role |
|---|---|---|
| `names/4GOLD_tables_noms_COMPLET.csv`, `subjects/4GOLD_tables_matieres_sujets.csv` | all steps | scope: a **table** = an ARK and a **folio range** (a volume holds up to four tables) |
| `names/pages_supprimees.csv`, `names/doublons_exclusion.csv`, `subjects/qc_matieres_verdicts.csv` | `clean` | discarded pages: preliminary pages, duplicates, out-of-scope appendices |
| `names/troncatures_ocr.csv`, `subjects/troncatures_matieres.csv` | `clean` | page ends where the OCR looped |
| `subjects/fantomes_matieres.csv` | `clean` | paragraphs invented by the OCR |
| `names/pages_hors_index.csv` | `ner`, `skeleton` | pages that are not part of the index |
| `names/lignes_en_paragraphes.csv`, `subjects/racine_squelette/lignes_en_paragraphes.csv` | `skeleton` | pages the OCR rendered as lines instead of paragraphs |
| `names/entetes_manquants.csv`, `names/faux_entetes.csv` | `build` | headers that typography does not reveal, or reveals wrongly |
| `names/vedettes_cadratin.csv` | `build` | folios where the heading stops at the first em dash |
| `names/divisions_legislature.csv` | `build` | tables where an inline "Nᵉ législature" opens a sub-entry |
| `subjects/vide_*.csv` | `build` | empty equivalents for the subjects tables (their rules are in the code) |

These files are in `src/decidon_tables/config/`; `run --config <folder>` takes others. The
principle is the same everywhere: **the detector sorts, the human decides, the CSV makes the
decision replayable.** Each row carries a textual anchor; an anchor that cannot be found is
reported.

## Limitations

- **`--ner relancer` does not give back exactly the published entities.** On the names tables, the
  published output (`ner/names.jsonl`) was produced in August 2026, before corrections to the
  corpus and to the scope; the rules rely on a lexicon drawn from the whole corpus (the "lowercase
  witness"), so the NER rerun today differs on **0.24 % of the entities** (1,516 out of 631,900,
  609 pages), mostly subjects turned into persons. On the subjects tables, it gives back the same
  251,963 entities. In both cases the **entity `uuid`s are new**: they are UUID v4, drawn at each
  run of `ner`. This is why `run` reuses by default the NER outputs of the inputs.
- The human review is attached to the tree that these entities produced: replaying the logs on
  another tree (`--ner relancer`) may quarantine some operations.
- The intermediate trees (`travail/*/trees/`) record the path of the NER and gold files read: from
  one machine to another, they differ only in these two fields.

## Licences

- Code: **MIT** (`LICENSE`).
- Input asset (OCR, entities, annotation, logs): **CC BY 4.0**. Text from Gallica digital
  reproductions — Source gallica.bnf.fr / Bibliothèque nationale de France. Commercial use, and AI
  use beyond non-profit academic research, are subject to the BnF's conditions. The images are not
  redistributed.

## Citation

Authors: Mathieu Rivière ([ORCID 0009-0006-5829-7152](https://orcid.org/0009-0006-5829-7152)), Bertrand Duménieu ([ORCID 0000-0002-2517-2058](https://orcid.org/0000-0002-2517-2058)). *TODO: DOI of the dataset.* Please mention the ANR DECIDON project
(ANR-25-CE38-4063).

---

# decidon-tables — structuration des tables du *Journal officiel* (1880-1939)

Code de la chaîne qui transforme la transcription OCR des **tables annuelles des débats
parlementaires** du *Journal officiel* (Chambre des députés et Sénat, 1880-1939, numérisées par la
BnF dans Gallica) en **index structurés** : pour chaque personne ou chaque sujet, ses actes
parlementaires et les renvois aux pages du compte rendu des débats.

Le jeu de données produit par cette chaîne est publié sur Zenodo : *DECIDON — Tables annuelles des
débats parlementaires du Journal officiel (1880–1939) : transcriptions OCR structurées, Chandra v2*
(*TODO : DOI*). Son format (`decidon_tables_v2`) y est décrit.

Projet **DECIDON**, financé par l'Agence nationale de la recherche (ANR-25-CE38-4063).

## Installation

Python 3.10 ou plus. La chaîne n'utilise que la **bibliothèque standard** ; seules les commandes
d'acquisition (`fetch`, `columns`) demandent `requests` et `Pillow`.

```bash
git clone https://github.com/DECIDON/WP3.1-Nominal-tables-extraction-pipeline
cd WP3.1-Nominal-tables-extraction-pipeline
uv sync                         # ou : uv sync --extra acquisition
uv run decidon-tables --help
```

Sans `uv` : `python -m venv .venv && .venv/bin/pip install -e .` (ou `-e ".[acquisition]"`), puis
`.venv/bin/decidon-tables --help`.

## Reproduire le jeu de données publié

Les entrées de la chaîne sont jointes à la release, en artefact : **`decidon-tables-entrees-261116.tar.gz`**
(OCR brut des 4 789 pages, sorties de la reconnaissance d'entités, annotation humaine de référence,
journaux de la relecture humaine).

```bash
tar -xzf decidon-tables-entrees-261116.tar.gz
uv run decidon-tables run \
    --entrees decidon-tables-entrees-261116 \
    --travail travail \
    --sortie 261116-tables-chandrav2
```

Environ 5 minutes sur un portable, un seul cœur. `--sortie` reçoit les 153 JSON (`names/`,
`names_and_subjects/`, `subjects/`) et `index.csv`. Pour vérifier qu'on retrouve exactement les
fichiers publiés :

```bash
uv run decidon-tables compare <dossier téléchargé de Zenodo> 261116-tables-chandrav2
# 154 fichiers comparés, 0 écart(s) (ignorés : export.date, export.code)
```

La comparaison se fait au caractère près ; seules la date de l'export et la version du code, qui
changent à chaque exécution, sont ignorées.

Deux variantes :

| option | effet |
|---|---|
| `--sans-corrections` | ne rejoue pas la relecture humaine : livre l'**arbre automatique**, tel que les règles le construisent |
| `--ner relancer` | refait la reconnaissance d'entités au lieu de reprendre celle des entrées (voir *Limites*) |

## La chaîne

```
images Gallica ──fetch──► OCR Chandra ──ocr──► contrôles (qc-*) ──► verdicts humains (config/)
                                                                         │
   ┌─────────────────────────────────────────────────────────────────────┘
   ▼
 1 clean ──► 2 ner ──► 3 skeleton ──► 4 build ──► 5 check ──► relecture humaine ──► 6 export
 (OCR nettoyé) (entités) (paragraphes) (arbre)     (flags)     (journaux rejoués)    (JSON v2)
```

Deux familles de tables traversent la chaîne séparément : les tables **des noms** et **des noms et
matières** (`names`, réglages dans `config/names/`) et les tables **des matières**, 1913-1939
(`subjects`, `config/subjects/`).

1. **`clean` — nettoyage.** Retire de l'OCR ce qui n'est pas dans l'imprimé : descriptions
   d'images, titres courants, notes de tête de volume, morceaux de la colonne de la page voisine,
   fins de page où l'OCR a bouclé, paragraphes inventés. Tout retrait est **rejouable** : les pages
   écartées et les passages retirés sont lus dans des CSV de `config/`, chacun tranché sur le scan.
   Les pages ré-OCRisées colonne par colonne (`<folio>c1.md`, `c2.md`…) remplacent la page entière.
2. **`ner` — entités par règles**, sans modèle appris : personnes (`PER`), matières (`MAT`),
   fonctions (`FCT`), renvois aux pages du compte rendu (`PAG`), aux documents parlementaires
   (`DOC`) et aux subdivisions d'une autre entrée (`NUM`). Chaque entité est une position dans la
   page. Sur les 357 pages annotées à la main, l'annotation humaine fait foi.
3. **`skeleton` — squelette.** Découpe chaque table en pages, puis en paragraphes. Ne décide rien.
4. **`build` — arbre.** **La typographie localise** une vedette (gras, italique, titre, capitales)
   et **l'empan de l'entité la délimite et la type** ; quand le NER se tait sur une tête grasse,
   c'est une sous-entrée, pas une entrée. Le builder reconstruit ensuite les actes (séparés par le
   tiret cadratin `—`), l'ellipse `=` (« même prédicat que ci-dessus »), les phrases, les membres
   de phrase et les renvois. Dans les tables des matières, la tête `Chambre.` / `Sénat.` devient
   l'assemblée de l'acte, et les sous-entrées sont les divisions imprimées du sujet (articles,
   ministères, numéros d'interpellation, départements…).
5. **`check` — invariants.** Liste ce qui casse (ordre alphabétique, renvois hors plage, entrée
   vide, vedette en double, continuité entre pages…) dans `flags.csv`. C'est l'ordre de relecture.
6. **`export` — livrable.** Rejoue les journaux de la relecture humaine sur l'arbre, puis écrit le
   format `decidon_tables_v2` : OCR brut, blocs, retraits, entités et arbre relu, un JSON par
   table. Les `uuid` des nœuds de l'arbre et des blocs sont **déterministes** (UUID v5), donc
   stables d'un export à l'autre.

`decidon-tables run` enchaîne 1 à 6. Chaque étape se lance aussi seule ; ses options sont
listées par `decidon-tables <commande> --help`, et `run` affiche les commandes qu'il exécute.

### Acquisition (amont de `clean`)

Hors de la reproduction : ces commandes refont les images et l'OCR, ce que l'artefact évite.

```bash
# images : API Image IIIF de Gallica, 4 requêtes/minute, gris, côté long 3 600 px
uv run decidon-tables fetch --csv src/decidon_tables/config/names/4GOLD_tables_noms_COMPLET.csv \
    --image-root images
# OCR : CLI `chandra` (paquet chandra-ocr) contre un serveur vLLM qui sert datalab-to/chandra-ocr-2
uv run decidon-tables ocr --images images --sortie ocr --endpoint http://localhost:8000
# page mal lue : découpe en trois colonnes, puis OCR de chaque colonne
uv run decidon-tables columns images/…/f0121.png colonnes/<ark>/f0121
```

`ocr` est un client **poli** : il n'envoie que `--npar` requêtes à la fois (2 par défaut) et
attend, avant chaque page, que le serveur n'ait ni file d'attente ni trafic d'un autre usager.
Il reprend là où il s'est arrêté, et abandonne une page après trois sorties vides : le CLI peut
sortir en succès sur un `.md` vide.

### Contrôles de l'OCR

Ils **listent des pages suspectes** et ne corrigent rien : chaque cas se tranche sur le scan, et la
décision s'écrit dans un CSV de `config/` que `clean`, `skeleton` ou `build` relisent.

| commande | repère |
|---|---|
| `qc-loops` | boucles d'hallucination (segment ou tête répétés), compteurs emballés, pages blanches |
| `qc-missing` | doublons de folio (Gallica sert parfois deux fois la même page), pages manquantes (rupture alphabétique) |
| `qc-out-of-index` | pages qui ne sont pas de l'index : liminaires, tables chronologiques, planches, grilles |

## Les entrées (`--entrees`)

```
decidon-tables-entrees-261116/
├── ocr/
│   ├── names/
│   │   ├── ocr_chandra2_tables/<ark>/<folio>/<folio>.md (+ _metadata.json)
│   │   ├── ocr_chandra2/…            trois campagnes d'OCR, lues dans cet ordre :
│   │   ├── ocr_chandra2_gt_nel/…     la première qui a la page gagne
│   │   └── columns/<ark>/<folio>/<folio>c1.md …     ré-OCR par colonnes, prioritaire
│   └── subjects/
│       ├── pages/…
│       └── columns/…
├── ner/
│   ├── names.jsonl  subjects.jsonl  sorties de `ner` qui ont servi au livrable
│   └── labels.json                  leur description (champ export.ner)
├── gold/annotations_normalisees.json   annotation humaine de 357 pages de tables des noms
│                                       (export Label Studio, champs d'identité retirés)
└── corrections/
    ├── names/<table_id>.jsonl, _gel/<table_id>/<folio>.json
    └── subjects/…
```

L'OCR est la sortie **brute** du CLI `chandra` (markdown natif, sans conversion) : c'est la
typographie (gras, italique) qui porte la structure de l'index.

**Les journaux de relecture** (`corrections/`) contiennent les 17 738 gestes de la relecture
humaine des 4 789 pages : une opération par ligne (`retyper`, `fusionner`, `promouvoir`,
`scinder_item`…), ancrée sur une entrée par son rang **et** sa vedette attendue ; un geste dont
l'ancre ne retrouve plus sa vedette est mis en quarantaine plutôt qu'appliqué ailleurs. `_gel/`
garde l'état de chaque page validée (« une page validée ne bouge plus »). Le moteur qui les rejoue
est `patches_arbres.py` ; l'outil de relecture lui-même (un visualiseur web) n'est pas publié.
Le champ `qui: script` marque les gestes écrits par script plutôt que dans le visualiseur.

## `config/` : les décisions humaines

| fichier | lu par | rôle |
|---|---|---|
| `names/4GOLD_tables_noms_COMPLET.csv`, `subjects/4GOLD_tables_matieres_sujets.csv` | toutes les étapes | périmètre : une **table** = un ARK et une **plage de folios** (un volume porte jusqu'à quatre tables) |
| `names/pages_supprimees.csv`, `names/doublons_exclusion.csv`, `subjects/qc_matieres_verdicts.csv` | `clean` | pages écartées : liminaires, doublons, annexes hors périmètre |
| `names/troncatures_ocr.csv`, `subjects/troncatures_matieres.csv` | `clean` | fins de page où l'OCR a bouclé |
| `subjects/fantomes_matieres.csv` | `clean` | paragraphes inventés par l'OCR |
| `names/pages_hors_index.csv` | `ner`, `skeleton` | pages qui ne sont pas de l'index |
| `names/lignes_en_paragraphes.csv`, `subjects/racine_squelette/lignes_en_paragraphes.csv` | `skeleton` | pages que l'OCR a rendues en lignes au lieu de paragraphes |
| `names/entetes_manquants.csv`, `names/faux_entetes.csv` | `build` | têtes que la typographie ne permet pas de voir, ou qu'elle fait voir à tort |
| `names/vedettes_cadratin.csv` | `build` | folios où la vedette s'arrête au premier cadratin |
| `names/divisions_legislature.csv` | `build` | tables où « Nᵉ législature » en ligne ouvre une sous-entrée |
| `subjects/vide_*.csv` | `build` | équivalents vides pour les matières (leurs règles sont dans le code) |

Ces fichiers sont dans `src/decidon_tables/config/` ; `run --config <dossier>` en prend d'autres.
Le principe est le même partout : **le détecteur trie, l'humain tranche, le CSV rend la décision
rejouable.** Chaque ligne porte une ancre textuelle ; une ancre introuvable est signalée.

## Limites

- **`--ner relancer` ne redonne pas exactement les entités publiées.** Sur les tables des noms,
  la sortie publiée (`ner/names.jsonl`) a été produite en août 2026, avant des corrections du
  corpus et du périmètre ; les règles s'appuient sur un lexique tiré du corpus entier (le « témoin
  minuscule »), si bien que le NER rejoué aujourd'hui diffère sur **0,24 % des entités** (1 516 sur
  631 900, 609 pages), surtout des matières devenues personnes. Sur les tables des matières, il
  redonne les mêmes 251 963 entités. Dans les deux cas les **`uuid` des entités sont neufs** :
  ce sont des UUID v4, tirés à chaque exécution de `ner`. C'est pourquoi `run` reprend par défaut
  les sorties NER des entrées.
- La relecture humaine est attachée à l'arbre que ces entités ont produit : rejouer les journaux
  sur un autre arbre (`--ner relancer`) peut mettre des gestes en quarantaine.
- Les arbres intermédiaires (`travail/*/trees/`) enregistrent le chemin des fichiers NER et gold
  lus : d'une machine à l'autre, ils ne diffèrent que par ces deux champs.

## Licences

- Code : **MIT** (`LICENSE`).
- Artefact d'entrées (OCR, entités, annotation, journaux) : **CC BY 4.0**. Texte issu de
  reproductions numériques Gallica — Source gallica.bnf.fr / Bibliothèque nationale de France.
  Usage commercial, et usage en IA hors recherche académique non lucrative, soumis aux conditions
  de la BnF. Les images ne sont pas redistribuées.

## Citation

Auteurs : Mathieu Rivière ([ORCID 0009-0006-5829-7152](https://orcid.org/0009-0006-5829-7152)), Bertrand Duménieu ([ORCID 0000-0002-2517-2058](https://orcid.org/0000-0002-2517-2058)). *TODO : DOI du jeu de données.* Merci de mentionner le projet ANR DECIDON
(ANR-25-CE38-4063).
