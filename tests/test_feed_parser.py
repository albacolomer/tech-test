"""Parser rules, one at a time, on small synthetic feeds."""

from __future__ import annotations

from decimal import Decimal

import pytest

from catalog_sync.enums import RejectionReason
from catalog_sync.feed import FeedRow, ParsedFeed, RowErrorCode, WarningCode, parse_feed

HEADER = "product_id,title,price,store_id\n"
E = RowErrorCode
R = RejectionReason


def parse(text: str | bytes, max_invalid_ratio: float = 1.0) -> ParsedFeed:
    data = text.encode("utf-8") if isinstance(text, str) else text
    return parse_feed(data, known_accounts=(1, 2, 3, 4), max_invalid_ratio=max_invalid_ratio)


def feed(*lines: str) -> str:
    return HEADER + "".join(f"{line}\n" for line in lines)


def issue_codes(parsed: ParsedFeed) -> list[RejectionReason]:
    return [issue.code for issue in parsed.file_issues]


def single_error(parsed: ParsedFeed) -> tuple[RowErrorCode, ...]:
    [error] = parsed.row_errors
    return error.codes


# --------------------------------------------------------------------- file format


def test_valid_row_is_normalised() -> None:
    parsed = parse(feed("  A1 ,  Faro izquierdo  ,  12.5 , 3| 1 "))

    assert parsed.rows == (FeedRow(2, "A1", "Faro izquierdo", Decimal("12.50"), (1, 3)),)
    assert parsed.file_issues == ()


@pytest.mark.parametrize(
    "data",
    [
        b"\xef\xbb\xbfproduct_id,title,price,store_id\r\nA1,Faro,1.00,1\r\n",  # BOM + CRLF
        b"product_id,title,price,store_id\rA1,Faro,1.00,1\r",  # old Mac line endings
        b" Title , PRODUCT_ID,store_id ,price\nFaro,A1,1,1.00\n",  # any order, case, spaces
    ],
)
def test_accepted_file_variants(data: bytes) -> None:
    parsed = parse(data)

    assert parsed.file_issues == ()
    assert parsed.rows == (FeedRow(2, "A1", "Faro", Decimal("1.00"), (1,)),)


@pytest.mark.parametrize(
    ("data", "code"),
    [
        (b"", R.NO_ROWS),
        (b"\xef\xbb\xbf", R.NO_ROWS),
        (HEADER.encode(), R.NO_ROWS),
        ((HEADER + "\n  \n").encode(), R.NO_ROWS),
        (b"product_id,title,price\nA1,Faro,1.00\n", R.HEADER_MISMATCH),
        (b"product_id,title,price,store_id,stock\nA1,Faro,1.00,1,3\n", R.HEADER_MISMATCH),
        (b"product_id,title,title,store_id\nA1,Faro,Faro,1\n", R.HEADER_MISMATCH),
        (b"A1,Faro,1.00,1\nA2,Faro,2.00,1\n", R.HEADER_MISMATCH),  # header missing
        ("product_id,title,price,store_id\nA1,Cigüeñal,1.00,1\n".encode("cp1252"), R.UNDECODABLE),
        (b"product_id,title,price,store_id\nA1,Fa\x00ro,1.00,1\n", R.UNDECODABLE),
        (b'product_id,title,price,store_id\nA1,"Faro"x,1.00,1\nA2,Faro,1.00,1\n', R.UNDECODABLE),
    ],
)
def test_unacceptable_files_are_not_forceable(data: bytes, code: RejectionReason) -> None:
    parsed = parse(data)

    assert issue_codes(parsed) == [code]
    assert parsed.rows == ()
    assert parsed.row_errors == ()
    assert not parsed.is_acceptable(force=True)


def test_undecodable_message_points_at_the_byte() -> None:
    parsed = parse(b"product_id,title,price,store_id\nA1,Cig\xfce\xf1al,1.00,1\n")

    assert parsed.file_issues[0].message == "no es texto UTF-8 válido (byte 38)"


# -------------------------------------------------------------------------- truncation


def test_missing_final_line_break_means_truncated() -> None:
    parsed = parse(HEADER + "A1,Faro,1.00,1\nA2,Piloto,2.00,2")

    [issue] = parsed.file_issues
    assert (issue.code, issue.line_no) == (R.TRUNCATED, 3)
    assert issue.forceable
    assert not parsed.is_acceptable()
    assert parsed.is_acceptable(force=True)
    assert len(parsed.rows) == 2


