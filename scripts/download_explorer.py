"""Baixa uma edição dos dados publicados pelo Explorer para uma pasta nova."""

import argparse
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.request import urlopen

BASE = "https://obronco.github.io/itbi-sp-dashboard/parquet/"
ROOT = Path(__file__).resolve().parents[1]


def fetch(name):
    with urlopen(BASE + name, timeout=90) as response:
        return response.read()


def download(destination):
    if destination.exists():
        raise SystemExit(f"{destination} já existe. Escolha uma pasta nova para esta edição.")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=destination.parent) as temp:
        staging = Path(temp) / "parquet"
        staging.mkdir()
        raw = fetch("manifest.json")
        manifest = json.loads(raw)
        for entry in manifest["years"]:
            name = f"itbi_{int(entry['year']):04d}.parquet"
            if name != entry["file"]:
                raise ValueError("Nome de partição inesperado no manifesto.")
            data = fetch(name)
            if len(data) != entry["bytes"]:
                raise ValueError(f"Tamanho divergente em {name}. Repita o download.")
            (staging / name).write_bytes(data)
        if manifest.get("ipca"):
            (staging / "ipca.json").write_bytes(fetch("ipca.json"))
        if raw != fetch("manifest.json"):
            raise ValueError("A publicação mudou durante o download. Repita o comando.")
        (staging / "manifest.json").write_bytes(raw)
        staging.rename(destination)
    print(f"{len(manifest['years'])} anos de pagamento em {destination}.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", nargs="?", type=Path, default=ROOT / "parquet")
    download(parser.parse_args().destination)
