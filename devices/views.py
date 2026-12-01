import json
import shutil
import zipfile
from pathlib import Path

from django.conf import settings
from django.contrib import messages
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST
from django.urls import reverse

from packages.models import DevicePackage

from .models import Device, DiscoverySession
from .services import collector, detection
from .services import discovery


def _sweep_stale_packages():
    """Marca como error los paquetes pending/running sin thread vivo.

    Cubre jobs colgados por reinicio del servidor o procesos muertos
    (p.ej. dispositivo desconectado a mitad de recolección)."""
    stale = DevicePackage.objects.filter(status__in=('pending', 'running'))
    for pkg in stale:
        if collector.is_job_active(pkg.pk):
            continue
        pkg.status = DevicePackage.Status.ERROR
        pkg.save(update_fields=['status'])
        pkg.append_log('[sistema] recolección interrumpida '
                       '(proceso finalizado o dispositivo desconectado)')


def device_list(request):
    devices = Device.objects.prefetch_related('packages').all()
    connected = [d for d in devices if d.state != 'offline']
    return render(request, 'devices/list.html', {
        'devices': devices,
        'connected_count': len(connected),
        'offline_count': len(devices) - len(connected),
    })


def _apply_scan() -> list:
    """Ejecuta la detección y actualiza la BD. Devuelve los Devices vistos."""
    _sweep_stale_packages()
    found = detection.scan_devices()
    seen_serials = set()
    for det in found:
        seen_serials.add(det.serial)
        existing = Device.objects.filter(serial=det.serial).first()
        platform = det.platform
        if platform == 'unknown' and existing:
            platform = existing.platform
        Device.objects.update_or_create(
            serial=det.serial,
            defaults={
                'state': det.state,
                'platform': platform,
                'model': det.model or (existing.model if existing else ''),
                'codename': (det.codename or
                             (existing.codename if existing else '')),
                'extra': det.extra,
            },
        )
    Device.objects.exclude(serial__in=seen_serials).update(state='offline')
    return list(Device.objects.filter(serial__in=seen_serials))


@require_POST
def scan(request):
    found = _apply_scan()
    if request.headers.get('Accept') == 'application/json':
        return JsonResponse({'found': len(found)})
    messages.success(request, f'{len(found)} dispositivo(s) detectado(s)')
    return redirect('devices:list')


def scan_status(request):
    """Polling automático desde la lista: detecta y devuelve el estado
    actual sin recargar."""
    devices = _apply_scan()
    return JsonResponse({
        'devices': [
            {
                'pk': d.pk,
                'serial': d.serial,
                'state': d.state,
                'platform': d.platform,
            } for d in devices
        ],
    })


@require_POST
def import_image(request, pk):
    """Importa un boot.img subido por el usuario (p. ej. de la imagen de
    fábrica) y lo analiza como si se hubiera extraído del dispositivo."""
    device = get_object_or_404(Device, pk=pk)
    running = device.packages.filter(status__in=('pending', 'running')).first()
    if running:
        messages.warning(request, f'Ya hay un proceso en curso (#{running.pk})')
        return redirect('devices:detail', pk=pk)

    upload = request.FILES.get('image')
    if not upload:
        messages.error(request, 'No se recibió ningún archivo')
        return redirect('devices:detail', pk=pk)
    data = upload.read()
    if len(data) < 2048 or data[:8] != b'ANDROID!':
        messages.error(request, 'El archivo no parece un boot.img válido '
                                '(falta el magic ANDROID!)')
        return redirect('devices:detail', pk=pk)

    pkg = DevicePackage.objects.create(device=device)
    collector.start_boot_import(pkg.pk, data)
    messages.info(request, f'Analizando {upload.name} (paquete #{pkg.pk})')
    return redirect('devices:detail', pk=pk)


