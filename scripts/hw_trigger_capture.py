#!/usr/bin/env python
"""Captura sincronizada de las 4 cámaras por trigger de hardware desde el
CC320 (vía Line0), con fps y resolución configurables.

Este script siempre LEE primero el periodo de trigger ya programado en el
CC320 (comando de solo lectura `ST`). Con ese dato:
  - si no se pide --fps, lo deja como está y lo usa para calcular una
    exposición segura por defecto (si no se indica -e);
  - si se pide --fps y ya coincide, tampoco toca nada;
  - si se pide --fps y NO coincide, lo programa (comando `RB1,p`, un único
    envío, sin guardarlo de forma permanente con AW) y vuelve a leer para
    confirmar el cambio antes de seguir.

Para que las cámaras empiecen y terminen en el mismo pulso, el reloj interno
del CC320, común a todas sus salidas, se para antes de armarlas (`RB1,0`), se
arranca con todas esperando (`RB1,p`) y se vuelve a parar al terminar. Al
salir se restaura el periodo. No se usa la puerta (RV3): se comprobó que,
una vez abierta, `RV3,0` no detenía los pulsos.

Cada toma se valida antes de guardarla (ver `validate_take`): si alguna cámara
no tiene exactamente los mismos pulsos que las demás, o falta alguno, los
vídeos llevan NO_VALIDA en el nombre y el script termina con código 2. Las
tomas válidas incluyen un .csv con el instante de cada fotograma.

Uso:
    python hw_trigger_capture.py -d SEGUNDOS [--fps FPS] [--resolution WxH]
"""
import argparse
import csv
import os
import re
import socket
import statistics
import sys
import time
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
from typing import Optional

import cv2
from vmbpy import Camera, Frame, FrameStatus, PixelFormat, Stream, VmbSystem

from speed_test_capture import parse_resolution, set_resolution, wait_before_recording

CC320_PORT = 30313
STAGGER_S = 0.3
# Margen para que lleguen los últimos fotogramas tras parar el reloj (en
# pruebas, el último llegó a los ~14ms).
DRAIN_S = 0.5
# Verificado contra la conversión BGR8 nativa del SDK: con BayerRG2BGR los
# canales rojo y azul salían intercambiados.
BAYER_TO_BGR = cv2.COLOR_BayerBG2BGR


def cc320(cmd: str, ip: str, connect_timeout: float = 3.0, settle: float = 0.3) -> str:
    """Envía un comando y lee la respuesta completa hasta el terminador '>'
    (en vez de una sola lectura de tamaño fijo) — necesario para respuestas
    largas como la de ST, que no caben en un solo paquete."""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(connect_timeout)
    s.connect((ip, CC320_PORT))
    s.sendall(cmd.encode() + b"\r")
    time.sleep(settle)
    s.settimeout(0.5)
    chunks = []
    try:
        while True:
            chunk = s.recv(4096)
            if not chunk:
                break
            chunks.append(chunk)
            if b">" in chunk:
                break
    except socket.timeout:
        pass
    s.close()
    return b"".join(chunks).decode(errors="replace")


def read_trigger_period_ms(ip: str) -> float:
    """Lee el periodo de trigger actualmente programado en el CC320 (comando
    de solo lectura ST). No cambia nada en el dispositivo.

    El CC320 reporta el periodo en la unidad que corresponda según su
    magnitud (s, ms o us — ver manual CC320 sección 10.2/10.3, comando ST),
    no siempre en ms."""
    reply = cc320("ST", ip)
    m = re.search(r"trigger period\s*=\s*([\d.]+)\s*(ms|us|s)?", reply, re.IGNORECASE)
    if not m:
        raise RuntimeError(f"no se pudo interpretar la respuesta de ST: {reply!r}")
    value = float(m.group(1))
    unit = (m.group(2) or "ms").lower()
    if unit == "s":
        return value * 1000.0
    if unit == "us":
        return value / 1000.0
    return value


