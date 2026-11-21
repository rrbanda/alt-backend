from datetime import date
from decimal import Decimal as D

from scripts.sec_original_tieout import compare


def test_rounded_fiscal_end_requires_unique_comparison_and_one_security():
    review = dict(ends=["2022-06-02", "2021-06-03"], eps=["2.34", "1.52"], classes=["common"])
    facts = {date(2022, 5, 31): {D("2.34")}, date(2021, 5, 31): {D("1.52")}}
    assert compare(review, facts) == "EPS_AND_COVER_MATCH"
    assert compare(review | dict(classes=["A", "B"]), facts) == "EPS_MATCH_CLASS_AMBIGUOUS"
    assert compare(review, facts | {date(2022, 6, 2): {D("2.35")}}) == "ORIGINAL_ARCHIVE_CONFLICT"
