"""Flujo de recolección por dispositivo: SOLO LECTURA.

Genera en settings.PACKAGES_DIR/<pkg_id>/:
    boot.img (si se pudo extraer), vendor_boot.img, gpt_raw.txt,
    partitions.json, device_info.json, offsets.json, device_tree/,
    report.md y <serial>_<id>.zip
"""
import sys
import json
import threading
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from django.conf import settings

from .bootimg import analyze_bootimg
from .gpt import parse_gpt_output
from .runner import command_exists, run_command

ACTIVE_JOBS = {}
_ACTIVE_LOCK = threading.Lock()


def is_job_active(package_id: int) -> bool:
    with _ACTIVE_LOCK:
        return package_id in ACTIVE_JOBS


def start_collection(package_id: int) -> threading.Thread:
    thread = threading.Thread(
        target=_collect_safe, args=(package_id,), daemon=True,
        name=f'collect-pkg-{package_id}',
    )
    with _ACTIVE_LOCK:
        ACTIVE_JOBS[package_id] = thread
    thread.start()
    return thread


def _collect_safe(package_id: int):
    try:
        _collect(package_id)
    finally:
        with _ACTIVE_LOCK:
            ACTIVE_JOBS.pop(package_id, None)


def start_pipeline(package_id: int) -> threading.Thread:
    """Pipeline de un clic: recolectar + generar boot_adb/recovery_adb +
    paquete final, todo en un solo trabajo con log unificado."""
    thread = threading.Thread(
        target=_pipeline_safe, args=(package_id,), daemon=True,
        name=f'pipeline-pkg-{package_id}',
    )
    with _ACTIVE_LOCK:
        ACTIVE_JOBS[package_id] = thread
    thread.start()
    return thread


def _pipeline_safe(package_id: int):
    try:
        _collect(package_id, pipeline=True)
    finally:
        with _ACTIVE_LOCK:
            ACTIVE_JOBS.pop(package_id, None)


def start_boot_import(package_id: int, data: bytes) -> threading.Thread:
    """Analiza un boot.img subido por el usuario como si se hubiera
    extraído del dispositivo (offsets, device tree, props)."""
    thread = threading.Thread(
        target=_import_safe, args=(package_id, data), daemon=True,
        name=f'import-pkg-{package_id}',
    )
    with _ACTIVE_LOCK:
        ACTIVE_JOBS[package_id] = thread
    thread.start()
    return thread


def _import_safe(package_id: int, data: bytes):
    try:
        _import_boot(package_id, data)
    finally:
        with _ACTIVE_LOCK:
            ACTIVE_JOBS.pop(package_id, None)


def _import_boot(package_id: int, data: bytes):
    from packages.models import DevicePackage

    pkg = DevicePackage.objects.select_related('device').get(pk=package_id)
    device = pkg.device
    _set_status(pkg, DevicePackage.Status.RUNNING)

    workdir = Path(settings.PACKAGES_DIR) / f'pkg_{pkg.pk}'
    workdir.mkdir(parents=True, exist_ok=True)
    _log(pkg, f'Directorio de trabajo: {workdir}')
    _log(pkg, '[IMPORT] boot.img recibido por subida '
              f'({len(data)} bytes); analizando...')

    boot = workdir / 'boot.img'
    boot.write_bytes(data)

    ctx = {
        'pkg': pkg,
        'device': device,
        'workdir': workdir,
        'device_info': {'source': 'boot.img importado por el usuario'},
        'partitions': [],
        'boot_image': boot,
        'offsets': None,
        'warnings': [],
        'steps': [{'step': 'import boot.img', 'ok': True}],
    }
    try:
        _analyze_boot(ctx)
        _finish(ctx)
    except Exception as exc:
        _log(pkg, f'ERROR inesperado: {exc}')
        ctx['warnings'].append(str(exc))
        _set_status(pkg, DevicePackage.Status.ERROR)
        try:
            _finish(ctx)
        except Exception:
            pass


