#!/usr/bin/env python
"""Convierte una toma en crudo de hw_trigger_capture.py a vídeos .mp4, o
extrae fotogramas sueltos como .png sin pérdida. No modifica los .raw.

Para medir (p.ej. estimar la pose) son preferibles los .png o los propios
.raw: el .mp4 comprime con pérdida.

Uso:
    python raw_to_mp4.py /data/toma_20261222_120000
    python raw_to_mp4.py /data/toma_20261222_120000 --png 0 125 250
"""
import argparse
import csv
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import cv2
import numpy as np

# Aunque la cámara llama "BayerRG8" a este formato, corresponde a la constante
# "BG" de OpenCV (verificado contra la conversión BGR8 nativa del SDK): con
# BayerRG2BGR los canales rojo y azul salían intercambiados.
BAYER_TO_BGR = cv2.COLOR_BayerBG2BGR


def open_raw(folder: Path, cam_id: str, cam: dict) -> np.ndarray:
    """Fotogramas en crudo (n, alto, ancho), leídos del disco bajo demanda."""
    shape = (cam["fotogramas"], cam["alto"], cam["ancho"])
    path = folder / f"{cam_id}.raw"
    if path.stat().st_size != int(np.prod(shape, dtype=np.int64)):
        raise ValueError(f"{path} no tiene el tamaño que indica toma.json")
    return np.memmap(path, np.uint8, "r", shape=shape)


def real_fps(folder: Path, info: dict) -> int:
    """fps medidos en la toma; los programados si no hay tiempos.csv."""
    path = folder / "tiempos.csv"
    if path.exists():
        with open(path, newline="") as f:
            rows = list(csv.reader(f))[1:]
        if len(rows) > 1:
            return max(1, round((len(rows) - 1) / float(rows[-1][1])))
    return max(1, round(info["fps_programados"]))


def write_mp4(folder: Path, cam_id: str, cam: dict, fps: int) -> str:
    raw = open_raw(folder, cam_id, cam)
    path = folder / f"{cam_id}.mp4"
    writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), fps,
                             (cam["ancho"], cam["alto"]))
    if not writer.isOpened():
        raise RuntimeError(f"no se pudo crear {path}")
    for image in raw:
        writer.write(cv2.cvtColor(np.asarray(image), BAYER_TO_BGR))
    writer.release()
    return f"{path}  ({len(raw)} frames @ {fps}fps)"


def write_pngs(folder: Path, cam_id: str, cam: dict, numbers: "list[int]") -> str:
    raw = open_raw(folder, cam_id, cam)
    out = folder / "png"
    out.mkdir(exist_ok=True)
    for n in numbers:
        if not 0 <= n < len(raw):
            raise ValueError(f"{cam_id} no tiene el fotograma {n} (hay {len(raw)})")
        path = out / f"{cam_id}_{n:06d}.png"
        if not cv2.imwrite(str(path), cv2.cvtColor(np.asarray(raw[n]), BAYER_TO_BGR)):
            raise RuntimeError(f"no se pudo escribir {path}")
    return f"{cam_id}: {len(numbers)} imágenes en {out}"


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("toma", type=Path, help="carpeta de la toma")
    parser.add_argument("--png", type=int, nargs="+", metavar="N",
                         help="extrae estos fotogramas (desde 0) de cada cámara "
                              "como .png, en lugar de generar los .mp4")
    parser.add_argument("--force", action="store_true",
                         help="convierte aunque la toma no sea válida")
    args = parser.parse_args()

    try:
        info = json.loads((args.toma / "toma.json").read_text())
    except OSError as e:
        print(f"No es una toma terminada: {e}", file=sys.stderr)
        return 1
    if not info["valida"] and not args.force:
        print(f"Toma NO VÁLIDA: {info['motivo_no_valida']}. Usa --force para "
              f"convertirla igualmente.", file=sys.stderr)
        return 2

    fps = real_fps(args.toma, info)

    def convert(item):
        cam_id, cam = item
        if args.png:
            return write_pngs(args.toma, cam_id, cam, args.png)
        return write_mp4(args.toma, cam_id, cam, fps)

    try:
        with ThreadPoolExecutor() as pool:
            for line in pool.map(convert, info["camaras"].items()):
                print(line)
    except (OSError, ValueError, RuntimeError) as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
