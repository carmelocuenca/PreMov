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

Los fotogramas se escriben en disco mientras se graba, en crudo (Bayer de 8
bits, sin comprimir), así que la duración la limita el disco y no la RAM. Son
unos 1.2GB/s con 4 cámaras a 1936x1216 y 125fps: 71GB por minuto. Cada toma
es una carpeta nueva:

    toma_<fecha>_<hora>/
        <cámara>.raw             fotogramas seguidos, sin cabecera
        <cámara>_fotogramas.csv  identificador y hora de cada fotograma
        tiempos.csv              instante de cada pulso (solo tomas válidas)
        toma.json                resolución, fps, exposición, validez...

Se llama ..._EN_CURSO mientras se graba. Al terminar se valida (ver
`validate_take`): si alguna cámara no tiene exactamente los mismos pulsos que
las demás, o falta alguno, pasa a llamarse ..._NO_VALIDA y el script termina
con código 2. Si el disco no da abasto, la toma se detiene y no es válida:
nunca se descartan fotogramas en silencio.

Para obtener vídeos .mp4 o imágenes .png, usa después raw_to_mp4.py.

Uso:
    python hw_trigger_capture.py -d SEGUNDOS [--fps FPS] [--resolution WxH]
"""
import argparse
import csv
import json
import math
import mmap
import os
import queue
import re
import shutil
import socket
import statistics
import sys
import threading
import time
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
from typing import Optional

import numpy as np
from vmbpy import Camera, Frame, FrameStatus, PixelFormat, Stream, VmbSystem

from speed_test_capture import parse_resolution, set_resolution, wait_before_recording

CC320_PORT = 30313
STAGGER_S = 0.3
# Margen para que lleguen los últimos fotogramas tras parar el reloj (en
# pruebas, el último llegó a los ~14ms).
DRAIN_S = 0.5
# Bloque de escritura: múltiplo de 4096, como exige O_DIRECT, y del ancho de
# franja del RAID (1MB).
WRITE_BLOCK = 16 * 1024 * 1024
# Segundos de grabación que caben en la cola de cada cámara para absorber
# parones del disco. Si se llena, la toma se detiene.
QUEUE_SECONDS = 10.0
MAX_QUEUE_RAM_FRACTION = 0.5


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


def validate_take(results: "dict[str, DiskRecorder]", period_s: float) -> None:
    """Lanza AlignmentError si la toma no sirve para estéreo: todas las
    cámaras deben tener exactamente los mismos pulsos, sin que falte ninguno
    entre el primero y el último."""
    for cid, res in results.items():
        if res.error:
            raise AlignmentError(f"{cid}: {res.error}")
        if res.incomplete:
            raise AlignmentError(f"{cid}: {res.incomplete} fotogramas incompletos")
    counts = {cid: len(res.frames) for cid, res in results.items()}
    if len(set(counts.values())) > 1:
        raise AlignmentError(f"distinto número de fotogramas por cámara: {counts}")
    common, keep = align_by_pulse(
        {cid: res.frames for cid, res in results.items()}, period_s)
    n = next(iter(counts.values()))
    if len(common) != n or any(k != list(range(n)) for k in keep.values()):
        raise AlignmentError("las cámaras no empezaron o terminaron en el mismo pulso")
    missing = common[-1] - common[0] + 1 - n
    if missing:
        raise AlignmentError(f"faltan {missing} pulsos en mitad de la toma")


class DiskRecorder:
    """Recibe los fotogramas de una cámara y los escribe en disco desde un
    hilo propio, para no frenar la recepción.

    El .raw contiene los fotogramas uno detrás de otro, sin cabecera ni
    relleno. Se escribe con O_DIRECT para que el ritmo sea constante: a través
    de la caché del sistema habría parones al volcarla."""

    def __init__(self, folder: Path, cam_id: str, frame_bytes: int,
                 expected_frames: int, queue_frames: int):
        self.frames = []  # (t_llegada, t_cámara) en segundos
        self.incomplete = 0
        self.error = None
        self.written = 0
        self.max_queue = 0
        self.slowest_write_s = 0.0
        self._frame_bytes = frame_bytes
        self._queue = queue.Queue(maxsize=queue_frames)
        self._log = open(folder / f"{cam_id}_fotogramas.csv", "w", newline="")
        self._fd = os.open(folder / f"{cam_id}.raw",
                           os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_DIRECT, 0o664)
        try:
            # Reserva real de espacio: si no cabe, falla aquí y no a mitad.
            os.posix_fallocate(self._fd, 0, frame_bytes * expected_frames)
        except OSError:
            os.close(self._fd)
            self._log.close()
            raise
        self._thread = threading.Thread(target=self._run, name=f"disco-{cam_id}")
        self._thread.start()

    def __call__(self, cam: Camera, stream: Stream, frame: Frame):
        arrival = time.perf_counter()
        if frame.get_status() != FrameStatus.Complete:
            self.incomplete += 1
        elif self.error is None:
            item = (frame.as_numpy_ndarray().copy(), frame.get_id(),
                    frame.get_timestamp() / 1e9, arrival)
            try:
                self._queue.put_nowait(item)
            except queue.Full:
                self.error = ("el disco no ha podido seguir el ritmo de la "
                              "cámara (cola llena)")
            else:
                self.frames.append((arrival, item[2]))
                self.max_queue = max(self.max_queue, self._queue.qsize())
        cam.queue_frame(frame)

    def _write(self, block: memoryview) -> None:
        start = time.perf_counter()
        n = os.write(self._fd, block)
        if n != len(block):
            raise OSError(f"escritura incompleta ({n} de {len(block)} bytes)")
        self.slowest_write_s = max(self.slowest_write_s, time.perf_counter() - start)

    def _run(self) -> None:
        buffer = mmap.mmap(-1, WRITE_BLOCK)  # alineado a página, para O_DIRECT
        view = memoryview(buffer)
        array = np.frombuffer(buffer, np.uint8)
        used = 0
        log = csv.writer(self._log)
        log.writerow(["fotograma", "id_camara", "t_camara_s", "t_llegada_s"])
        while (item := self._queue.get()) is not None:
            if self.error is not None and self.written < 0:
                continue  # ya falló el disco: solo vaciar la cola
            image, frame_id, t_cam, arrival = item
            try:
                data = image.reshape(-1)
                if data.size != self._frame_bytes:
                    raise OSError(f"fotograma de {data.size} bytes, se "
                                  f"esperaban {self._frame_bytes}")
                pos = 0
                while pos < data.size:
                    n = min(data.size - pos, WRITE_BLOCK - used)
                    array[used:used + n] = data[pos:pos + n]
                    used += n
                    pos += n
                    if used == WRITE_BLOCK:
                        self._write(view)
                        used = 0
                log.writerow([self.written, frame_id, f"{t_cam:.9f}", f"{arrival:.6f}"])
                self.written += 1
            except OSError as e:
                self.error = f"error al escribir en disco: {e}"
                self.written = -1
        try:
            if self.written >= 0:
                if used:
                    padded = (used + 4095) // 4096 * 4096
                    self._write(view[:padded])
                os.ftruncate(self._fd, self.written * self._frame_bytes)
                os.fsync(self._fd)
            self._log.close()
        except OSError as e:
            self.error = f"error al cerrar el fichero: {e}"
        finally:
            os.close(self._fd)

    def close(self) -> None:
        """Escribe lo que quede en la cola y cierra. Llamar solo cuando la
        cámara ya no entregue fotogramas."""
        self._queue.put(None)
        self._thread.join()
        if self.error is None and self.written != len(self.frames):
            self.error = (f"recibidos {len(self.frames)} fotogramas pero "
                          f"escritos {self.written}")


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
    parser.add_argument("-o", "--output", type=Path, default=Path("/data"),
                         help="carpeta donde crear la de la toma (default "
                              "/data, el RAID 0). Necesita un disco capaz de "
                              "sostener el ritmo de las cámaras.")
    parser.add_argument("--prefix", type=str, default="toma",
                         help="nombre de la toma; se le añaden fecha y hora, "
                              "así que nunca sobrescribe otra (default 'toma')")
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
    if not (args.output.is_dir() and os.access(args.output, os.W_OK)):
        print(f"No se puede escribir en {args.output}. Indica otra carpeta con -o.",
              file=sys.stderr)
        return 1
    started = datetime.now()
    name = f"{args.prefix}_{started:%Y%m%d_%H%M%S}"
    folder = args.output / f"{name}_EN_CURSO"
    folder.mkdir()

    print(f"CC320: periodo programado {period_ms:.3f}ms ({configured_fps:.2f}fps), "
          f"exposición {exposure_us:.0f}us")

    recorders = {}
    dims = {}
    exposures = {}
    elapsed = 0.0
    failure = None
    try:
        with VmbSystem.get_instance() as vmb:
            cams = [c for c in vmb.get_all_cameras() if "Simulator" not in c.get_name()]
            if not cams:
                raise RuntimeError("no hay cámaras físicas")
            # Un segundo de más: el reloj se para algo después del plazo.
            expected_frames = math.ceil((args.duration + 1.0) * configured_fps)

            with ExitStack() as stack:
                opened = []
                try:
                    print("Parando el reloj del CC320 (RB1,0)...")
                    stop_trigger_clock(args.cc320_ip)
                    for cam in cams:
                        stack.enter_context(cam)
                        configure(cam, exposure_us, args.resolution)
                        cid = cam.get_id()
                        w, h = dims[cid] = (cam.Width.get(), cam.Height.get())
                        exposures[cid] = cam.ExposureTime.get()
                        queue_frames = max(8, int(min(
                            QUEUE_SECONDS * configured_fps,
                            available_ram_bytes() * MAX_QUEUE_RAM_FRACTION
                            / len(cams) / (w * h))))
                        recorders[cid] = DiskRecorder(folder, cid, w * h,
                                                      expected_frames, queue_frames)
                        opened.append(cam)
                        cam.start_streaming(handler=recorders[cid], buffer_count=64)
                        print(f"{cid}: armada (TriggerMode=On, Line0, "
                              f"{w}x{h}, exposición {exposure_us:.0f}us)")
                        time.sleep(STAGGER_S)

                    rate = sum(w * h for w, h in dims.values()) * configured_fps
                    print(f"\nLas {len(opened)} cámaras armadas. Ritmo previsto "
                          f"{rate / 1e9:.2f}GB/s, {rate * args.duration / 1e9:.1f}GB "
                          f"en total.")
                    wait_before_recording(args.pause, args.delay, args.beep)
                    early = sum(len(r.frames) + r.incomplete for r in recorders.values())
                    if early:
                        raise RuntimeError(f"han llegado {early} fotogramas con el "
                                           f"reloj del CC320 parado")

                    t_ready = time.perf_counter()
                    print("Grabando: arranca el reloj del CC320 (Ctrl+C para "
                          "terminar antes)...")
                    try:
                        set_trigger_period_ms(args.cc320_ip, period_ms, settle=0.1)
                        deadline = t_ready + args.duration
                        while time.perf_counter() < deadline:
                            time.sleep(min(0.1, max(0.0, deadline - time.perf_counter())))
                            if any(r.error for r in recorders.values()):
                                print("!! Error de grabación: se detiene la toma.",
                                      file=sys.stderr)
                                break
                    except KeyboardInterrupt:
                        print("\nDetenida por el usuario.")
                    elapsed = time.perf_counter() - t_ready
                    stop_trigger_clock(args.cc320_ip)
                    print("Fin: reloj del CC320 parado. Vaciando colas a disco...")
                    time.sleep(DRAIN_S)
                finally:
                    # Se ejecuta pase lo que pase, para no dejar las cámaras
                    # atascadas en TriggerMode=On (rompería cualquier script
                    # posterior que no use trigger), los hilos de escritura
                    # esperando ni el CC320 sin su periodo.
                    for cam in opened:
                        try:
                            cam.stop_streaming()
                        except Exception:
                            pass
                        try:
                            cam.TriggerMode.set("Off")
                        except Exception:
                            pass
                    for rec in recorders.values():
                        rec.close()
                    try:
                        set_trigger_period_ms(args.cc320_ip, period_ms)
                    except Exception as e:
                        print(f"!! No se pudo restaurar el periodo del CC320 "
                              f"({type(e).__name__}): su reloj puede seguir "
                              f"parado. Usa --fps en la próxima captura.",
                              file=sys.stderr)
    except (Exception, KeyboardInterrupt) as e:
        failure = f"{type(e).__name__}: {e}"
        print(f"Error durante la captura ({failure})", file=sys.stderr)
        if not any(rec.frames for rec in recorders.values()):
            shutil.rmtree(folder)  # solo contiene ficheros vacíos de esta toma
            return 1

    print(f"\n--- Resultado tras {elapsed:.2f}s a {configured_fps:.2f}fps "
          f"programados (esperado ~{elapsed * configured_fps:.0f} frames/cámara) ---")
    for cid, rec in recorders.items():
        n = len(rec.frames)
        span = rec.frames[-1][0] - rec.frames[0][0] if n >= 2 else 0
        fps_real = (n - 1) / span if span > 0 else 0
        print(f"{cid}: {n} frames  fps_real={fps_real:.2f}  cola máxima "
              f"{rec.max_queue}  escritura más lenta {rec.slowest_write_s * 1000:.0f}ms")

    if failure is None:
        try:
            validate_take(recorders, period_ms / 1000.0)
        except AlignmentError as e:
            failure = str(e)

    info = {
        "valida": failure is None,
        "motivo_no_valida": failure,
        "inicio": started.isoformat(timespec="seconds"),
        "periodo_ms": period_ms,
        "fps_programados": configured_fps,
        "formato": "BayerRG8",
        "camaras": {cid: {"ancho": dims[cid][0], "alto": dims[cid][1],
                          "exposicion_us": exposures[cid],
                          "fotogramas": max(rec.written, 0)}
                    for cid, rec in recorders.items()},
    }
    if failure is None:
        # Instante de cada fotograma según el reloj de cada cámara, contado
        # desde su primer pulso (que es el mismo para todas).
        with open(folder / "tiempos.csv", "w", newline="") as f:
            out = csv.writer(f)
            out.writerow(["fotograma"] + [f"t_s_{cid}" for cid in recorders])
            for i, row in enumerate(zip(*(rec.frames for rec in recorders.values()))):
                out.writerow([i] + [f"{t_cam - rec.frames[0][1]:.6f}" for (_, t_cam), rec
                                    in zip(row, recorders.values())])
    (folder / "toma.json").write_text(json.dumps(info, indent=2, ensure_ascii=False) + "\n")
    folder = folder.rename(args.output / (name if failure is None else f"{name}_NO_VALIDA"))

    if failure is not None:
        print(f"\n!! TOMA NO VÁLIDA: {failure}.\n!! No la uses para estéreo: el "
              f"fotograma N puede no ser el mismo instante en todas las cámaras.\n"
              f"!! {folder}", file=sys.stderr)
        return 2
    spreads = [(max(ts) - min(ts)) * 1000 for ts in
               zip(*([t for t, _ in rec.frames] for rec in recorders.values()))]
    print(f"\nTOMA VÁLIDA: {len(spreads)} pulsos, los mismos en las "
          f"{len(recorders)} cámaras y sin huecos.\n"
          f"  Diferencia de llegada en un mismo pulso: mediana "
          f"{statistics.median(spreads):.2f} ms, máxima {max(spreads):.2f} ms\n"
          f"  {folder}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
