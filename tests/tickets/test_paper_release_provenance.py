import json
from subprocess import CompletedProcess

import pytest

from scripts import paper_release_provenance as trust


def case():
    image = dict(
        Digest="sha256:" + "d" * 64,
        Id="sha256:" + "c" * 64,
        Architecture="arm64",
        User="",
        Os="linux",
        RootFS=dict(Type="layers", Layers=["sha256:" + "1" * 64]),
        Config={"Cmd": ["python", "-m", "worker"]},
    )
    p = dict(
        scope="paper:local-strategy-shadow",
        mode="PAPER",
        account="fixture",
        brokerEndpoint="https://paper-api.alpaca.markets",
        version="ALT-MOM-01.1.0.0",
        automation="ALT_MOM_RANKED_AUTO_PAPER_PILOT_V1",
        releaseImage=image["Id"],
        ownerConsent="MAC_OWNER_AUTO_PAPER_V1",
        limits={"shares": 1},
        generation=1,
    )
    return (
        image,
        p,
        dict(
            signerCommit="a" * 40,
            runtimeRef=trust.runtime_ref(image),
            mandateRef=trust.mandate_ref(p),
        ),
    )


@pytest.mark.parametrize(
    "change", ["layers", "cmd", "account", "live", "risk", "epoch", "tag", "source"]
)
def test_refuses_mutations_before_verification(change):
    i, p, pin = case()
    source = "b" * 40
    if change == "layers":
        i["RootFS"]["Layers"].append("sha256:" + "2" * 64)
    if change == "cmd":
        i["Config"]["Cmd"] = ["other"]
    if change == "account":
        p["account"] = "other"
    if change == "live":
        p["mode"] = "LIVE"
    if change == "risk":
        p["limits"]["shares"] = 2
    if change == "epoch":
        p["generation"] += 1
    if change == "tag":
        i["Digest"] = "latest"
    if change == "source":
        source = "main"
    with pytest.raises(ValueError):
        trust.verify_candidate(
            pin, p, i, source, lambda *a, **kw: pytest.fail("unexpected verification")
        )


@pytest.mark.parametrize("result", ["ok", "wrong_subject", "unsigned"])
def test_provenance_only_and_immutable_signer_binding(result):
    i, p, pin = case()

    def verify(args, **kw):
        assert args[args.index("--signer-digest") + 1] == pin["signerCommit"]
        assert args[args.index("--cert-identity") + 1].endswith("@" + pin["signerCommit"])
        assert args[3].endswith("@" + i["Digest"])
        assert args[args.index("--source-digest") + 1] == "b" * 40
        assert "--deny-self-hosted-runners" in args
        s = dict(
            name=trust.SUBJECT, digest={"sha256": ("0" if result == "wrong_subject" else "d") * 64}
        )
        statement = dict(subject=[s])
        return CompletedProcess(
            args,
            int(result == "unsigned"),
            json.dumps([dict(verificationResult=dict(statement=statement))]).encode(),
            b"",
        )

    if result == "ok":
        assert trust.verify_candidate(pin, p, i, "b" * 40, verify)["state"] == "PROVENANCE_VERIFIED"
    else:
        with pytest.raises(ValueError):
            trust.verify_candidate(pin, p, i, "b" * 40, verify)
