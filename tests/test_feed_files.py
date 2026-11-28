"""The parser against the two real feeds. Expected values were worked out by reading
the files, independently of the parser (line numbers are physical lines, header = 1)."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest

from catalog_sync.enums import RejectionReason
from catalog_sync.feed import FeedRow, ParsedFeed, RowErrorCode, WarningCode, parse_feed

DATA = Path(__file__).resolve().parents[1] / "data"
ACCOUNTS = (1, 2, 3, 4)
E = RowErrorCode


def parse(name: str, max_invalid_ratio: float = 0.10) -> ParsedFeed:
    data = (DATA / name).read_bytes()
    return parse_feed(data, known_accounts=ACCOUNTS, max_invalid_ratio=max_invalid_ratio)


@pytest.fixture(scope="module")
def day1() -> ParsedFeed:
    return parse("feed_dia1.csv")


@pytest.fixture(scope="module")
def day2() -> ParsedFeed:
    return parse("feed_dia2.csv")


def row(feed: ParsedFeed, product_id: str) -> FeedRow:
    [match] = [r for r in feed.rows if r.product_id == product_id]
    return match


# ---------------------------------------------------------------------------- day 1


def test_day1_is_clean(day1: ParsedFeed) -> None:
    assert day1.file_issues == ()
    assert day1.is_acceptable()
    assert (day1.data_rows, day1.blank_lines, len(day1.rows)) == (600, 0, 600)
    assert day1.row_errors == ()
    assert day1.quarantined_ids == frozenset()
    assert [(w.code, w.line_nos, w.product_id) for w in day1.warnings] == [
        (WarningCode.TITLE_REPLACEMENT_CHARACTER, (184,), "3009780873"),
    ]


def test_day1_rows_are_normalised(day1: ParsedFeed) -> None:
    # Leading zeros and case are kept: ids are opaque strings.
    assert row(day1, "0044000602") == FeedRow(
        2, "0044000602", "Piloto luz matrícula derecho Renault Clio I", Decimal("6.00"), (3,)
    )
    assert "pca0432" in {r.product_id for r in day1.rows}
    # Surrounding whitespace in titles is trimmed; several accounts are parsed.
    elevalunas = row(day1, "10053900")
    assert elevalunas.title == "MANDO ELEVALUNAS TRASERO DERECHO CITROEN C5 BERLINA 1.6 16V"
    assert elevalunas.accounts == (3, 4)
    # Long titles are kept whole (they are cut when publishing) and the literal
    # "\xe9" escapes are left as they come (decoding them is an optional improvement).
    assert len(row(day1, "04772001").title) == 111
    assert row(day1, "108042E").title.startswith("Retrovisor izquierdo el\\xe9ctrico")
    # A quoted title with a comma.
    assert (
        row(day1, "P2000417").title == "Retrovisor eléctrico izquierdo, cromado, convexo, térmico"
    )
    assert row(day1, "P2000417").price == Decimal("163.89")


# ---------------------------------------------------------------------------- day 2

DAY2_ROW_ERRORS = [
    (30, "312042G", (E.PRICE_NOT_A_NUMBER,)),  # "443,90"
    (67, "2896715733", (E.STORES_INVALID,)),  # "1;3"
    (71, "54174", (E.DUPLICATE_CONFLICT,)),  # 20.00 vs 27.00 (line 103)
    (72, "1055419611", (E.DUPLICATE_CONFLICT,)),
    (92, "P2080700", (E.STORES_UNKNOWN_ACCOUNT,)),  # "1|7"
    (95, "55883", (E.DUPLICATE_CONFLICT,)),
    (103, "54174", (E.DUPLICATE_CONFLICT,)),
    (106, "74640", (E.FIELD_COUNT,)),  # 3 fields, id still readable
    (113, "22229", (E.PRICE_NOT_A_NUMBER,)),  # "12,5"
    (118, "5636619201", (E.DUPLICATE_CONFLICT,)),
    (129, "2836652695", (E.FIELD_COUNT,)),  # 5 fields, id still readable
    (137, "5636619201", (E.DUPLICATE_CONFLICT,)),
    (154, "5636619217", (E.PRICE_NOT_A_NUMBER,)),  # "GRATIS"
    (172, "1716345814", (E.DUPLICATE_CONFLICT,)),
    (206, "2401212", (E.STORES_UNKNOWN_ACCOUNT,)),  # "7"
    (261, "5382600", (E.STORES_INVALID,)),  # "abc"
    (277, "7320450", (E.PRICE_MISSING,)),  # ""
    (316, "5636619168", (E.PRICE_OUT_OF_RANGE,)),  # "0"
    (372, "5636619213", (E.PRICE_NOT_A_NUMBER,)),  # "N/D"
    (388, "202184J", (E.PRICE_OUT_OF_RANGE,)),  # "-5.00"
    (401, "5832504", (E.TITLE_MISSING,)),  # ""
    (405, "62997", (E.PRICE_OUT_OF_RANGE,)),  # "150000"
    (408, "5650201", (E.STORES_MISSING,)),  # ""
    (422, "1055419611", (E.DUPLICATE_CONFLICT,)),
    (438, "5636619180", (E.PRICE_OUT_OF_RANGE,)),  # "0.00"
    (465, None, (E.PRODUCT_ID_MISSING,)),  # unreadable: nothing to quarantine
    (467, "1716345814", (E.DUPLICATE_CONFLICT,)),
    (506, "97909", (E.STORES_INVALID,)),  # "1||3"
    (508, "48138", (E.PRICE_TOO_MANY_DECIMALS,)),  # "24.950"
    (514, None, (E.PRODUCT_ID_MISSING, E.TITLE_MISSING, E.PRICE_MISSING, E.STORES_MISSING)),
    (524, "1716345955", (E.DUPLICATE_CONFLICT,)),
    (529, "74075", (E.TITLE_MISSING,)),  # "   "
    (540, "91049", (E.PRICE_NOT_A_NUMBER,)),  # "1.234,50"
    (557, "1716345955", (E.DUPLICATE_CONFLICT,)),
    (577, "55883", (E.DUPLICATE_CONFLICT,)),
    (587, "5636619157", (E.PRICE_NOT_A_NUMBER,)),  # "45.90 €"
]

DAY2_QUARANTINED = {
    "1055419611", "1716345814", "1716345955", "202184J", "22229", "2401212", "2836652695",
    "2896715733", "312042G", "48138", "5382600", "54174", "55883", "5636619157", "5636619168",
    "5636619180", "5636619201", "5636619213", "5636619217", "5650201", "5832504", "62997",
    "7320450", "74075", "74640", "91049", "97909", "P2080700",
}  # fmt: skip

# Day-1 products missing from day 2: these, and only these, would be removed.
DAY2_REMOVED = {
    "0129700043", "108042E", "108111H", "108181B", "1104161335", "128111", "1427640063",
    "24409338", "397308511", "402042R", "41651", "5072488834", "5142534", "5222503",
    "5468332325", "550256C", "5621100", "5636619163", "6327534", "712363401129", "7130902",
    "75138", "83500", "85129", "9900876", "9900893", "OP752D", "P2072616", "P9319D", "VG0387323",
}  # fmt: skip


def test_day2_statistics(day2: ParsedFeed) -> None:
    assert day2.file_issues == ()  # 36/602 = 6.0% invalid, under the 10% limit
    assert day2.is_acceptable()
    assert (day2.data_rows, day2.blank_lines) == (602, 2)  # blank lines 5 and 28
    assert day2.invalid_rows == 36
    assert day2.invalid_ratio == pytest.approx(36 / 602)
    # 602 rows - 36 invalid - 4 identical repetitions merged = 562 products.
    assert len(day2.rows) == 562
    assert len({r.product_id for r in day2.rows}) == 562


def test_day2_row_errors_are_exact(day2: ParsedFeed) -> None:
    assert [(e.line_no, e.product_id, e.codes) for e in day2.row_errors] == DAY2_ROW_ERRORS


def test_day2_quarantine_and_presence(day1: ParsedFeed, day2: ParsedFeed) -> None:
    assert day2.quarantined_ids == DAY2_QUARANTINED
    assert not DAY2_QUARANTINED & {r.product_id for r in day2.rows}
    assert len(day2.present_ids) == 590  # 562 valid + 28 quarantined
    assert day1.present_ids - day2.present_ids == DAY2_REMOVED


def test_day2_malformed_rows_keep_raw_fields_and_readable_ids(day2: ParsedFeed) -> None:
    errors = {e.line_no: e for e in day2.row_errors}

    short = errors[106]
    assert short.product_id == "74640"
    assert short.raw_fields == ("74640", "portabobinas de rollos papel continuo kraft", "50.00")
    assert short.errors[0].message == "la fila tiene 3 campos; se esperan 4"

    long = errors[129]
    assert long.product_id == "2836652695"
    assert long.raw_fields == (
        "2836652695", "ALTAVOZ CITROEN C4 CACTUS (2)", "37.13", "2|3|4", "extra"
    )  # fmt: skip

    assert errors[514].raw_fields == ("", "", "", "")
    assert errors[465].raw_fields == ("", "Tapa distribuidor multimarcas", "9.99", "1")


def test_day2_conflicting_duplicates_reject_every_line(day2: ParsedFeed) -> None:
    errors = {e.line_no: e for e in day2.row_errors}
    first, second = errors[71], errors[103]

    assert first.raw_fields == ("54174", "Tercera luz de freno x trail", "20.00", "3")
    assert second.raw_fields == ("54174", "Tercera luz de freno x trail", "27.00", "3")
    assert first.errors == second.errors
    assert first.errors[0].message == (
        "product_id repetido con datos distintos o inválidos en las líneas 71, 103"
    )


def test_day2_error_messages_quote_the_raw_value(day2: ParsedFeed) -> None:
    messages = {e.line_no: [f.message for f in e.errors] for e in day2.row_errors}

    assert messages[154] == ["price 'GRATIS' no es un número con punto decimal"]
    assert messages[508] == ["price '24.950' tiene más de 2 decimales"]
    assert messages[388] == [
        "price '-5.00' fuera de rango: tiene que ser mayor que 0 y como mucho 99999.99"
    ]
    assert messages[92] == ["store_id '1|7' incluye cuentas que no existen: 7"]
    assert messages[67] == ["store_id '1;3' no es una lista de cuentas separadas por '|'"]


def test_day2_warnings_are_exact(day2: ParsedFeed) -> None:
    W = WarningCode
    assert [(w.code, w.line_nos, w.product_id) for w in day2.warnings] == [
        (W.DUPLICATE_IDENTICAL, (100, 588), "4704289"),
        (W.DUPLICATE_IDENTICAL, (112, 390), "5120522"),
        (W.DUPLICATE_IDENTICAL, (142, 483), "66376"),
        (W.DUPLICATE_STORE_ID, (145,), "84300"),
        (W.DUPLICATE_IDENTICAL, (150, 225), "A74012"),
        (W.TITLE_REPLACEMENT_CHARACTER, (195,), "3009780873"),
        (W.PRODUCT_ID_WHITESPACE, (243,), "OP971D"),
        (W.PRODUCT_ID_WHITESPACE, (582,), "2400200"),
    ]


def test_day2_normalisation(day2: ParsedFeed) -> None:
    # Whitespace around ids is trimmed, so these match their day-1 products.
    assert row(day2, "OP971D").line_no == 243
    assert row(day2, "2400200").accounts == (3, 4)
    # " 2 | 3 " -> (2, 3); "1|1" -> (1,)
    assert row(day2, "10053900").accounts == (2, 3)
    assert row(day2, "84300").accounts == (1,)
    # An identical repetition keeps its first line.
    assert row(day2, "4704289").line_no == 100
    # BOM and CRLF do not leak into the data.
    assert row(day2, "0044000602").product_id == "0044000602"
    assert row(day2, "pca0432").accounts == (1,)


def test_day2_with_a_stricter_invalid_limit_is_rejected_but_forceable() -> None:
    feed = parse("feed_dia2.csv", max_invalid_ratio=0.05)

    [issue] = feed.file_issues
    assert issue.code is RejectionReason.TOO_MANY_INVALID
    assert issue.message == "36 de 602 filas son inválidas (6.0%; el máximo es 5%)"
    assert not feed.is_acceptable()
    assert feed.is_acceptable(force=True)
    assert len(feed.rows) == 562  # still fully parsed, so --force can use it
