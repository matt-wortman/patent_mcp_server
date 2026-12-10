"""Unit tests for page_rows: one page cut out of an unpaged USPTO list.

Pure internal logic. PTAB's documents-of-one-proceeding endpoint returns
every row at once, so ptab_get_proceeding_documents pages the list itself.
The reply's total, offset, limit and has_more must describe the page.
"""

import pytest

from patent_mcp_server.util.response import ResponseEnvelope, page_rows


pytestmark = pytest.mark.unit


def _envelope(n):
    rows = [{"documentNumber": i} for i in range(n)]
    return ResponseEnvelope.success(results=rows, source="ptab", total=n)


def test_first_page_of_long_list_has_more():
    reply = page_rows(_envelope(88), offset=0, limit=25)
    assert [r["documentNumber"] for r in reply["results"]] == list(range(25))
    assert reply["count"] == 25
    assert reply["total"] == 88
    assert reply["has_more"] is True


def test_middle_page_starts_at_offset():
    reply = page_rows(_envelope(88), offset=25, limit=25)
    assert reply["results"][0]["documentNumber"] == 25
    assert reply["offset"] == 25
    assert reply["has_more"] is True


def test_last_page_is_short_and_has_no_more():
    reply = page_rows(_envelope(88), offset=75, limit=25)
    assert [r["documentNumber"] for r in reply["results"]] == list(range(75, 88))
    assert reply["count"] == 13
    assert reply["has_more"] is False


def test_page_exactly_reaching_the_end_has_no_more():
    reply = page_rows(_envelope(50), offset=25, limit=25)
    assert reply["count"] == 25
    assert reply["has_more"] is False


def test_offset_past_the_end_is_empty_with_true_total():
    reply = page_rows(_envelope(10), offset=40, limit=25)
    assert reply["results"] == []
    assert reply["total"] == 10
    assert reply["has_more"] is False


def test_total_counts_rows_not_upstream_count_field():
    envelope = _envelope(88)
    envelope["total"] = 999  # whatever USPTO said, the rows are the truth
    assert page_rows(envelope, 0, 25)["total"] == 88


def test_source_is_kept():
    assert page_rows(_envelope(3), 0, 25)["source"] == "ptab"


def test_non_list_results_pass_through():
    envelope = ResponseEnvelope.success(results={"one": 1}, source="ptab")
    assert page_rows(envelope, 0, 25) is envelope


def test_proceeding_documents_default_page_fits_inline():
    """The tool's default page must not exceed the rows a reply keeps inline.

    With a default of 25, truncate_response cut the page to 20 and the other
    5 rows were only in a file on disk, though has_more pointed past them.
    """
    import inspect

    from patent_mcp_server.patents import ptab_get_proceeding_documents
    from patent_mcp_server.util.response import truncate_response

    fn = getattr(ptab_get_proceeding_documents, "fn", ptab_get_proceeding_documents)
    default_limit = inspect.signature(fn).parameters["limit"].default
    inline_rows = inspect.signature(truncate_response).parameters["max_results"].default
    assert default_limit <= inline_rows