@require_POST
def import_recovery(request, pk):
    """Importa una imagen de recovery externa (TWRP u otra, en formato
    boot.img) y la guarda como recovery_adb.img del último paquete —
    queda disponible para 'Live: recovery_adb' sin repaquetarla."""
    from .services.bootimg import parse_bootimg

    device = get_object_or_404(Device, pk=pk)
    upload = request.FILES.get('image')
    if not upload:
        messages.error(request, 'No se recibió ningún archivo')
        return redirect('devices:detail', pk=pk)
    data = upload.read()
    if len(data) < 2048 or data[:8] != b'ANDROID!':
        messages.error(request, 'El archivo no parece una imagen válida '
                                '(falta el magic ANDROID!)')
        return redirect('devices:detail', pk=pk)

    pkg = device.packages.filter(status='done').first()
    if not pkg:
        pkg = DevicePackage.objects.create(
            device=device, status=DevicePackage.Status.DONE)
    workdir = Path(settings.PACKAGES_DIR) / f'pkg_{pkg.pk}'
    workdir.mkdir(parents=True, exist_ok=True)
    out = workdir / 'recovery_adb.img'
    out.write_bytes(data)

    try:
        info = parse_bootimg(data)
        desc = (f'header v{info.header_version}, kernel {info.kernel_size}B, '
                f'ramdisk {info.ramdisk_size}B')
    except Exception:
        desc = 'cabecera no analizada'
    pkg.append_log(
        f'[RECOVERY] imagen importada como recovery_adb.img '
        f'({upload.name}, {desc})')
    pkg.append_log(
        '[RECOVERY] Imagen externa: no parcheada — se arranca tal cual '
        'con `fastboot boot` (entorno de pruebas con su propio init)')
    _rewrite_package_zip(pkg, workdir)
    messages.success(request, f'{upload.name} importada como recovery '
                              f'del paquete #{pkg.pk} — úsala con '
                              '"Live: recovery_adb" en fastboot')
    return redirect('devices:detail', pk=pk)


@require_POST
def verify_adb(request, pk):
    """Ejecuta `adb shell id` para confirmar que adbd corre con root."""
    from .services.runner import run_command, command_exists

    device = get_object_or_404(Device, pk=pk)
    if device.state != 'adb':
        messages.error(request, 'El dispositivo debe estar en modo adb')
        return redirect('devices:detail', pk=pk)
    adb_bin = getattr(settings, 'ADB_BIN', 'adb')
    if not command_exists(adb_bin):
        messages.error(request, 'adb no está instalado')
        return redirect('devices:detail', pk=pk)
    res = run_command([adb_bin, '-s', device.serial, 'shell', 'id'],
                      timeout=30)
    out = (res.stdout or res.stderr or '').strip()
    if res.ok and 'uid=0' in out:
        messages.success(request, f'adbd con ROOT confirmado: {out}')
    elif res.ok:
        messages.warning(request, f'adb responde pero SIN root: {out} — '
                                  '¿arrancó boot_adb.img?')
    else:
        messages.error(request, f'adb shell id falló '
                                f'(rc={res.returncode}): {out[-300:]}')
    pkg = device.packages.first()
    if pkg:
        pkg.append_log(f'[ADB] shell id -> {out or f"rc={res.returncode}"}')
    return redirect('devices:detail', pk=pk)


# Sondas adb para verificar la estructura del dispositivo (base para
# portar un SO: particiones, fstab, display, input, almacenamiento...).
ADB_PROBES = [
    ('identidad', 'getprop ro.product.device; getprop ro.product.model; '
                  'getprop ro.board.platform; getprop ro.hardware'),
    ('kernel', 'uname -a; cat /proc/cmdline'),
    ('particiones', 'cat /proc/partitions; '
                    'ls /dev/block/by-name 2>/dev/null || '
                    'ls /dev/block/bootdevice/by-name 2>/dev/null || true'),
    ('montajes', 'cat /proc/mounts'),
    ('cpu', 'grep -E "processor|model name|Features|Hardware|Revision" '
            '/proc/cpuinfo | head -24'),
    ('memoria', 'head -5 /proc/meminfo'),
    ('display', 'ls /sys/class/graphics/ 2>/dev/null; '
                'cat /sys/class/graphics/fb0/modes 2>/dev/null'),
    ('input', 'cat /proc/bus/input/devices 2>/dev/null'),
    ('almacenamiento', 'df 2>/dev/null | head -16'),
    ('binarios', 'for b in sh busybox micropython adbd parted mkfs.ext4; do '
                 'command -v $b; done'),
]


