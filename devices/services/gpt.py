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

# Cada patrón indica cómo interpretar el segundo número:
#   'size'  -> start + size   |   'end' -> start + end
#   'auto'  -> según la palabra clave capturada (end/length/size)
#   'table' -> fila "idx name start size end"
_PATTERNS = [
    # mtkclient real: "boot:  Offset 0x0000000029a00000, Length 0x0000000004000000, Flags ..., UUID ..., Type ..."
    (re.compile(
        rf'^\s*([\w.\-]+)\s*:\s+Offset\s*({_HEX})\s*,\s*Length\s*({_HEX})',
        re.IGNORECASE,
    ), 'size'),
    # "preloader : 0x0000000000000000 - 0x000000000003ffff"
    (re.compile(
        rf'^\s*([\w.\-]+)\s*[:|]\s*({_HEX})\s*-\s*({_HEX})\s*$'
    ), 'end'),
    # "name: preloader, start: 0x0, size/length/end: 0x..."
    (re.compile(
        rf'(?:name|partition)\s*[:=]\s*([\w.\-]+).*?'
        rf'(?:start|offset|begin)\s*[:=]\s*({_HEX}|{_DEC}).*?'
        rf'(end|length|size)\s*[:=]\s*({_HEX}|{_DEC})',
        re.IGNORECASE,
    ), 'auto'),
    # Fila de tabla: "3  preloader  0x0  0x40000  0x3ffff"
    (re.compile(
        rf'^\s*\d+\s+([\w.\-]+)\s+({_HEX})\s+({_HEX})\s+({_HEX})?\s*$'
    ), 'table'),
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
        for pattern, kind in _PATTERNS:
            m = pattern.search(line)
            if not m:
                continue
            name = m.group(1)
            if not name or _NOISE.fullmatch(name):
                break
            start = _to_int(m.group(2))
            if kind == 'size':
                size = _to_int(m.group(3))
            elif kind == 'end':
                end = _to_int(m.group(3))
                size = end - start + 1 if end >= start else 0
            elif kind == 'auto':
                value = _to_int(m.group(4))
                size = value - start + 1 if m.group(3).lower() == 'end' \
                    else value
            else:  # 'table': col2=start, col3=size, col4=end
                size = _to_int(m.group(3))
            end = start + size - 1 if size else start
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
