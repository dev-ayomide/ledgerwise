"""Remove answer leaks from the synthetic data before a model reads it.

The generator names faulty references after the fault (`LW-20261014-DUP`,
`...-FEE-00`, `...-CUT-01`) and some ids do the same (`tkt_..._inject`). The
rule-based investigator never reads those names. A language model would, so a
score on the raw data would partly measure reading the label.

Every reference becomes `LW-<date>-<number>` and every row id becomes a hash,
consistently in all tables. Case and the `REF/` prefix are kept, because messy
bank references are part of the problem. Amounts, dates and statuses are not
touched.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

from backend.gateway.local import LocalDuckDBGateway

SCHEMAS = ("processor", "bank", "events", "support")
_REFERENCE = re.compile(r"LW-(\d{8})-[A-Z0-9]+(?:-\d+)?", re.IGNORECASE)
_ROW_ID = re.compile(r"\b(txn|led|line|wh|tkt)_\d{8}_\w+")


def _digest(value: str) -> str:
    return hashlib.sha256(f"ledgerwise-blind:{value}".encode()).hexdigest()


def blinded_gateway(data_dir: Path) -> LocalDuckDBGateway:
    """A local gateway whose in-memory copy of the sources has neutral names."""
    gateway = LocalDuckDBGateway(data_dir)
    connection = gateway._connection
    columns = connection.execute(
        "SELECT table_schema, table_name, column_name FROM information_schema.columns "
        f"WHERE table_schema IN {SCHEMAS} AND data_type = 'VARCHAR' ORDER BY ALL"
    ).fetchall()

    values = {
        (schema, table, column): [
            row[0]
            for row in connection.execute(
                f"SELECT DISTINCT {column} FROM {schema}.{table} WHERE {column} IS NOT NULL"
            ).fetchall()
        ]
        for schema, table, column in columns
    }
    names = _reference_names(text for group in values.values() for text in group)

    for (schema, table, column), texts in values.items():
        changes = [(old, new) for old in texts if (new := _blind(old, names)) != old]
        if not changes:
            continue
        connection.execute("CREATE OR REPLACE TEMP TABLE blind_map (old VARCHAR, new VARCHAR)")
        connection.executemany("INSERT INTO blind_map VALUES (?, ?)", changes)
        connection.execute(
            f"UPDATE {schema}.{table} SET {column} = blind_map.new "
            f"FROM blind_map WHERE {schema}.{table}.{column} = blind_map.old"
        )
    connection.execute("DROP TABLE IF EXISTS blind_map")
    return gateway


def _reference_names(texts) -> dict[str, str]:
    """Number the references of each day in hash order, so position says nothing."""
    by_day: dict[str, set[str]] = {}
    for text in texts:
        for match in _REFERENCE.finditer(text):
            by_day.setdefault(match.group(1), set()).add(match.group(0).upper())
    return {
        reference: f"LW-{day}-{number:04d}"
        for day, references in by_day.items()
        for number, reference in enumerate(sorted(references, key=_digest), start=1)
    }


def _blind(text: str, names: dict[str, str]) -> str:
    def reference(match: re.Match[str]) -> str:
        new = names[match.group(0).upper()]
        return new.lower() if match.group(0).islower() else new

    text = _REFERENCE.sub(reference, text)
    return _ROW_ID.sub(lambda m: f"{m.group(1)}_{_digest(m.group(0))[:12]}", text)
