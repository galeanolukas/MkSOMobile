from django.db import models


class DevicePackage(models.Model):
    class Status(models.TextChoices):
        PENDING = 'pending', 'Pendiente'
        RUNNING = 'running', 'En ejecución'
        DONE = 'done', 'Completado'
        ERROR = 'error', 'Error'

    device = models.ForeignKey(
        'devices.Device', on_delete=models.CASCADE, related_name='packages'
    )
    created_at = models.DateTimeField(auto_now_add=True)
    status = models.CharField(
        max_length=16, choices=Status.choices, default=Status.PENDING
    )
    path = models.CharField(max_length=512, blank=True)
    log = models.TextField(blank=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f'Paquete #{self.pk} de {self.device.serial} ({self.get_status_display()})'

    def append_log(self, line: str) -> None:
        self.log = (self.log or '') + line.rstrip('\n') + '\n'
        try:
            self.save(update_fields=['log'])
        except Exception:
            # El paquete pudo ser eliminado a mitad de la recolección
            # (borrado del dispositivo con job en curso).
            pass
