"""Unit tests for the note odp_get_adjustment adds to an empty PTA record.

Pure internal logic. For some applications USPTO's adjustment endpoint
answers with only the application number. Without a note that reply reads
as "no adjustment", which is wrong (patent 10,000,000 has 430 days).
"""

import pytest

from patent_mcp_server.patents import PTA_MISSING_NOTE, _note_missing_pta


pytestmark = pytest.mark.unit


def test_empty_record_gets_the_note():
    raw = {"count": 1, "patentFileWrapperDataBag": [{"applicationNumberText": "14643719"}]}
    reply = _note_missing_pta(raw)
    assert reply["note"] == PTA_MISSING_NOTE
    assert reply["patentFileWrapperDataBag"] == raw["patentFileWrapperDataBag"]
    assert "note" not in raw  # the original is not changed


def test_missing_bag_gets_the_note():
    assert _note_missing_pta({"count": 0})["note"] == PTA_MISSING_NOTE


def test_record_with_adjustment_data_is_unchanged():
    raw = {
        "count": 1,
        "patentFileWrapperDataBag": [{
            "applicationNumberText": "17364288",
            "patentTermAdjustmentData": {"adjustmentTotalQuantity": 453},
        }],
    }
    assert _note_missing_pta(raw) == raw


def test_error_passes_through():
    err = {"error": True, "message": "Not Found", "status_code": 404}
    assert _note_missing_pta(err) is err


def test_note_points_to_the_printed_patent_field():
    assert "termOfExtension" in PTA_MISSING_NOTE
    assert "ppubs_get_patent_by_number" in PTA_MISSING_NOTE
