# PreMov

Utilidades en Python para capturar vídeo simultáneo de 4 cámaras industriales
Allied Vision Alvium 1800 U-240c (USB3 Vision), conectadas a través de una
placa PCIe con hub USB3 de 4 puertos. Incluye captura en software a máxima
velocidad y captura sincronizada por hardware mediante un controlador de
disparo externo (Gardasoft CC320), con grabación continua en disco.

## Hardware necesario

- 4 cámaras Allied Vision Alvium 1800 U-240c (USB3 Vision), cada una
  conectada a un puerto USB3 independiente del hub.
- Una placa PCIe con hub USB3 de 4 puertos (probado con IOI
  U3X4-PCIE4XE304, basada en un switch Pericom + 4 controladores Renesas
  uPD720202, uno por puerto — cada cámara tiene su propio canal USB3
  completo, no hay reparto de ancho de banda entre ellas).
- (Opcional, solo para captura sincronizada por hardware) un controlador
  Gardasoft CC320, con su salida de disparo cableada a la línea `Line0` de
  cada cámara, y conectado al equipo por Ethernet (directamente, por
  ejemplo con un adaptador USB-Ethernet, o a través de la red local).
- (Solo para captura sincronizada por hardware) un disco capaz de escribir
  de forma sostenida unos 1.2GB/s, montado en `/data`. Probado con dos NVMe
  de 2TB en RAID 0. Un RAID 0 no tiene redundancia: si falla un disco se
  pierde todo, así que copia a otro sitio las tomas que quieras conservar.

## Software necesario

