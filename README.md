# MTK Device Kit

Herramienta web (Django 5 + Python 3) de **solo lectura** para recopilar
información de dispositivos Android conectados por USB y generar un
**paquete de adaptación** (device tree tipo TWRP/postmarketOS, offsets de
flasheo, tabla de particiones e informe).

> No es un recovery ni un sistema operativo. No escribe nada en el
> dispositivo: todos los comandos ejecutados son de lectura.

## Requisitos

- Linux (probado en Ubuntu 22.04+), Python 3.10+
- `adb` y `fastboot`: `sudo apt install android-tools-adb android-tools-fastboot`
- `unpack_bootimg` (opcional): paquete `android-tools`
- **mtkclient** (necesario para MediaTek en modo BROM/Preloader).
  No está en PyPI; se instala desde el repo:

  ```bash
  git clone https://github.com/bkerler/mtkclient.git
  pip install -e mtkclient   # dentro del venv
  # o: MTKCLIENT_DIR=./mtkclient ./setup.sh
  ```

## Instalación

```bash
./setup.sh
source .venv/bin/activate
python manage.py runserver
```

Abre http://localhost:8000

`setup.sh` crea el venv, instala `requirements.txt` (Django pinneado,
twrpdtgen), instala mtkclient si está clonado en `./mtkclient` (o en la ruta
indicada por `MTKCLIENT_DIR`) y ejecuta las migraciones sobre SQLite.

## Descubrimiento guiado (solo lectura)

Antes de recolectar puedes usar el **descubrimiento paso a paso** en
`/discover/` (enlace "Descubrir" en la barra). Ejecuta tres pasos
secuenciales, cada uno idempotente y guardado en una `DiscoverySession`:

1. **lsusb** — verifica la conexión física filtrando VID/PID de
   fabricantes Android (`18d1` Google, `2717` Xiaomi, `0e8d` MediaTek,
   `05c6` Qualcomm...).
2. **adb + fastboot** — determina el modo: `adb`, `adb_unauthorized`
   (depuración sin aceptar en el móvil), `fastboot`, `brom` (VID
   MediaTek sin adb/fastboot → instrucciones para entrar en BROM).
3. **Extracción** — según el modo: `getprop` de las claves clave (adb),
   `fastboot getvar all` (fastboot) o `mtk printgpt` (BROM). La función
   `detect_soc_platform()` deduce mediatek/qualcomm/samsung/unisoc de
   las propiedades — nunca del modelo comercial.

Cada paso se lanza con su botón, muestra el resultado en pantalla y se
persiste en la BD (endpoint `POST /api/discovery/<id>/step/<n>/`). Solo
se avanza si el paso anterior tuvo éxito. El paso 3 enlaza/crea el
`Device` correspondiente, desde donde sigue el flujo de
recolección/flasheo. **Nada de esto escribe en el dispositivo.**

## Uso

1. Conecta el dispositivo por USB en uno de estos modos:
   - **ADB** (Android arrancado con depuración USB)
   - **Fastboot** (`adb reboot bootloader` o Vol- + Power)
   - **BROM/Preloader** (MediaTek apagado; mtkclient lo detecta al conectar)
2. En la web: **Escanear** → aparece en la lista con plataforma detectada
   (MediaTek/Qualcomm se deduce en runtime, no se asume por modelo).
3. **Detalle → Recolectar información**: lanza la recolección en un thread
   en background; el log se actualiza solo (polling cada 2 s).
4. Al terminar, **Descargar ZIP** con:

   ```
   device_tree/      esqueleto generado por twrpdtgen (si boot.img disponible)
   offsets.json      deviceinfo_flash_offset_* y metadatos de la cabecera
   partitions.json   tabla GPT parseada
   gpt_raw.txt       salida cruda de mtk printgpt
   device_info.json  getvar all / props / mtk identify
   boot.img          imagen extraída (si fue posible)
   report.md         resumen legible
   ```

## Flujo por modo de conexión

El flujo se elige por el **modo** en que está el dispositivo, no por la
plataforma (un MediaTek en fastboot sigue el flujo fastboot):

- **Fastboot** (MTK y Qualcomm): `fastboot getvar all` →
  `getvar partition-size:<part>` para particiones comunes → intento
  `fastboot fetch boot` → twrpdtgen/offsets si se obtuvo boot.img.
  Si el bootloader no soporta `fetch` (lo habitual en Xiaomi), el paquete
  se genera igualmente con un aviso.
- **ADB** (Android arrancado): `getprop` de las propiedades clave →
  si hay root, lista `/dev/block/*/by-name` y extrae `boot`/`vendor_boot`
  por `adb pull` → twrpdtgen/offsets.
- **BROM/Preloader** (solo MediaTek): check USB → `mtk printgpt` →
  `mtk r boot` (+ `vendor_boot` y todas las `vbmeta*` presentes en la GPT)
  → **parcheo vbmeta** (copias `vbmeta*_disabled.img` con flags `0x3`,
  equivalente a `avbtool --disable-verity --disable-verification`)
  → twrpdtgen → offsets.

### Cómo entrar en BROM (MediaTek, p.ej. Redmi Note 9 / merlin)

