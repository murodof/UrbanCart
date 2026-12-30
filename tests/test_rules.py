"""Our own tests: one per rule of DATASET.md, on small files made in tmp_path.

The database tests need URBANCART_TEST_DSN (see test_examples.py). They wipe the `urbancart` schema.
"""
import datetime as dt
import os
from decimal import Decimal as Dec

import pytest

from urbancart import files, parsing, report, transform, warehouse

DAY = dt.date(2026, 12, 5)
CATALOG = {"SKU-1": "pcs", "SKU-2": "kg"}
HEADER = "receipt_id,line_no,sold_at,sku,qty,unit_price,discount,payment"


def landing(tmp_path, names, stores=("S01,,,2025-01-01,",)):
    folder = tmp_path / "sales" / DAY.isoformat()
    folder.mkdir(parents=True)
    (tmp_path / "stores.csv").write_text("\n".join(["store_id,name,city,opened_on,closed_on", *stores]))
    for name, text in names.items():
        (folder / name).write_text(text)
    return tmp_path


def read(tmp_path, *lines, header=HEADER, name="S01.csv"):
    path = tmp_path / name
    path.write_text("\n".join([header, *lines]) + "\n", encoding="utf-8")
    return transform.read_sales_file(path, DAY, CATALOG)


def line(receipt="R1", no=1, at="2026-12-05 10:00:00", sku="SKU-1", qty="1", price="100", disc="", pay="cash"):
    return f"{receipt},{no},{at},{sku},{qty},{price},{disc},{pay}"


# ---------------------------------------------------------------- T1-T2
def test_highest_version_is_compared_as_a_number(tmp_path):
    root = landing(tmp_path, {"S03.csv": "x", "S03_v2.csv": "x", "S03_v10.csv": "x", "s05.CSV": "x"})
    found = files.list_sales_files(root, DAY)
    assert {k: p.name for k, p in found.items()} == {"S03": "S03_v10.csv", "S05": "s05.CSV"}


def test_files_that_do_not_count(tmp_path):
    root = landing(tmp_path, {"S01.csv": "x", "S01_v2.csv": "", "S02.csv": "", "S04.csv.part": "x",
                              "README.txt": "x", ".DS_Store": "x"})
    found = files.list_sales_files(root, DAY)
    assert {k: p.name for k, p in found.items()} == {"S01": "S01.csv"}
    assert files.list_sales_files(root, dt.date(2020, 1, 1)) == {}


def test_opening_and_closing_days(tmp_path):
    root = landing(tmp_path, {}, ["S03,,,2026-12-05,", "S02,,,2026-12-06,", "S01,,,2025-01-01,2026-12-05",
                                  "S04,,,2025-01-01,2026-12-06"])
    assert files.expected_stores(root, DAY) == ["S03", "S04"]


def test_ready_counts_only_expected_stores(tmp_path):
    root = landing(tmp_path, {"S01.csv": "x", "S09.csv": "x"}, ["S01,,,2025-01-01,", "S02,,,2025-01-01,"])
    assert files.sales_ready(root, DAY, 0.5) is True
    assert files.sales_ready(root, DAY, 0.51) is False
    assert files.sales_ready(root, dt.date(2020, 1, 1), 1.0) is True      # nobody is expected


# ---------------------------------------------------------------- T3
@pytest.mark.parametrize("text", ["", "yesterday", "2026-12-05", "2026-02-31 10:00:00", "2026-12-05 25:00:00",
                                  "12/05/2026 10:00:00", "31.02.2026 10:00:00"])
def test_bad_timestamps(text):
    with pytest.raises(ValueError):
        parsing.parse_sold_at(text)


def test_business_day_of_utc_timestamps():
    assert parsing.business_date_of(parsing.parse_sold_at("2026-12-05T22:59:59Z")) == DAY
    assert parsing.business_date_of(parsing.parse_sold_at("2026-12-05T23:00:00Z")) == dt.date(2026, 12, 6)
    assert parsing.parse_sold_at("2026-12-05T10:00:00+03:00").hour == 12


@pytest.mark.parametrize("text", ["", "-", "abc", " 5", "5 ", "1 000", "1,000.5", "+5", "1e3", ".5", "5.", "NaN", "٣"])
def test_bad_numbers(text):
    with pytest.raises(ValueError):
        parsing.parse_decimal(text)


def test_qty_and_discount_limits():
    assert parsing.parse_qty("-2", "pcs") == -2
    assert parsing.parse_qty("-0,246", "kg") == Dec("-0.246")
    assert parsing.parse_discount("0,15") == parsing.parse_discount("15%") == Dec("0.15")
    for bad in ("0", "0.000"):
        with pytest.raises(ValueError):
            parsing.parse_qty(bad, "kg")
    for bad in ("1", "1.5", "-0.1", "100%", "120%", "-5%", "%", "abc"):
        with pytest.raises(ValueError):
            parsing.parse_discount(bad)


# ---------------------------------------------------------------- T4
def test_first_reason_wins_and_line_numbers(tmp_path):
    b = read(tmp_path,
             line(at="", sku="NO", qty="0"),
             line(at="2026-12-05 03:59:59", sku="NO"),
             line(sku="NO", qty="0"),
             line(qty="1.5", price="0"),
             line(price="0", disc="2"),
             line(disc="2"),
             line())
    assert b.rejects == [(2, "BAD_TIMESTAMP"), (3, "WRONG_DATE"), (4, "UNKNOWN_SKU"), (5, "BAD_QTY"),
                         (6, "BAD_PRICE"), (7, "BAD_DISCOUNT")]
    assert (b.rows_read, len(b.rows), b.duplicates) == (7, 1, 0)


