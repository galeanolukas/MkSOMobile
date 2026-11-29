"""Flujo de recolección por dispositivo: SOLO LECTURA.

Genera en settings.PACKAGES_DIR/<pkg_id>/:
    boot.img (si se pudo extraer), vendor_boot.img, gpt_raw.txt,
    partitions.json, device_info.json, offsets.json, device_tree/,
    report.md y <serial>_<id>.zip
"""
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


def _log(pkg, line: str):
    stamp = datetime.now(timezone.utc).strftime('%H:%M:%S')
    pkg.append_log(f'[{stamp}] {line}')


def _set_status(pkg, status: str):
    pkg.status = status
    pkg.save(update_fields=['status'])


def _collect(package_id: int):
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

    try:
        if device.platform == 'mediatek' or device.state == 'brom':
            _collect_mediatek(ctx)
        else:
            _collect_qualcomm(ctx)
        _finish(ctx)
    except Exception as exc:  # no dejar el paquete colgado en running
        _log(pkg, f'ERROR inesperado: {exc}')
        ctx['warnings'].append(str(exc))
        _set_status(pkg, DevicePackage.Status.ERROR)
        try:
            _finish(ctx)
        except Exception:
            pass


# ---------------------------------------------------------------- MediaTek

def _collect_mediatek(ctx):
    pkg, device, workdir = ctx['pkg'], ctx['device'], ctx['workdir']
    mtk = settings.MTK_BIN

    if not command_exists(mtk):
        raise RuntimeError(
            'mtkclient no está instalado. Clona https://github.com/bkerler/mtkclient '
            'y ejecútalo con pip install -e . (ver README).'
        )

    _log(pkg, '[MTK] Verificando modo BROM/Preloader...')
    res = run_command([mtk, 'identify'], timeout=settings.CMD_TIMEOUT_SHORT)
    ctx['steps'].append({'step': 'mtk identify', 'ok': res.ok})
    _log(pkg, f'mtk identify rc={res.returncode}')
    if res.not_found or res.timed_out:
        raise RuntimeError(f'No se pudo contactar con el dispositivo: {res.stderr}')
    ctx['device_info']['mtk_identify'] = res.output[-4000:]

    _log(pkg, '[MTK] Leyendo tabla de particiones (printgpt)...')
    res = run_command([mtk, 'printgpt'], timeout=settings.CMD_TIMEOUT_LONG)
    gpt_raw = res.output
    (workdir / 'gpt_raw.txt').write_text(gpt_raw)
    ctx['partitions'] = parse_gpt_output(gpt_raw)
    ctx['steps'].append({'step': 'mtk printgpt', 'ok': bool(ctx['partitions'])})
    _log(pkg, f"GPT parseada: {len(ctx['partitions'])} particiones")
    if not ctx['partitions']:
        ctx['warnings'].append('printgpt no devolvió particiones parseables (ver gpt_raw.txt)')

    for part in ('boot', 'vendor_boot'):
        if part == 'vendor_boot' and not any(
                p['name'] == 'vendor_boot' for p in ctx['partitions']):
            _log(pkg, '[MTK] No existe vendor_boot, se omite')
            continue
        out = workdir / f'{part}.img'
        _log(pkg, f'[MTK] Extrayendo {part} -> {out.name} (puede tardar)...')
        res = run_command(
            [mtk, 'r', part, str(out)], timeout=settings.CMD_TIMEOUT_LONG
        )
        ok = res.ok and out.exists() and out.stat().st_size > 0
        ctx['steps'].append({'step': f'mtk r {part}', 'ok': ok})
        _log(pkg, f'mtk r {part} rc={res.returncode}')
        if ok and part == 'boot':
            ctx['boot_image'] = out
        elif not ok:
            ctx['warnings'].append(f'No se pudo extraer {part}.img')

    _analyze_boot(ctx)


# ---------------------------------------------------------------- Qualcomm

