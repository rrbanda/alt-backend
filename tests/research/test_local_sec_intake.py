from zipfile import ZipFile

import pytest

from scripts.sec_quarter_intake import reconcile


@pytest.mark.parametrize("unit", ["USD", "USD/shares"])
def test_local_archive_preserves_missing_and_cofilers(tmp_path, unit):
    census = tmp_path / "census.csv"
    census.write_text(
        "accession,issuerCik,filed,disposition\nabc,0000000001,2022-08-01,\n"
        "abc,0000000002,2022-08-01,\nmissing,0000000003,2022-08-01,\n"
    )
    archive = tmp_path / "manual.zip"
    dest = tmp_path / "result.csv"
    with ZipFile(archive, "w") as z:
        z.writestr("sub.txt", "adsh\tcik\tfiled\tform\tperiod\nabc\t1\t20220801\t10-Q\t20220630\n")
        z.writestr(
            "num.txt",
            "adsh\ttag\tversion\tqtrs\tuom\tcoreg\tddate\tvalue\n"
            f"abc\tEarningsPerShareDiluted\tus-gaap/2022\t1\t{unit}\t\t20220630\t1.2\n"
            f"abc\tEarningsPerShareDiluted\tus-gaap/2022\t1\t{unit}\t\t20210630\t1\n",
        )
    assert reconcile(archive, census, dest) == {
        "POSITIVE_EPS_REQUIRES_ORIGINAL": 1,
        "REGISTRANT_OR_DATE_MISMATCH": 1,
        "NO_SUBMISSION_IN_EXTRACT": 1,
    }
    before = dest.read_bytes()
    with ZipFile(archive, "w") as z:
        z.writestr(
            "sub.txt", "adsh\tcik\tfiled\tform\tperiod\nwrong\t1\t20220101\t10-Q\t20211231\n"
        )
        z.writestr("num.txt", "")
    with pytest.raises(ValueError, match="archive quarter"):
        reconcile(archive, census, dest)
    assert dest.read_bytes() == before
