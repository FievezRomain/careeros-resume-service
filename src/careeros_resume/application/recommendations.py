from hashlib import sha256
from typing import Literal, Protocol
from uuid import UUID, uuid5

from pydantic import ConfigDict, Field, SecretStr

from careeros_resume.application.drafts import DraftInputInvalid, GenerateDraft
from careeros_resume.application.exports import ResumeExports
from careeros_resume.application.versions import (
    Actor,
    Denied,
    NotFound,
    RegistrationConflict,
    Versions,
)
from careeros_resume.domain.draft import DraftEntry, DraftRequest, SourceAccess
from careeros_resume.domain.version import (
    ApprovalRequest,
    Contract,
    FactProof,
    MissingRequirement,
    RecommendationEvidence,
    RecommendationPins,
    Version,
    VersionReview,
)


class Finding(Contract):
    model_config = ConfigDict(extra="ignore")
    requirement_id: UUID
    statement: str = Field(min_length=1, max_length=1000)
    fact_id: UUID | None
    status: Literal["satisfied", "partial", "missing", "unknown"]


class Match(Contract):
    model_config = ConfigDict(extra="ignore")
    profile_snapshot_id: UUID
    opportunity_version_id: UUID
    source_access: SourceAccess
    findings: tuple[Finding, ...] = Field(max_length=100)


class Recommendation(Contract):
    model_config = ConfigDict(extra="ignore")
    recommendation_id: UUID
    evaluation_id: UUID
    group_id: UUID
    criteria_version_id: UUID
    state: Literal["active", "inactive", "unassessed"]
    reason: str
    match: Match

    def pins(self) -> RecommendationPins:
        return RecommendationPins(
            recommendation_id=self.recommendation_id,
            evaluation_id=self.evaluation_id,
            group_id=self.group_id,
            criteria_version_id=self.criteria_version_id,
            profile_snapshot_id=self.match.profile_snapshot_id,
            opportunity_version_id=self.match.opportunity_version_id,
        )


class RecommendationFailure(Exception):
    def __init__(
        self, code: str, status: int, missing: tuple[MissingRequirement, ...] = ()
    ) -> None:
        super().__init__(code)
        self.code = code
        self.status = status
        self.missing = missing


class RecommendationSources(Protocol):
    def recommendation(
        self, group_id: UUID, credential: SecretStr, correlation_id: UUID
    ) -> Recommendation: ...

    def current_facts(
        self, ids: set[UUID], credential: SecretStr, correlation_id: UUID
    ) -> tuple[DraftEntry, ...]: ...


def _digest(entry: DraftEntry) -> str:
    return sha256(entry.model_dump_json().encode()).hexdigest()


class RecommendationResumes:
    def __init__(
        self,
        sources: RecommendationSources,
        drafts: GenerateDraft,
        exports: ResumeExports,
        versions: Versions,
    ) -> None:
        self._sources = sources
        self._drafts = drafts
        self._exports = exports
        self._versions = versions

    def create(
        self,
        actor: Actor,
        credential: SecretStr,
        pins: RecommendationPins,
        key: UUID,
        correlation_id: UUID,
    ) -> tuple[Version, bool]:
        if not {
            "resume:versions:write",
            "resume:drafts:generate",
            "profile:read",
            "matching:recommendations:read",
            "jobs:read",
        }.issubset(actor.scopes):
            raise Denied
        resume_id = pins.recommendation_id
        export_key = uuid5(key, "recommendation-resume")
        existing = self._exports.find(actor, resume_id, export_key)
        if existing is not None:
            if existing.recommendation is None or existing.recommendation.pins != pins:
                raise RegistrationConflict
            return existing, False

        recommendation = self._sources.recommendation(pins.group_id, credential, correlation_id)
        if recommendation.pins() != pins:
            raise RecommendationFailure("stale_snapshot", 409)
        if recommendation.match.source_access != "full_text":
            raise RecommendationFailure("full_text_required", 422)
        if recommendation.state != "active" or recommendation.reason != "qualified":
            raise RecommendationFailure("recommendation_not_qualified", 422)

        missing: list[MissingRequirement] = []
        requirements: dict[UUID, list[UUID]] = {}
        for finding in recommendation.match.findings:
            if finding.status != "satisfied":
                missing.append(
                    MissingRequirement(
                        requirement_id=finding.requirement_id,
                        statement=finding.statement,
                        status=finding.status,
                    )
                )
            if finding.status in {"satisfied", "partial"} and finding.fact_id is not None:
                requirements.setdefault(finding.fact_id, []).append(finding.requirement_id)
        if not requirements:
            raise RecommendationFailure("missing_facts", 422, tuple(missing))
        try:
            draft = self._drafts.execute(
                actor,
                credential,
                DraftRequest(
                    profile_snapshot_id=pins.profile_snapshot_id,
                    opportunity_version_id=pins.opportunity_version_id,
                    fact_ids=tuple(requirements),
                ),
                correlation_id,
            )
        except DraftInputInvalid:
            raise RecommendationFailure("stale_snapshot", 409) from None
        evidence = RecommendationEvidence(
            pins=pins,
            missing_requirements=tuple(missing),
            facts=tuple(
                FactProof(
                    source_fact_id=fact.source_fact_id,
                    sha256=_digest(fact),
                    requirement_ids=tuple(requirements[fact.source_fact_id]),
                )
                for fact in draft.entries
            ),
        )
        if not self._current(evidence, credential, correlation_id):
            raise RecommendationFailure("stale_snapshot", 409)
        return self._exports.render(actor, resume_id, export_key, draft, evidence)

    def _current(
        self,
        evidence: RecommendationEvidence,
        credential: SecretStr,
        correlation_id: UUID,
    ) -> bool:
        expected = {fact.source_fact_id: fact.sha256 for fact in evidence.facts}
        live = self._sources.current_facts(set(expected), credential, correlation_id)
        return expected == {fact.source_fact_id: _digest(fact) for fact in live}

    def review(
        self,
        actor: Actor,
        credential: SecretStr,
        resume_id: UUID,
        number: int,
        correlation_id: UUID,
    ) -> VersionReview:
        if "profile:read" not in actor.scopes:
            raise Denied
        version = self._versions.get(actor, resume_id, number)
        if version.recommendation is None:
            raise NotFound
        current = self._current(version.recommendation, credential, correlation_id)
        approval = self._versions.approval(actor, resume_id, number)
        return VersionReview(
            version=version,
            current=current,
            approval=approval,
            eligible_for_package=current and approval is not None,
        )

    def approve(
        self,
        actor: Actor,
        credential: SecretStr,
        resume_id: UUID,
        number: int,
        request: ApprovalRequest,
        correlation_id: UUID,
    ) -> VersionReview:
        if "resume:versions:approve" not in actor.scopes:
            raise Denied
        review = self.review(actor, credential, resume_id, number, correlation_id)
        if not review.current:
            raise RecommendationFailure("stale_snapshot", 409)
        if not any(
            item.format == "pdf" and item.sha256 == request.pdf_sha256
            for item in review.version.artifacts
        ):
            raise DraftInputInvalid
        self._exports.download(actor, resume_id, number, "pdf")
        approval = self._versions.approve(actor, resume_id, number, request.pdf_sha256)
        return VersionReview(
            version=review.version, current=True, approval=approval, eligible_for_package=True
        )
