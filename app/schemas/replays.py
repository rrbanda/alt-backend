"""AR-001/004/005/006: private evidence and the separate qualitative projection."""

from typing import Annotated, Literal

from pydantic import Field

from app.research.decisions import Frozen, Packet

Outcome = Literal["BLOCKED", "SETUP_ONLY", "SIZED_SCENARIO", "SCENARIO", "KEEP"]
Binding = Literal["STOP_RISK", "SECTOR", "SETTLED_CASH"]
EvidenceKind = Literal["USER_SUPPLIED_REPLAY"]
Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


class ReplayLeg(Frozen):
    account: str
    fund: str
    asset: Literal["EQUITY", "BOND"]
    exchangeUsd: str
    afterUsd: dict[str, str]


class ReplayAllocation(Frozen):
    outcome: Literal["SCENARIO", "KEEP"]
    legs: list[ReplayLeg]
    totalUsd: str
    beforeUsd: dict[str, str]
    afterUsd: dict[str, str]
    fundingCashAfterUsd: str
    taxableSalesUsd: Literal["0"]


class ReplayBlocked(Frozen):
    outcome: Literal["BLOCKED"]
    reasons: list[str]
    evidence: dict[str, str | list[str] | dict[str, bool]]


class ReplaySetup(Frozen):
    outcome: Literal["SETUP_ONLY"]
    evidence: dict[str, str | dict[str, bool]]


class ReplaySize(Frozen):
    outcome: Literal["SIZED_SCENARIO", "BLOCKED"]
    units: int
    binding: list[Binding]
    unitLimits: dict[Binding, int]
    plannedRiskUsd: str
    notionalUsd: str
    riskBudgetUsd: str
    remainingSectorUsd: str
    evidence: dict[str, str | dict[str, bool]]


class ReplayDecision(Frozen):
    decisionId: str
    engineVersion: str
    policyVersion: str
    policy: dict[str, str | int]
    policyDigest: Digest
    inputDigest: Digest
    evidenceKind: EvidenceKind
    executionAuthority: Literal["NONE"]
    result: ReplayAllocation | ReplayBlocked | ReplaySetup | ReplaySize


class ReplayStored(ReplayDecision):
    packet: Packet


class ReplayVerification(Frozen):
    decisionId: str
    matches: bool


class ReplayExplanation(Frozen):
    evidenceKind: EvidenceKind
    policyVersion: str
    outcome: Outcome
    reasonCodes: list[str]
    binding: list[Binding]
    conditions: dict[str, bool]
    executionAuthority: Literal["NONE"]