def test_short_last_row_means_truncated() -> None:
    parsed = parse(feed("A1,Faro,1.00,1", "A2,Pilo"))

    assert issue_codes(parsed) == [R.TRUNCATED]
    assert parsed.file_issues[0].line_no == 3
    # The cut row is still reported, and its product counts as present.
    assert single_error(parsed) == (E.FIELD_COUNT,)
    assert parsed.present_ids == {"A1", "A2"}


def test_cut_without_line_break_and_short_row_reports_both() -> None:
    parsed = parse(HEADER + "A1,Faro,1.00,1\nA2,Pilo")

    assert issue_codes(parsed) == [R.TRUNCATED, R.TRUNCATED]


def test_file_ending_inside_quotes_is_truncated() -> None:
    parsed = parse(HEADER + 'A1,Faro,1.00,1\nA2,"Piloto, trasero')

    [issue] = parsed.file_issues
    assert (issue.code, issue.line_no) == (R.TRUNCATED, 3)
    assert issue.forceable
    assert [r.product_id for r in parsed.rows] == ["A1"]


def test_blank_lines_are_skipped_and_counted() -> None:
    parsed = parse(HEADER + "\nA1,Faro,1.00,1\n   \n\nA2,Faro,2.00,1\n\n")

    assert (parsed.data_rows, parsed.blank_lines) == (2, 4)
    assert [r.line_no for r in parsed.rows] == [3, 6]
    assert parsed.file_issues == ()


def test_line_numbers_follow_physical_lines_with_multiline_fields() -> None:
    # The quoted title spans lines 2-3, so the next record starts on line 4.
    parsed = parse(feed('A1,"Faro\nizquierdo",1.00,1', "A2,Piloto,x,1"))

    assert [(e.line_no, e.codes) for e in parsed.row_errors] == [
        (2, (E.TITLE_INVALID,)),  # a line break is not valid in a title
        (4, (E.PRICE_NOT_A_NUMBER,)),
    ]


# ------------------------------------------------------------------------ invalid ratio


@pytest.mark.parametrize(("invalid", "flagged"), [(1, False), (2, True)])
def test_invalid_ratio_limit_is_exclusive(invalid: int, flagged: bool) -> None:
    lines = [f"A{i},Faro,1.00,1" for i in range(10 - invalid)] + [
        f"B{i},Faro,GRATIS,1" for i in range(invalid)
    ]
    parsed = parse(feed(*lines), max_invalid_ratio=0.10)

    assert (R.TOO_MANY_INVALID in issue_codes(parsed)) is flagged


# ---------------------------------------------------------------------------- fields


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("6", Decimal("6.00")),
        ("6.5", Decimal("6.50")),
        ("0.01", Decimal("0.01")),
        ("012.50", Decimal("12.50")),
        ("99999.99", Decimal("99999.99")),
        (" 9.99 ", Decimal("9.99")),
    ],
)
def test_valid_prices(raw: str, expected: Decimal) -> None:
    assert parse(feed(f"A1,Faro,{raw},1")).rows[0].price == expected


@pytest.mark.parametrize(
    ("raw", "code"),
    [
        ("", E.PRICE_MISSING),
        ("  ", E.PRICE_MISSING),
        ('"12,5"', E.PRICE_NOT_A_NUMBER),
        ('"1.234,50"', E.PRICE_NOT_A_NUMBER),
        ("45.90 €", E.PRICE_NOT_A_NUMBER),
        ("€45.90", E.PRICE_NOT_A_NUMBER),
        ("GRATIS", E.PRICE_NOT_A_NUMBER),
        ("N/D", E.PRICE_NOT_A_NUMBER),
        ("1e3", E.PRICE_NOT_A_NUMBER),
        ("+5", E.PRICE_NOT_A_NUMBER),
        (".5", E.PRICE_NOT_A_NUMBER),
        ("5.", E.PRICE_NOT_A_NUMBER),
        ("NaN", E.PRICE_NOT_A_NUMBER),
        ("24.950", E.PRICE_TOO_MANY_DECIMALS),
        ("0", E.PRICE_OUT_OF_RANGE),
        ("0.00", E.PRICE_OUT_OF_RANGE),
        ("-5.00", E.PRICE_OUT_OF_RANGE),
        ("100000", E.PRICE_OUT_OF_RANGE),
        ("150000", E.PRICE_OUT_OF_RANGE),
    ],
)
def test_invalid_prices(raw: str, code: RowErrorCode) -> None:
    parsed = parse(feed(f"A1,Faro,{raw},1"))

    assert single_error(parsed) == (code,)
    assert parsed.quarantined_ids == {"A1"}


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("1", (1,)), ("3|1", (1, 3)), (" 2 | 3 ", (2, 3)), ("1|2|3|4", (1, 2, 3, 4)), ("04", (4,))],
)
def test_valid_store_lists(raw: str, expected: tuple[int, ...]) -> None:
    assert parse(feed(f"A1,Faro,1.00,{raw}")).rows[0].accounts == expected