@require_POST
def run_probes(request, pk):
    """Ejecuta la batería de sondas por adb y guarda probes.json/probes.md
    en el último paquete 'done' del dispositivo (o del mismo codename)."""
    from .services.runner import run_command, command_exists

    device = get_object_or_404(Device, pk=pk)
    if device.state != 'adb':
        messages.error(request, 'El dispositivo debe estar en modo adb')
        return redirect('devices:detail', pk=pk)
    adb_bin = settings.ADB_BIN
    if not command_exists(adb_bin):
        messages.error(request, 'adb no está instalado')
        return redirect('devices:detail', pk=pk)

    results = {}
    ok_count = 0
    for name, cmd in ADB_PROBES:
        res = run_command([adb_bin, '-s', device.serial, 'shell', cmd],
                          timeout=30)
        results[name] = {
            'cmd': cmd,
            'rc': res.returncode,
            'output': (res.stdout or '').strip(),
            'error': (res.stderr or '').strip()[:500],
        }
        if res.ok:
            ok_count += 1

    pkg = device.packages.filter(status='done', path__gt='').first()
    if not pkg and device.codename:
        pkg = DevicePackage.objects.filter(
            status='done', path__gt='',
            device__codename=device.codename).exclude(
                device=device).first()
    if pkg:
        workdir = Path(settings.PACKAGES_DIR) / f'pkg_{pkg.pk}'
        (workdir / 'probes.json').write_text(json.dumps(
            {'serial': device.serial, 'probes': results},
            indent=2, ensure_ascii=False))
        md = [f'# Sondas adb — {device.serial}', '']
        for name, r in results.items():
            md += [f'## {name}', '```', r['output'] or r['error'] or
                   '(vacío)', '```', '']
        (workdir / 'probes.md').write_text('\n'.join(md))
        try:
            from .services.pmos import write_pmos_package
            pkg_device = pkg.device
            ctx = {
                'offsets': json.loads(
                    (workdir / 'offsets.json').read_text())
                if (workdir / 'offsets.json').exists() else {},
                'boot_image': workdir / 'boot.img'
                if (workdir / 'boot.img').exists() else None,
                'partitions': json.loads(
                    (workdir / 'partitions.json').read_text()).get(
                        'partitions', [])
                if (workdir / 'partitions.json').exists() else [],
            }
            write_pmos_package(workdir, pkg_device, ctx)
        except Exception:
            pass
        _rewrite_package_zip(pkg, workdir)
        pkg.append_log(f'[ADB] Sondas ejecutadas: {ok_count}/'
                       f'{len(ADB_PROBES)} ok -> probes.json/probes.md')

    failed = [n for n, r in results.items() if not r['rc'] == 0]
    if failed:
        messages.warning(request, f'Sondas: {ok_count}/{len(ADB_PROBES)} ok; '
                                  f'fallaron: {", ".join(failed)}')
    else:
        messages.success(request, f'{ok_count} sondas ejecutadas — '
                                  'ver probes.md en el paquete')
    return redirect('devices:detail', pk=pk)


# Destinos de reinicio soportados por modo de conexión.
_REBOOT_TARGETS = {
    'adb': {
        'system': ['reboot'],
        'bootloader': ['reboot', 'bootloader'],
        'recovery': ['reboot', 'recovery'],
    },
    'fastboot': {
        'system': ['reboot'],
        'bootloader': ['reboot-bootloader'],
        'recovery': ['reboot', 'recovery'],
    },
}


@require_POST
def reboot_device(request, pk, target):
    """Reinicia el dispositivo a system/bootloader/recovery según el modo
    en que esté conectado (adb o fastboot)."""
    from .services.runner import run_command, command_exists

    device = get_object_or_404(Device, pk=pk)
    targets = _REBOOT_TARGETS.get(device.state)
    if targets is None:
        messages.error(request, f'No se puede reiniciar desde el estado '
                                f"'{device.state}' (solo adb o fastboot)")
        return redirect('devices:detail', pk=pk)
    args = targets.get(target)
    if args is None:
        messages.error(request, f"Destino de reinicio '{target}' no válido")
        return redirect('devices:detail', pk=pk)

    binary = (settings.ADB_BIN if device.state == 'adb'
              else settings.FASTBOOT_BIN)
    if not command_exists(binary):
        messages.error(request, f'{binary} no está instalado')
        return redirect('devices:detail', pk=pk)

    res = run_command([binary, '-s', device.serial] + args, timeout=30)
    if res.ok:
        messages.success(request, f'Reinicio a {target} enviado al dispositivo')
        Device.objects.filter(pk=device.pk).update(state='offline')
    else:
        tail = (res.stderr or res.stdout or '')[-300:]
        messages.error(request, f'reboot falló (rc={res.returncode}): {tail}')
    return redirect('devices:detail', pk=pk)


def _artifact_source(device, filename):
    """Devuelve (pkg, ruta) del artefacto.

    Primero los paquetes 'done' del propio dispositivo; si no, los de
    otros dispositivos con el MISMO codename — el mismo móvil aparece
    con serial distinto en BROM y en fastboot, y los artefactos se
    recolectan en BROM pero se usan en fastboot."""
    candidates = list(device.packages.filter(status='done', path__gt=''))
    if device.codename:
        candidates += list(DevicePackage.objects.filter(
            status='done', path__gt='',
            device__codename=device.codename).exclude(device=device))
    for pkg in candidates:
        img = Path(settings.PACKAGES_DIR) / f'pkg_{pkg.pk}' / filename
        if img.exists():
            return pkg, img
    return None, None