def _pipeline_images(ctx):
    """Genera boot_adb.img y recovery_adb.img dentro del mismo trabajo
    (pipeline de un clic), inyectando los binarios de workdir/tools/."""
    from . import image_builder

    pkg, workdir = ctx['pkg'], ctx['workdir']
    boot = workdir / 'boot.img'
    if not boot.exists():
        _log(pkg, '[PIPELINE] sin boot.img: se omiten las imágenes custom')
        return

    tools = Path(settings.WORK_DIR) / 'tools'

    def tool(name):
        path = tools / name
        return path.read_bytes() if path.exists() else None

    specs = (
        ('boot_adb.img', {'sbin/micropython': tool('micropython')}),
        ('recovery_adb.img', {'sbin/busybox': tool('busybox'),
                              'sbin/micropython': tool('micropython')}),
    )
    for out, extra in specs:
        extra = {k: v for k, v in extra.items() if v}
        try:
            res = image_builder.build_adb_bootimg(
                boot, workdir / out, extra_files=extra)
            _log(pkg, f'[PIPELINE] {out} generado: ramdisk '
                      f'{res.ramdisk_size_new}B ({res.ramdisk_format}), '
                      f'extras: {", ".join(res.extra_files) or "ninguno"}')
            ctx['steps'].append({'step': f'generar {out}', 'ok': True})
        except Exception as exc:
            _log(pkg, f'[PIPELINE] {out} falló: {exc}')
            ctx['warnings'].append(f'{out}: {exc}')
            ctx['steps'].append({'step': f'generar {out}', 'ok': False})


def _log(pkg, line: str):
    stamp = datetime.now(timezone.utc).strftime('%H:%M:%S')
    pkg.append_log(f'[{stamp}] {line}')


def _set_status(pkg, status: str):
    pkg.status = status
    pkg.save(update_fields=['status'])


def _collect(package_id: int, pipeline: bool = False):
    from packages.models import DevicePackage  # import local (apps listas)

    pkg = DevicePackage.objects.select_related('device').get(pk=package_id)
    device = pkg.device
    _set_status(pkg, DevicePackage.Status.RUNNING)

    workdir = Path(settings.PACKAGES_DIR) / f'pkg_{pkg.pk}'
    workdir.mkdir(parents=True, exist_ok=True)
    _log(pkg, f'Directorio de trabajo: {workdir}')

    ctx = {
        'pkg': pkg,
        'device': device,
        'workdir': workdir,
        'device_info': {},
        'partitions': [],
        'boot_image': None,
        'offsets': None,
        'warnings': [],
        'steps': [],
    }

    # El flujo se elige por MODO de conexión, no por plataforma:
    # un MediaTek en fastboot usa el flujo fastboot igual que un Qualcomm.
    try:
        if device.state == 'brom':
            _collect_brom(ctx)
        elif device.state == 'fastboot':
            _collect_fastboot(ctx)
        elif device.state == 'adb':
            _collect_adb(ctx)
        else:
            raise RuntimeError(
                f"Estado '{device.state}' no soportado: conecta el dispositivo "
                "en fastboot, adb o BROM y vuelve a escanear."
            )
        if pipeline:
            _pipeline_images(ctx)
        _finish(ctx)
    except Exception as exc:  # no dejar el paquete colgado en running
        _log(pkg, f'ERROR inesperado: {exc}')
        ctx['warnings'].append(str(exc))
        _set_status(pkg, DevicePackage.Status.ERROR)
        try:
            _finish(ctx)
        except Exception:
            pass


# ------------------------------------------------------------- BROM (MTK)