1. Instala mtkclient: `git clone https://github.com/bkerler/mtkclient.git`
   y `pip install -e mtkclient` dentro del venv (o `MTKCLIENT_DIR=./mtkclient ./setup.sh`).
2. Instala las reglas udev y detén ModemManager:
   `sudo cp mtkclient/Setup/Linux/*.rules /etc/udev/rules.d/ &&
    sudo udevadm control --reload-rules && sudo udevadm trigger &&
    sudo systemctl stop ModemManager`
3. **Importante — orden de conexión**: mtkclient funciona mejor si lanzas
   la recolección ANTES de enchufar el móvil. Haz clic en *Recolectar
   información*, y cuando el log diga que está esperando:
   - móvil completamente **apagado**,
   - mantén **Vol+ y Vol-** y enchufa el USB,
   - mtkclient hará el handshake en el momento de la conexión.
   Si enchufas el móvil antes de lanzar, la ventana del preloader puede
   expirar y verás `Handshake failed, retrying...` en el log.
4. El proyecto usa `tools/mtk` como wrapper (ver siguiente nota).

> Nota: el script `mtk` que instala pip puede estar roto en mtkclient 2.1.x
> (apunta a `mtkclient.mtk:main`, que no existe). El proyecto llama a
> `tools/mtk`, que ejecuta `mtkclient/mtk.py` con el python del `.venv`.

## Generación de imagen de arranque ADB (boot_adb.img)

Cuando un paquete incluye `boot.img`, en el detalle del dispositivo aparece
el botón **Generar boot_adb.img**. La app:

1. Desempaqueta la ramdisk (cpio newc + gzip, en Python puro, sin mkbootimg).
2. Parchea `default.prop`/`prop.default` con:
   `ro.secure=0`, `ro.debuggable=1`, `ro.adb.secure=0`,
   `persist.sys.usb.config=adb`, `service.adb.root=1`
   → adbd arranca sin autenticación y con root.
3. Si existe `workdir/tools/micropython` (binario estático arm64 que
   proporciones tú), lo añade como `sbin/micropython` en la ramdisk.
4. Reempaqueta conservando kernel y el resto de secciones byte a byte,
   recalculando `ramdisk_size` y el campo `id` (SHA-1 estilo mkbootimg).
5. Regenera el ZIP del paquete incluyendo `boot_adb.img`.

### Arranque live (sin flashear)

Con el dispositivo en **fastboot**, el botón **Arranque live** ejecuta
`fastboot boot boot_adb.img`: la imagen arranca en RAM sin escribir nada
en el dispositivo. Si arranca, `adb devices` te da shell con acceso total.

> ⚠️ **Requisitos**: bootloader desbloqueado y vbmeta con
> `--disable-verity --disable-verification`. Con bootloader bloqueado,
> `fastboot boot` lo rechazará y el flasheo manual vía BROM (mtkclient)
> necesita también el vbmeta parcheado para que arranque.
> Formatos de ramdisk soportados: **gzip** y sin compresión
> (lz4/xz/zstd se detectan y se rechazan con aviso).

## API

| Método | Ruta | Descripción |
|---|---|---|
| POST | `/api/devices/scan/` | Escanea adb/fastboot/BROM |
| POST | `/api/devices/<id>/collect/` | Lanza recolección en background |
| GET | `/api/packages/<id>/status/` | Estado + log (polling) |
| GET | `/api/packages/<id>/download/` | Descarga el ZIP |

## Configuración (variables de entorno)

- `DJANGO_SECRET_KEY`, `DJANGO_DEBUG`, `DJANGO_ALLOWED_HOSTS`
- `DB_ENGINE`/`DB_NAME`/`DB_USER`/`DB_PASSWORD`/`DB_HOST`/`DB_PORT`
  (SQLite por defecto; preparado para PostgreSQL)
- `MTKDK_WORK_DIR` — dónde se guardan artefactos y ZIPs (def. `./workdir`)
- `ADB_BIN`, `FASTBOOT_BIN`, `MTK_BIN`, `TWRPDTGEN_BIN`, `UNPACK_BOOTIMG_BIN`
  (`MTK_BIN` apunta por defecto a `./tools/mtk`)

## Pruebas

```bash
python manage.py test devices
```

Los tests cubren el parser de la salida de `printgpt` (varios formatos) y el
análisis de cabeceras `boot.img` (v1 con offsets, v4/GKI sin direcciones,
magic inválido) — no requieren dispositivo.

## Limitaciones conocidas

- **Solo lectura**: no se implementa `flash`/`erase` ni desbloqueo.
- mtkclient debe estar instalado manualmente (no está en PyPI).
- El parser de `printgpt` es tolerante pero depende del formato de salida
  de la versión de mtkclient instalada; el crudo siempre se guarda en
  `gpt_raw.txt`.
- En Qualcomm, extraer `boot.img` suele requerir root o un bootloader con
  `fetch`; si no hay forma, el paquete se genera sin device tree.
- El device tree de twrpdtgen es un **esqueleto de partida**, no un árbol
  listo para compilar.
- La recolección corre en un `threading.Thread` del proceso web: con
  `runserver` es suficiente para uso local; para producción habría que
  moverlo a celery/django-q y usar un ASGI/worker real.
- `fastboot fetch` y comandos BROM pueden requerir permisos: instala reglas
  udev o ejecuta con los permisos adecuados.
