"""
ETL: HRDataset_v14.csv  →  Supabase HR Star Schema
Deps: pandas, psycopg2-binary, python-dotenv
"""

import os
from datetime import date, datetime

import pandas as pd
import psycopg2
from psycopg2.extras import execute_values
from dotenv import load_dotenv

load_dotenv()

DSN = dict(
    host=os.environ["POSTGRES_HOST"],
    port=int(os.environ["POSTGRES_PORT"]),
    dbname=os.environ["POSTGRES_DATABASE"],
    user=os.environ["POSTGRES_USER"],
    password=os.environ["POSTGRES_PASSWORD"],
)

CSV_PATH = "HRDataset_v14.csv"
TODAY = date.today()
BATCH = 500          # rows per execute_values call

# ── Helpers ──────────────────────────────────────────────────────────────────

def parse_date(val) -> date | None:
    """Handles M/D/YYYY, MM/DD/YYYY, MM/DD/YY; returns None for blanks."""
    if pd.isna(val) or not str(val).strip():
        return None
    for fmt in ("%m/%d/%Y", "%m/%d/%y", "%#m/%#d/%Y"):   # %# = no-pad on Windows
        try:
            return datetime.strptime(str(val).strip(), fmt).date()
        except ValueError:
            pass
    try:
        return pd.to_datetime(val, dayfirst=False).date()
    except Exception:
        return None


def date_key(d: date | None) -> int | None:
    return int(d.strftime("%Y%m%d")) if d else None


def age_years(dob: date | None, ref: date | None) -> int | None:
    if not dob or not ref:
        return None
    y = ref.year - dob.year - ((ref.month, ref.day) < (dob.month, dob.day))
    return y if y >= 0 else None


def na_str(val) -> str | None:
    """Return None for NaN/None, otherwise stripped string."""
    return None if pd.isna(val) else str(val).strip() or None


def na_int(val) -> int | None:
    """Return None for NaN/None, otherwise int."""
    return None if pd.isna(val) else int(val)


# ── Setup: add computed columns + unique constraint ───────────────────────────

def setup(conn):
    cur = conn.cursor()
    # Add derived measure columns if they don't already exist
    cur.execute("""
        ALTER TABLE fact_employment
            ADD COLUMN IF NOT EXISTS age_at_hire   SMALLINT,
            ADD COLUMN IF NOT EXISTS tenure_days   INT,
            ADD COLUMN IF NOT EXISTS is_terminated BOOLEAN
    """)
    # Unique on employee_key so ON CONFLICT works for idempotent re-runs
    cur.execute("""
        DO $$ BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname = 'fact_employment_employee_key_key'
                  AND conrelid = 'fact_employment'::regclass
            ) THEN
                ALTER TABLE fact_employment
                    ADD CONSTRAINT fact_employment_employee_key_key
                    UNIQUE (employee_key);
            END IF;
        END $$
    """)
    conn.commit()
    cur.close()
    print("  setup: columns + unique constraint OK")


# ── Clean & enrich CSV ────────────────────────────────────────────────────────

