# HR Workforce Analytics BI Agent

A BI solution for non-technical HR managers, built on a PostgreSQL star-schema data
warehouse (hosted on Supabase) with Apache Superset dashboards and a Claude Code agent
that answers ad-hoc workforce questions in natural language.

The agent reads `CLAUDE.md` — an analyst persona encoding the schema, the business
definitions (attrition, tenure, active headcount), and SQL/visualization rules — and
reaches the warehouse and Superset through MCP servers configured in `.mcp.json`.

## Project Structure

- `HRDataset_v14.csv` — source dataset, 311 employees (one row per employee).
- `etl_process.py` — ETL script (extract, clean, load into the star schema).
- `CLAUDE.md` — agent instructions: schema, business rules, output format.
- `.mcp.json` — MCP server config (`postgres` for the warehouse, `superset` for charts).
- `.env` — database credentials (not committed; see `.env.example`).
- `BI_PROJECT_LOG.md` — build log: design decisions, issues hit, and how they were resolved.
- `requirements.txt` — Python dependencies.

## Star Schema Design

A star schema with a **point-in-time snapshot fact** at employee grain:

- **Fact table**: `fact_employment` (311 rows — 207 active, 104 terminated).
  Measures: `salary`, `engagement_survey`, `emp_satisfaction`, `special_projects_count`,
  `days_late_last30`, `absences`, plus derived `age_at_hire`, `tenure_days`, `is_terminated`.
- **Dimensions**: `dim_employee`, `dim_department`, `dim_position`, `dim_manager`
  (nullable), `dim_performance`, `dim_employment_status`, `dim_recruitment_source`,
  `dim_term_reason` (NULL while active), and `dim_date` — role-played three times as
  `hire_date_key`, `termination_date_key`, and `last_review_date_key`.

Two properties drive most of the query rules in `CLAUDE.md`:

- **All fact measures are semi-additive.** They describe a snapshot, not a flow, so they
  are aggregated with `AVG()`/`COUNT()` — never `SUM()`.
- **`tenure_days` is frozen at ETL time.** It is correct for terminated employees but
  stale for active ones, so live tenure is computed from the date dimension instead:
  `(COALESCE(td.full_date, CURRENT_DATE) - hd.full_date) / 365.25`.

## Prerequisites

- Python 3.10+
- Access to the Supabase PostgreSQL warehouse
- Docker (for the local Superset stack)

## Setup

1. **Install dependencies**:
   ```bash
   pip install -r requirements.txt
   ```

2. **Configure environment** — copy `.env.example` to `.env` and fill in your credentials:
   ```env
   POSTGRES_HOST=your-supabase-host.pooler.supabase.com
   POSTGRES_PORT=5432
   POSTGRES_DATABASE=postgres
   POSTGRES_USER=postgres.your-project-id
   POSTGRES_PASSWORD=your-secure-password
   ```

3. **Run the ETL** (only needed to (re)populate the warehouse — the data is already loaded):
   ```bash
   python etl_process.py
   ```

## ETL Notes

The script cleans the source CSV before loading: it strips and normalises casing across
string columns, parses the mixed date formats (`M/D/YYYY`, `MM/DD/YY`), nulls out the
`N/A-StillEmployed` sentinels in termination date and reason, deduplicates on `EmpID`,
and derives `age_at_hire`, `tenure_days`, and `is_terminated`.

Two source-data quirks are handled explicitly:

- **Blank `ManagerID`** — some rows name a manager but leave the ID empty. These are
  backfilled from `ManagerName`, so a known manager isn't loaded as NULL. Employees with
  no manager at all load as NULL (`manager_key` is nullable by design).
- **Unresolved surrogates** — rows whose non-nullable dimension keys can't be resolved are
  skipped with a warning rather than loaded incomplete.

Loads are **idempotent**: dimensions use `ON CONFLICT DO NOTHING` (or `DO UPDATE` for
`dim_employee`, to refresh demographics), and the fact table upserts on a unique
`employee_key`. Rows are inserted in batches of 500 via `execute_values`.

## Dashboards

Three Superset dashboards run against the warehouse, all backed by the `hr_employee_flat`
virtual dataset (the star schema flattened to employee grain, PII excluded):

| Dashboard | Contents |
|---|---|
| **Executive Overview** | KPI row (active headcount, attrition rate, average salary, average engagement) plus headcount and attrition by department, performance distribution, and hires vs. terminations by year. |
| **Operational Deep-Dive** | Tenure by department, headcount and engagement by manager, absences and late days, salary quartiles by position, performance heatmap, and a row-level employee table (active only). |
| **Attrition / Anomaly Monitor** | Voluntary vs. involuntary attrition, terminations by quarter, attrition by recruitment source and by manager, top termination reasons, and diversity-hire comparison. |

Baseline figures, queried live: active headcount **207**, overall attrition **33.44%**
(voluntary 28.30%, involuntary 4.50%), average active salary **$70,694.03**, average
active engagement **4.12**.

## Running the Demo

1. **Start Superset** (from the `superset/` directory at the repo root):
   ```bash
   docker compose -f docker-compose-image-tag.yml up -d
   ```
   Then open <http://localhost:8088> and log in. The three dashboards are at
   `/superset/dashboard/10/` (Executive Overview), `/11/` (Operational Deep-Dive), and
   `/12/` (Attrition / Anomaly Monitor).

2. **Start the agent** — from this directory, so that `CLAUDE.md` and `.mcp.json` are
   picked up:
   ```bash
   cd bi-agent
   claude
   ```
   Then ask a workforce question in plain English, for example:
   - *"What's the attrition rate by recruitment source, and which source has the best retention?"*
   - *"Compare average tenure between diversity job fair hires and everyone else."*

   The agent verifies the schema against `information_schema` before its first query, runs
   real SQL, and answers with the query plus a plain-English summary for a non-technical
   reader.

## Known Caveats

- `fact_employment` is a **snapshot, not a periodic fact**, so "attrition over time" is
  approximated by termination-event counts rather than a true rolling rate.
- **Small-sample groups** to flag if cited: Executive Office (n=1), Software Engineering
  and Admin Offices (n=10 each), Diversity Job Fair hires (n=29), Website (n=13),
  On-Line Web Application (n=1).
- **Known data-quality issue**: `fact_employment.is_terminated` disagrees with
  `dim_employment_status.is_terminated` on 2 of 311 rows. Flagged, not corrected — the
  project is read-only by default and data isn't modified without confirmation.
- Involuntary attrition matches `'Terminated For Cause'` — **capital F**. The lowercase
  form matches no rows and silently returns 0.00%.

See `BI_PROJECT_LOG.md` for the full build history, including the Superset rebuild after
metadata loss and the issues resolved along the way.
