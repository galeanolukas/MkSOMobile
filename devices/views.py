import shutil
from pathlib import Path

from django.contrib import messages
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from packages.models import DevicePackage

from .models import Device
from .services import collector, detection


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
    return render(request, 'devices/list.html', {'devices': devices})


@require_POST
def scan(request):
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
                'model': det.model or '',
                'codename': det.codename or '',
                'extra': det.extra,
            },
        )
    Device.objects.exclude(serial__in=seen_serials).update(state='offline')
    if request.headers.get('Accept') == 'application/json':
        return JsonResponse({'found': len(found)})
    messages.success(request, f'{len(found)} dispositivo(s) detectado(s)')
    return redirect('devices:list')


def device_detail(request, pk):
    _sweep_stale_packages()
    device = get_object_or_404(Device, pk=pk)
    latest = device.packages.first()
    return render(request, 'devices/detail.html', {
        'device': device,
        'latest_package': latest,
        'packages': device.packages.all()[:10],
    })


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


@require_POST
def device_delete(request, pk):
    device = get_object_or_404(Device, pk=pk)
    serial = device.serial
    _delete_device(device)
    messages.info(request, f'Dispositivo {serial} eliminado junto con sus paquetes')
    return redirect('devices:list')


@require_POST
def devices_purge_offline(request):
    """Elimina todos los dispositivos en estado offline."""
    offline = list(Device.objects.filter(state='offline'))
    count = 0
    for device in offline:
        _delete_device(device)
        count += 1
    messages.info(request, f'{count} dispositivo(s) offline eliminado(s)')
    return redirect('devices:list')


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