def load_csv() -> pd.DataFrame:
    df = pd.read_csv(CSV_PATH)
    print(f"  {len(df)} rows read from {CSV_PATH}")

    # 1. Strip all string columns
    str_cols = df.select_dtypes("object").columns
    df[str_cols] = df[str_cols].apply(lambda c: c.str.strip())

    # 2. Normalise casing
    df["Employee_Name"]     = df["Employee_Name"].str.title()
    df["ManagerName"]       = df["ManagerName"].str.title()
    df["Sex"]               = df["Sex"].str.upper().str[:1]
    df["MaritalDesc"]       = df["MaritalDesc"].str.title()
    df["CitizenDesc"]       = df["CitizenDesc"].str.title()
    df["RaceDesc"]          = df["RaceDesc"].str.title()
    df["PerformanceScore"]  = df["PerformanceScore"].str.title()
    df["EmploymentStatus"]  = df["EmploymentStatus"].str.title()
    df["RecruitmentSource"] = df["RecruitmentSource"].str.title()
    df["Department"]        = df["Department"].str.strip()
    df["Position"]          = df["Position"].str.strip()

    # 3. Backfill blank ManagerID from ManagerName. Some source rows name a
    #    manager but leave the ID empty; without this they load as NULL even
    #    though the manager is known. Only blanks are filled, so the arbitrary
    #    pick for names sharing several IDs (Brandon R. Leblanc, Michael
    #    Albert) never applies — the affected rows are all Webster Butler.
    name_to_id = (df.dropna(subset=["ManagerID"])
                    .drop_duplicates("ManagerName")
                    .set_index("ManagerName")["ManagerID"])
    mapped = df["ManagerName"].map(name_to_id)
    backfilled = df["ManagerID"].isna() & mapped.notna()
    df["ManagerID"] = df["ManagerID"].fillna(mapped)
    if backfilled.any():
        print(f"  backfilled ManagerID from ManagerName: {backfilled.sum()} rows")
    still_blank = df["ManagerID"].isna().sum()
    if still_blank:
        print(f"  NOTE: {still_blank} rows still have no manager — loading as NULL")

    # 4. Null-out "still employed" sentinels
    na_sentinels = ["N/A-StillEmployed", "N/A-Stillemployed", ""]
    df["DateofTermination"] = df["DateofTermination"].replace(na_sentinels, pd.NA)
    df["TermReason"]        = df["TermReason"].replace(na_sentinels, pd.NA)

    # 5. Parse dates into Python date objects (stored in new columns, no leading _)
    df["dob_parsed"]    = df["DOB"].apply(parse_date)
    df["hire_date"]     = df["DateofHire"].apply(parse_date)
    df["term_date"]     = df["DateofTermination"].apply(parse_date)
    df["review_date"]   = df["LastPerformanceReview_Date"].apply(parse_date)

    # 6. Derived / computed fields
    df["age_at_hire"] = df.apply(
        lambda r: age_years(r["dob_parsed"], r["hire_date"]), axis=1
    ).astype("Int64")   # nullable integer

    df["tenure_days"] = df.apply(
        lambda r: (r["term_date"] - r["hire_date"]).days if r["term_date"] and r["hire_date"]
                  else (TODAY - r["hire_date"]).days     if r["hire_date"] else None,
        axis=1
    ).astype("Int64")

    df["is_terminated"] = df["Termd"].astype(bool)

    # 7. Deduplicate employees (keep last occurrence just in case)
    dupes = df.duplicated(subset=["EmpID"]).sum()
    if dupes:
        print(f"  WARNING: {dupes} duplicate EmpID rows — keeping last")
        df = df.drop_duplicates(subset=["EmpID"], keep="last")

    return df


# ── Load dimension tables ─────────────────────────────────────────────────────

