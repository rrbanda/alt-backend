import pytest

from ops.portable.key_distribution import verify_placement


@pytest.mark.parametrize(
    "case",
    ["armed", "read-recovery", "early", "duplicate", "legacy", "dormant", "changed", "partial"],
)
def test_portable_key_allocation(case):
    img = "sha256:" + "a" * 64
    old = {"old-id", "old-secret"}
    new = {"new-id", "new-secret"}
    row = dict(
        service="executor",
        containerId="b" * 64,
        image=img,
        running=True,
        restartable=True,
        secretIds=new,
    )
    rows = [row]
    phase = "read-recovery" if case in ("early", "read-recovery") else "armed"
    if case == "read-recovery":
        rows = []
    if case == "duplicate":
        rows.append(dict(row, containerId="c" * 64))
    if case == "dormant":
        rows.append(
            dict(row, containerId="c" * 64, service="scanner", running=False, restartable=False)
        )
    if case == "legacy":
        rows.append(dict(row, containerId="c" * 64, secretIds=old))
    if case == "changed":
        row["image"] = "sha256:" + "f" * 64
    if case == "partial":
        row["secretIds"] = {"new-id"}
    args = dict(successor_image=img, successor_id="b" * 64, old_refs=old, new_refs=new, phase=phase)
    if case in ("armed", "read-recovery"):
        assert verify_placement(rows, **args) == int(case == "armed")
    else:
        with pytest.raises(ValueError):
            verify_placement(rows, **args)