def test_duplicates_are_searched_among_valid_rows(tmp_path):
    b = read(tmp_path, line(qty="0"), line(qty="2"), line(qty="3"), line(no=2))
    assert [(r["line_no"], r["qty"]) for r in b.rows] == [(1, 2), (2, 1)]
    assert (b.duplicates, b.rejects) == (1, [(2, "BAD_QTY")])


def test_values_and_rounding(tmp_path):
    b = read(tmp_path, line(sku=" sku -1 ", qty="3", price="0.33", disc="0.5"),
             line(receipt="R1R", sku="SKU-2", qty="-0.5", price="0.01"))
    assert b.rows[0]["sku"] == "SKU-1" and b.rows[0]["payment"] == "CASH"
    assert b.rows[0]["amount"] == Dec("0.50")                 # 0.495, half up
    assert b.rows[1]["amount"] == Dec("-0.01")                # -0.005, half up = away from zero


def test_columns_are_found_by_name(tmp_path):
    b = read(tmp_path, "2026-12-05T10:00:00Z;R1;7;c9;SKU-2;0,848;1000;15%;click",
             header="sold_at;receipt_id;line_no;cashier_id;sku;qty;unit_price;discount;payment")
    assert b.rows[0]["amount"] == Dec("720.80") and b.rows[0]["line_no"] == 7


def test_header_only_file(tmp_path):
    b = read(tmp_path)
    assert (b.rows_read, b.rows, b.rejects) == (0, [], [])


# ---------------------------------------------------------------- T5-T7 (need a database)
DSN = os.environ.get("URBANCART_TEST_DSN")
needs_db = pytest.mark.skipif(not DSN, reason="set URBANCART_TEST_DSN to run the database tests")


@pytest.fixture(params=["psycopg2", "psycopg"])     # laptop driver, and the one Airflow's hook returns
def conn(request):
    conn = pytest.importorskip(request.param).connect(DSN)
    with conn.cursor() as cur:
        cur.execute("DROP SCHEMA IF EXISTS urbancart CASCADE")
    warehouse.create_tables(conn)
    yield conn
    conn.close()


def rows(conn, sql):
    with conn.cursor() as cur:
        cur.execute(sql)
        return cur.fetchall()


@needs_db
def test_rerun_replaces_the_day_only(conn, tmp_path):
    a = read(tmp_path, line(), line(no=2, qty="0"))
    b = read(tmp_path, line(receipt="B1"), name="S02.csv")
    other = read(tmp_path, line(receipt="OLD"))
    warehouse.load_sales(conn, dt.date(2026, 12, 4), {"S01": other})
    warehouse.load_sales(conn, DAY, {"S01": a, "S02": b})
    warehouse.load_sales(conn, DAY, {"S02": b})               # S01 must leave nothing behind
    assert rows(conn, "SELECT receipt_id FROM urbancart.sales_lines ORDER BY 1") == [("B1",), ("OLD",)]
    assert rows(conn, "SELECT count(*) FROM urbancart.rejects") == [(0,)]
    assert rows(conn, "SELECT store_id FROM urbancart.load_audit ORDER BY business_date") == [("S01",), ("S02",)]


@needs_db
def test_failed_load_keeps_the_previous_state(conn, tmp_path):
    good = read(tmp_path, line())
    warehouse.load_sales(conn, DAY, {"S01": good})
    bad = read(tmp_path, line(receipt="NEW"))
    bad.rows *= 2                                             # breaks the primary key
    with pytest.raises(Exception):
        warehouse.load_sales(conn, DAY, {"S01": bad})
    assert rows(conn, "SELECT receipt_id FROM urbancart.sales_lines") == [("R1",)]


@needs_db
def test_mart_quality_and_report(conn, tmp_path):
    a = read(tmp_path, line(qty="2"), line(no=2), line(receipt="R1R", qty="-1"), line(no=3, price="abc"))
    empty = read(tmp_path, name="S02.csv")
    assert warehouse.check_quality(conn, DAY, 0.05) == ["NO_DATA"]
    warehouse.load_sales(conn, DAY, {"S01": a, "S02": empty})
    for _ in range(2):
        warehouse.build_daily_summary(conn, DAY)
    assert rows(conn, """SELECT store_id, receipts, items, gross_amount, refunds_amount, net_amount
                         FROM urbancart.daily_store_sales ORDER BY 1""") == [
        ("S01", 1, 3, 300, 100, 200), ("S02", 0, 0, 0, 0, 0)]
    assert warehouse.check_quality(conn, DAY, 0.25) == []      # equal to the maximum is fine
    assert warehouse.check_quality(conn, DAY, 0.24) == ["HIGH_REJECTS:S01"]
    found = {s: tmp_path / f"{s}.csv" for s in ("S01", "S02", "S13")}
    assert report.build_report(conn, DAY, ["S01", "S02", "S03"], found) == {
        "business_date": "2026-12-05", "expected_stores": ["S01", "S02", "S03"],
        "loaded_stores": ["S01", "S02"], "missing_stores": ["S03"], "ignored_files": ["S13.csv"],
        "rows_loaded": 3, "rows_rejected": 1, "duplicates": 0,
        "rejects_by_reason": {"BAD_PRICE": 1}, "net_amount": "200.00"}