def _collect_brom(ctx):
    pkg, device, workdir = ctx['pkg'], ctx['device'], ctx['workdir']
    mtk = settings.MTK_BIN

    if not command_exists(mtk):
        raise RuntimeError(
            'mtkclient no está instalado. Clona https://github.com/bkerler/mtkclient '
            'y ejecútalo con pip install -e . (ver README).'
        )

    from .detection import mtk_brom_present
    if mtk_brom_present():
        _log(pkg, '[MTK] Dispositivo BROM/Preloader detectado en el bus USB')
    else:
        # mtkclient espera al dispositivo: el handshake funciona mejor
        # conectando el móvil DESPUÉS de lanzar el comando.
        _log(pkg, '[MTK] Aún no hay dispositivo en el bus. '
                 '>> CONECTA AHORA el móvil APAGADO (mantén Vol+/Vol- al '
                 'enchufar el USB): mtkclient esperará y hará handshake '
                 'en el momento de la conexión <<')
    ctx['steps'].append({'step': 'usb brom check', 'ok': True})

    _log(pkg, '[MTK] Leyendo tabla de particiones (printgpt)...')
    res = run_command([mtk, 'printgpt'], timeout=settings.CMD_TIMEOUT_LONG)
    _check_result(res, 'mtk printgpt', ctx, pkg)
    gpt_raw = res.output
    (workdir / 'gpt_raw.txt').write_text(gpt_raw)
    ctx['partitions'] = parse_gpt_output(gpt_raw)
    ctx['steps'].append({'step': 'mtk printgpt', 'ok': bool(ctx['partitions'])})
    _log(pkg, f"GPT parseada: {len(ctx['partitions'])} particiones")
    if not ctx['partitions']:
        if 'disconnect' in gpt_raw.lower() or 'handshake failed' \
                in gpt_raw.lower():
            ctx['warnings'].append(
                'El handshake con el dispositivo falló: conecta el móvil '
                'APAGADO *después* de lanzar la recolección (mtkclient '
                'espera al dispositivo y sincroniza al enchufarlo)')
        else:
            ctx['warnings'].append(
                'printgpt no devolvió particiones parseables (ver gpt_raw.txt)')
        _log(pkg, '[MTK] Sin GPT no se extraen particiones; '
                  'cada comando re-haría el handshake')
        _analyze_boot(ctx)
        return

    part_names = {p['name'] for p in ctx['partitions']}
    to_extract = ['boot']
    if 'vendor_boot' in part_names:
        to_extract.append('vendor_boot')
    else:
        _log(pkg, '[MTK] No existe vendor_boot, se omite')
    to_extract += sorted(p for p in part_names if p.startswith('vbmeta'))

    vbmeta_files = []
    for part in to_extract:
        out = workdir / f'{part}.img'
        _log(pkg, f'[MTK] Extrayendo {part} -> {out.name} (puede tardar)...')
        res = run_command(
            [mtk, 'r', part, str(out)], timeout=settings.CMD_TIMEOUT_LONG
        )
        _check_result(res, f'mtk r {part}', ctx, pkg, fatal=False)
        ok = res.ok and out.exists() and out.stat().st_size > 0
        ctx['steps'].append({'step': f'mtk r {part}', 'ok': ok})
        if ok and part == 'boot':
            ctx['boot_image'] = out
        elif ok and part.startswith('vbmeta'):
            vbmeta_files.append(out)
        elif not ok:
            ctx['warnings'].append(f'No se pudo extraer {part}.img')

    _patch_vbmetas(ctx, vbmeta_files)
    _analyze_boot(ctx)


def _patch_vbmetas(ctx, vbmeta_files: list):
    """Genera copias parcheadas (flags 0x3) de los vbmeta extraídos."""
    from .vbmeta import patch_vbmeta_file, parse_vbmeta
    pkg, workdir = ctx['pkg'], ctx['workdir']
    for src in vbmeta_files:
        dst = src.with_name(src.stem + '_disabled.img')
        try:
            info = patch_vbmeta_file(src, dst)
            ctx['steps'].append(
                {'step': f'vbmeta patch {src.name}', 'ok': True})
            ctx['device_info'].setdefault('vbmeta', {})[src.stem] = info
            _log(pkg, f'[VBMeta] {dst.name} generado '
                      f'(flags 0x{info["flags"]:x} -> '
                      f'0x{info["flags"] | 3:x})')
        except ValueError as exc:
            ctx['warnings'].append(f'vbmeta {src.name}: {exc}')
            _log(pkg, f'[VBMeta] {src.name} no es una imagen AVB válida')


