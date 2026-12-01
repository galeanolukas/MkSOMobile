from django.db import models


class Device(models.Model):
    class Platform(models.TextChoices):
        MEDIATEK = 'mediatek', 'MediaTek'
        QUALCOMM = 'qualcomm', 'Qualcomm'
        UNKNOWN = 'unknown', 'Desconocida'

    class State(models.TextChoices):
        FASTBOOT = 'fastboot', 'Fastboot'
        BROM = 'brom', 'BROM/Preloader'
        ADB = 'adb', 'ADB'
        OFFLINE = 'offline', 'Offline'

    serial = models.CharField(max_length=128, unique=True)
    platform = models.CharField(
        max_length=16, choices=Platform.choices, default=Platform.UNKNOWN
    )
    model = models.CharField(max_length=128, blank=True)
    codename = models.CharField(max_length=64, blank=True)
    state = models.CharField(
        max_length=16, choices=State.choices, default=State.OFFLINE
    )
    last_seen = models.DateTimeField(auto_now=True)
    extra = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ['serial']

    def __str__(self):
        return f'{self.serial} ({self.get_platform_display()}, {self.get_state_display()})'


class DiscoverySession(models.Model):
    """Registro de un descubrimiento guiado (lsusb → modo → info).

    Solo lectura: guarda lo que devolvió cada paso para que la sesión
    sea re-ejecutable (idempotente) y auditable."""

    class Mode(models.TextChoices):
        ADB = 'adb', 'ADB'
        ADB_UNAUTHORIZED = 'adb_unauthorized', 'ADB sin autorizar'
        FASTBOOT = 'fastboot', 'Fastboot'
        BROM = 'brom', 'BROM/Preloader'
        UNKNOWN = 'unknown', 'Desconocido'

    created_at = models.DateTimeField(auto_now_add=True)
    usb_devices = models.JSONField(default=list, blank=True)   # paso 1
    mode = models.CharField(max_length=20, choices=Mode.choices,
                            default=Mode.UNKNOWN)               # paso 2
    mode_detail = models.JSONField(default=dict, blank=True)   # paso 2 raw
    props = models.JSONField(default=dict, blank=True)         # paso 3
    soc_platform = models.CharField(max_length=16, blank=True) # paso 3
    step_done = models.PositiveSmallIntegerField(default=0)    # 0-3
    device = models.ForeignKey(
        Device, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='discoveries')

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f'Discovery #{self.pk} ({self.mode}, {self.created_at:%d/%m %H:%M})'
