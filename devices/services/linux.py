"""Despliegue de un userspace Linux (Alpine ARM64) en chroot sobre el
kernel Android del dispositivo.

Requisito: adb con uid=0 (boot_adb/recovery_adb arrancado en RAM, o un
sistema con Magisk/root). El kernel sigue siendo el de Android; el
userspace es Alpine Linux completo (apk, busybox, musl).

El rootfs se descarga una vez a workdir/tools/alpine-aarch64.tar.gz y se
reutiliza en despliegues posteriores.
"""
import json
import re
import shlex
import urllib.request
from pathlib import Path

from django.conf import settings

from .runner import run_command

LINUX_DIR = '/data/local/linux'
ALPINE_INDEX = ('https://dl-cdn.alpinelinux.org/alpine/v3.21/'
                'releases/aarch64/')
ROOTFS_NAME = 'alpine-aarch64.tar.gz'


def _adb(device, *args, timeout=120):
    return run_command(
        [settings.ADB_BIN, '-s', device.serial, *args], timeout=timeout)


def check_root(device) -> bool:
    """True si adb responde con uid=0."""
    res = _adb(device, 'shell', 'id -u', timeout=15)
    return res.ok and res.stdout.strip().endswith('0')


def _latest_alpine_url() -> str:
    """Resuelve el último alpine-minirootfs aarch64 del índice oficial."""
    html = urllib.request.urlopen(ALPINE_INDEX, timeout=30).read().decode()
    names = re.findall(r'alpine-minirootfs-[\d.]+-aarch64\.tar\.gz', html)
    if not names:
        raise RuntimeError('No se encontró alpine-minirootfs en '
                           f'{ALPINE_INDEX}')

    def key(name):
        m = re.search(r'([\d.]+)-aarch64', name)
        return [int(x) for x in m.group(1).split('.')]

    return ALPINE_INDEX + sorted(names, key=key)[-1]


def ensure_rootfs() -> Path:
    """Descarga el rootfs Alpine una vez; lo cachea en workdir/tools/."""
    dest = Path(settings.WORK_DIR) / 'tools' / ROOTFS_NAME
    if dest.exists():
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    url = _latest_alpine_url()
    tmp = dest.with_suffix('.downloading')
    urllib.request.urlretrieve(url, tmp)
    tmp.rename(dest)
    return dest


def is_deployed(device) -> bool:
    return _adb(device, 'shell', f'test -x {LINUX_DIR}/bin/busybox '
                f'&& echo ok', timeout=15).stdout.strip().endswith('ok')


def deploy(device, log=print) -> dict:
    """Copia y configura Alpine en {LINUX_DIR}. Devuelve un dict con el
    resultado para guardarlo en device.extra['linux']."""
    if not check_root(device):
        raise RuntimeError('adb no tiene root (uid!=0): arranca '
                           'boot_adb/recovery_adb o un sistema con root')

    rootfs = ensure_rootfs()
    log(f'rootfs: {rootfs.name} ({rootfs.stat().st_size // 1024} KB)')

    log('adb push del rootfs al dispositivo...')
    res = _adb(device, 'push', str(rootfs),
               '/data/local/tmp/' + ROOTFS_NAME, timeout=300)
    if not res.ok:
        raise RuntimeError(f'adb push falló: {res.stderr or res.stdout}')

    log(f'extrayendo en {LINUX_DIR}...')
    cmd = (f'mkdir -p {LINUX_DIR} && cd {LINUX_DIR} && '
           f'tar -xzf /data/local/tmp/{ROOTFS_NAME} && '
           f'rm /data/local/tmp/{ROOTFS_NAME}')
    res = _adb(device, 'shell', cmd, timeout=300)
    if not res.ok:
        raise RuntimeError(f'extracción falló: {res.stderr or res.stdout}')

    # DNS + bind-mounts de proc/sys/dev para que el chroot sea usable.
    log('configurando mounts y DNS...')
    setup = (
        f'echo "nameserver 8.8.8.8" > {LINUX_DIR}/etc/resolv.conf; '
        f'mountpoint -q {LINUX_DIR}/proc || '
        f'mount --bind /proc {LINUX_DIR}/proc; '
        f'mountpoint -q {LINUX_DIR}/sys || '
        f'mount --bind /sys {LINUX_DIR}/sys; '
        f'mountpoint -q {LINUX_DIR}/dev || '
        f'mount --bind /dev {LINUX_DIR}/dev; '
        f'mountpoint -q {LINUX_DIR}/dev/pts || '
        f'mount --bind /dev/pts {LINUX_DIR}/dev/pts')
    _adb(device, 'shell', setup, timeout=60)

    res = _adb(device, 'shell',
               f'chroot {LINUX_DIR} /bin/sh -c "uname -a; '
               f'cat /etc/alpine-release"', timeout=30)
    uname = res.stdout.strip()
    if not res.ok or not uname:
        raise RuntimeError(f'chroot no responde: '
                           f'{res.stderr or res.stdout}')
    log(f'chroot OK: {uname}')

    return {
        'deployed': True,
        'rootfs': rootfs.name,
        'path': LINUX_DIR,
        'uname': uname.splitlines()[0],
    }


def run_in_chroot(device, cmd: str, timeout: int = 60):
    """Ejecuta un comando dentro del chroot Alpine y devuelve el
    resultado de run_command."""
    inner = f'chroot {LINUX_DIR} /bin/sh -lc {shlex.quote(cmd)}'
    return _adb(device, 'shell', inner, timeout=timeout)