@pytest.mark.parametrize(
    ("raw", "code"),
    [
        ("", E.STORES_MISSING),
        (" ", E.STORES_MISSING),
        ("abc", E.STORES_INVALID),
        ("1;3", E.STORES_INVALID),
        ("1||3", E.STORES_INVALID),
        ("1|", E.STORES_INVALID),
        ("|1", E.STORES_INVALID),
        ("-1", E.STORES_INVALID),
        ("1.0", E.STORES_INVALID),
        ("7", E.STORES_UNKNOWN_ACCOUNT),
        ("1|7", E.STORES_UNKNOWN_ACCOUNT),
        ("0", E.STORES_UNKNOWN_ACCOUNT),
    ],
)
def test_invalid_store_lists(raw: str, code: RowErrorCode) -> None:
    assert single_error(parse(feed(f"A1,Faro,1.00,{raw}"))) == (code,)


def test_repeated_store_is_deduplicated_with_a_warning() -> None:
    parsed = parse(feed("A1,Faro,1.00,1|1"))

    assert parsed.rows[0].accounts == (1,)
    assert [(w.code, w.product_id) for w in parsed.warnings] == [
        (WarningCode.DUPLICATE_STORE_ID, "A1")
    ]


@pytest.mark.parametrize("raw", ["", "   "])
def test_missing_product_id_is_unreadable(raw: str) -> None:
    parsed = parse(feed(f"{raw},Faro,1.00,1"))

    assert single_error(parsed) == (E.PRODUCT_ID_MISSING,)
    assert parsed.row_errors[0].product_id is None
    assert parsed.present_ids == frozenset()


@pytest.mark.parametrize("raw", ["A\u200b1", "A\t1", "\u00a0A1\x07"])
def test_product_id_with_control_or_invisible_characters_is_unreadable(raw: str) -> None:
    parsed = parse(feed(f"{raw},Faro,1.00,1"))

    assert single_error(parsed) == (E.PRODUCT_ID_INVALID,)
    assert parsed.row_errors[0].product_id is None


def test_product_id_whitespace_is_trimmed_with_a_warning() -> None:
    parsed = parse(feed("  OP971D ,Espejo,10.00,3"))

    assert parsed.rows[0].product_id == "OP971D"
    assert [(w.code, w.line_nos) for w in parsed.warnings] == [
        (WarningCode.PRODUCT_ID_WHITESPACE, (2,))
    ]


def test_product_ids_are_case_sensitive_and_keep_leading_zeros() -> None:
    parsed = parse(feed("pca0432,Cristal,1.00,1", "PCA0432,Cristal,1.00,1", "0115,Piloto,1.00,2"))

    assert [r.product_id for r in parsed.rows] == ["pca0432", "PCA0432", "0115"]
    assert parsed.warnings == ()


@pytest.mark.parametrize(("raw", "code"), [("", E.TITLE_MISSING), ("   ", E.TITLE_MISSING)])
def test_blank_titles(raw: str, code: RowErrorCode) -> None:
    assert single_error(parse(feed(f"A1,{raw},1.00,1"))) == (code,)


def test_title_with_a_tab_is_invalid() -> None:
    assert single_error(parse(feed("A1,Faro\tizquierdo,1.00,1"))) == (E.TITLE_INVALID,)


def test_title_is_kept_as_written() -> None:
    title = "Cristal + soporte retrovisor derecho t\\xe9rmico PORCHE CAYENNE " + "X" * 60
    parsed = parse(feed(f'A1,"{title}",1.00,1'))

    assert parsed.rows[0].title == title.strip()  # not truncated, escapes untouched


def test_replacement_character_in_title_is_a_warning() -> None:
    parsed = parse(feed("A1,POLEA CIGUE\ufffdAL,1.00,1"))

    assert parsed.rows[0].title == "POLEA CIGUE\ufffdAL"
    assert [w.code for w in parsed.warnings] == [WarningCode.TITLE_REPLACEMENT_CHARACTER]


