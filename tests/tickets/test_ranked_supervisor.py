"""Host receipts, not startup, control the one pinned worker. No real Podman or broker."""

import json

import pytest

from scripts import pilot_supervisor as host


@pytest.mark.parametrize(
    "state,starts",
    [
        ("DISABLED", 0),
        ("PAUSED", 0),
        ("WAITING_FOR_SPY_EXIT", 0),
        ("ACTIVATED", 1),
        ("ALREADY_CONSUMED", 1),
    ],
)
def test_supervisor_starts_only_committed_pinned_grant(state, starts):
    cfg = dict(native="fixture-7e7f", desk="desk", image="sha256:" + "f" * 64)
    ident = "a" * 64
    calls = []

    def podman(*args):
        if args[0] == "inspect":
            if args[-1] == "{{.Id}}":
                return ident
            assert args[1] == ident
            return {
                "{{.Image}}": "f" * 64,
                "{{json .Config.Cmd}}": json.dumps(host.WORKER_CMD),
                "{{.State.Running}}": "true" if calls else "false",
            }[args[-1]]
        if args[0] == "run":
            assert args[-3:] == ("tick", "--desk", "desk")
            return json.dumps(dict(state=state, ref="b" * 64))
        assert args == ("start", ident)
        calls.append(args)
        return ident

    for _ in range(2):
        host.supervise(cfg, ("desk", "fixture-7e7f"), podman)
    assert len(calls) == starts