def device_detail(request, pk):
    _sweep_stale_packages()
    device = get_object_or_404(Device, pk=pk)
    latest = device.packages.first()
    boot_pkg, _ = _artifact_source(device, 'boot.img')
    adb_pkg, _ = _artifact_source(device, 'boot_adb.img')
    rec_pkg, _ = _artifact_source(device, 'recovery_adb.img')
    has_bootimg = boot_pkg is not None
    has_adbimg = adb_pkg is not None
    has_recimg = rec_pkg is not None
    flashable = []
    source_pkgs = {}
    for key, (fname, part) in FLASHABLE.items():
        pkg, _ = _artifact_source(device, fname)
        if not pkg:
            continue
        if key == 'recovery_adb' and device.extra.get('current_slot'):
            continue  # A/B: no hay partición recovery dedicada
        parts = _package_partitions(pkg)
        if parts and part not in parts and key != 'boot_adb':
            continue  # p.ej. 'recovery' no existe en dispositivos A/B
        flashable.append({'key': key, 'file': fname, 'partition': part})
        source_pkgs[pkg.pk] = pkg
    external = [p for p in source_pkgs.values() if p.device_id != device.pk]
    sibling = None
    if device.state != 'fastboot' and device.codename:
        sibling = Device.objects.filter(
            codename=device.codename, state='fastboot'
        ).exclude(pk=device.pk).first()
    return render(request, 'devices/detail.html', {
        'device': device,
        'latest_package': latest,
        'packages': device.packages.all()[:10],
        'has_bootimg': has_bootimg,
        'has_adbimg': has_adbimg,
        'flashable': flashable,
        'artifact_source': external[0] if external else None,
        'sibling': sibling,
        'steps': _build_steps(device, latest, has_bootimg, has_adbimg,
                              has_recimg, flashable),
    })


def _build_steps(device, latest, has_bootimg, has_adbimg, has_recimg,
                 flashable):
    """Wizard del flujo: cada paso lleva su estado y sus acciones."""
    pkg_done = bool(latest and latest.status == 'done')
    pkg_running = bool(latest and latest.status in ('pending', 'running'))
    fastboot = device.state == 'fastboot'
    vbmeta = [f for f in flashable if f['key'].startswith('vbmeta')]
    boot_adb = next((f for f in flashable if f['key'] == 'boot_adb'), None)

    def form(url_name, label, cls, confirm='', args=None):
        return {
            'url': reverse(url_name, args=args or [device.pk]),
            'label': label, 'cls': cls, 'confirm': confirm,
        }

    steps = [
        {
            'title': 'Recolectar información',
            'hint': '"Pipeline completo" recolecta y ya genera '
                    'boot_adb/recovery_adb en un solo paso. BROM: móvil '
                    'apagado + Vol+/Vol- + USB al pulsar.',
            'done': pkg_done and has_bootimg,
            'running': pkg_running,
            'forms': [] if (pkg_done and has_bootimg) or pkg_running else [
                form('devices:pipeline', 'Pipeline completo',
                     'btn-success'),
                form('devices:collect', 'Solo recolectar',
                     'btn-outline-success')],
        },
        {
            'title': 'Generar imágenes custom',
            'hint': 'boot_adb.img (sistema) y recovery_adb.img (entorno '
                    'de pruebas): ramdisk parcheada con adbd root.',
            'done': has_adbimg,
            'forms': ([] if has_adbimg or not has_bootimg else [
                form('devices:build_image', 'boot_adb.img', 'btn-warning'),
            ]) + ([] if not has_bootimg else [
                form('devices:build_recovery', 'recovery_adb.img',
                     'btn-outline-warning'),
            ]),
        },
        {
            'title': 'Reiniciar a fastboot y escanear',
            'hint': 'Apaga y arranca con Vol- + Power (o '
                    '`adb reboot bootloader`); luego pulsa Escanear '
                    'en la lista de dispositivos.',
            'done': fastboot,
            'forms': [],
        },
        {
            'title': 'Probar arranque live (opcional)',
            'hint': 'Arranca la imagen en RAM (`fastboot boot`), sin '
                    'escribir. Ideal para validar antes de flashear; '
                    'en A/B es la vía para probar el recovery.',
            'done': False,
            'forms': ([
                form('devices:boot_live', 'Live: boot_adb', 'btn-danger',
                     '¿Arrancar boot_adb.img en RAM (sin flashear)?'),
            ] if fastboot and has_adbimg else []) + ([
                form('devices:boot_live_img', 'Live: recovery_adb',
                     'btn-outline-danger',
                     '¿Arrancar recovery_adb.img en RAM (sin flashear)?',
                     args=[device.pk, 'recovery_adb']),
            ] if fastboot and has_recimg else []),
        },
        {
            'title': 'Flashear vbmeta parcheado',
            'hint': 'Desactiva la verificación AVB (obligatorio una vez '
                    'para que una imagen custom arranque).',
            'done': False,
            'forms': [
                form('devices:flash', f'Flash {i["partition"]}',
                     'btn-outline-danger',
                     f'ESCRITURA REAL: ¿flashear {i["file"]} en '
                     f'{i["partition"]}?',
                     args=[device.pk, i['key']])
                for i in vbmeta
            ] if fastboot else [],
        },
        {
            'title': 'Flashear boot_adb.img',
            'hint': 'Instalación permanente (en A/B apunta al slot '
                    'activo: boot_a/boot_b). Tras esto el móvil arranca '
                    'siempre con adb root.',
            'done': False,
            'forms': [
                form('devices:flash', 'Flash boot', 'btn-danger',
                     'ESCRITURA REAL: ¿flashear boot_adb.img en boot?',
                     args=[device.pk, 'boot_adb'])
            ] if fastboot and boot_adb else [],
        },
        {
            'title': 'Verificar adb y sondear (resultado final)',
            'hint': 'Tras flashear y reiniciar: `adb shell id` debe '
                    'mostrar uid=0; las sondas extraen la estructura '
                    'del dispositivo y "Desplegar Linux" instala un '
                    'Alpine ARM64 en chroot para pruebas del port.',
            'done': False,
            'forms': [
                form('devices:verify_adb', 'Comprobar root',
                     'btn-success'),
                form('devices:run_probes', 'Ejecutar sondas',
                     'btn-outline-primary'),
                form('devices:deploy_linux', 'Desplegar Linux',
                     'btn-outline-dark'),
            ] if device.state == 'adb' else [],
        },
    ]
    for step in steps:
        if not step['done']:
            step['current'] = True
            break
    return steps


