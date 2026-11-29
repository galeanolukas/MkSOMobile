from pathlib import Path

from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, render

from .models import DevicePackage


def package_list(request):
    packages = DevicePackage.objects.select_related('device').all()
    return render(request, 'packages/list.html', {'packages': packages})


def package_download(request, pk):
    pkg = get_object_or_404(DevicePackage, pk=pk)
    if pkg.status != 'done' or not pkg.path:
        raise Http404('Paquete no disponible')
    path = Path(pkg.path)
    if not path.exists():
        raise Http404('El archivo ya no existe en disco')
    return FileResponse(
        path.open('rb'), as_attachment=True, filename=path.name
    )
