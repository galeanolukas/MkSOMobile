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