def _check_result(res, step: str, ctx, pkg, fatal: bool = True):
    """Registra el resultado de un comando y aborta si hubo timeout o fallo
    (p.ej. dispositivo desconectado a mitad del proceso)."""
    _log(pkg, f'{step} rc={res.returncode}')
    if res.timed_out:
        tail = (res.stdout or res.stderr or '')[-400:].strip()
        if tail:
            _log(pkg, f'{step} salida parcial: {tail}')
        msg = f'{step}: timeout tras {settings.CMD_TIMEOUT_LONG}s — ' \
              'dispositivo desconectado o sin respuesta (en BROM, reconecta ' \
              'el USB con el móvil apagado y reintenta enseguida)'
        if fatal:
            raise RuntimeError(msg)
        ctx['warnings'].append(msg)
    elif not res.ok:
        tail = (res.stderr or res.stdout or '')[-500:].strip()
        if tail:
            _log(pkg, f'{step} stderr: {tail}')
        if fatal:
            raise RuntimeError(f'{step} falló (rc={res.returncode}): {tail}')


# ----------------------------------------------------- Fastboot (MTK y QC)

def _collect_fastboot(ctx):
    pkg, device, workdir = ctx['pkg'], ctx['device'], ctx['workdir']
    serial = device.serial

    if not command_exists(settings.FASTBOOT_BIN):
        raise RuntimeError('fastboot no está instalado (apt install android-tools-fastboot)')

    _log(pkg, '[FB] Comprobando fastboot devices...')
    res = run_command([settings.FASTBOOT_BIN, 'devices'],
                      timeout=settings.CMD_TIMEOUT_SHORT)
    if serial not in res.stdout:
        raise RuntimeError(
            f'{serial} no aparece en fastboot devices '
            '(¿se desconectó o reinició?)')

    _log(pkg, '[FB] fastboot getvar all...')
    res = run_command(
        [settings.FASTBOOT_BIN, '-s', serial, 'getvar', 'all'],
        timeout=settings.CMD_TIMEOUT_SHORT,
    )
    getvars = _parse_getvars(res.output)
    ctx['device_info']['getvar_all'] = getvars
    ctx['device_info']['getvar_raw'] = res.output[-8000:]
    ctx['steps'].append({'step': 'fastboot getvar all', 'ok': bool(getvars)})
    _log(pkg, f'getvar: {len(getvars)} variables')

    # Enriquecer la ficha del dispositivo con lo que diga el bootloader.
    if getvars.get('product') and not device.model:
        device.model = getvars['product']
        device.codename = getvars['product']
    if device.platform == 'unknown':
        from .detection import guess_platform
        device.platform = guess_platform(
            getvars.get('platform', ''), getvars.get('product', ''))
    device.extra.update({'getvar_summary': {
        k: getvars.get(k) for k in
        ('product', 'unlocked', 'current-slot', 'is-userspace',
         'secure', 'version-android')
        if k in getvars
    }})
    device.save()

    # Algunos fastboot exponen tamaños de partición por getvar.
    for part in ('boot', 'vendor_boot', 'init_boot', 'recovery', 'dtbo'):
        res = run_command(
            [settings.FASTBOOT_BIN, '-s', serial, 'getvar',
             f'partition-size:{part}'], timeout=settings.CMD_TIMEOUT_SHORT)
        m = _parse_getvars(res.output, prefix=f'partition-size:{part}')
        if m:
            ctx['partitions'].append({
                'name': part, 'start': None,
                'size': int(m[f'partition-size:{part}'], 16)
                if str(m[f'partition-size:{part}']).startswith('0x')
                else int(m[f'partition-size:{part}']),
                'end': None, 'source': 'getvar',
            })

    boot = _try_extract_boot_fastboot(ctx)
    ctx['boot_image'] = boot
    if boot:
        _analyze_boot(ctx)
    else:
        ctx['warnings'].append(
            'boot.img no disponible en modo fastboot: '
            'fastboot fetch no soportado por este bootloader. '
            'Alternativas: arrancar Android y usar adb con root, '
            'o en MediaTek entrar en BROM con mtkclient.'
        )
        _log(pkg, '[FB] boot.img no disponible; el paquete se genera sin device tree')


def _parse_getvars(text: str, prefix: str = '') -> dict:
    getvars = {}
    for line in (text or '').splitlines():
        if ':' not in line:
            continue
        key, _, value = line.partition(':')
        key = key.strip().replace('(bootloader) ', '')
        if prefix and key != prefix:
            continue
        getvars[key] = value.strip()
    return getvars


# ------------------------------------------------------------ ADB (ambos)