- Ubuntu 26.04 LTS (o similar).
- [VimbaX SDK](https://www.alliedvision.com/en/products/software/vimba-x-sdk/)
  de Allied Vision — **no se distribuye en este repositorio** ni por pip:
  hay que descargarlo del sitio de Allied Vision (requiere cuenta gratuita)
  e instalarlo en `/opt`.
- Conda (miniforge/miniconda/anaconda) para el entorno de Python.

## Instalación en una máquina nueva

1. **Descargar este repositorio.** Si no tienes el código todavía:
   ```bash
   git clone https://github.com/carmelocuenca/PreMov.git
   cd PreMov
   ```

2. **Instalar VimbaX.** Descarga el instalador de Allied Vision para Linux
   x86_64 y ejecútalo como root. Se instala en `/opt/VimbaX_<versión>/` e
   incluye un script que configura la variable de entorno
   `GENICAM_GENTL64_PATH` de forma permanente (crea
   `/etc/profile.d/VimbaX_GenTL_Path_64bit.sh`). Reinicia la sesión tras
   instalarlo.

3. **Añadir el usuario al grupo `video`.** La regla udev de VimbaX
   (`/etc/udev/rules.d/99-AVTUSBTL.rules`) intenta dar acceso a estas
   cámaras a cualquier usuario (`MODE="0666"`), pero si también hay
   instalado el SDK CVB de Stemmer Imaging (paquete `cvb*` en `/opt`),
   su regla `59-cvb_u3v.rules` reconoce antes estos mismos dispositivos
   por su clase USB3 Vision genérica y les asigna `GROUP="video"` con
   permisos más restrictivos — esa es la que gana en la práctica. Sin
   estar en ese grupo, `vmbpy`/VimbaX no verá ninguna cámara aunque
   estén bien conectadas. Comprueba los nodos reales con
   `ls -l /dev/bus/usb/*/*` si quieres verificarlo.
   ```
   sudo usermod -aG video $USER
   ```
   Cierra la sesión y vuelve a entrar (la pertenencia a un grupo nuevo
   no se aplica a una sesión ya abierta).

4. **Ampliar la memoria USB del kernel.** El límite por defecto (16MB) no
   basta para 4 cámaras a la vez: alguna falla al arrancar con errores
   `VmbError` -33 o -22. Para subirlo a 1000MB, también tras reiniciar:
   ```
   echo 'w /sys/module/usbcore/parameters/usbfs_memory_mb - - - - 1000' | sudo tee /etc/tmpfiles.d/usbfs-memory.conf
   sudo systemd-tmpfiles --create /etc/tmpfiles.d/usbfs-memory.conf
   cat /sys/module/usbcore/parameters/usbfs_memory_mb   # debe mostrar 1000
   ```

5. **Comprobar que las cámaras se detectan.** Con las 4 cámaras conectadas
   al hub USB, ejecuta:
   ```
   /opt/VimbaX_<versión>/bin/ListCameras_VmbCPP
   ```
   o abre `VimbaXViewer` (misma carpeta `bin/`). Debes ver las 4 cámaras
   físicas (si solo ves "no transport layers were found", revisa el paso 2;
   si las ves pero fallan al abrir por permisos, revisa el paso 3).

6. **Instalar conda, si el usuario que vas a usar no lo tiene ya.** Cada
   usuario del sistema necesita su propia instalación (conda vive en el
   `$HOME` de quien lo instala, no es compartido entre usuarios). Con
   Miniforge, de forma no interactiva:
   ```
   cd ~
   curl -L -O https://github.com/conda-forge/miniforge/releases/latest/download/Miniforge3-Linux-x86_64.sh
   bash Miniforge3-Linux-x86_64.sh -b -p "$HOME/miniforge3"
   source "$HOME/miniforge3/etc/profile.d/conda.sh"
   ```
   Con `-b` el instalador **no** modifica `~/.bashrc`. Para tener `conda`
   disponible en las terminales nuevas, ejecuta una vez:
   ```
   conda init bash
   ```
   Si no, hay que repetir la línea `source .../conda.sh` en cada terminal.

7. **Crear el entorno conda:**
   ```
   conda env create -f environment.yml
   conda activate PreMov
   ```

8. **Instalar vmbpy** (las bindings de Python de VimbaX). Vienen dentro del
   propio SDK, no en PyPI — instala el wheel correspondiente a la versión
   instalada en el paso 2, con el entorno `PreMov` activo:
   ```
   pip install /opt/VimbaX_<versión>/api/python/vmbpy-*.whl
   ```

9. **(Solo si usas el CC320) Configurar la red.** El CC320 tiene una IP
   fija (consultable en su pantalla; en esta instalación, `192.168.1.71`).
   Si está conectado directamente a un adaptador de red del equipo, ese
   adaptador necesita una IP fija de la misma subred. Busca su nombre con
   `ip -br link` y créale una conexión:
   ```
   nmcli connection add type ethernet con-name cc320 ifname <adaptador> \
     ipv4.method manual ipv4.addresses 192.168.1.10/24 \
     ipv4.never-default yes ipv6.method disabled
   nmcli connection up cc320
   ping -c 3 192.168.1.71
   ```
   `never-default` evita que el equipo intente salir a Internet por ahí.

10. **(Solo si usas el CC320) Indicar su IP a los scripts.** Copia
    `.env.example` a `.env` y ajústala:
    ```
    cp .env.example .env
    # edita .env con la IP real
    export $(grep -v '^#' .env | xargs)
    ```
    Los scripts no leen `.env` por su cuenta: repite la línea `export` en
    cada terminal nueva, o pasa la IP con `--cc320-ip`.

11. **Probar.** Con el entorno activado y `GENICAM_GENTL64_PATH` presente en
    la sesión (`echo $GENICAM_GENTL64_PATH`):
    ```
    python scripts/capture_frames.py
    ```
    Debería generar un `.png` por cada cámara física en `captures/`.

## Cómo funciona

### Captura de un fotograma (`scripts/capture_frames.py`)

Prueba rápida de conectividad: abre cada cámara física, pide un único
fotograma y lo guarda como PNG. Útil para comprobar que una cámara
concreta responde antes de lanzar pruebas más largas.

```
python scripts/capture_frames.py              # solo cámaras físicas
python scripts/capture_frames.py --all         # incluye las simuladas de VimbaX
python scripts/capture_frames.py -o /ruta/salida
```

### Captura de velocidad en software (`scripts/speed_test_capture.py`)

Arranca el streaming de las 4 cámaras a la vez (con un pequeño retardo
escalonado entre cada una, necesario para que el hub USB3 no rechace la
negociación de conexión si se abren exactamente en el mismo instante) y
graba cada una a su `.mp4` en `captures/speedtest/`. Mide el throughput real
alcanzado (fps y MB/s) por cámara y en total.

Ejemplos:
```
# 15s a máxima velocidad, exposición fija
python scripts/speed_test_capture.py -d 15 -e 4000

# auto-exposición (necesario si las cámaras no reciben la misma luz)
python scripts/speed_test_capture.py -d 15 --auto-exposure

# fps objetivo concreto, garantizando que se cumple aunque haya poca luz
python scripts/speed_test_capture.py --target-fps 60 --auto-exposure --guarantee-fps

# fps objetivo concreto con duración corta (p.ej. 2.5s a 125fps): con la
# exposición manual por defecto (4000us, más corta que el periodo de 8ms
# que exige 125fps) no hace falta tocar nada más
python scripts/speed_test_capture.py -d 2.5 --target-fps 125

# a mitad de resolución por binning (más fps)
python scripts/speed_test_capture.py -b 2

# resolución 1K estándar, recortada centrada en el sensor (más fps que a
# resolución completa: 143.67fps medidos frente a 128.64fps)
python scripts/speed_test_capture.py --resolution 1920x1080

# recorte que alcanza los 176fps reales de esta cámara (su techo a
# resolución completa son 128.64fps)
python scripts/speed_test_capture.py --resolution 1936x862

# para grabarte solo: espera a ENTER, cuenta atrás 5s y pita al empezar
python scripts/speed_test_capture.py -d 10 -p -s 5 --beep
```

Por defecto (sin `--resolution`) usa la resolución máxima del sensor. Un
valor menor recorta la imagen centrada (no reescala) — por eso recortes
más pequeños permiten más fps, al leer menos píxeles del sensor por
fotograma.

**`-p`/`--pause`**, **`-s`/`--delay SEGUNDOS`** y **`--beep`** (sin alias
corto en este script: `-b` ya es `--binning`) sirven para grabarte sin
tener a nadie más pulsando el botón: `-p` espera a que pulses ENTER,
`-s` hace una cuenta atrás después (o justo al arrancar si no usas `-p`)
para dar tiempo a colocarte delante de las cámaras, y `--beep` emite un
pitido (carácter BEL del terminal — depende de que la campana del
terminal esté activada para oírse) justo al empezar a grabar de verdad.
La espera ocurre con las cámaras ya configuradas pero sin producir
fotogramas todavía, así que no resta duración de grabación.

El techo real medido de esta cámara es 128.64fps, así que un `--target-fps`
cercano a ese valor (como 125) está muy próximo al límite pero debería
cumplirse sin problema. Esta captura no sincroniza las cámaras entre sí:
para estéreo usa `hw_trigger_capture.py` (ver más abajo).

Incluye un guardia de seguridad de RAM: los fotogramas se acumulan sin
comprimir en memoria mientras dura la captura (pueden ser varios GB/s con
las 4 cámaras), así que si el uso llega al 60% de la RAM disponible
(configurable con `--ram-fraction`) la captura se corta antes de forzar swap.

### Captura sincronizada por hardware (`scripts/hw_trigger_capture.py`)

Es el script para grabar tomas de verdad: las 4 cámaras disparadas a la vez
por el CC320, grabando en disco mientras se captura. El fotograma N de cada
cámara corresponde al mismo pulso, y por tanto al mismo instante, que es lo
que exige el estéreo. La duración (`-d`) es obligatoria:

```
# 60s con el fps ya programado en el CC320, a resolución máxima
python scripts/hw_trigger_capture.py -d 60

# para grabarte solo: espera a ENTER, cuenta atrás 5s y pita al empezar
python scripts/hw_trigger_capture.py -d 60 -p -s 5 -b

# exposición de 2ms: menos desenfoque de movimiento, pero exige más luz
python scripts/hw_trigger_capture.py -d 60 -e 2000

# otro fps, resolución recortada, nombre y carpeta de la toma
python scripts/hw_trigger_capture.py -d 60 --fps 60 --resolution 1920x1080 \
  --prefix marcha -o /otro/disco
```

**Sincronización.** Todas las salidas del CC320 comparten un reloj interno.
El script lo para (`RB1,0`), arma las 4 cámaras, lo arranca con todas ya
esperando (`RB1,<periodo>`) y lo vuelve a parar al terminar. Así todas
reciben el mismo primer pulso y el mismo último. Al salir deja el reloj
en marcha con el periodo de la toma (el que hubiera, o el pedido con
`--fps`), y nunca guarda nada de forma permanente en el CC320 (`AW`). No se
usa la puerta (`RV3`) porque se comprobó que, una vez abierta, `RV3,0` no
detenía los pulsos.

**Validación.** Al terminar comprueba que las 4 cámaras tengan exactamente
los mismos pulsos y que no falte ninguno. Nunca descarta fotogramas en
silencio: si algo falla, la toma se marca como no válida. El código de
salida es 0 si la toma es válida, 2 si no lo es y 1 si hubo un error.

**Fps y exposición.** Sin `--fps` usa el periodo programado en el CC320; con
`--fps` lo cambia si no coincide. El periodo va en pasos de 0.1ms, así que
el fps puede no ser exacto (pedir 60 da 59.88). La exposición por defecto es
el 90% del periodo (7.2ms a 125fps); si no cabe en el periodo, las cámaras
se saltan pulsos.

#### Ficheros de una toma

Cada toma es una carpeta nueva en `/data` (o en `-o DIR`):

```
toma_<fecha>_<hora>/
    <cámara>.raw             fotogramas seguidos, Bayer de 8 bits sin cabecera
    <cámara>_fotogramas.csv  identificador y hora de cada fotograma
    tiempos.csv              instante de cada pulso (solo tomas válidas)
    toma.json                resolución, fps, exposición, validez...
```

El nombre termina en `_EN_CURSO` mientras se graba y en `_NO_VALIDA` si la
toma no supera la validación.

**Empareja siempre las imágenes por número de fotograma, no por las horas de
los `.csv`.** Esas horas vienen del reloj interno de cada cámara, y los
relojes se van separando: unos 15ms tras 20 minutos.

#### Espacio y rendimiento

A 1936x1216 y 125fps, las 4 cámaras producen 1.18GB/s:

| Duración | Espacio |
|---|---|
| 1 minuto | 71GB |
| 5 minutos | 353GB |
| 20 minutos | 1.41TB |

El espacio se reserva antes de empezar: si la toma no cabe, el script falla
en ese momento y no a mitad. La toma más larga probada es de 20 minutos, sin
perder ningún fotograma.

Cada cámara tiene una cola en RAM de 10 segundos para absorber parones del
disco (se han medido de hasta 2.1s). Llenas, las 4 ocupan unos 12GB; con
poca RAM libre se reducen solas. Si una cola se llena, la grabación se
detiene y la toma no es válida. El resumen final muestra la cola máxima
alcanzada (de 1250 fotogramas a 125fps) y la escritura más lenta.

Tras borrar tomas grandes, y nunca mientras se graba, conviene avisar a los
SSD del espacio liberado:

```
sudo fstrim -v /data
```

### Convertir una toma a vídeo o imágenes (`scripts/raw_to_mp4.py`)

```
# un .mp4 por cámara, dentro de la carpeta de la toma
python scripts/raw_to_mp4.py /data/toma_20261222_120000

# solo los fotogramas 0, 125 y 250 de cada cámara, en la subcarpeta png/
python scripts/raw_to_mp4.py /data/toma_20261222_120000 --png 0 125 250
```

No modifica los `.raw`. Para medir (p.ej. estimar la pose) usa los `.png` o
los `.raw`: el `.mp4` comprime con pérdida. Rechaza las tomas no válidas
salvo que se indique `--force`.

### Pruebas del disparo por hardware

Scripts de diagnóstico, anteriores al método de sincronización descrito
arriba. **No garantizan que las cámaras empiecen en el mismo pulso**, así que
no sirven para grabar tomas de estéreo.

- `scripts/hw_trigger_test.py` — prueba con **una sola cámara**: abre la
  puerta del CC320, captura N segundos y guarda cada fotograma como PNG con
  su instante de llegada. Los pulsos pueden seguir después de terminar.
  ```
  python scripts/hw_trigger_test.py -c DEV_1AB22C0C4403 -d 30
  ```

- `scripts/hw_trigger_4cam.py` — las **4 cámaras a la vez**, en modo
  pasivo: no manda ningún comando al CC320 (asume que ya está disparando),
  solo escucha e informa de la desalineación en ms entre el primer
  fotograma de cada cámara.
  ```
  python scripts/hw_trigger_4cam.py -d 30
  ```

### Comprobar visualmente la sincronización (`scripts/make_mosaic.py`)

Toma los 4 vídeos de una captura sincronizada y monta un mosaico 2x2 (cada
uno reducido al 50%), para ver a simple vista si las 4 cámaras van a la
par. Útil sobre todo si las imágenes llevan un reloj en pantalla (p.ej.
apuntando las 4 cámaras a un cronómetro de milisegundos): en el mosaico se
ve de un vistazo si las 4 marcan lo mismo o si alguna va desfasada.

```
python scripts/make_mosaic.py /data/toma_20261222_120000/DEV_*.mp4
```

Genera `mosaic_2x2.mp4` junto a los vídeos de entrada (o en `-o DIR` si se
indica), más una copia reducida al 50% de cada vídeo individual
(`half_<nombre>.mp4`). No depende de qué script haya generado los 4
vídeos de entrada: sirve igual para los de `raw_to_mp4.py` que para los de
`speed_test_capture.py`.

### Diagnóstico del bus USB (`scripts/probe_dropout_timing.py`,
`scripts/probe_staggered_start.py`)

Scripts de diagnóstico que no graban vídeo, usados para caracterizar por
qué fallaba la conexión simultánea de las 4 cámaras (ver el código: ambos
tienen una docstring explicando qué comprueba cada uno). Útiles si se
cambia de hub USB o de cámaras y vuelven a aparecer caídas de conexión.
```
python scripts/probe_dropout_timing.py
python scripts/probe_staggered_start.py -s 300
```

## Salida

`hw_trigger_capture.py` crea cada toma en `/data` (ver más arriba). Los
demás scripts de captura escriben en `captures/<subcarpeta>/`, que no se
versiona en git (son ficheros binarios pesados, no código; ver `.gitignore`). Cada
ejecución crea la carpeta de salida si no existe.