# ------------------------------------------------------------- Discovery


def discover(request):
    """Portada del descubrimiento guiado: crea una sesión nueva o muestra
    la última con sus resultados."""
    if request.method == 'POST':
        session = DiscoverySession.objects.create()
        return redirect('devices:discover_detail', pk=session.pk)
    sessions = DiscoverySession.objects.select_related('device')[:15]
    return render(request, 'devices/discover_index.html', {
        'sessions': sessions,
    })


def discover_detail(request, pk):
    session = get_object_or_404(DiscoverySession, pk=pk)
    return render(request, 'devices/discover.html', {
        'session': session,
    })


@require_POST
def discovery_step(request, pk, step):
    """Ejecuta el paso `step` (1-3) de una DiscoverySession y devuelve el
    resultado en JSON. Idempotente y de solo lectura."""
    session = get_object_or_404(DiscoverySession, pk=pk)
    step = int(step)

    if step == 1:
        result = discovery.step1_lsusb()
        session.usb_devices = result.get('devices', [])
        if result['ok'] and result.get('found'):
            session.step_done = max(session.step_done, 1)
        session.save(update_fields=['usb_devices', 'step_done'])
        return JsonResponse(result)

    if step == 2:
        if session.step_done < 1:
            return JsonResponse(
                {'ok': False,
                 'error': 'Ejecuta primero el paso 1 (lsusb) con éxito'},
                status=400)
        result = discovery.step2_mode(session.usb_devices)
        session.mode = result.get('mode', 'unknown')
        session.mode_detail = {
            'adb': result.get('adb', []),
            'fastboot': result.get('fastboot', []),
            'message': result.get('message', ''),
        }
        if session.mode in ('adb', 'adb_unauthorized', 'fastboot', 'brom'):
            session.step_done = max(session.step_done, 2)
        session.save(update_fields=['mode', 'mode_detail', 'step_done'])
        return JsonResponse(result)

    if step == 3:
        if session.step_done < 2:
            return JsonResponse(
                {'ok': False,
                 'error': 'Ejecuta primero el paso 2 (modo) con éxito'},
                status=400)
        serial = ''
        for item in session.mode_detail.get('adb', []) + \
                session.mode_detail.get('fastboot', []):
            if item.get('status') in ('device', 'fastboot'):
                serial = item['serial']
                break
        result = discovery.step3_info(session.mode, serial)
        if result.get('ok'):
            session.props = result.get('props', {})
            session.soc_platform = result.get('soc_platform', '')
            session.step_done = 3
            session.device = _link_discovered_device(session, serial)
            session.save(update_fields=['props', 'soc_platform',
                                        'step_done', 'device'])
        return JsonResponse(result)

    return JsonResponse({'ok': False, 'error': f'paso {step} no existe'},
                        status=404)


def _link_discovered_device(session: DiscoverySession, serial: str):
    """Crea/actualiza el Device asociado según las props obtenidas."""
    if not serial:
        return None
    props = session.props or {}
    model = props.get('ro.product.model') or props.get('product', '')
    codename = (props.get('ro.product.device') or
                props.get('product', ''))
    platform = session.soc_platform if session.soc_platform in (
        'mediatek', 'qualcomm') else 'unknown'
    existing = Device.objects.filter(serial=serial).first()
    device, _ = Device.objects.update_or_create(
        serial=serial,
        defaults={
            'state': session.mode if session.mode in (
                'adb', 'fastboot', 'brom') else 'unknown',
            'platform': platform if platform != 'unknown' else (
                existing.platform if existing else 'unknown'),
            'model': model or (existing.model if existing else ''),
            'codename': codename or (existing.codename if existing else ''),
        })
    return device