def set_trigger_period_ms(ip: str, period_ms: float, settle: float = 0.5) -> str:
    """Programa el periodo del trigger interno del CC320 (comando RB1,p —
    manual CC320 sección 10.3, "Set the internal free running trigger").
    Un único comando, sin reintentos: enviar muchos comandos de
    reconfiguración seguidos ya bloqueó el CC320 una vez en este proyecto.

    No se envía AW: el cambio no se guarda de forma permanente, así que un
    corte de corriente del CC320 restaura el último periodo que sí se
    guardó (desde su web/teclado, o con AW)."""
    return cc320(f"RB1,{period_ms:.1f}ms", ip, settle=settle)


def stop_trigger_clock(ip: str) -> None:
    """Para el reloj interno del CC320 (periodo 0): deja de haber pulsos en
    todas las salidas a la vez. No es permanente (no se envía AW)."""
    reply = cc320("RB1,0", ip)
    if ">" not in reply:
        raise RuntimeError(f"el CC320 no confirmó la parada del reloj: {reply!r}")


def available_ram_bytes() -> int:
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) * 1024
    except Exception:
        pass
    return 2 * 1024 ** 3


class AlignmentError(RuntimeError):
    """No se puede asegurar qué fotogramas corresponden al mismo pulso."""


# Desvío máximo admitido, en fracciones de periodo, entre lo medido y un
# número entero de pulsos. A partir de 0.5 se confundiría un pulso con el
# siguiente; 0.25 deja margen.
MAX_PULSE_ERROR = 0.25


def align_by_pulse(times: "dict[str, list[tuple[float, float]]]",
                   period_s: float) -> "tuple[list[int], dict[str, list[int]]]":
    """Empareja los fotogramas de varias cámaras por pulso de trigger.

    `times` tiene, por cámara, una tupla (t_llegada, t_cámara) en segundos
    por fotograma. Devuelve los números de los pulsos recibidos por TODAS las
    cámaras y, por cámara, los índices de sus fotogramas para esos pulsos.

    1. Dentro de cada cámara, los pulsos se numeran con su reloj interno,
       que no sufre los retrasos del USB: un pulso perdido deja un hueco.
    2. Los relojes de las cámaras no son comparables entre sí, así que el
       desfase entre numeraciones sale de la mediana de las diferencias de
       hora de llegada, insensible a retrasos puntuales.

    Lanza AlignmentError si algo no encaja con un número entero de pulsos."""
    pulses = {}
    for cid, ts in times.items():
        if not ts:
            raise AlignmentError(f"{cid} no ha recibido ningún fotograma")
        numbers = [0]
        for (_, prev), (_, cur) in zip(ts, ts[1:]):
            steps = (cur - prev) / period_s
            if round(steps) < 1 or abs(steps - round(steps)) > MAX_PULSE_ERROR:
                raise AlignmentError(
                    f"{cid}: {(cur - prev) * 1000:.2f}ms entre dos fotogramas, "
                    f"no es múltiplo del periodo ({period_s * 1000:.3f}ms)")
            numbers.append(numbers[-1] + round(steps))
        pulses[cid] = numbers

    ref = next(iter(times))
    ref_arrival = {n: t for n, (t, _) in zip(pulses[ref], times[ref])}
    index = {}
    for cid, ts in times.items():
        diffs = [t - ref_arrival[n] for n, (t, _) in zip(pulses[cid], ts)
                 if n in ref_arrival]
        if not diffs:
            raise AlignmentError(f"{cid} y {ref} no tienen pulsos comparables")
        shift = statistics.median(diffs) / period_s
        if abs(shift - round(shift)) > MAX_PULSE_ERROR:
            raise AlignmentError(
                f"{cid}: desfase de {shift:.2f} pulsos respecto a {ref}, "
                f"demasiado lejos de un número entero")
        index[cid] = {n + round(shift): i for i, n in enumerate(pulses[cid])}

    common = sorted(set.intersection(*(set(d) for d in index.values())))
    if not common:
        raise AlignmentError("ningún pulso ha llegado a todas las cámaras")
    return common, {cid: [d[n] for n in common] for cid, d in index.items()}


