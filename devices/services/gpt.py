"""Parser tolerante de la salida de `mtk printgpt` (mtkclient).

mtkclient ha cambiado de formato de salida entre versiones, así que el parser
acepta varios patrones habituales:

  - "partition_name : 0xSTART - 0xEND"
  - "name: xxx, start: 0x..., length/size: 0x..."
  - filas de tabla con columnas nombre/inicio/tamaño en hex

Cualquier línea que no encaje se ignora; el texto crudo siempre se conserva
en el paquete generado (gpt_raw.txt).
"""
import re

_HEX = r'0x[0-9a-fA-F]+'
_DEC = r'\d+'

_PATTERNS = [
    # "preloader : 0x0000000000000000 - 0x000000000003ffff"
    re.compile(
        rf'^\s*([\w.\-]+)\s*[:|]\s*({_HEX})\s*-\s*({_HEX})\s*$'
    ),
    # "name: preloader, start: 0x0, end: 0x3ffff" / length / size
    re.compile(
        rf'(?:name|partition)\s*[:=]\s*([\w.\-]+).*?'
        rf'(?:start|offset|begin)\s*[:=]\s*({_HEX}|{_DEC}).*?'
        rf'(?:end|length|size)\s*[:=]\s*({_HEX}|{_DEC})',
        re.IGNORECASE,
    ),
    # Fila de tabla: "3  preloader  0x0  0x40000  0x3ffff" (idx, nombre, start, size, end)
    re.compile(
        rf'^\s*\d+\s+([\w.\-]+)\s+({_HEX})\s+({_HEX})\s+({_HEX})?\s*$'
    ),
]

# Palabras típicas de cabeceras/ruido que no son nombres de partición.
_NOISE = re.compile(
    r'gpt|table|partition|number|offset|sector|size|name|---|===',
    re.IGNORECASE,
)
_HEX_RE = re.compile(_HEX)


def _to_int(value: str) -> int:
    value = value.strip()
    return int(value, 16) if value.lower().startswith('0x') else int(value)


def parse_gpt_output(text: str) -> list:
    """Devuelve lista de dicts {name, start, size, end} (enteros, en sectores/bytes
    según los haya impreso mtkclient) a partir de la salida de `mtk printgpt`."""
    partitions = []
    seen = set()
    for raw_line in (text or '').splitlines():
        line = raw_line.strip()
        if not line or not _HEX_RE.search(line):
            continue
        for pattern in _PATTERNS:
            m = pattern.search(line)
            if not m:
                continue
            name = m.group(1)
            if not name or _NOISE.fullmatch(name):
                break
            first = _to_int(m.group(2))
            second = _to_int(m.group(3))
            if second < first:
                first, second = second, first
            # Heurística: si el segundo valor parece un "end" (mayor y cercano),
            # lo tratamos como end; mtk suele imprimir start+end o start+size.
            if len(m.groups()) >= 4 and m.group(4):
                # Formato tabla: col2=start, col3=size, col4=end
                start, size, end = first, second, _to_int(m.group(4))
            else:
                start = first
                # Si el gap es pequeño respecto al valor, probablemente es un end.
                end = second
                size = end - start + (1 if end else 0) if end >= start else second
            key = (name, start)
            if key in seen:
                break
            seen.add(key)
            partitions.append({
                'name': name,
                'start': start,
                'size': size,
                'end': start + size - 1 if size else start,
            })
            break
    return partitions
