"""Stage 2: Silver normalization, audit logging, and strict row accounting."""

from __future__ import annotations

import re
from datetime import date

import duckdb

# Known unit conversions for numeric labs:
# (loinc_code, source_unit_lower) -> (canonical_unit, scale, offset)
# converted_value = raw_value * scale + offset
UNIT_CONVERSIONS: dict[tuple[str, str], tuple[str, float, float]] = {
    # HbA1c (4548-4): canonical unit is '%'
    ("4548-4", "mmol/mol"): ("%", 1.0 / 10.929, 2.15),
    ("4548-4", "percent"): ("%", 1.0, 0.0),
    ("4548-4", "%"): ("%", 1.0, 0.0),
    # Glucose (2339-0, 2345-7): canonical unit is 'mg/dL'
    ("2339-0", "mmol/l"): ("mg/dL", 18.0182, 0.0),
    ("2345-7", "mmol/l"): ("mg/dL", 18.0182, 0.0),
    # Body weight (29463-7): canonical unit is 'kg'
    ("29463-7", "lb"): ("kg", 0.453592, 0.0),
    ("29463-7", "lbs"): ("kg", 0.453592, 0.0),
    ("29463-7", "g"): ("kg", 0.001, 0.0),
    # Body height (8302-2): canonical unit is 'cm'
    ("8302-2", "m"): ("cm", 100.0, 0.0),
    ("8302-2", "in"): ("cm", 2.54, 0.0),
    # Globulin (10834-0): canonical unit is 'g/L'
    ("10834-0", "g/dl"): ("g/L", 10.0, 0.0),
}

# Explicit canonical unit overrides for critical lab codes
CANONICAL_UNITS_OVERRIDE: dict[str, str] = {
    "4548-4": "%",
}

# Unit string normalization (case/spelling cleanup without numeric conversion)
UNIT_SYNONYMS: dict[str, str] = {
    "percent": "%",
    "mmhg": "mm[Hg]",
    "mm[hg]": "mm[Hg]",
    "kg/m2": "kg/m2",
    "mg/dl": "mg/dL",
    "mmol/l": "mmol/L",
    "mmol/mol": "mmol/mol",
    "g/dl": "g/dL",
    "u/l": "U/L",
    "[iu]/l": "U/L",
    "meq/l": "mEq/L",
    "cel": "Cel",
    "degc": "Cel",
}

# Regex patterns for stripping dose, form, route, salt, and brand names from medications
_BRAND_RE = re.compile(r"\[[^\]]*\]")
_PREFIX_RE = re.compile(r"^\s*\d+\s*hr\s+", re.IGNORECASE)
_DOSE_RE = re.compile(
    r"\b\d+(?:\.\d+)?(?:\s*(?:mg|mcg|g|kg|ml|l|meq|iu|unt|units?|%|hr|h|actuat))+"
    r"(?:\s*/\s*\d*(?:\.\d+)?\s*(?:mg|mcg|g|ml|l|hr|h|actuat|24\s*hr)?)?\b",
    re.IGNORECASE,
)
_FORM_WORDS = {
    "oral",
    "tablet",
    "tablets",
    "capsule",
    "capsules",
    "solution",
    "suspension",
    "injection",
    "injectable",
    "extended",
    "release",
    "delayed",
    "modified",
    "chewable",
    "disintegrating",
    "sublingual",
    "topical",
    "cream",
    "ointment",
    "gel",
    "patch",
    "transdermal",
    "spray",
    "inhaler",
    "prefilled",
    "syringe",
    "cartridge",
    "pen",
    "vial",
    "auto-injector",
    "autoinjector",
    "film",
    "coated",
    "er",
    "xr",
    "xl",
    "sr",
    "cr",
    "dr",
    "hr",
    "24",
    "12",
    "day",
    "pack",
    "dose",
    "metered",
    "nasal",
    "ophthalmic",
    "otic",
    "rectal",
    "vaginal",
    "intravenous",
    "intramuscular",
    "subcutaneous",
    "for",
    "and",
    "with",
    "in",
    "of",
}
_SALT_WORDS = {
    "hydrochloride",
    "hcl",
    "sodium",
    "potassium",
    "calcium",
    "maleate",
    "tartrate",
    "succinate",
    "mesylate",
    "fumarate",
    "sulfate",
    "sulphate",
    "phosphate",
    "acetate",
    "citrate",
    "besylate",
    "bromide",
    "chloride",
    "monohydrate",
    "dihydrate",
    "trihydrate",
    "hemihydrate",
    "anhydrous",
    "calcium",
    "disodium",
    "dipotassium",
}
_NUM_ONLY_RE = re.compile(r"^\d+(?:\.\d+)?$")


