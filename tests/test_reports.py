import pytest

from refund_audit.reports import parse_report_csv
from refund_audit.util import ValidationError


def csv_bytes(text: str) -> bytes:
    return text.encode("utf-8")


def test_parses_header_aliases_and_groups_pages():
    parsed = parse_report_csv(
        csv_bytes("页码,门店,净退款额(分)\n1,S001,1200\n1,S002,-300\n2,S001,900\n")
    )
    assert parsed.page_count == 2
    assert parsed.row_count == 3
    assert parsed.pages[0].rows == (("S001", 1200), ("S002", -300))
    assert parsed.pages[1].rows == (("S001", 900),)


def test_bom_and_crlf_are_tolerated():
    data = b"\xef\xbb\xbfpage,store,net_refund\r\n1,A,5\r\n"
    parsed = parse_report_csv(data)
    assert parsed.pages[0].rows == (("A", 5),)


def test_missing_column_is_rejected():
    with pytest.raises(ValidationError, match="缺少"):
        parse_report_csv(csv_bytes("page,store\n1,A\n"))


def test_non_contiguous_pages_rejected():
    with pytest.raises(ValidationError, match="连续"):
        parse_report_csv(csv_bytes("page,store,net_refund\n1,A,0\n3,A,0\n"))


def test_duplicate_store_on_page_rejected():
    with pytest.raises(ValidationError, match="重复"):
        parse_report_csv(csv_bytes("page,store,net_refund\n1,A,0\n1,A,5\n"))


def test_non_integer_amount_rejected():
    with pytest.raises(ValidationError, match="整数分"):
        parse_report_csv(csv_bytes("page,store,net_refund\n1,A,1.50\n"))


def test_empty_file_rejected():
    with pytest.raises(ValidationError, match="空"):
        parse_report_csv(b"")


def test_invalid_utf8_rejected():
    with pytest.raises(ValidationError, match="UTF-8"):
        parse_report_csv(b"page,store,net_refund\n1,A,\xff\n")


def test_page_zero_rejected():
    with pytest.raises(ValidationError, match="从 1 开始"):
        parse_report_csv(csv_bytes("page,store,net_refund\n0,A,0\n"))


def test_control_characters_in_store_rejected():
    with pytest.raises(ValidationError, match="控制字符"):
        parse_report_csv(csv_bytes("page,store,net_refund\n1,A\x01,0\n"))


def test_oversized_amount_rejected():
    with pytest.raises(ValidationError, match="范围"):
        parse_report_csv(csv_bytes("page,store,net_refund\n1,A,9999999999999999\n"))


def test_ambiguous_aliases_rejected():
    with pytest.raises(ValidationError, match="多列"):
        parse_report_csv(csv_bytes("page,页号,store,net_refund\n1,1,A,0\n"))


def test_extra_columns_are_ignored():
    parsed = parse_report_csv(
        csv_bytes("page,store,net_refund,remark\n1,A,5,ignored\n")
    )
    assert parsed.pages[0].rows == (("A", 5),)


def test_short_row_missing_amount_rejected():
    with pytest.raises(ValidationError, match="整数分"):
        parse_report_csv(csv_bytes("page,store,net_refund\n1,A\n"))


def test_header_only_file_rejected():
    with pytest.raises(ValidationError, match="没有任何数据行"):
        parse_report_csv(csv_bytes("page,store,net_refund\n"))
