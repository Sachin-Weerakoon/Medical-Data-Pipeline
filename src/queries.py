"""Stage 4: Parameterized count-only research queries and k-anonymity suppression."""

from __future__ import annotations

import math
import duckdb

K_ANONYMITY_THRESHOLD = 10


class SuppressedResultError(Exception):
    """Raised when a query count falls below the k-anonymity threshold."""

    def __init__(self, k: int = K_ANONYMITY_THRESHOLD) -> None:
        super().__init__(
            f"Result suppressed: fewer than {k} patients matched (privacy guardrail)."
        )


def enforce_k_anonymity(count: int, k: int = K_ANONYMITY_THRESHOLD) -> int:
    """Allow counts >= k; suppress anything below k (including 0) with no numeric leak."""
    if count < k:
        raise SuppressedResultError(k)
    return int(count)


def _clean_term(value: str, field_name: str) -> str:
    """Trim and reject blank query terms (whitespace-only input is a client error)."""
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"Query parameter '{field_name}' must not be blank.")
    return cleaned


def raw_count_t2d_metformin_hba1c(conn: duckdb.DuckDBPyConnection) -> int:
    """Raw cohort count for the hackathon research question (internal use only).

    Distinct patient_tokens with:
      1. Condition code '44054006' (Type 2 diabetes) on any date.
      2. Earliest medication containing 'metformin' started at age_at_start >= 18.
      3. At least one HbA1c ('4548-4') in '%' with value > 5.7 strictly after first metformin date.
    """
    sql = """
        WITH first_metformin AS (
            SELECT
                patient_token,
                start_date AS first_metformin_date,
                age_at_start,
                ROW_NUMBER() OVER (
                    PARTITION BY patient_token
                    ORDER BY start_date ASC, age_at_start ASC
                ) AS rn
            FROM gold_medications
            WHERE LOWER(generic_ingredients) LIKE '%metformin%'
        ),
        eligible_adults AS (
            SELECT patient_token, first_metformin_date
            FROM first_metformin
            WHERE rn = 1 AND age_at_start >= 18
        ),
        t2d_patients AS (
            SELECT DISTINCT patient_token
            FROM gold_conditions
            WHERE code = '44054006'
        )
        SELECT COUNT(DISTINCT o.patient_token)
        FROM gold_observations o
        JOIN eligible_adults m ON o.patient_token = m.patient_token
        JOIN t2d_patients t ON o.patient_token = t.patient_token
        WHERE o.code = '4548-4'
          AND o.unit = '%'
          AND o.value > 5.7
          AND o.obs_date > m.first_metformin_date
    """
    return int(conn.execute(sql).fetchone()[0])


def count_t2d_metformin_hba1c(
    conn: duckdb.DuckDBPyConnection,
    k: int = K_ANONYMITY_THRESHOLD,
) -> int:
    return enforce_k_anonymity(raw_count_t2d_metformin_hba1c(conn), k=k)


def count_by_condition(
    conn: duckdb.DuckDBPyConnection,
    code: str,
    k: int = K_ANONYMITY_THRESHOLD,
) -> int:
    cleaned = _clean_term(code, "code")
    cnt = conn.execute(
        "SELECT COUNT(DISTINCT patient_token) FROM gold_conditions WHERE code = ?",
        [cleaned],
    ).fetchone()[0]
    return enforce_k_anonymity(int(cnt), k=k)


def _escape_like(term: str) -> str:
    """Escape LIKE wildcards so caller input is matched literally."""
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def count_by_medication(
    conn: duckdb.DuckDBPyConnection,
    drug: str,
    k: int = K_ANONYMITY_THRESHOLD,
) -> int:
    term = _clean_term(drug, "drug").lower()
    cleaned = _escape_like(term)
    pattern = f"%{cleaned}%"
    cnt = conn.execute(
        "SELECT COUNT(DISTINCT patient_token) FROM gold_medications WHERE LOWER(generic_ingredients) LIKE ? ESCAPE '\\'",
        [pattern],
    ).fetchone()[0]
    return enforce_k_anonymity(int(cnt), k=k)


def count_by_lab(
    conn: duckdb.DuckDBPyConnection,
    code: str,
    gt: float | None = None,
    k: int = K_ANONYMITY_THRESHOLD,
) -> int:
    cleaned = _clean_term(code, "code")
    if gt is None:
        cnt = conn.execute(
            "SELECT COUNT(DISTINCT patient_token) FROM gold_observations WHERE code = ?",
            [cleaned],
        ).fetchone()[0]
    else:
        val = float(gt)
        if not math.isfinite(val):
            raise ValueError("Threshold 'gt' must be a finite number.")
        cnt = conn.execute(
            "SELECT COUNT(DISTINCT patient_token) FROM gold_observations WHERE code = ? AND value > ?",
            [cleaned, val],
        ).fetchone()[0]
    return enforce_k_anonymity(int(cnt), k=k)