@require_POST
def collect(request, pk):
    device = get_object_or_404(Device, pk=pk)
    running = device.packages.filter(status__in=('pending', 'running')).first()
    if running:
        messages.warning(request, f'Ya hay una recolección en curso (#{running.pk})')
        return redirect('devices:detail', pk=pk)
    pkg = DevicePackage.objects.create(device=device)
    collector.start_collection(pkg.pk)
    messages.info(request, f'Recolección iniciada (paquete #{pkg.pk})')
    return redirect('devices:detail', pk=pk)


@require_POST
def pipeline(request, pk):
    """Pipeline de un clic: recolección + generación de boot_adb y
    recovery_adb + paquete final, en un solo trabajo."""
    device = get_object_or_404(Device, pk=pk)
    running = device.packages.filter(status__in=('pending', 'running')).first()
    if running:
        messages.warning(request, f'Ya hay un trabajo en curso (#{running.pk})')
        return redirect('devices:detail', pk=pk)
    pkg = DevicePackage.objects.create(device=device)
    collector.start_pipeline(pkg.pk)
    messages.info(request, f'Pipeline iniciado (paquete #{pkg.pk}): '
                           'recolectar → generar imágenes → empaquetar')
    return redirect('devices:detail', pk=pk)


@require_POST
def deploy_linux(request, pk):
    """Despliega un userspace Alpine ARM64 en chroot (requiere adb root)."""
    from .services import linux

    device = get_object_or_404(Device, pk=pk)
    if device.state != 'adb':
        messages.error(request, 'El dispositivo debe estar en modo adb '
                                'para desplegar Linux')
        return redirect('devices:detail', pk=pk)

    pkg = device.packages.first()

    def log(line):
        if pkg:
            pkg.append_log(f'[LINUX] {line}')

    try:
        info = linux.deploy(device, log=log)
        extra = dict(device.extra or {})
        extra['linux'] = info
        device.extra = extra
        device.save(update_fields=['extra'])
        log(f'Linux desplegado: {info["uname"]}')
        messages.success(request,
                         f'Alpine Linux desplegado en {info["path"]} — '
                         f'{info["uname"]}')
    except Exception as exc:
        messages.error(request, f'Despliegue de Linux falló: {exc}')
    return redirect('devices:detail', pk=pk)


@require_POST
def linux_exec(request, pk):
    """Ejecuta un comando dentro del chroot Alpine del dispositivo."""
    from .services import linux

    device = get_object_or_404(Device, pk=pk)
    cmd = (request.POST.get('cmd') or '').strip()
    if not cmd:
        messages.warning(request, 'Comando vacío')
        return redirect('devices:detail', pk=pk)
    if not (device.extra or {}).get('linux', {}).get('deployed'):
        messages.warning(request, 'Linux no está desplegado en este '
                                  'dispositivo')
        return redirect('devices:detail', pk=pk)
    res = linux.run_in_chroot(device, cmd)
    out = (res.stdout or res.stderr or '').strip() or '(sin salida)'
    if len(out) > 1000:
        out = out[:1000] + '…'
    (messages.info if res.ok else messages.error)(
        request, f'$ {cmd}\n{out}')
    return redirect('devices:detail', pk=pk)


def _delete_device(device: Device) -> int:
    """Borra un dispositivo, sus paquetes y los ZIPs asociados en disco."""
    removed = 0
    for pkg in device.packages.all():
        if pkg.path:
            Path(pkg.path).unlink(missing_ok=True)
            removed += 1
        workdir = Path(pkg.path).parent / f'pkg_{pkg.pk}' if pkg.path else None
        if workdir and workdir.is_dir():
            shutil.rmtree(workdir, ignore_errors=True)
    device.delete()
    return removed


def _has_active_job(device: Device) -> bool:
    return any(collector.is_job_active(p.pk)
               for p in device.packages.all())


@require_POST
def device_delete(request, pk):
    device = get_object_or_404(Device, pk=pk)
    if _has_active_job(device):
        messages.error(request, 'No se puede eliminar: hay una recolección '
                                'en curso para este dispositivo')
        return redirect('devices:list')
    serial = device.serial
    _delete_device(device)
    messages.info(request, f'Dispositivo {serial} eliminado junto con sus paquetes')
    return redirect('devices:list')


