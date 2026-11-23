"""Découpe une page d'index en 3 COLONNES.

⚠️ Deux régimes de séparation coexistent dans le corpus, et un détecteur qui n'en connaît qu'un
échoue sur la moitié des pages (mesuré : 3 · 3 · 2 · 0 · 0 · 3 · 1 colonnes sur 7 pages) :
  * un FILET vertical imprimé  → colonne de pixels SOMBRES sur presque toute la hauteur ;
  * une simple gouttière blanche → colonne de pixels CLAIRS.
La mise en page est connue (3 colonnes régulières) : plutôt que de deviner le régime, on cherche
la meilleure coupure dans une FENÊTRE autour de chaque tiers, en prenant l'extremum du profil
d'encre — max s'il y a un filet, min sinon. Le nombre de colonnes n'est jamais deviné.
"""
import sys
from pathlib import Path
from PIL import Image

N = 300


def profil(im):
    g = im.convert("L")
    w, h = g.size
    d = g.crop((0, int(h * .08), w, int(h * .92))).resize((w, N)).load()
    return [sum(1 for y in range(N) if d[x, y] < 150) for x in range(w)]


def filets(p, w, part=0.40):
    """Centres des colonnes de pixels sombres sur ≥ `part` de la hauteur = les filets imprimés."""
    out, deb = [], None
    for x, v in enumerate(p + [0]):
        if v >= N * part and deb is None:
            deb = x
        elif v < N * part and deb is not None:
            out.append((deb + x) // 2)
            deb = None
    return out


def colonnes(im, n=3, fen=0.05):
    p = profil(im)
    w = im.width
    encre = [x for x, v in enumerate(p) if v >= N * .02]
    g, d = (encre[0], encre[-1]) if encre else (0, w - 1)
    # 1) régime FILET : n-1 filets internes, chacun près de son tiers → on les prend tels quels
    tiers = [g + (d - g) * i // n for i in range(1, n)]
    intern = [x for x in filets(p, w) if g + w * .04 < x < d - w * .04]
    pris = [min((x for x in intern if abs(x - c) < w * 0.10), key=lambda x: abs(x - c), default=None)
            for c in tiers]
    if all(x is not None for x in pris) and len(set(pris)) == n - 1:
        return list(zip([g] + pris, pris + [d]))
    # 2) sinon régime GOUTTIÈRE : extremum du profil dans la fenêtre du tiers
    coupes = [g]
    for i in range(1, n):
        c = g + (d - g) * i // n
        a, b = max(g + 1, int(c - w * fen)), min(d, int(c + w * fen))
        zone = p[a:b]
        # filet = pic net (>=40 % de la hauteur) ; sinon gouttière = minimum
        k = zone.index(max(zone)) if max(zone) >= N * .4 else zone.index(min(zone))
        coupes.append(a + k)
    return list(zip(coupes, coupes[1:] + [d]))


def cli() -> None:
    """decidon-tables columns <image> <dossier> : écrit <dossier>/<folio>c1.png … c3.png."""
    if len(sys.argv) != 3 or sys.argv[1] in ("-h", "--help"):
        raise SystemExit("usage : decidon-tables columns <image fNNNN.png> <dossier de sortie>\n\n"
                         + __doc__)
    src, dst = Path(sys.argv[1]), Path(sys.argv[2])
    im = Image.open(src)
    cols = colonnes(im)
    larg = [b - a for a, b in cols]
    print(f"{src.parent.name}/{src.stem} {im.size} → {cols} largeurs {larg}")
    dst.mkdir(parents=True, exist_ok=True)
    for i, (a, b) in enumerate(cols, 1):
        im.crop((max(0, a - 16), 0, min(im.width, b + 16), im.height)).save(dst / f"{src.stem}c{i}.png")


if __name__ == "__main__":
    cli()