def test_all_field_errors_of_a_row_are_reported_together() -> None:
    parsed = parse(feed("A1, ,GRATIS,7"))

    assert single_error(parsed) == (E.TITLE_MISSING, E.PRICE_NOT_A_NUMBER, E.STORES_UNKNOWN_ACCOUNT)
    assert [f.field for f in parsed.row_errors[0].errors] == ["title", "price", "store_id"]


@pytest.mark.parametrize(
    ("line", "readable"),
    [("A1,Faro,1.00", "A1"), ("A1,Faro,1.00,1,extra", "A1"), (" A1 ", "A1"), (",Faro,1.00", None)],
)
def test_wrong_field_count_keeps_a_readable_product_id(line: str, readable: str | None) -> None:
    parsed = parse(feed(line, "B1,Faro,1.00,1"))

    [error] = parsed.row_errors
    assert error.codes == (E.FIELD_COUNT,)
    assert error.product_id == readable


def test_product_id_column_need_not_be_first() -> None:
    parsed = parse("title,product_id,price,store_id\nFaro,A1,1.00\nPiloto,B1,1.00,1\n")

    assert parsed.row_errors[0].product_id == "A1"


# ------------------------------------------------------------------------- duplicates


def test_identical_duplicates_merge_into_the_first_line() -> None:
    parsed = parse(feed("A1,Faro,20.00,1|3", "B1,Piloto,1.00,1", "A1, Faro ,20,3|1"))

    assert [(r.product_id, r.line_no) for r in parsed.rows] == [("A1", 2), ("B1", 3)]
    assert parsed.row_errors == ()
    [warning] = parsed.warnings
    assert (warning.code, warning.line_nos, warning.product_id) == (
        WarningCode.DUPLICATE_IDENTICAL,
        (2, 4),
        "A1",
    )


@pytest.mark.parametrize(
    "second",
    [
        "A1,Faro,27.00,1",  # different price
        "A1,Faro nuevo,20.00,1",  # different title
        "A1,Faro,20.00,1|2",  # different accounts
        "A1,Faro,GRATIS,1",  # one repetition is invalid
        "A1,Faro,20.00",  # one repetition is malformed
    ],
)
def test_conflicting_duplicates_quarantine_every_line(second: str) -> None:
    parsed = parse(feed("A1,Faro,20.00,1", "B1,Piloto,1.00,1", second))

    assert [r.product_id for r in parsed.rows] == ["B1"]
    assert [(e.line_no, e.product_id) for e in parsed.row_errors] == [(2, "A1"), (4, "A1")]
    for error in parsed.row_errors:
        assert error.codes[-1] is E.DUPLICATE_CONFLICT
    assert parsed.quarantined_ids == {"A1"}
    assert parsed.present_ids == {"A1", "B1"}


def test_conflicting_duplicate_keeps_its_own_errors_too() -> None:
    parsed = parse(feed("A1,Faro,20.00,1", "A1,Faro,GRATIS,1"))

    assert [e.codes for e in parsed.row_errors] == [
        (E.DUPLICATE_CONFLICT,),
        (E.PRICE_NOT_A_NUMBER, E.DUPLICATE_CONFLICT),
    ]
    assert parsed.row_errors[0].raw_fields == ("A1", "Faro", "20.00", "1")


def test_three_occurrences_list_all_lines() -> None:
    parsed = parse(feed("A1,Faro,1.00,1", "A1,Faro,1.00,1", "A1,Faro,2.00,1"))

    assert [e.line_no for e in parsed.row_errors] == [2, 3, 4]
    assert parsed.row_errors[0].errors[0].message.endswith("en las líneas 2, 3, 4")


def test_unreadable_ids_are_never_grouped_as_duplicates() -> None:
    parsed = parse(feed(",Faro,1.00,1", ",Piloto,2.00,2"))

    assert [e.codes for e in parsed.row_errors] == [(E.PRODUCT_ID_MISSING,)] * 2
    assert parsed.warnings == ()


def test_duplicates_count_as_invalid_rows_for_the_ratio() -> None:
    parsed = parse(feed("A1,Faro,1.00,1", "A1,Faro,2.00,1", "B1,Faro,1.00,1"))

    assert (parsed.data_rows, parsed.invalid_rows) == (3, 2)