def _collect_qualcomm(ctx):
    pkg, device, workdir = ctx['pkg'], ctx['device'], ctx['workdir']
    serial = device.serial

    if not command_exists(settings.FASTBOOT_BIN):
        raise RuntimeError('fastboot no está instalado (apt install android-tools-fastboot)')

    _log(pkg, '[QC] Comprobando fastboot devices...')
    res = run_command([settings.FASTBOOT_BIN, 'devices'],
                      timeout=settings.CMD_TIMEOUT_SHORT)
    if serial not in res.stdout:
        _log(pkg, f'[QC] {serial} no aparece en fastboot devices; '
                  'se intentará vía ADB si está disponible')

    _log(pkg, '[QC] fastboot getvar all...')
    res = run_command(
        [settings.FASTBOOT_BIN, '-s', serial, 'getvar', 'all'],
        timeout=settings.CMD_TIMEOUT_SHORT,
    )
    getvars = {}
    for line in res.output.splitlines():
        if ':' in line:
            key, _, value = line.partition(':')
            key = key.strip().replace('(bootloader) ', '')
            getvars[key] = value.strip()
    ctx['device_info']['getvar_all'] = getvars
    ctx['device_info']['getvar_raw'] = res.output[-8000:]
    ctx['steps'].append({'step': 'fastboot getvar all', 'ok': bool(getvars)})
    _log(pkg, f'getvar: {len(getvars)} variables')

    boot = _try_extract_boot_qualcomm(ctx)
    ctx['boot_image'] = boot
    if boot:
        _analyze_boot(ctx)
    else:
        ctx['warnings'].append(
            'boot.img no disponible en Qualcomm: sin root (adb) y '
            'fastboot fetch no soportado/falló'
        )
        _log(pkg, '[QC] boot.img no disponible; el paquete se genera sin device tree')


def _try_extract_boot_qualcomm(ctx):
    pkg, device, workdir = ctx['pkg'], ctx['device'], ctx['workdir']
    serial = device.serial
    out = workdir / 'boot.img'

    # 1) fastboot fetch (solo algunos bootloaders lo soportan)
    _log(pkg, '[QC] Intentando fastboot fetch boot...')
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

    # 2) adb con root
    if command_exists(settings.ADB_BIN):
        root = run_command([settings.ADB_BIN, '-s', serial, 'shell', 'id'],
                           timeout=settings.CMD_TIMEOUT_SHORT)
        if root.ok and 'uid=0' in root.stdout:
            for path in ('/dev/block/bootdevice/by-name/boot',
                         '/dev/block/by-name/boot',
                         '/dev/block/platform/*/by-name/boot'):
                tmp = '/data/local/tmp/_mksomobile_boot.img'
                res = run_command(
                    [settings.ADB_BIN, '-s', serial, 'shell',
                     f'cat {path} > {tmp}'], timeout=settings.CMD_TIMEOUT_LONG,
                )
                if not res.ok:
                    continue
                res = run_command(
                    [settings.ADB_BIN, '-s', serial, 'pull', tmp, str(out)],
                    timeout=settings.CMD_TIMEOUT_LONG,
                )
                run_command([settings.ADB_BIN, '-s', serial, 'shell',
                             f'rm -f {tmp}'], timeout=settings.CMD_TIMEOUT_SHORT)
                if res.ok and out.exists() and out.stat().st_size > 0:
                    ctx['steps'].append({'step': 'adb pull boot', 'ok': True})
                    _log(pkg, f'boot.img extraído vía adb desde {path}')
                    return out
                out.unlink(missing_ok=True)
        else:
            _log(pkg, '[QC] adb sin root; no se puede leer /dev/block')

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

    if command_exists(settings.TWRPDTGEN_BIN):
        dt_dir = workdir / 'device_tree'
        _log(pkg, '[ANALYSIS] Generando device tree con twrpdtgen...')
        res = run_command(
            [settings.TWRPDTGEN_BIN, str(boot), '--output', str(dt_dir)],
            timeout=settings.CMD_TIMEOUT_LONG,
        )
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
        lines.append('_Sin tabla de particiones (Qualcomm o fallo de lectura)._')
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