def load_dimensions(conn, df: pd.DataFrame):
    cur = conn.cursor()

    # dim_department
    rows = df[["DeptID", "Department"]].drop_duplicates("DeptID").dropna()
    execute_values(cur,
        "INSERT INTO dim_department (dept_id, department_name) VALUES %s "
        "ON CONFLICT (dept_id) DO NOTHING",
        [(int(r.DeptID), r.Department) for r in rows.itertuples()],
        page_size=BATCH)
    print(f"  dim_department       : {len(rows):>4} rows")

    # dim_manager
    rows = df[["ManagerID", "ManagerName"]].drop_duplicates("ManagerID").dropna()
    execute_values(cur,
        "INSERT INTO dim_manager (manager_id, manager_name) VALUES %s "
        "ON CONFLICT (manager_id) DO NOTHING",
        [(int(r.ManagerID), r.ManagerName) for r in rows.itertuples()],
        page_size=BATCH)
    print(f"  dim_manager          : {len(rows):>4} rows")

    # dim_performance
    rows = df[["PerfScoreID", "PerformanceScore"]].drop_duplicates("PerfScoreID").dropna()
    execute_values(cur,
        "INSERT INTO dim_performance (perf_score_id, performance_score) VALUES %s "
        "ON CONFLICT (perf_score_id) DO NOTHING",
        [(int(r.PerfScoreID), r.PerformanceScore) for r in rows.itertuples()],
        page_size=BATCH)
    print(f"  dim_performance      : {len(rows):>4} rows")

    # dim_employment_status — derive is_terminated from Termd per status_id
    rows = (df.groupby("EmpStatusID")
              .agg(employment_status=("EmploymentStatus", "first"),
                   is_terminated=("is_terminated", "first"))
              .reset_index())
    execute_values(cur,
        "INSERT INTO dim_employment_status (emp_status_id, employment_status, is_terminated) VALUES %s "
        "ON CONFLICT (emp_status_id) DO NOTHING",
        [(int(r.EmpStatusID), r.employment_status, bool(r.is_terminated))
         for r in rows.itertuples()],
        page_size=BATCH)
    print(f"  dim_employment_status: {len(rows):>4} rows")

    # dim_recruitment_source
    sources = df["RecruitmentSource"].drop_duplicates().dropna().tolist()
    execute_values(cur,
        "INSERT INTO dim_recruitment_source (recruitment_source_name) VALUES %s "
        "ON CONFLICT (recruitment_source_name) DO NOTHING",
        [(s,) for s in sources],
        page_size=BATCH)
    print(f"  dim_recruitment_source: {len(sources):>3} rows")

    # dim_term_reason
    reasons = df["TermReason"].drop_duplicates().dropna().tolist()
    execute_values(cur,
        "INSERT INTO dim_term_reason (term_reason) VALUES %s "
        "ON CONFLICT (term_reason) DO NOTHING",
        [(r,) for r in reasons],
        page_size=BATCH)
    print(f"  dim_term_reason      : {len(reasons):>4} rows")

    # dim_position
    rows = df[["PositionID", "Position"]].drop_duplicates("PositionID").dropna()
    execute_values(cur,
        "INSERT INTO dim_position (position_id, position) VALUES %s "
        "ON CONFLICT (position_id) DO NOTHING",
        [(int(r.PositionID), r.Position) for r in rows.itertuples()],
        page_size=BATCH)
    print(f"  dim_position         : {len(rows):>4} rows")

    # dim_employee  (upsert to refresh name/demographic changes on re-run)
    rows = df.drop_duplicates("EmpID")
    execute_values(cur, """
        INSERT INTO dim_employee (
            emp_id, employee_name, dob, sex,
            marital_status_id, married_id, marital_desc,
            citizen_desc, hispanic_latino, race_desc, from_diversity_job_fair
        ) VALUES %s
        ON CONFLICT (emp_id) DO UPDATE SET
            employee_name           = EXCLUDED.employee_name,
            dob                     = EXCLUDED.dob,
            sex                     = EXCLUDED.sex,
            marital_status_id       = EXCLUDED.marital_status_id,
            married_id              = EXCLUDED.married_id,
            marital_desc            = EXCLUDED.marital_desc,
            citizen_desc            = EXCLUDED.citizen_desc,
            hispanic_latino         = EXCLUDED.hispanic_latino,
            race_desc               = EXCLUDED.race_desc,
            from_diversity_job_fair = EXCLUDED.from_diversity_job_fair
    """, [
        (int(r.EmpID), r.Employee_Name, r.dob_parsed, na_str(r.Sex),
         int(r.MaritalStatusID), int(r.MarriedID), na_str(r.MaritalDesc),
         na_str(r.CitizenDesc), na_str(r.HispanicLatino), na_str(r.RaceDesc),
         bool(r.FromDiversityJobFairID))
        for r in rows.itertuples()
    ], page_size=BATCH)
    print(f"  dim_employee         : {len(rows):>4} rows")

    conn.commit()
    cur.close()


# ── Build surrogate-key lookup maps ──────────────────────────────────────────

def build_maps(conn) -> dict:
    cur = conn.cursor()
    maps = {}

    for table, sk, nk in [
        ("dim_employee",          "employee_key",           "emp_id"),
        ("dim_department",        "department_key",         "dept_id"),
        ("dim_manager",           "manager_key",            "manager_id"),
        ("dim_performance",       "performance_key",        "perf_score_id"),
        ("dim_employment_status", "emp_status_key",         "emp_status_id"),
        ("dim_position",          "position_key",           "position_id"),
    ]:
        cur.execute(f"SELECT {nk}, {sk} FROM {table}")
        maps[table] = {row[0]: row[1] for row in cur.fetchall()}

    cur.execute("SELECT recruitment_source_name, recruitment_source_key FROM dim_recruitment_source")
    maps["dim_recruitment_source"] = {r[0]: r[1] for r in cur.fetchall()}

    cur.execute("SELECT term_reason, term_reason_key FROM dim_term_reason")
    maps["dim_term_reason"] = {r[0]: r[1] for r in cur.fetchall()}

    cur.close()
    return maps