def validate_take(results: "dict[str, Collector]", period_s: float) -> None:
    """Lanza AlignmentError si la toma no sirve para estéreo: todas las
    cámaras deben tener exactamente los mismos pulsos, sin que falte ninguno
    entre el primero y el último."""
    for cid, res in results.items():
        if res.incomplete:
            raise AlignmentError(f"{cid}: {res.incomplete} fotogramas incompletos")
    counts = {cid: len(res.frames) for cid, res in results.items()}
    if len(set(counts.values())) > 1:
        raise AlignmentError(f"distinto número de fotogramas por cámara: {counts}")
    common, keep = align_by_pulse(
        {cid: [(t, tc) for t, _, tc in res.frames] for cid, res in results.items()},
        period_s)
    n = next(iter(counts.values()))
    if len(common) != n or any(k != list(range(n)) for k in keep.values()):
        raise AlignmentError("las cámaras no empezaron o terminaron en el mismo pulso")
    missing = common[-1] - common[0] + 1 - n
    if missing:
        raise AlignmentError(f"faltan {missing} pulsos en mitad de la toma")


class Collector:
    def __init__(self):
        self.frames = []  # (t_llegada, ndarray, t_cámara), tiempos en segundos
        self.incomplete = 0

    def __call__(self, cam: Camera, stream: Stream, frame: Frame):
        if frame.get_status() == FrameStatus.Complete:
            self.frames.append((time.perf_counter(),
                                frame.as_numpy_ndarray().copy(),
                                frame.get_timestamp() / 1e9))
        else:
            self.incomplete += 1
        cam.queue_frame(frame)


def configure(cam: Camera, exposure_us: float, resolution: Optional["tuple[int, int]"]) -> None:
    cam.set_pixel_format(PixelFormat.BayerRG8)
    # Si una sesión anterior dejó la cámara en modo libre con
    # AcquisitionFrameRateEnable=True, TriggerMode.set("On") más abajo
    # falla con "write access not allowed": son modos mutuamente excluyentes.
    try:
        cam.AcquisitionFrameRateEnable.set(False)
    except Exception:
        pass
    set_resolution(cam, resolution)
    tlo, thi = cam.DeviceLinkThroughputLimit.get_range()
    cam.DeviceLinkThroughputLimit.set(thi)
    cam.ExposureAuto.set("Off")
    lo, hi = cam.ExposureTime.get_range()
    cam.ExposureTime.set(min(max(exposure_us, lo), hi))
    cam.TriggerSelector.set("FrameStart")
    cam.TriggerSource.set("Line0")
    cam.TriggerActivation.set("RisingEdge")
    cam.TriggerMode.set("On")