def extract_generic_ingredients(description: str | None) -> str:
    """Derive a lowercase comma-separated generic ingredient list from a drug description."""
    if not description:
        return ""
    cleaned = _BRAND_RE.sub(" ", description)
    parts = [p.strip() for p in cleaned.split("/") if p.strip()]
    ingredients: list[str] = []

    for part in parts:
        p = _PREFIX_RE.sub(" ", part)
        p = _DOSE_RE.sub(" ", p)
        p = re.sub(r"[,;()]+", " ", p)
        tokens = [t.strip().lower() for t in p.split() if t.strip()]
        kept: list[str] = []
        for tok in tokens:
            if _NUM_ONLY_RE.match(tok):
                continue
            if tok in _FORM_WORDS or tok in _SALT_WORDS:
                continue
            kept.append(tok)
        ing = " ".join(kept).strip()
        if ing and ing not in ingredients:
            ingredients.append(ing)

    return ", ".join(ingredients)


def _get_col_map(conn: duckdb.DuckDBPyConnection, table: str) -> dict[str, str]:
    rows = conn.execute(f"DESCRIBE {table}").fetchall()
    return {r[0].upper(): r[0] for r in rows}


def _ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _col_or_null(col_map: dict[str, str], *candidates: str) -> str:
    for cand in candidates:
        if cand.upper() in col_map:
            return _ident(col_map[cand.upper()])
    return "NULL"


