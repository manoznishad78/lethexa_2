"""Read-only preview of records affected by a subject deletion."""

from collections import defaultdict, deque
from dataclasses import dataclass, field

from psycopg import sql

from connectors import PostgresConnector
from .locate import locate_subject
from .scan import Finding


@dataclass(frozen=True)
class TableImpact:
    table: str
    row_count: int
    exact: bool
    key_columns: list[str]
    keys: list[tuple] = field(repr=False)


@dataclass(frozen=True)
class DeletionPlan:
    category: str
    impacts: list[TableImpact]
    complete: bool
    warnings: list[str]

    @property
    def total_rows(self) -> int:
        return sum(item.row_count for item in self.impacts)


def plan_deletion(
    db: PostgresConnector,
    findings: list[Finding],
    identifier: str,
    category: str | None = None,
    *,
    max_rows_per_table: int = 10000,
) -> DeletionPlan:
    """Count discovered subject and dependent records without changing data."""

    if not 1 <= max_rows_per_table <= 100000:
        raise ValueError("max_rows_per_table must be between 1 and 100000")

    located = locate_subject(
        db, findings, identifier, category, max_keys=100
    )
    schema = db.get_schema()
    conn = db._require_conn()

    primary_keys = {
        table.name: db._primary_key_columns("public", table.name)
        for table in schema.tables
    }

    # Group composite foreign keys by constraint.
    grouped = defaultdict(list)
    for fk in schema.foreign_keys:
        grouped[(fk.constraint, fk.table, fk.ref_table)].append(fk)

    seen = defaultdict(set)
    key_columns = {}
    incomplete_tables = set()
    warnings = []
    queue = deque()

    # Start with every matching subject record.
    for match in located.matches:
        table = match.table

        if not match.key_columns or not match.keys:
            incomplete_tables.add(table)
            warnings.append(f"{table}: matching records have no usable primary keys")
            continue

        if table in key_columns and key_columns[table] != match.key_columns:
            incomplete_tables.add(table)
            warnings.append(f"{table}: inconsistent primary-key information")
            continue

        key_columns[table] = match.key_columns

        if match.match_count > len(match.keys):
            incomplete_tables.add(table)
            warnings.append(
                f"{table}: more matching records exist than the locator returned"
            )

        for key in match.keys:
            if key not in seen[table]:
                seen[table].add(key)
                queue.append((table, key))

    # Follow foreign keys from parent records to dependent records.
    while queue:
        parent_table, parent_key = queue.popleft()
        parent_columns = key_columns[parent_table]

        for (_, child_table, ref_table), foreign_keys in grouped.items():
            if ref_table != parent_table:
                continue

            child_columns = [fk.column for fk in foreign_keys]
            ref_columns = [fk.ref_column for fk in foreign_keys]

            # This version follows references to primary-key columns.
            if any(column not in parent_columns for column in ref_columns):
                incomplete_tables.add(child_table)
                warnings.append(
                    f"{child_table}: foreign key references non-primary-key columns"
                )
                continue

            parent_values = tuple(
                parent_key[parent_columns.index(column)]
                for column in ref_columns
            )

            child_keys = primary_keys.get(child_table, [])
            if not child_keys:
                incomplete_tables.add(child_table)
                warnings.append(
                    f"{child_table}: dependent records have no primary key"
                )
                continue

            if len(child_columns) == 1:
                condition = sql.SQL("{} = %s").format(
                    sql.Identifier(child_columns[0])
                )
            else:
                left = sql.SQL(", ").join(
                    sql.Identifier(column) for column in child_columns
                )
                right = sql.SQL(", ").join(
                    sql.Placeholder() for _ in child_columns
                )
                condition = sql.SQL("({}) = ({})").format(left, right)

            select_keys = sql.SQL(", ").join(
                sql.Identifier(column) for column in child_keys
            )

            query = sql.SQL(
                "SELECT {} FROM {}.{} WHERE {} ORDER BY {} LIMIT {}"
            ).format(
                select_keys,
                sql.Identifier("public"),
                sql.Identifier(child_table),
                condition,
                select_keys,
                sql.Literal(max_rows_per_table + 1),
            )

            rows = conn.execute(query, parent_values).fetchall()

            for row in rows:
                child_key = tuple(row)

                if child_key in seen[child_table]:
                    continue

                if len(seen[child_table]) >= max_rows_per_table:
                    incomplete_tables.add(child_table)
                    warnings.append(
                        f"{child_table}: reached the preview row limit"
                    )
                    break

                seen[child_table].add(child_key)
                key_columns[child_table] = child_keys
                queue.append((child_table, child_key))

            if len(rows) > max_rows_per_table:
                incomplete_tables.add(child_table)
                warnings.append(
                    f"{child_table}: dependent records exceed the preview limit"
                )

        while queue:
        parent_table, parent_key = queue.popleft()

        # Existing loop code remains here.

    impacts = [
        TableImpact(
            table=table,
            row_count=len(keys),
            exact=table not in incomplete_tables,
            key_columns=key_columns[table],
            keys=list(keys),
        )
        for table, keys in sorted(seen.items())
    ]

    warnings = list(dict.fromkeys(warnings))

    return DeletionPlan(
        category=located.category,
        impacts=impacts,
        complete=not warnings,
        warnings=warnings,
    )
