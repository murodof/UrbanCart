"""
UrbanCart daily sales pipeline (Week 3).

Every day at 06:00 Tashkent time, load yesterday's POS files into the warehouse, check the data
quality, publish the mart and write the daily report. Requirements: TASKS.md, T8-T10.

Tasks:   [wait_for_sales, create_tables] >> load_sales >> check_quality >> build_daily_summary >> write_report

Useful imports (Airflow 3):
    import pendulum
    from airflow.sdk import DAG, task, Variable
    from airflow.exceptions import AirflowFailException
    from airflow.providers.standard.sensors.python import PythonSensor
    from airflow.providers.postgres.hooks.postgres import PostgresHook

Your pipeline code is the `urbancart` package in include/ (it's on PYTHONPATH):
    from urbancart import files, transform, warehouse, report
"""
from __future__ import annotations

from datetime import timedelta

import pendulum
from airflow.providers.standard.sensors.python import PythonSensor
from airflow.sdk import DAG, Variable, task
from airflow.sdk.exceptions import AirflowFailException

# Only constants here: the scheduler re-parses this file every 30 seconds.
TIMEZONE = "Asia/Tashkent"
CONN_ID = "urbancart_dw"


# Helpers. They read settings and open connections, so call them only inside a task.
def _business_date(logical_date):
    """The 06:00 run of 6 December loads business day 5 December."""
    return pendulum.instance(logical_date).in_timezone(TIMEZONE).date().subtract(days=1)


def _landing_dir() -> str:
    return Variable.get("urbancart_landing_dir", default="/opt/airflow/data/landing")


def _connect():
    """A warehouse connection that is closed at the end of a `with` block."""
    from contextlib import closing

    from airflow.providers.postgres.hooks.postgres import PostgresHook

    return closing(PostgresHook(postgres_conn_id=CONN_ID).get_conn())


def _sales_ready(logical_date) -> bool:
    from urbancart import files

    min_share = float(Variable.get("urbancart_min_store_share", default="0.8"))
    return files.sales_ready(_landing_dir(), _business_date(logical_date), min_share)


with DAG(
    dag_id="urbancart_daily",
    description="Load yesterday's POS files, check them and publish the daily sales",
    schedule="0 6 * * *",                                   # in the time zone of start_date
    start_date=pendulum.datetime(2026, 12, 2, tz=TIMEZONE),
    end_date=pendulum.datetime(2026, 12, 15, 6, tz=TIMEZONE),
    catchup=True,
    max_active_runs=1,
    default_args={
        "owner": "data-team",
        "retries": 2,
        "retry_delay": timedelta(minutes=5),
    },
    tags=["urbancart"],
):
    wait_for_sales = PythonSensor(
        task_id="wait_for_sales",
        python_callable=_sales_ready,
        mode="reschedule",                                  # free the worker slot between checks
        poke_interval=timedelta(minutes=10).total_seconds(),
        timeout=timedelta(hours=3).total_seconds(),
    )

    @task
    def create_tables():
        from urbancart import warehouse

        with _connect() as conn:
            warehouse.create_tables(conn)

    @task
    def load_sales(logical_date=None) -> dict:
        from urbancart import files, transform, warehouse

        business_date = _business_date(logical_date)
        landing_dir = _landing_dir()
        expected = set(files.expected_stores(landing_dir, business_date))
        catalog = transform.load_catalog(landing_dir)
        batches = {
            store_id: transform.read_sales_file(path, business_date, catalog)
            for store_id, path in files.list_sales_files(landing_dir, business_date).items()
            if store_id in expected
        }
        with _connect() as conn:
            warehouse.load_sales(conn, business_date, batches)
        return {
            "business_date": business_date.isoformat(),
            "stores": len(batches),
            "rows_loaded": sum(len(b.rows) for b in batches.values()),
        }

    @task
    def check_quality(logical_date=None) -> None:
        from urbancart import warehouse

        business_date = _business_date(logical_date)
        max_reject_rate = float(Variable.get("urbancart_max_reject_rate", default="0.05"))
        with _connect() as conn:
            problems = warehouse.check_quality(conn, business_date, max_reject_rate)
        if problems:
            # Bad data stays bad: fail at once, without the retries of default_args.
            raise AirflowFailException(f"{business_date}: {', '.join(problems)}")

    @task
    def build_daily_summary(logical_date=None) -> None:
        from urbancart import warehouse

        with _connect() as conn:
            warehouse.build_daily_summary(conn, _business_date(logical_date))

    @task
    def write_report(logical_date=None) -> None:
        import json
        from pathlib import Path

        from urbancart import files, report

        business_date = _business_date(logical_date)
        landing_dir = _landing_dir()
        with _connect() as conn:
            content = report.build_report(
                conn,
                business_date,
                files.expected_stores(landing_dir, business_date),
                files.list_sales_files(landing_dir, business_date),
            )
        reports_dir = Path(Variable.get("urbancart_reports_dir", default="/opt/airflow/reports"))
        reports_dir.mkdir(parents=True, exist_ok=True)
        path = reports_dir / f"{business_date.isoformat()}.json"
        path.write_text(json.dumps(content, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    (
        [wait_for_sales, create_tables()]
        >> load_sales()
        >> check_quality()
        >> build_daily_summary()
        >> write_report()
    )