def _collect_adb(ctx):
    pkg, device, workdir = ctx['pkg'], ctx['device'], ctx['workdir']
    serial = device.serial

    if not command_exists(settings.ADB_BIN):
        raise RuntimeError('adb no está instalado (apt install android-tools-adb)')

    _log(pkg, '[ADB] Recopilando propiedades del sistema...')
    props = {}
    for prop in ('ro.product.model', 'ro.product.device', 'ro.product.brand',
                 'ro.board.platform', 'ro.hardware', 'ro.build.fingerprint',
                 'ro.build.version.release', 'ro.build.version.sdk',
                 'ro.build.product', 'ro.boot.bootloader',
                 'ro.boot.vbmeta.device_state', 'ro.secure', 'ro.debuggable'):
        res = run_command([settings.ADB_BIN, '-s', serial, 'shell',
                           'getprop', prop], timeout=settings.CMD_TIMEOUT_SHORT)
        if res.ok and res.stdout.strip():
            props[prop] = res.stdout.strip()
    ctx['device_info']['getprop'] = props
    ctx['steps'].append({'step': 'adb getprop', 'ok': bool(props)})
    _log(pkg, f'getprop: {len(props)} propiedades')

    root = run_command([settings.ADB_BIN, '-s', serial, 'shell', 'id'],
                       timeout=settings.CMD_TIMEOUT_SHORT)
    has_root = root.ok and 'uid=0' in root.stdout
    ctx['device_info']['adb_root'] = has_root
    _log(pkg, f'[ADB] root: {"sí" if has_root else "no"}')

    if has_root:
        # Lista de particiones por nombre (la tabla real vive en /dev/block/by-name)
        res = run_command(
            [settings.ADB_BIN, '-s', serial, 'shell',
             'ls -l /dev/block/bootdevice/by-name /dev/block/by-name '
             '2>/dev/null'], timeout=settings.CMD_TIMEOUT_SHORT)
        if res.ok:
            for line in res.stdout.splitlines():
                parts = line.split()
                if '->' in parts:
                    idx = parts.index('->')
                    if idx > 0:
                        ctx['partitions'].append({
                            'name': parts[idx - 1], 'start': None,
                            'size': None, 'end': None,
                            'source': 'by-name', 'target': parts[idx + 1]
                            if len(parts) > idx + 1 else '',
                        })

        boot = _adb_pull_partition(ctx, 'boot')
        ctx['boot_image'] = boot
        if boot:
            vb = _adb_pull_partition(ctx, 'vendor_boot')
            if vb:
                _log(pkg, '[ADB] vendor_boot.img extraído')
            _analyze_boot(ctx)
        else:
            ctx['warnings'].append(
                'No se localizó la partición boot vía adb pese a tener root')
            _log(pkg, '[ADB] boot.img no encontrado en rutas by-name')
    else:
        ctx['warnings'].append(
            'adb sin root: solo se recopilan getprop. Para boot.img se '
            'necesita root, fastboot fetch o BROM (MediaTek).')
        _log(pkg, '[ADB] Sin root; el paquete se genera solo con getprop')


def _adb_pull_partition(ctx, name: str):
    pkg, device, workdir = ctx['pkg'], ctx['device'], ctx['workdir']
    serial = device.serial
    out = workdir / f'{name}.img'
    tmp = f'/data/local/tmp/_mtkdk_{name}.img'
    candidates = [f'/dev/block/bootdevice/by-name/{name}',
                  f'/dev/block/by-name/{name}']
    # Rutas by-name ya resueltas en la lista de particiones
    for p in ctx['partitions']:
        if p.get('name') == name and p.get('target'):
            candidates.insert(0, p['target'])
    for path in candidates:
        res = run_command([settings.ADB_BIN, '-s', serial, 'shell',
                           f'cat {path} > {tmp}'],
                          timeout=settings.CMD_TIMEOUT_LONG)
        if not res.ok:
            continue
        res = run_command([settings.ADB_BIN, '-s', serial, 'pull', tmp,
                           str(out)], timeout=settings.CMD_TIMEOUT_LONG)
        run_command([settings.ADB_BIN, '-s', serial, 'shell', f'rm -f {tmp}'],
                    timeout=settings.CMD_TIMEOUT_SHORT)
        if res.ok and out.exists() and out.stat().st_size > 0:
            ctx['steps'].append({'step': f'adb pull {name}', 'ok': True})
            _log(pkg, f'{name}.img extraído desde {path}')
            return out
        out.unlink(missing_ok=True)
    ctx['steps'].append({'step': f'adb pull {name}', 'ok': False})
    return None


