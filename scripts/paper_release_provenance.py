"""AR-004: host-only release evidence gate. Success is NOT owner or order authority."""

import hashlib
import json
import re
import subprocess

REPO = "rrbanda/alt-backend"
PATH = ".github/workflows/paper-release-signer.yml"
SUBJECT = "ghcr.io/rrbanda/alt-backend-paper"
ISSUER = "https://token.actions.githubusercontent.com"


def exact(pattern, value):
    if not isinstance(value, str) or not re.fullmatch(pattern, value):
        raise ValueError("INVALID_RELEASE_IDENTITY")
    return value


def fingerprint(obj):
    return hashlib.sha256(
        json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()


def runtime_ref(image):
    """Trust the host's inspected image, never a label declaring a policy hash.

    Deliberately conservative first profile: all filesystem layers and all
    runtime settings must match. Even a signed dependency change is unsupported.
    """
    layers = image["RootFS"]["Layers"]
    if image["RootFS"]["Type"] != "layers" or not isinstance(layers, list) or not layers:
        raise ValueError("MISSING_EXECUTABLE_CLOSURE")
    for layer in layers:
        exact(r"sha256:[0-9a-f]{64}", layer)
    if image["Architecture"] != "arm64" or image["Os"] != "linux" or not image["Config"]:
        raise ValueError("UNSUPPORTED_RUNTIME")
    return fingerprint([layers, image["Config"], image["User"], image["Architecture"], image["Os"]])


def mandate_ref(policy):
    if (
        policy["mode"] != "PAPER"
        or policy["brokerEndpoint"] != "https://paper-api.alpaca.markets"
        or policy["scope"] != "paper:local-strategy-shadow"
        or policy["version"] != "ALT-MOM-01.1.0.0"
        or policy["automation"] != "ALT_MOM_RANKED_AUTO_PAPER_PILOT_V1"
        or policy["ownerConsent"] != "MAC_OWNER_AUTO_PAPER_V1"
    ):
        raise ValueError("EXACT_PAPER_MANDATE_REQUIRED")
    # Includes the full native account, limits, reservation, strategy, timing,
    # epoch, owner, procedure, and any future field. Only packaging/time vary.
    return fingerprint({k: v for k, v in policy.items() if k not in ("issued", "releaseImage")})


def verify_candidate(pin, policy, image, source, execute=subprocess.run):
    """Independent preflight only; caller must supply the *locally approved* pin."""
    signer = exact(r"[0-9a-f]{40}", pin["signerCommit"])
    source = exact(r"[0-9a-f]{40}", source)
    manifest = exact(r"sha256:[0-9a-f]{64}", image["Digest"])
    image_id = exact(r"sha256:[0-9a-f]{64}", image["Id"])
    if pin["mandateRef"] != mandate_ref(policy) or pin["runtimeRef"] != runtime_ref(image):
        raise ValueError("SIGNED_RELEASE_POLICY_OR_CODE_CHANGED")
    if policy["releaseImage"] != image_id:
        raise ValueError("LOCAL_IMAGE_BINDING_CHANGED")
    args = [
        "/opt/homebrew/bin/gh",
        "attestation",
        "verify",
        f"oci://{SUBJECT}@{manifest}",
        "--hostname",
        "github.com",
        "--repo",
        REPO,
        "--signer-workflow",
        f"{REPO}/{PATH}",
        "--signer-digest",
        signer,
        "--cert-oidc-issuer",
        ISSUER,
        "--cert-identity",
        f"https://github.com/{REPO}/{PATH}@{signer}",
        "--source-ref",
        "refs/heads/main",
        "--source-digest",
        source,
        "--predicate-type",
        "https://slsa.dev/provenance/v1",
        "--deny-self-hosted-runners",
        "--format",
        "json",
    ]
    # No shell, candidate execution, ambient GH_HOST, or caller-supplied verifier.
    from pathlib import Path

    r = execute(
        args,
        capture_output=True,
        timeout=45,
        check=False,
        env={"HOME": str(Path.home()), "PATH": "/usr/bin:/bin:/opt/homebrew/bin"},
    )
    if r.returncode or not r.stdout:
        raise ValueError("RELEASE_ATTESTATION_UNVERIFIED")
    records = json.loads(r.stdout)
    if not isinstance(records, list) or not any(
        s.get("digest", {}).get("sha256") == manifest[7:] and s.get("name") == SUBJECT
        for record in records
        for s in record["verificationResult"]["statement"]["subject"]
    ):
        raise ValueError("EXACT_SIGNED_SUBJECT_REQUIRED")
    return dict(
        image=image_id,
        manifest=manifest,
        source=source,
        signer=signer,
        attestationRef=hashlib.sha256(r.stdout).hexdigest(),
        state="PROVENANCE_VERIFIED",
    )
