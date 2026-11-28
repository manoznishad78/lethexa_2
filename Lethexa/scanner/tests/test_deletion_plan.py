from scanner.deletion_plan import plan_deletion
from scanner.scan import scan_database


def _first_email(db):
    return db.sample_rows("customers", limit=1).column_values("email")[0]


def test_plan_finds_customer_and_dependencies(db):
    findings = scan_database(db)
    email = _first_email(db)

    result = plan_deletion(db, findings, email, "EMAIL")

    assert result.category == "EMAIL"
    assert result.total_rows >= 1
    assert any(item.table == "customers" for item in result.impacts)


def test_plan_for_unknown_email_has_no_matches(db):
    findings = scan_database(db)

    result = plan_deletion(
        db, findings, "nobody-here@example.invalid", "EMAIL"
    )

    assert result.impacts == []
    assert result.total_rows == 0
    assert result.complete


def test_plan_does_not_change_customer_count(db):
    findings = scan_database(db)
    email = _first_email(db)

    before = db._require_conn().execute(
        "SELECT count(*) FROM public.customers"
    ).fetchone()[0]

    plan_deletion(db, findings, email, "EMAIL")

    after = db._require_conn().execute(
        "SELECT count(*) FROM public.customers"
    ).fetchone()[0]

    assert before == after


def test_invalid_preview_limit_is_rejected(db):
    findings = scan_database(db)

    try:
        plan_deletion(
            db, findings, "nobody@example.invalid", "EMAIL",
            max_rows_per_table=0,
        )
    except ValueError:
        pass
    else:
        raise AssertionError("Invalid preview limit was accepted")