@require_POST
def devices_purge_offline(request):
    """Elimina todos los dispositivos en estado offline."""
    offline = list(Device.objects.filter(state='offline'))
    count = skipped = 0
    for device in offline:
        if _has_active_job(device):
            skipped += 1
            continue
        _delete_device(device)
        count += 1
    msg = f'{count} dispositivo(s) offline eliminado(s)'
    if skipped:
        msg += f' ({skipped} omitido(s) con recolección en curso)'
    messages.info(request, msg)
    return redirect('devices:list')


def _rewrite_package_zip(pkg, workdir: Path):
    """Regenera el ZIP del paquete incluyendo los artefactos nuevos."""
    zip_path = Path(pkg.path)
    with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED) as zf:
        for item in sorted(workdir.rglob('*')):
            if item.is_file():
                zf.write(item, item.relative_to(workdir))


@require_POST
def build_adb_image(request, pk):
    """Genera boot_adb.img a partir del boot.img del último paquete done."""
    from .services import image_builder

    device = get_object_or_404(Device, pk=pk)
    pkg, src = _artifact_source(device, 'boot.img')
    if not pkg:
        messages.warning(request, 'No hay ningún paquete completado con '
                                  'boot.img para este dispositivo ni para '
                                  'su codename')
        return redirect('devices:detail', pk=pk)
    workdir = Path(settings.PACKAGES_DIR) / f'pkg_{pkg.pk}'

    extra = {}
    mp_path = Path(settings.WORK_DIR) / 'tools' / 'micropython'
    if mp_path.exists():
        extra['sbin/micropython'] = mp_path.read_bytes()

    try:
        result = image_builder.build_adb_bootimg(
            src, workdir / 'boot_adb.img', extra_files=extra)
        pkg.append_log(
            f'[IMG] boot_adb.img generado: ramdisk {result.ramdisk_size_new}B '
            f'({result.ramdisk_format}), props: '
            f'{", ".join(result.props_patched) or "ninguna"}'
            + (f', extras: {", ".join(result.extra_files)}'
               if result.extra_files else ''))
        pkg.append_log(
            '[IMG] AVISO: requiere bootloader desbloqueado y vbmeta con '
            'verity/verification desactivados para arrancar')
        if image_builder.is_system_as_root(src):
            pkg.append_log(
                '[IMG] AVISO system-as-root: este dispositivo monta '
                'system.img como raíz — las props parcheadas no se '
                'aplican; para adb root usa una recovery externa (TWRP) '
                'o un parche tipo Magisk')
        _rewrite_package_zip(pkg, workdir)
        messages.success(request, 'boot_adb.img generado e incluido en el '
                                  'paquete (botón Descargar paquete)')
    except Exception as exc:
        messages.error(request, f'Error generando la imagen: {exc}')
    return redirect('devices:detail', pk=pk)


@require_POST
def build_recovery_image(request, pk):
    """Genera recovery_adb.img: mismo boot repaquetado con adbd root +
    busybox estático (si existe en workdir/tools/) para sondear el
    dispositivo desde la app."""
    from .services import image_builder

    device = get_object_or_404(Device, pk=pk)
    pkg, src = _artifact_source(device, 'boot.img')
    if not pkg:
        messages.warning(request, 'No hay boot.img para generar el recovery')
        return redirect('devices:detail', pk=pk)
    workdir = Path(settings.PACKAGES_DIR) / f'pkg_{pkg.pk}'

    extra = {}
    tools = Path(settings.WORK_DIR) / 'tools'
    for name, dst in (('busybox', 'sbin/busybox'),
                      ('micropython', 'sbin/micropython')):
        path = tools / name
        if path.exists():
            extra[dst] = path.read_bytes()

    try:
        result = image_builder.build_adb_bootimg(
            src, workdir / 'recovery_adb.img', extra_files=extra)
        pkg.append_log(
            f'[RECOVERY] recovery_adb.img generado: ramdisk '
            f'{result.ramdisk_size_new}B ({result.ramdisk_format}), extras: '
            f'{", ".join(result.extra_files) or "ninguno"}')
        pkg.append_log(
            '[RECOVERY] Arráncala con `fastboot boot recovery_adb.img` '
            '(sin flashear) o flashea a la partición recovery')
        _rewrite_package_zip(pkg, workdir)
        messages.success(request, 'recovery_adb.img generado e incluido en '
                                  'el paquete')
    except Exception as exc:
        messages.error(request, f'Error generando el recovery: {exc}')
    return redirect('devices:detail', pk=pk)


# Artefactos flasheables por fastboot: archivo -> partición destino.
# Solo imágenes parcheadas/generadas; nunca las originales extraídas.
FLASHABLE = {
    'boot_adb': ('boot_adb.img', 'boot'),
    'recovery_adb': ('recovery_adb.img', 'recovery'),
    'vbmeta_disabled': ('vbmeta_disabled.img', 'vbmeta'),
    'vbmeta_system_disabled': ('vbmeta_system_disabled.img', 'vbmeta_system'),
    'vbmeta_vendor_disabled': ('vbmeta_vendor_disabled.img', 'vbmeta_vendor'),
}