# ── Load fact table ───────────────────────────────────────────────────────────

def load_fact(conn, df: pd.DataFrame, maps: dict):
    cur = conn.cursor()
    rows = []
    skipped = 0

    for r in df.itertuples(index=False):
        emp_key    = maps["dim_employee"].get(na_int(r.EmpID))
        dept_key   = maps["dim_department"].get(na_int(r.DeptID))
        # manager_key is nullable — employees without a manager get NULL
        mgr_key    = maps["dim_manager"].get(na_int(r.ManagerID)) if not pd.isna(r.ManagerID) else None
        perf_key   = maps["dim_performance"].get(na_int(r.PerfScoreID))
        status_key = maps["dim_employment_status"].get(na_int(r.EmpStatusID))
        pos_key    = maps["dim_position"].get(na_int(r.PositionID))
        rec_key    = maps["dim_recruitment_source"].get(r.RecruitmentSource)
        term_key   = maps["dim_term_reason"].get(r.TermReason) if not pd.isna(r.TermReason) else None

        # mgr_key intentionally excluded — it's nullable
        if None in (emp_key, dept_key, perf_key, status_key, pos_key, rec_key):
            print(f"  WARN: unresolved surrogate for EmpID={r.EmpID}, skipping")
            skipped += 1
            continue

        rows.append((
            emp_key, dept_key, mgr_key, perf_key, status_key, rec_key, pos_key, term_key,
            date_key(r.hire_date),
            date_key(r.term_date),
            date_key(r.review_date),
            float(r.Salary)              if not pd.isna(r.Salary)              else None,
            float(r.EngagementSurvey)    if not pd.isna(r.EngagementSurvey)    else None,
            int(r.EmpSatisfaction)       if not pd.isna(r.EmpSatisfaction)      else None,
            int(r.SpecialProjectsCount)  if not pd.isna(r.SpecialProjectsCount) else None,
            int(r.DaysLateLast30)        if not pd.isna(r.DaysLateLast30)       else None,
            int(r.Absences)              if not pd.isna(r.Absences)             else None,
            int(r.age_at_hire)           if not pd.isna(r.age_at_hire)          else None,
            int(r.tenure_days)           if not pd.isna(r.tenure_days)          else None,
            bool(r.is_terminated),
        ))

    sql = """
        INSERT INTO fact_employment (
            employee_key, department_key, manager_key,
            performance_key, emp_status_key, recruitment_source_key,
            position_key, term_reason_key,
            hire_date_key, termination_date_key, last_review_date_key,
            salary, engagement_survey, emp_satisfaction,
            special_projects_count, days_late_last30, absences,
            age_at_hire, tenure_days, is_terminated
        ) VALUES %s
        ON CONFLICT (employee_key) DO UPDATE SET
            manager_key = EXCLUDED.manager_key
    """

    total = len(rows)
    for i in range(0, total, BATCH):
        batch = rows[i : i + BATCH]
        execute_values(cur, sql, batch, page_size=BATCH)
        print(f"  fact_employment: batch {i // BATCH + 1} — "
              f"{min(i + BATCH, total)}/{total} rows inserted")

    conn.commit()
    cur.close()
    if skipped:
        print(f"  WARNING: {skipped} rows skipped due to missing surrogates")


# ── Entrypoint ────────────────────────────────────────────────────────────────

def main():
    print("=" * 55)
    print("HR ETL -- HRDataset_v14.csv -> Supabase Star Schema")
    print("=" * 55)

    print("\n[1/4] Reading & cleaning CSV ...")
    df = load_csv()

    print("\n[2/4] Connecting to Supabase ...")
    with psycopg2.connect(**DSN) as conn:

        print("\n[3/4] Setup (computed columns + unique constraint) ...")
        setup(conn)

        print("\n[4/4] Loading dimensions ...")
        load_dimensions(conn, df)

        print("\n[5/5] Building surrogate maps & loading fact table ...")
        maps = build_maps(conn)
        load_fact(conn, df, maps)

    print("\nETL complete.")


if __name__ == "__main__":
    main()