EPILOG = """\
Ejemplos:
  # 5s, usando el fps y la resolución que ya tenga el CC320/la cámara
  python hw_trigger_capture.py -d 5

  # 5s a 60fps: si el CC320 no está ya a 60fps, lo reprograma antes de capturar
  python hw_trigger_capture.py -d 5 --fps 60

  # 2.5s, recorte 1K (más fps posibles que a resolución completa)
  python hw_trigger_capture.py -d 2.5 --resolution 1920x1080

  # el recorte con el que esta cámara alcanza su techo real (176fps)
  python hw_trigger_capture.py -d 2 --fps 176 --resolution 1936x862

  # espera a ENTER, cuenta atrás 5s y pita al empezar — para grabarte
  # solo, dando tiempo a colocarte delante de las cámaras
  python hw_trigger_capture.py -d 5 -p -s 5 -b

Resoluciones de referencia de esta cámara (Alvium 1800 U-240c), ANCHOxALTO:
  1936x1216   máxima del sensor (valor por defecto, sin --resolution)
  1920x1080   1080p/1K estándar
  1936x862    recorte con el que se alcanzan los 176fps reales de la cámara
  968x608     mitad de la máxima (menos detalle, más margen de fps/ancho de banda)

--resolution acepta cualquier ANCHOxALTO dentro del rango del sensor (no
hace falta que sea uno de los de arriba): se recorta centrado al valor
más cercano permitido por los incrementos de la cámara, nunca reescala.
"""


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, epilog=EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("-d", "--duration", type=float, required=True,
                         help="duración de la captura en segundos. "
                              "Obligatorio, sin valor por defecto. "
                              "Ejemplo: -d 5  (5 segundos)")
    parser.add_argument("--fps", type=float, default=None,
                         help="fps deseado (p.ej. --fps 60). Si no coincide "
                              "con el periodo ya programado en el CC320, lo "
                              "reprograma (un único comando, ver manual CC320 "
                              "sección 10.3) antes de capturar. Opcional: si "
                              "no se indica, deja el fps que ya esté "
                              "programado en el CC320 tal cual.")
    parser.add_argument("--resolution", type=parse_resolution, default=None,
                         help="resolución ANCHOxALTO (p.ej. --resolution "
                              "1920x1080). Opcional: por defecto, la máxima "
                              "del sensor (1936x1216 en esta cámara). Un "
                              "valor menor recorta centrado, no reescala — "
                              "ver más abajo valores de referencia conocidos "
                              "de esta cámara.")
    parser.add_argument("-e", "--exposure", type=float, default=None,
                         help="exposición fija en microsegundos. Por defecto, "
                              "90%% del periodo de trigger ya programado en "
                              "el CC320 (margen de seguridad para no perder "
                              "disparos).")
    parser.add_argument("--ram-fraction", type=float, default=0.6,
                         help="fracción de la RAM disponible que se puede "
                              "llenar de frames en crudo antes de cortar la "
                              "captura por seguridad (default 0.6)")
    parser.add_argument("-o", "--output", type=Path,
                         default=Path(__file__).resolve().parent.parent / "captures" / "hwtrigger",
                         help="carpeta de salida para los .mp4 (default "
                              "captures/hwtrigger)")
    parser.add_argument("--prefix", type=str, default=None,
                         help="prefijo de los ficheros generados; si se repite, "
                              "sobrescribe los anteriores (default "
                              "'hwtrig_<fecha>_<hora>', distinto en cada toma)")
    parser.add_argument("--cc320-ip", default=os.environ.get("PREMOV_CC320_IP"),
                         help="IP del controlador CC320 (o variable de entorno "
                              "PREMOV_CC320_IP; ver .env.example)")
    parser.add_argument("-p", "--pause", action="store_true",
                         help="espera a pulsar ENTER antes de arrancar los pulsos "
                              "del CC320 (las cámaras ya están armadas en ese punto, "
                              "la espera no cuesta fotogramas: el CC320 todavía "
                              "no está disparando pulsos)")
    parser.add_argument("-s", "--delay", type=float, default=0.0,
                         help="segundos de cuenta atrás después de pulsar ENTER "
                              "(o justo tras armar las cámaras si no se usa "
                              "-p/--pause) antes de arrancar los pulsos — para dar "
                              "tiempo a colocarse delante de las cámaras si se "
                              "está solo (default 0)")
    parser.add_argument("-b", "--beep", action="store_true",
                         help="emite un pitido (carácter BEL del terminal) justo "
                              "antes de arrancar los pulsos, tras la pausa/cuenta atrás "
                              "si las hay")
    args = parser.parse_args()

    if not args.cc320_ip:
        print("Falta la IP del CC320: pasa --cc320-ip o define PREMOV_CC320_IP "
              "(ver .env.example).", file=sys.stderr)
        return 1

    try:
        period_ms = read_trigger_period_ms(args.cc320_ip)
    except Exception as e:
        print(f"No se pudo leer el estado del CC320 ({type(e).__name__}): {e}",
              file=sys.stderr)
        return 1

    if period_ms <= 0 and args.fps is None:
        print("El reloj del CC320 está parado (periodo 0), quizá porque una "
              "captura se interrumpió. Indica los fps, p.ej. --fps 125.",
              file=sys.stderr)
        return 1
    configured_fps = 1000.0 / period_ms if period_ms > 0 else 0.0

    if args.fps is not None and abs(configured_fps - args.fps) / args.fps > 0.01:
        target_period_ms = round(1000.0 / args.fps, 1)
        print(f"El CC320 está a {configured_fps:.2f}fps (periodo {period_ms:.3f}ms); "
              f"programando {args.fps:.2f}fps pedidos (periodo {target_period_ms:.1f}ms)...")
        try:
            set_trigger_period_ms(args.cc320_ip, target_period_ms)
            period_ms = read_trigger_period_ms(args.cc320_ip)
        except Exception as e:
            print(f"No se pudo programar/verificar el periodo del CC320 "
                  f"({type(e).__name__}): {e}", file=sys.stderr)
            return 1

        configured_fps = 1000.0 / period_ms if period_ms > 0 else 0.0
        if abs(configured_fps - args.fps) / args.fps > 0.01:
            print(f"El CC320 sigue sin coincidir tras programarlo: ahora está "
                  f"a {configured_fps:.2f}fps (periodo {period_ms:.3f}ms), no "
                  f"a los {args.fps:.2f}fps pedidos.", file=sys.stderr)
            return 1
        print(f"CC320 reprogramado a {configured_fps:.2f}fps "
              f"(periodo {period_ms:.3f}ms).")

    exposure_us = args.exposure if args.exposure is not None else 0.9 * period_ms * 1000.0
    args.output.mkdir(parents=True, exist_ok=True)
    prefix = args.prefix or f"hwtrig_{datetime.now():%Y%m%d_%H%M%S}"

    print(f"CC320: periodo programado {period_ms:.3f}ms ({configured_fps:.2f}fps), "
          f"exposición {exposure_us:.0f}us")

    try:
        with VmbSystem.get_instance() as vmb:
            cams = [c for c in vmb.get_all_cameras() if "Simulator" not in c.get_name()]
            if not cams:
                print("No hay cámaras físicas.", file=sys.stderr)
                return 1

            results = {c.get_id(): Collector() for c in cams}
            dims = {}
            ram_budget = int(available_ram_bytes() * args.ram_fraction)
            stopped_early = False

            with ExitStack() as stack:
                opened = []
                try:
                    print("Parando el reloj del CC320 (RB1,0)...")
                    stop_trigger_clock(args.cc320_ip)
                    for cam in cams:
                        stack.enter_context(cam)
                        configure(cam, exposure_us, args.resolution)
                        dims[cam.get_id()] = (cam.Width.get(), cam.Height.get())
                        handler = results[cam.get_id()]
                        cam.start_streaming(handler=handler, buffer_count=64)
                        opened.append(cam)
                        w, h = dims[cam.get_id()]
                        print(f"{cam.get_id()}: armada (TriggerMode=On, Line0, "
                              f"{w}x{h}, exposición {exposure_us:.0f}us)")
                        time.sleep(STAGGER_S)

                    print(f"\nLas {len(opened)} cámaras armadas.")
                    wait_before_recording(args.pause, args.delay, args.beep)
                    early = sum(len(r.frames) + r.incomplete for r in results.values())
                    if early:
                        raise RuntimeError(f"han llegado {early} fotogramas con el "
                                           f"reloj del CC320 parado")

                    t_ready = time.perf_counter()
                    print("Grabando: arranca el reloj del CC320...")
                    set_trigger_period_ms(args.cc320_ip, period_ms, settle=0.1)

                    deadline = t_ready + args.duration
                    while time.perf_counter() < deadline:
                        time.sleep(0.1)
                        used = sum(len(r.frames) * dims[cid][0] * dims[cid][1]
                                   for cid, r in results.items())
                        if used >= ram_budget:
                            stopped_early = True
                            break
                    elapsed = time.perf_counter() - t_ready
                    stop_trigger_clock(args.cc320_ip)
                    print("Fin: reloj del CC320 parado.")
                    time.sleep(DRAIN_S)
                finally:
                    # Se ejecuta pase lo que pase, para no dejar las cámaras
                    # atascadas en TriggerMode=On (rompería cualquier script
                    # posterior que no use trigger) ni el CC320 sin su periodo.
                    for cam in opened:
                        try:
                            cam.stop_streaming()
                        except Exception:
                            pass
                        try:
                            cam.TriggerMode.set("Off")
                        except Exception:
                            pass
                    try:
                        set_trigger_period_ms(args.cc320_ip, period_ms)
                    except Exception as e:
                        print(f"!! No se pudo restaurar el periodo del CC320 "
                              f"({type(e).__name__}): su reloj puede seguir "
                              f"parado. Usa --fps en la próxima captura.",
                              file=sys.stderr)
    except Exception as e:
        print(f"Error durante la captura ({type(e).__name__}): {e}", file=sys.stderr)
        return 1

    if stopped_early:
        print(f"\n!! Corte de seguridad por RAM tras {elapsed:.2f}s "
              f"(pedidos {args.duration:.1f}s)")

    print(f"\n--- Resultado tras {elapsed:.2f}s a {configured_fps:.2f}fps "
          f"programados (esperado ~{elapsed * configured_fps:.0f} frames/cámara) ---")
    for cid, res in results.items():
        n = len(res.frames)
        if n >= 2:
            span = res.frames[-1][0] - res.frames[0][0]
            fps_real = (n - 1) / span if span > 0 else 0
            print(f"{cid}: {n} frames  fps_real={fps_real:.2f}")
        else:
            print(f"{cid}: {n} frames")

    valid = True
    try:
        validate_take(results, period_ms / 1000.0)
    except AlignmentError as e:
        valid = False
        prefix += "_NO_VALIDA"
        print(f"\n!! TOMA NO VÁLIDA: {e}.\n!! No la uses para estéreo: el "
              f"fotograma N puede no ser el mismo instante en todas las cámaras.",
              file=sys.stderr)
    else:
        spreads = [(max(ts) - min(ts)) * 1000 for ts in
                   zip(*([fr[0] for fr in res.frames] for res in results.values()))]
        print(f"\nTOMA VÁLIDA: {len(spreads)} pulsos, los mismos en las "
              f"{len(results)} cámaras y sin huecos.\n"
              f"  Diferencia de llegada en un mismo pulso: mediana "
              f"{statistics.median(spreads):.2f} ms, máxima {max(spreads):.2f} ms")
        # Instante de cada fotograma según el reloj de cada cámara, contado
        # desde su primer pulso (que es el mismo para todas).
        csv_path = args.output / f"{prefix}_tiempos.csv"
        with open(csv_path, "w", newline="") as f:
            out = csv.writer(f)
            out.writerow(["fotograma"] + [f"t_s_{cid}" for cid in results])
            for i, frs in enumerate(zip(*(res.frames for res in results.values()))):
                out.writerow([i] + [f"{fr[2] - res.frames[0][2]:.6f}"
                                    for fr, res in zip(frs, results.values())])
        print(f"  Tiempos -> {csv_path}")

    print("\nEscribiendo .mp4 ...")
    for cid, res in results.items():
        if not res.frames:
            continue
        w, h = dims[cid]
        span = res.frames[-1][0] - res.frames[0][0]
        fps_video = max(1, round((len(res.frames) - 1) / span)) if span > 0 else 1
        out_path = args.output / f"{prefix}_{cid}.mp4"
        writer = cv2.VideoWriter(str(out_path), cv2.VideoWriter_fourcc(*"mp4v"),
                                  fps_video, (w, h))
        for _, raw, _ in res.frames:
            writer.write(cv2.cvtColor(raw, BAYER_TO_BGR))
        writer.release()
        print(f"  {cid} -> {out_path}  ({len(res.frames)} frames @ {fps_video}fps)")

    return 0 if valid else 2


if __name__ == "__main__":
    sys.exit(main())