def _try_extract_boot_fastboot(ctx):
    pkg, device, workdir = ctx['pkg'], ctx['device'], ctx['workdir']
    serial = device.serial
    out = workdir / 'boot.img'

    # fastboot fetch: solo lo soportan algunos bootloaders (es lectura).
    _log(pkg, '[FB] Intentando fastboot fetch boot...')
    res = run_command(
        [settings.FASTBOOT_BIN, '-s', serial, 'fetch', 'boot', str(out)],
        timeout=settings.CMD_TIMEOUT_LONG,
    )
    if res.ok and out.exists() and out.stat().st_size > 0:
        ctx['steps'].append({'step': 'fastboot fetch boot', 'ok': True})
        _log(pkg, 'boot.img obtenido por fastboot fetch')
        return out
    ctx['steps'].append({'step': 'fastboot fetch boot', 'ok': False})
    out.unlink(missing_ok=True)
    return None


# ------------------------------------------------------------ Post-proceso

def _analyze_boot(ctx):
    pkg, workdir = ctx['pkg'], ctx['workdir']
    boot = ctx['boot_image']
    if not boot:
        return

    _log(pkg, '[ANALYSIS] Parseando cabecera de boot.img...')
    try:
        ctx['offsets'] = analyze_bootimg(boot)
        (workdir / 'offsets.json').write_text(
            json.dumps(ctx['offsets'], indent=2, ensure_ascii=False))
        n = len(ctx['offsets'].get('offsets', {}))
        _log(pkg, f'Offsets calculados: {n} entradas deviceinfo_*')
        ctx['steps'].append({'step': 'bootimg analyze', 'ok': True})
    except Exception as exc:
        ctx['warnings'].append(f'Análisis de boot.img falló: {exc}')
        ctx['steps'].append({'step': 'bootimg analyze', 'ok': False})
        _log(pkg, f'[ANALYSIS] Error: {exc}')
        return

    try:
        from .image_builder import read_ramdisk_props
        props = read_ramdisk_props(boot)

        def _product(key):
            return props.get(f'ro.product.{key}') or next(
                (v for k, v in props.items()
                 if k.startswith('ro.product.') and k.endswith(f'.{key}')),
                '')

        device = ctx['device']
        fields = {}
        codename = _product('device')
        model = _product('model')
        brand = _product('brand')
        if codename and device.codename != codename:
            fields['codename'] = codename
        if model and device.model != f'{brand} {model}'.strip():
            fields['model'] = f'{brand} {model}'.strip()
        if fields:
            for field, value in fields.items():
                setattr(device, field, value)
            device.save(update_fields=list(fields))
            _log(pkg, f"[ANALYSIS] Dispositivo identificado: "
                      f"{fields.get('model', device.model)} "
                      f"({fields.get('codename', device.codename)})")
    except Exception as exc:
        _log(pkg, f'[ANALYSIS] No se pudieron leer props de ramdisk: {exc}')

    import importlib.util
    module_ok = importlib.util.find_spec('twrpdtgen') is not None
    if module_ok or command_exists(settings.TWRPDTGEN_BIN):
        dt_dir = workdir / 'device_tree'
        _log(pkg, '[ANALYSIS] Generando device tree con twrpdtgen...')
        cmd = ([sys.executable, '-m', 'twrpdtgen'] if module_ok
               else [settings.TWRPDTGEN_BIN])
        dtgen_src = boot
        try:
            from .image_builder import build_dtgen_bootimg
            tmp = workdir / 'boot_dtgen_tmp.img'
            build_dtgen_bootimg(boot, tmp)
            dtgen_src = tmp
            _log(pkg, '[ANALYSIS] prop.default/recovery.fstab '
                     'sintetizados para twrpdtgen')
        except Exception as exc:
            _log(pkg, f'[ANALYSIS] No se pudo sintetizar imagen para '
                      f'twrpdtgen ({exc}); se usa boot.img tal cual')
        res = run_command(
            cmd + [str(dtgen_src), '--output', str(dt_dir)],
            timeout=settings.CMD_TIMEOUT_LONG,
        )
        if dtgen_src != boot:
            dtgen_src.unlink(missing_ok=True)
        ok = res.ok and dt_dir.exists() and any(dt_dir.iterdir())
        ctx['steps'].append({'step': 'twrpdtgen', 'ok': ok})
        _log(pkg, f'twrpdtgen rc={res.returncode}')
        if not ok:
            ctx['warnings'].append('twrpdtgen no generó device_tree (ver log)')
    else:
        _log(pkg, '[ANALYSIS] twrpdtgen no instalado; se omite device tree')
        ctx['warnings'].append('twrpdtgen no instalado')