def _package_partitions(pkg) -> set:
    """Nombres de partición de la GPT del paquete (si hay partitions.json)."""
    if not pkg:
        return set()
    path = Path(settings.PACKAGES_DIR) / f'pkg_{pkg.pk}' / 'partitions.json'
    try:
        data = json.loads(path.read_text())
        return {p['name'] for p in data.get('partitions', [])}
    except Exception:
        return set()


@require_POST
def flash_fastboot(request, pk, artifact):
    """ESCRIBE en el dispositivo vía `fastboot flash` (botón con confirmación)."""
    from .services.runner import run_command, command_exists

    device = get_object_or_404(Device, pk=pk)
    if artifact not in FLASHABLE:
        messages.error(request, 'Artefacto no flasheable')
        return redirect('devices:detail', pk=pk)
    filename, partition = FLASHABLE[artifact]
    if device.state != 'fastboot':
        messages.error(request, 'El dispositivo debe estar en modo fastboot')
        return redirect('devices:detail', pk=pk)
    pkg, img = _artifact_source(device, filename)
    if not img:
        messages.warning(request, f'No existe {filename} en ningún paquete '
                                  'de este dispositivo ni de su codename')
        return redirect('devices:detail', pk=pk)
    if not command_exists(settings.FASTBOOT_BIN):
        messages.error(request, 'fastboot no está instalado')
        return redirect('devices:detail', pk=pk)

    # En dispositivos A/B el boot va al slot activo (boot_a/boot_b).
    if partition == 'boot':
        slot_res = run_command(
            [settings.FASTBOOT_BIN, '-s', device.serial, 'getvar',
             'current-slot'], timeout=20)
        out = (slot_res.stdout or '') + (slot_res.stderr or '')
        import re
        m = re.search(r'current-slot:\s*([ab])', out)
        if m:
            partition = f'boot_{m.group(1)}'

    res = run_command(
        [settings.FASTBOOT_BIN, '-s', device.serial, 'flash', partition,
         str(img)], timeout=60)
    if res.ok:
        messages.success(request,
                         f'{filename} flasheado en {partition} correctamente')
        pkg.append_log(f'[FLASH] fastboot flash {partition} {filename} '
                       f'-> OK')
    else:
        tail = (res.stderr or res.stdout or '')[-300:]
        messages.error(request, f'fastboot flash {partition} falló '
                                f'(rc={res.returncode}): {tail}')
    return redirect('devices:detail', pk=pk)


# Imágenes arrancables en RAM con `fastboot boot` (no se escribe nada).
BOOTABLE = {
    'boot_adb': 'boot_adb.img',
    'recovery_adb': 'recovery_adb.img',
}


@require_POST
def boot_live(request, pk, img_key='boot_adb'):
    """Arranca una imagen en RAM vía `fastboot boot` (sin flashear)."""
    from .services.runner import run_command, command_exists

    device = get_object_or_404(Device, pk=pk)
    if device.state != 'fastboot':
        messages.error(request, 'El dispositivo debe estar en modo fastboot '
                                'para arranque live')
        return redirect('devices:detail', pk=pk)
    filename = BOOTABLE.get(img_key)
    if not filename:
        messages.error(request, 'Imagen no arrancable')
        return redirect('devices:detail', pk=pk)
    pkg, img = _artifact_source(device, filename)
    if not img:
        messages.warning(request, f'No hay {filename}: genera primero la '
                                  'imagen desde un paquete con boot.img')
        return redirect('devices:detail', pk=pk)
    if not command_exists(settings.FASTBOOT_BIN):
        messages.error(request, 'fastboot no está instalado')
        return redirect('devices:detail', pk=pk)

    res = run_command(
        [settings.FASTBOOT_BIN, '-s', device.serial, 'boot', str(img)],
        timeout=60)
    if res.ok:
        messages.success(request, 'Imagen enviada: el dispositivo debería '
                                  'arrancar en modo live (revisa `adb devices`)')
    else:
        tail = (res.stderr or res.stdout or '')[-300:]
        messages.error(request, f'fastboot boot falló (rc={res.returncode}): '
                                f'{tail}')
    return redirect('devices:detail', pk=pk)


def package_status(request, package_id):
    """Endpoint JSON para el polling del log en vivo (cada 2s desde el template)."""
    pkg = get_object_or_404(DevicePackage, pk=package_id)
    return JsonResponse({
        'id': pkg.pk,
        'status': pkg.status,
        'log': pkg.log,
        'download_url': f'/api/packages/{pkg.pk}/download/' if pkg.status == 'done'
        and pkg.path else None,
    })