def _sql_str(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _orig_cols(conn: duckdb.DuckDBPyConnection, table: str) -> list[str]:
    rows = conn.execute(f"DESCRIBE {table}").fetchall()
    return [r[0] for r in rows if r[0].lower() not in {"source_file", "row_num"}]


def _log_rule(conn: duckdb.DuckDBPyConnection, file: str, rule: str, count: int) -> None:
    if count > 0:
        conn.execute(
            "INSERT INTO transformation_log VALUES (?, ?, ?)",
            [file, rule, count],
        )


def _dedup_bronze(
    conn: duckdb.DuckDBPyConnection,
    bronze_table: str,
    dedup_table: str,
    filename: str,
) -> int:
    orig_cols = _orig_cols(conn, bronze_table)
    partition_expr = ", ".join(f"COALESCE({_ident(c)}, '<__NULL__>')" for c in orig_cols)

    conn.execute(f"DROP TABLE IF EXISTS {dedup_table}")
    conn.execute(
        f"""
        CREATE TABLE {dedup_table} AS
        SELECT * EXCLUDE (_rn)
        FROM (
            SELECT
                *,
                ROW_NUMBER() OVER (PARTITION BY {partition_expr} ORDER BY row_num ASC) AS _rn
            FROM {bronze_table}
        )
        WHERE _rn = 1
        """
    )

    total = conn.execute(f"SELECT COUNT(*) FROM {bronze_table}").fetchone()[0]
    kept = conn.execute(f"SELECT COUNT(*) FROM {dedup_table}").fetchone()[0]
    dups = total - kept

    # Per-row removal audit: record every exact-duplicate row removed, with safe metadata only.
    conn.execute(
        f"""
        INSERT INTO audit_removed_rows (source_file, row_num, reason, safe_detail)
        SELECT ?, b.row_num, 'exact_duplicate', 'duplicate_of_earlier_row'
        FROM {bronze_table} b
        LEFT JOIN {dedup_table} d ON b.row_num = d.row_num
        WHERE d.row_num IS NULL
        """,
        [filename],
    )
    _log_rule(conn, filename, "exact_duplicate_removed", dups)
    return dups


def _date_expr(col_sql: str) -> str:
    """Parse first 10 chars strictly as YYYY-MM-DD with no timezone conversion."""
    return f"""
        CASE
            WHEN {col_sql} IS NULL OR TRIM({col_sql}) = '' THEN NULL
            WHEN REGEXP_MATCHES(LEFT(TRIM({col_sql}), 10), '^\\d{{4}}-\\d{{2}}-\\d{{2}}$')
                THEN TRY_CAST(LEFT(TRIM({col_sql}), 10) AS DATE)
            ELSE NULL
        END
    """


def _is_nonblank(col_sql: str) -> str:
    return f"({col_sql} IS NOT NULL AND TRIM({col_sql}) <> '')"


def _normalize_patients(conn: duckdb.DuckDBPyConnection, ref_date: str) -> int:
    filename = "patients.csv"
    dups = _dedup_bronze(conn, "bronze_patients", "_dedup_patients", filename)
    col_map = _get_col_map(conn, "_dedup_patients")

    id_col = _ident(col_map["ID"])
    bdate_col = _ident(col_map["BIRTHDATE"])
    ddate_col = _col_or_null(col_map, "DEATHDATE")

    conn.execute("DROP TABLE IF EXISTS _pat_classified")
    conn.execute(
        f"""
        CREATE TABLE _pat_classified AS
        WITH parsed AS (
            SELECT
                *,
                TRIM({id_col}) AS _pid,
                {_date_expr(bdate_col)} AS _birthdate,
                {_date_expr(ddate_col)} AS _deathdate,
                {_is_nonblank(bdate_col)} AS _has_bdate
            FROM _dedup_patients
        ),
        id_counts AS (
            SELECT _pid, COUNT(*) AS _id_cnt
            FROM parsed
            WHERE _pid IS NOT NULL AND _pid <> ''
            GROUP BY _pid
        )
        SELECT
            p.*,
            COALESCE(c._id_cnt, 0) AS _id_cnt,
            CASE
                WHEN p._pid IS NULL OR p._pid = '' THEN 'blank_patient_id'
                WHEN COALESCE(c._id_cnt, 0) > 1 THEN 'conflicting_duplicate_patient_id'
                WHEN NOT p._has_bdate OR p._birthdate IS NULL THEN 'invalid_birthdate'
                WHEN p._birthdate > DATE '{ref_date}' THEN 'future_birthdate'
                ELSE NULL
            END AS _reject_reason
        FROM parsed p
        LEFT JOIN id_counts c ON p._pid = c._pid
        """
    )

    conn.execute(
        f"""
        INSERT INTO audit_rejected_rows (source_file, row_num, reason, safe_detail)
        SELECT
            {_sql_str(filename)},
            row_num,
            _reject_reason,
            CASE
                WHEN _reject_reason IN ('invalid_birthdate', 'future_birthdate') THEN 'BIRTHDATE'
                ELSE 'ID'
            END
        FROM _pat_classified
        WHERE _reject_reason IS NOT NULL
        """
    )

    for reason, cnt in conn.execute(
        "SELECT _reject_reason, COUNT(*) FROM _pat_classified WHERE _reject_reason IS NOT NULL GROUP BY _reject_reason"
    ).fetchall():
        _log_rule(conn, filename, f"rejected_{reason}", cnt)

    conn.execute("DROP TABLE IF EXISTS silver_patients")
    conn.execute(
        f"""
        CREATE TABLE silver_patients AS
        SELECT
            _pid AS id,
            _birthdate AS birthdate,
            CASE
                WHEN _deathdate IS NOT NULL
                     AND _deathdate >= _birthdate
                     AND _deathdate <= DATE '{ref_date}'
                THEN _deathdate
                ELSE NULL
            END AS deathdate,
            source_file,
            row_num
        FROM _pat_classified
        WHERE _reject_reason IS NULL
        """
    )

    conn.execute("DROP TABLE IF EXISTS _pat_classified")
    conn.execute("DROP TABLE IF EXISTS _dedup_patients")
    return dups


def _normalize_conditions(conn: duckdb.DuckDBPyConnection, ref_date: str) -> int:
    filename = "conditions.csv"
    dups = _dedup_bronze(conn, "bronze_conditions", "_dedup_conditions", filename)
    col_map = _get_col_map(conn, "_dedup_conditions")

    pat_col = _ident(col_map["PATIENT"])
    code_col = _ident(col_map["CODE"])
    desc_col = _col_or_null(col_map, "DESCRIPTION")
    start_col = _ident(col_map["START"])
    stop_col = _col_or_null(col_map, "STOP")

    conn.execute("DROP TABLE IF EXISTS _cond_classified")
    conn.execute(
        f"""
        CREATE TABLE _cond_classified AS
        SELECT
            c.source_file,
            c.row_num,
            TRIM({pat_col}) AS _pid,
            TRIM({code_col}) AS _code,
            TRIM(COALESCE({desc_col}, '')) AS _desc,
            {_date_expr(start_col)} AS _start,
            {_date_expr(stop_col)} AS _stop_parsed,
            {_is_nonblank(stop_col)} AS _has_stop,
            p.id AS _known_pid,
            p.birthdate AS _birthdate,
            CASE
                WHEN TRIM(COALESCE({pat_col}, '')) = '' THEN 'blank_patient_id'
                WHEN p.id IS NULL THEN 'unknown_patient'
                WHEN {_date_expr(start_col)} IS NULL THEN 'invalid_date'
                WHEN {_date_expr(start_col)} > DATE '{ref_date}' THEN 'future_date'
                WHEN {_date_expr(start_col)} < p.birthdate THEN 'date_before_birth'
                ELSE NULL
            END AS _reject_reason
        FROM _dedup_conditions c
        LEFT JOIN silver_patients p ON TRIM({pat_col}) = p.id
        """
    )

    conn.execute(
        f"""
        INSERT INTO audit_rejected_rows (source_file, row_num, reason, safe_detail)
        SELECT
            {_sql_str(filename)},
            row_num,
            _reject_reason,
            CASE
                WHEN _reject_reason IN ('invalid_date', 'future_date', 'date_before_birth') THEN 'START'
                ELSE COALESCE(NULLIF(_code, ''), 'PATIENT')
            END
        FROM _cond_classified
        WHERE _reject_reason IS NOT NULL
        """
    )

    for reason, cnt in conn.execute(
        "SELECT _reject_reason, COUNT(*) FROM _cond_classified WHERE _reject_reason IS NOT NULL GROUP BY _reject_reason"
    ).fetchall():
        _log_rule(conn, filename, f"rejected_{reason}", cnt)

    bad_stop_cnt = conn.execute(
        f"""
        SELECT COUNT(*)
        FROM _cond_classified
        WHERE _reject_reason IS NULL
          AND _has_stop
          AND (_stop_parsed IS NULL OR _stop_parsed > DATE '{ref_date}' OR _stop_parsed < _start)
        """
    ).fetchone()[0]
    _log_rule(conn, filename, "invalid_stop_cleared_to_null", bad_stop_cnt)

    conn.execute("DROP TABLE IF EXISTS silver_conditions")
    conn.execute(
        f"""
        CREATE TABLE silver_conditions AS
        SELECT
            _pid AS patient_id,
            _code AS code,
            _desc AS description,
            _start AS start_date,
            CASE
                WHEN _has_stop AND _stop_parsed IS NOT NULL AND _stop_parsed <= DATE '{ref_date}' AND _stop_parsed >= _start
                THEN _stop_parsed
                ELSE NULL
            END AS stop_date,
            source_file,
            row_num
        FROM _cond_classified
        WHERE _reject_reason IS NULL
        """
    )

    conn.execute("DROP TABLE IF EXISTS _cond_classified")
    conn.execute("DROP TABLE IF EXISTS _dedup_conditions")
    return dups


def _normalize_medications(conn: duckdb.DuckDBPyConnection, ref_date: str) -> int:
    filename = "medications.csv"
    dups = _dedup_bronze(conn, "bronze_medications", "_dedup_medications", filename)
    col_map = _get_col_map(conn, "_dedup_medications")

    pat_col = _ident(col_map["PATIENT"])
    code_col = _ident(col_map["CODE"])
    desc_col = _ident(col_map["DESCRIPTION"])
    start_col = _ident(col_map["START"])
    stop_col = _col_or_null(col_map, "STOP")

    # Build a small lookup table of distinct medication descriptions -> generic ingredients
    distinct_descs = conn.execute(
        f"SELECT DISTINCT COALESCE({desc_col}, '') FROM _dedup_medications"
    ).fetchall()
    conn.execute("DROP TABLE IF EXISTS _med_generic_map")
    conn.execute(
        "CREATE TABLE _med_generic_map (raw_desc VARCHAR PRIMARY KEY, generic_ingredients VARCHAR)"
    )
    map_rows = [(d[0], extract_generic_ingredients(d[0])) for d in distinct_descs]
    if map_rows:
        conn.executemany(
            "INSERT INTO _med_generic_map VALUES (?, ?)",
            map_rows,
        )

    conn.execute("DROP TABLE IF EXISTS _med_classified")
    conn.execute(
        f"""
        CREATE TABLE _med_classified AS
        SELECT
            m.source_file,
            m.row_num,
            TRIM({pat_col}) AS _pid,
            TRIM({code_col}) AS _code,
            TRIM(COALESCE({desc_col}, '')) AS _desc,
            g.generic_ingredients AS _ingredients,
            {_date_expr(start_col)} AS _start,
            {_date_expr(stop_col)} AS _stop_parsed,
            {_is_nonblank(stop_col)} AS _has_stop,
            CASE
                WHEN TRIM(COALESCE({pat_col}, '')) = '' THEN 'blank_patient_id'
                WHEN p.id IS NULL THEN 'unknown_patient'
                WHEN {_date_expr(start_col)} IS NULL THEN 'invalid_date'
                WHEN {_date_expr(start_col)} > DATE '{ref_date}' THEN 'future_date'
                WHEN {_date_expr(start_col)} < p.birthdate THEN 'date_before_birth'
                ELSE NULL
            END AS _reject_reason
        FROM _dedup_medications m
        LEFT JOIN silver_patients p ON TRIM({pat_col}) = p.id
        LEFT JOIN _med_generic_map g ON COALESCE({desc_col}, '') = g.raw_desc
        """
    )

    conn.execute(
        f"""
        INSERT INTO audit_rejected_rows (source_file, row_num, reason, safe_detail)
        SELECT
            {_sql_str(filename)},
            row_num,
            _reject_reason,
            CASE
                WHEN _reject_reason IN ('invalid_date', 'future_date', 'date_before_birth') THEN 'START'
                ELSE COALESCE(NULLIF(_code, ''), 'PATIENT')
            END
        FROM _med_classified
        WHERE _reject_reason IS NOT NULL
        """
    )

    for reason, cnt in conn.execute(
        "SELECT _reject_reason, COUNT(*) FROM _med_classified WHERE _reject_reason IS NOT NULL GROUP BY _reject_reason"
    ).fetchall():
        _log_rule(conn, filename, f"rejected_{reason}", cnt)

    bad_stop_cnt = conn.execute(
        f"""
        SELECT COUNT(*)
        FROM _med_classified
        WHERE _reject_reason IS NULL
          AND _has_stop
          AND (_stop_parsed IS NULL OR _stop_parsed > DATE '{ref_date}' OR _stop_parsed < _start)
        """
    ).fetchone()[0]
    _log_rule(conn, filename, "invalid_stop_cleared_to_null", bad_stop_cnt)

    unparsed_cnt = conn.execute(
        """
        SELECT COUNT(*)
        FROM _med_classified
        WHERE _reject_reason IS NULL AND (_ingredients IS NULL OR TRIM(_ingredients) = '')
        """
    ).fetchone()[0]
    _log_rule(conn, filename, "unparsed_medication_description", unparsed_cnt)

    conn.execute("DROP TABLE IF EXISTS silver_medications")
    conn.execute(
        f"""
        CREATE TABLE silver_medications AS
        SELECT
            _pid AS patient_id,
            _code AS code,
            _desc AS description,
            COALESCE(_ingredients, '') AS generic_ingredients,
            _start AS start_date,
            CASE
                WHEN _has_stop AND _stop_parsed IS NOT NULL AND _stop_parsed <= DATE '{ref_date}' AND _stop_parsed >= _start
                THEN _stop_parsed
                ELSE NULL
            END AS stop_date,
            source_file,
            row_num
        FROM _med_classified
        WHERE _reject_reason IS NULL
        """
    )

    conn.execute("DROP TABLE IF EXISTS _med_classified")
    conn.execute("DROP TABLE IF EXISTS _med_generic_map")
    conn.execute("DROP TABLE IF EXISTS _dedup_medications")
    return dups


def _canonicalize_unit_str(raw_unit: str) -> str:
    u = raw_unit.strip()
    if not u:
        return ""
    return UNIT_SYNONYMS.get(u.lower(), u)


def _normalize_observations(conn: duckdb.DuckDBPyConnection, ref_date: str) -> tuple[int, int]:
    filename = "observations.csv"
    dups = _dedup_bronze(conn, "bronze_observations", "_dedup_observations", filename)
    col_map = _get_col_map(conn, "_dedup_observations")

    pat_col = _ident(col_map["PATIENT"])
    code_col = _ident(col_map["CODE"])
    desc_col = _col_or_null(col_map, "DESCRIPTION")
    date_col = _ident(col_map["DATE"])
    val_col = _ident(col_map["VALUE"])
    unit_col = _ident(col_map["UNITS"] if "UNITS" in col_map else col_map["UNIT"])

    # Stage 1: FK, date, and value-type classification
    conn.execute("DROP TABLE IF EXISTS _obs_stage")
    conn.execute(
        f"""
        CREATE TABLE _obs_stage AS
        WITH base AS (
            SELECT
                o.source_file,
                o.row_num,
                TRIM({pat_col}) AS _pid,
                TRIM({code_col}) AS _code,
                TRIM(COALESCE({desc_col}, '')) AS _desc,
                {_date_expr(date_col)} AS _obs_date,
                TRIM(COALESCE({val_col}, '')) AS _raw_val,
                TRY_CAST(TRIM(COALESCE({val_col}, '')) AS DOUBLE) AS _num_val,
                TRIM(COALESCE({unit_col}, '')) AS _raw_unit,
                p.id AS _known_pid,
                p.birthdate AS _birthdate
            FROM _dedup_observations o
            LEFT JOIN silver_patients p ON TRIM({pat_col}) = p.id
        )
        SELECT
            source_file,
            row_num,
            _pid,
            _code,
            _desc,
            _obs_date,
            _raw_val,
            _num_val,
            _raw_unit,
            CASE
                WHEN _pid = '' OR _pid IS NULL THEN 'blank_patient_id'
                WHEN _known_pid IS NULL THEN 'unknown_patient'
                WHEN _obs_date IS NULL THEN 'invalid_date'
                WHEN _obs_date > DATE '{ref_date}' THEN 'future_date'
                WHEN _obs_date < _birthdate THEN 'date_before_birth'
                WHEN _raw_val = '' THEN 'blank_value'
                ELSE NULL
            END AS _base_reject
        FROM base
        """
    )

    # Build unit conversion + canonical-unit mapping for numeric rows
    unit_pairs = conn.execute(
        """
        SELECT _code, _raw_unit, COUNT(*) AS cnt
        FROM _obs_stage
        WHERE _base_reject IS NULL AND _num_val IS NOT NULL
        GROUP BY _code, _raw_unit
        """
    ).fetchall()

    # Determine canonical unit per code
    code_unit_counts: dict[str, dict[str, int]] = {}
    pair_info: dict[tuple[str, str], tuple[str, float, float, bool]] = {}

    for code, raw_unit, cnt in unit_pairs:
        raw_lower = raw_unit.strip().lower()
        conv = UNIT_CONVERSIONS.get((code, raw_lower))
        if conv is not None:
            norm_unit, scale, offset = conv
            converted = not (scale == 1.0 and offset == 0.0)
        else:
            norm_unit = _canonicalize_unit_str(raw_unit)
            scale, offset, converted = 1.0, 0.0, False

        pair_info[(code, raw_unit)] = (norm_unit, scale, offset, converted)
        if norm_unit:
            code_unit_counts.setdefault(code, {})
            code_unit_counts[code][norm_unit] = code_unit_counts[code].get(norm_unit, 0) + cnt

    canonical_by_code: dict[str, str] = {}
    for code, counts in code_unit_counts.items():
        if code in CANONICAL_UNITS_OVERRIDE:
            canonical_by_code[code] = CANONICAL_UNITS_OVERRIDE[code]
        else:
            canonical_by_code[code] = max(counts.items(), key=lambda kv: kv[1])[0]
    for code, unit in CANONICAL_UNITS_OVERRIDE.items():
        canonical_by_code[code] = unit

    conn.execute("DROP TABLE IF EXISTS _obs_unit_map")
    conn.execute(
        """
        CREATE TABLE _obs_unit_map (
            code VARCHAR,
            raw_unit VARCHAR,
            canon_unit VARCHAR,
            scale DOUBLE,
            conv_offset DOUBLE,
            is_converted BOOLEAN,
            is_valid BOOLEAN,
            PRIMARY KEY (code, raw_unit)
        )
        """
    )

    map_rows = []
    for (code, raw_unit), (norm_unit, scale, offset, converted) in pair_info.items():
        expected = canonical_by_code.get(code, "")
        is_valid = (expected == "" and norm_unit == "") or (norm_unit == expected)
        map_rows.append((code, raw_unit, expected, scale, offset, converted, is_valid))

    if map_rows:
        conn.executemany(
            "INSERT INTO _obs_unit_map VALUES (?, ?, ?, ?, ?, ?, ?)",
            map_rows,
        )

    # Record base rejections
    conn.execute(
        f"""
        INSERT INTO audit_rejected_rows (source_file, row_num, reason, safe_detail)
        SELECT
            {_sql_str(filename)},
            row_num,
            _base_reject,
            CASE
                WHEN _base_reject IN ('invalid_date', 'future_date', 'date_before_birth') THEN 'DATE'
                WHEN _base_reject = 'blank_value' THEN COALESCE(NULLIF(_code, ''), 'VALUE')
                ELSE COALESCE(NULLIF(_code, ''), 'PATIENT')
            END
        FROM _obs_stage
        WHERE _base_reject IS NOT NULL
        """
    )
    for reason, cnt in conn.execute(
        "SELECT _base_reject, COUNT(*) FROM _obs_stage WHERE _base_reject IS NOT NULL GROUP BY _base_reject"
    ).fetchall():
        _log_rule(conn, filename, f"rejected_{reason}", cnt)

    # Record non-numeric text observations (excluded from numeric Gold table, NOT errors)
    excluded_text = conn.execute(
        "SELECT COUNT(*) FROM _obs_stage WHERE _base_reject IS NULL AND _num_val IS NULL"
    ).fetchone()[0]
    # Per-row removal audit for non-numeric text observations (safe detail = lab code only).
    conn.execute(
        """
        INSERT INTO audit_removed_rows (source_file, row_num, reason, safe_detail)
        SELECT ?, row_num, 'excluded_non_numeric_text',
               COALESCE(NULLIF(_code, ''), '<BLANK_CODE>')
        FROM _obs_stage
        WHERE _base_reject IS NULL AND _num_val IS NULL
        """,
        [filename],
    )
    _log_rule(conn, filename, "excluded_non_numeric_text_observation", excluded_text)

    # Record invalid-unit numeric observations
    conn.execute(
        f"""
        INSERT INTO audit_rejected_rows (source_file, row_num, reason, safe_detail)
        SELECT
            {_sql_str(filename)},
            o.row_num,
            'invalid_unit',
            o._code || ':' || COALESCE(NULLIF(o._raw_unit, ''), '<BLANK>')
        FROM _obs_stage o
        JOIN _obs_unit_map u ON o._code = u.code AND o._raw_unit = u.raw_unit
        WHERE o._base_reject IS NULL AND o._num_val IS NOT NULL AND NOT u.is_valid
        """
    )
    invalid_unit_cnt = conn.execute(
        """
        SELECT COUNT(*)
        FROM _obs_stage o
        JOIN _obs_unit_map u ON o._code = u.code AND o._raw_unit = u.raw_unit
        WHERE o._base_reject IS NULL AND o._num_val IS NOT NULL AND NOT u.is_valid
        """
    ).fetchone()[0]
    _log_rule(conn, filename, "rejected_invalid_unit", invalid_unit_cnt)

    converted_cnt = conn.execute(
        """
        SELECT COUNT(*)
        FROM _obs_stage o
        JOIN _obs_unit_map u ON o._code = u.code AND o._raw_unit = u.raw_unit
        WHERE o._base_reject IS NULL AND o._num_val IS NOT NULL AND u.is_valid AND u.is_converted
        """
    ).fetchone()[0]
    _log_rule(conn, filename, "unit_converted_to_canonical", converted_cnt)

    conn.execute("DROP TABLE IF EXISTS silver_observations")
    conn.execute(
        """
        CREATE TABLE silver_observations AS
        SELECT
            o._pid AS patient_id,
            o._code AS code,
            o._desc AS description,
            o._obs_date AS obs_date,
            (o._num_val * u.scale + u.conv_offset) AS value,
            u.canon_unit AS unit,
            o.source_file,
            o.row_num
        FROM _obs_stage o
        JOIN _obs_unit_map u ON o._code = u.code AND o._raw_unit = u.raw_unit
        WHERE o._base_reject IS NULL AND o._num_val IS NOT NULL AND u.is_valid
        """
    )

    conn.execute("DROP TABLE IF EXISTS _obs_stage")
    conn.execute("DROP TABLE IF EXISTS _obs_unit_map")
    conn.execute("DROP TABLE IF EXISTS _dedup_observations")
    return dups, excluded_text


def normalize_silver(
    conn: duckdb.DuckDBPyConnection,
    reference_date: date | None = None,
) -> dict[str, dict[str, int]]:
    """Build silver_* tables, log all rules, and enforce strict row accounting."""
    ref_str = (reference_date or date.today()).isoformat()

    pat_dups = _normalize_patients(conn, ref_str)
    cond_dups = _normalize_conditions(conn, ref_str)
    med_dups = _normalize_medications(conn, ref_str)
    obs_dups, obs_text = _normalize_observations(conn, ref_str)

    accounting_specs = [
        ("patients.csv", "silver_patients", pat_dups, 0),
        ("conditions.csv", "silver_conditions", cond_dups, 0),
        ("medications.csv", "silver_medications", med_dups, 0),
        ("observations.csv", "silver_observations", obs_dups, obs_text),
    ]

    conn.execute("DROP TABLE IF EXISTS file_accounting")
    conn.execute(
        """
        CREATE TABLE file_accounting (
            source_file VARCHAR PRIMARY KEY,
            source_rows BIGINT,
            silver_rows BIGINT,
            rejected_rows BIGINT,
            duplicate_rows BIGINT,
            excluded_text_rows BIGINT,
            balanced BOOLEAN
        )
        """
    )

    summary: dict[str, dict[str, int]] = {}
    for filename, silver_table, dups, excl_text in accounting_specs:
        source_rows = conn.execute(
            "SELECT source_rows FROM source_file_counts WHERE source_file = ?",
            [filename],
        ).fetchone()[0]
        silver_rows = conn.execute(f"SELECT COUNT(*) FROM {silver_table}").fetchone()[0]
        rejected_rows = conn.execute(
            "SELECT COUNT(*) FROM audit_rejected_rows WHERE source_file = ?",
            [filename],
        ).fetchone()[0]

        balanced = source_rows == (silver_rows + rejected_rows + dups + excl_text)
        conn.execute(
            "INSERT INTO file_accounting VALUES (?, ?, ?, ?, ?, ?, ?)",
            [filename, source_rows, silver_rows, rejected_rows, dups, excl_text, balanced],
        )

        summary[filename] = {
            "source_rows": source_rows,
            "silver_rows": silver_rows,
            "rejected_rows": rejected_rows,
            "duplicate_rows": dups,
            "excluded_text_rows": excl_text,
            "balanced": balanced,
        }

        if not balanced:
            raise RuntimeError(
                f"Row accounting mismatch for {filename}: "
                f"source={source_rows} != silver({silver_rows}) + rejected({rejected_rows}) "
                f"+ duplicates({dups}) + excluded_text({excl_text})"
            )

    return summary