def _finish(ctx):
    pkg, device, workdir = ctx['pkg'], ctx['device'], ctx['workdir']

    (workdir / 'partitions.json').write_text(json.dumps(
        {'sector_hint': 'bytes o sectores según salida de mtkclient',
         'partitions': ctx['partitions']}, indent=2, ensure_ascii=False))

    info = {
        'serial': device.serial,
        'platform': device.platform,
        'model': device.model,
        'codename': device.codename,
        'state_at_collect': device.state,
        'collected_at': datetime.now(timezone.utc).isoformat(),
        **ctx['device_info'],
    }
    (workdir / 'device_info.json').write_text(
        json.dumps(info, indent=2, ensure_ascii=False))

    (workdir / 'report.md').write_text(_render_report(ctx, info))

    if ctx.get('boot_image'):
        try:
            from .pmos import write_pmos_package
            pkg_dir = write_pmos_package(workdir, device, ctx)
            _log(pkg, f'[PMOS] device package en {pkg_dir.name}/')
            ctx['steps'].append({'step': 'pmos deviceinfo', 'ok': True})
        except Exception as exc:
            _log(pkg, f'[PMOS] No se pudo generar deviceinfo: {exc}')
            ctx['warnings'].append(f'pmos deviceinfo: {exc}')

    zip_path = workdir.parent / f'{device.serial}_pkg{pkg.pk}.zip'
    _log(pkg, f'Empaquetando {zip_path.name}...')
    with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED) as zf:
        for item in sorted(workdir.rglob('*')):
            if item.is_file():
                zf.write(item, item.relative_to(workdir))
    pkg.path = str(zip_path)
    pkg.save(update_fields=['path'])

    if pkg.status != 'error':
        _set_status(pkg, 'done')
    _log(pkg, f'Finalizado: {zip_path}')


def _render_report(ctx, info) -> str:
    lines = [
        '# Informe de recolección — MTK Device Kit',
        '',
        f"- Serial: `{info['serial']}`",
        f"- Plataforma: **{info['platform']}**",
        f"- Modelo: {info.get('model') or 'desconocido'}",
        f"- Codename: {info.get('codename') or 'desconocido'}",
        f"- Fecha: {info['collected_at']}",
        '',
        '## Pasos ejecutados',
        '',
    ]
    for step in ctx['steps']:
        mark = 'OK' if step['ok'] else 'FALLO'
        lines.append(f"- [{mark}] {step['step']}")
    lines += ['', '## Particiones', '']
    if ctx['partitions']:
        lines += ['| Nombre | Inicio | Tamaño | Fin |', '|---|---|---|---|']
        for p in ctx['partitions']:
            lines.append(f"| {p['name']} | {p['start']} | {p['size']} | {p['end']} |")
    else:
        lines.append('_Sin tabla de particiones disponible en este modo '
                     '(solo BROM/mtkclient la expone completa)._')
    lines += ['', '## Offsets de flasheo', '']
    if ctx['offsets'] and ctx['offsets'].get('deviceinfo'):
        lines += ['```']
        for k, v in ctx['offsets']['deviceinfo'].items():
            lines.append(f'{k}="{v}"')
        lines += ['```']
    else:
        lines.append('_No se pudo analizar boot.img._')
    if ctx['warnings']:
        lines += ['', '## Avisos', '']
        lines += [f'- {w}' for w in ctx['warnings']]
    return '\n'.join(lines) + '\n'
