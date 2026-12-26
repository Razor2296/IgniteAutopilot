"""Generate the per-layer DBML files of a business case from its complete model (docs/dbt/negocio/<caso>/00_caso_completo.dbml).

Each layer file holds the layer's tables in full plus, in grey, the tables of the other layers they relate to (only the
columns of those relationships), so every entity keeps its relationships and nothing is left loose. Edit the complete
model only and run:

    python scripts/docs/generate_negocio_layers.py conciliacion_pagos
"""

import logging
import re
import sys
from pathlib import Path

logger = logging.getLogger(__name__)

NEGOCIO = Path(__file__).resolve().parents[2] / "docs" / "dbt" / "negocio"
"""Folder of the business cases."""

LAYERS = (
    ("01_fuentes", "1 · Fuentes", "#1E88E5", "Tablas del sistema del cliente y datos de referencia (seeds): lo que existe antes de dbt."),
    ("02_staging", "2 · Staging", "#00897B", "Modelos stg_*: una por tabla fuente, limpios y con nombres estándar."),
    ("03_intermedio", "3 · Intermedio", "#FB8C00", "Vistas int_*: la lógica del caso."),
    ("04_reportes", "4 · Reportes", "#43A047", "Vistas rpt_*: lo que leen las personas, Ignite Autopilot y los procedimientos."),
)
"""Layer key, title, color and description (same in every case)."""

NEIGHBOR_COLOR = "#9E9E9E"
"""Header color of the tables of other layers shown for context."""

TABLE = re.compile(r"(?ms)^Table (\S+) \[headercolor: (#[0-9A-Fa-f]{6})\] \{\n(.*?)^\}\n")
"""A table block of the complete model."""

REF = re.compile(r"(?m)^Ref: (\S+)\.(\w+) ([-<>]) (\S+)\.(\w+)(.*)$")
"""A single-column relationship line."""

GROUP = re.compile(r"(?ms)^TableGroup (\w+)__(\w+) \[.*?\] \{\n(.*?)^\}\n")
"""A layer group of the complete model."""


def column_lines(body: str) -> dict[str, str]:
    """Column name → its line, for a table body (indexes and notes left out)."""
    columns = {}
    for line in body.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith(("indexes", "Note", "(", "}", "'''")) or not re.match(r"^\w+ ", stripped):
            continue
        columns[stripped.split()[0]] = line
    return columns


def generate(case: str) -> dict[str, str]:
    """Layer file name → content, generated from the case's complete model."""
    source = (NEGOCIO / case / "00_caso_completo.dbml").read_text(encoding="utf-8")
    tables = {m.group(1): (m.group(2), m.group(3)) for m in TABLE.finditer(source)}
    layer_of = {name.strip(): layer for _, layer, body in GROUP.findall(source) for name in body.split()}
    refs = REF.findall(source)
    files = {}
    for key, title, color, description in LAYERS:
        own = [name for name in tables if layer_of.get(name) == key]
        related = [r for r in refs if layer_of.get(r[0]) == key or layer_of.get(r[3]) == key]
        neighbors: dict[str, set[str]] = {}
        for left, left_col, _, right, right_col, _ in related:
            for table, column in ((left, left_col), (right, right_col)):
                if layer_of.get(table) != key:
                    neighbors.setdefault(table, set()).add(column)
        text = [
            f"// Ignite · dbt · NEGOCIO · caso {case} · {title}",
            f"// {description}",
            "// GENERADO desde 00_caso_completo.dbml con scripts/docs/generate_negocio_layers.py: no editar a mano.",
            f"// En gris ({NEIGHBOR_COLOR}) las tablas de otras capas con las que esta capa se relaciona (solo esas columnas).",
            "// Ver en https://dbdiagram.io (pegar el archivo).",
            "",
            f"Project {case}_{key} {{",
            "  database_type: 'SQL Server'",
            f"  Note: 'Conciliación de pagos — {title}: {description}'",
            "}",
            "",
        ]
        for name in own:
            table_color, body = tables[name]
            text.append(f"Table {name} [headercolor: {table_color}] {{\n{body}}}\n")
        for name in sorted(neighbors):
            other_layer = next(t for k, t, _, _ in LAYERS if k == layer_of.get(name))
            lines = column_lines(tables[name][1])
            body = "\n".join(lines[column] for column in sorted(neighbors[name]))
            text.append(f"Table {name} [headercolor: {NEIGHBOR_COLOR}] {{\n{body}\n  Note: 'Capa {other_layer} (referencia)'\n}}\n")
        for left, left_col, kind, right, right_col, rest in related:
            text.append(f"Ref: {left}.{left_col} {kind} {right}.{right_col}{rest}")
        text.append("")
        text.append(f"TableGroup {case}__{key} [color: {color}, note: '{title}'] {{")
        text += [f"  {name}" for name in own]
        text.append("}")
        if neighbors:
            text.append("")
            text.append(f"TableGroup {case}__{key}__otras_capas [color: {NEIGHBOR_COLOR}, note: 'Otras capas (referencia)'] {{")
            text += [f"  {name}" for name in sorted(neighbors)]
            text.append("}")
        files[f"{key}.dbml"] = "\n".join(text) + "\n"
    return files


def main() -> int:
    """Write the layer files of the case given on the command line."""
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    if len(sys.argv) != 2:
        logger.error("usage: generate_negocio_layers.py <caso>")
        return 2
    case = sys.argv[1]
    for name, content in generate(case).items():
        (NEGOCIO / case / name).write_text(content, encoding="utf-8")
        logger.info("wrote docs/dbt/negocio/%s/%s", case, name)
    return 0


if __name__ == "__main__":
    sys.exit(main())
