"""OCR des folios par Chandra OCR 2, en client POLI d'un serveur vLLM partagé.

    decidon-tables ocr --images <dossier d'images> --sortie <racine OCR> \
        [--endpoint http://localhost:8000] [--chandra chemin/vers/chandra] [--npar 2]

Prérequis (hors de ce paquet) : le CLI `chandra` (paquet `chandra-ocr`, modèle
`datalab-to/chandra-ocr-2`) et un serveur vLLM qui sert ce modèle sous le nom `chandra`
(API compatible OpenAI). Le CLI écrit `<racine>/<ark>/<folio>/<folio>.md` (+ `.html`,
`_metadata.json`) : c'est le format attendu par `decidon-tables clean`. Le markdown est gardé tel
que le CLI l'écrit, sans conversion : c'est la typographie (gras, italique) qui porte la structure.

Politesse, pour un serveur que d'autres utilisent :
- `--npar` requêtes en parallèle au plus (2 par défaut) ;
- avant chaque page, lecture de `/metrics` : on attend tant que le serveur a une file d'attente
  (`num_requests_waiting > 0`), plus de `--npar` requêtes en cours (trafic d'un autre usager) ou ne
  répond pas. `--sans-attente` ne se justifie que sur un serveur dont on est le seul client.

Reprise : une image dont le `.md` existe et n'est PAS VIDE est sautée. Le CLI peut sortir en succès
en écrivant un `.md` vide : seul le contenu fait foi. Après `--max-vides` sorties vides, la page
est abandonnée (`<folio>.giveup`, à inspecter à la main).

Images attendues : `<…>/<ark>/fNNNN.png` (l'ARK est le nom du dossier parent), comme les écrit
`decidon-tables fetch`.
"""
from __future__ import annotations

import argparse
import csv
import os
import subprocess
import sys
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

_verrou = threading.Lock()


def log(msg: str) -> None:
    with _verrou:
        print(msg, flush=True)


def metriques(endpoint: str) -> dict[str, float] | None:
    try:
        with urllib.request.urlopen(f"{endpoint}/metrics", timeout=5) as r:
            texte = r.read().decode("utf-8", "replace")
    except OSError:
        return None
    out = {}
    for ligne in texte.splitlines():
        for k in ("vllm:num_requests_running", "vllm:num_requests_waiting"):
            if ligne.startswith(k) and k not in out:
                try:
                    out[k] = float(ligne.split()[-1])
                except ValueError:
                    pass
    return out


def attendre_creux(endpoint: str, npar: int, pause: float, nom: str) -> None:
    attendu = 0.0
    while True:
        m = metriques(endpoint)
        if m is None:
            raison = "serveur injoignable"
        elif m.get("vllm:num_requests_waiting", 0) > 0:
            raison = f"file d'attente du serveur ({int(m['vllm:num_requests_waiting'])})"
        elif m.get("vllm:num_requests_running", 0) > npar:
            raison = f"trafic externe ({int(m['vllm:num_requests_running'])} > {npar})"
        else:
            if attendu:
                log(f"reprise {nom} après {int(attendu)} s d'attente")
            return
        if attendu % 300 < pause:
            log(f"attente {nom} : {raison} ({int(attendu)} s)")
        time.sleep(pause)
        attendu += pause


def a_faire(images: Path, sortie: Path, priorite: set[tuple[str, str]]) -> list[Path]:
    todo = []
    for img in sorted(images.rglob("f*.png")):
        ark, folio = img.parent.name, img.stem
        d = sortie / ark / folio
        if (d / f"{folio}.md").is_file() and (d / f"{folio}.md").stat().st_size:
            continue
        if (d / f"{folio}.giveup").exists():
            continue
        todo.append(img)
    # tri stable : les pages prioritaires d'abord, le reste dans l'ordre alphabétique
    return sorted(todo, key=lambda p: (p.parent.name, p.stem) not in priorite)


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="decidon-tables ocr", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--images", type=Path, required=True)
    ap.add_argument("--sortie", type=Path, required=True)
    ap.add_argument("--endpoint", default=os.environ.get("CHANDRA_ENDPOINT", "http://localhost:8000"),
                    help="serveur vLLM (défaut : $CHANDRA_ENDPOINT, sinon http://localhost:8000)")
    ap.add_argument("--chandra", default="chandra", help="exécutable du CLI chandra")
    ap.add_argument("--npar", type=int, default=2)
    ap.add_argument("--pause", type=float, default=20.0, help="secondes entre deux lectures de /metrics")
    ap.add_argument("--sans-attente", action="store_true", help="ne pas consulter /metrics (serveur à soi)")
    ap.add_argument("--max-vides", type=int, default=3)
    ap.add_argument("--max-output-tokens", type=int, default=12384)
    ap.add_argument("--limite", type=int, default=0, help="n'OCRiser que N images (essai)")
    ap.add_argument("--priorite", type=Path, default=None,
                    help="CSV `ark,folio` (folio en nombre) des pages à traiter d'abord")
    a = ap.parse_args(argv)

    try:
        with urllib.request.urlopen(f"{a.endpoint}/v1/models", timeout=5) as r:
            if b"chandra" not in r.read().lower():
                raise SystemExit(f"le serveur {a.endpoint} ne sert pas de modèle « chandra »")
    except OSError as err:
        raise SystemExit(f"serveur injoignable : {a.endpoint} ({err})") from err

    priorite = set()
    if a.priorite:
        with a.priorite.open(encoding="utf-8") as f:
            for r in csv.DictReader(f):
                priorite.add((r["ark"], f"f{int(r['folio']):04d}"))
    todo = a_faire(a.images, a.sortie, priorite)
    if a.limite:
        todo = todo[:a.limite]
    log(f"à traiter : {len(todo)} images (npar={a.npar}, serveur {a.endpoint})")
    env = dict(os.environ, VLLM_API_BASE=f"{a.endpoint}/v1")   # le CLI lit VLLM_API_BASE

    def une(img: Path) -> str:
        ark, folio = img.parent.name, img.stem
        nom = f"{ark}/{folio}"
        if not a.sans_attente:
            attendre_creux(a.endpoint, a.npar, a.pause, nom)
        t0 = time.time()
        r = subprocess.run([a.chandra, str(img), str(a.sortie / ark), "--method", "vllm",
                            "--max-output-tokens", str(a.max_output_tokens)],
                           env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        d = a.sortie / ark / folio
        md = d / f"{folio}.md"
        if r.returncode:
            log(f"ÉCHEC {nom} ({time.time() - t0:.0f} s)")
            return "echec"
        if md.is_file() and md.stat().st_size:
            log(f"ok    {nom} ({time.time() - t0:.0f} s)")
            return "ok"
        d.mkdir(parents=True, exist_ok=True)
        compteur = d / f"{folio}.empty"
        n = (int(compteur.read_text()) if compteur.exists() else 0) + 1
        compteur.write_text(str(n))
        if n >= a.max_vides:
            (d / f"{folio}.giveup").touch()
            log(f"ABANDON {nom} : {n} sorties vides, page à inspecter à la main")
            return "abandon"
        log(f"VIDE  {nom} (tentative {n}/{a.max_vides})")
        return "vide"

    with ThreadPoolExecutor(max_workers=a.npar) as pool:
        bilans = list(pool.map(une, todo))
    log("bilan : " + ", ".join(f"{k} {bilans.count(k)}" for k in ("ok", "vide", "abandon", "echec")))
    if any(b in ("vide", "echec") for b in bilans):
        log("relancer la même commande reprend les pages restantes")
        sys.exit(1)


if __name__ == "__main__":
    main()
