from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator
from pydantic.alias_generators import to_camel

ArtifactFormat = Literal["pdf", "docx"]


class Contract(BaseModel):
    model_config = ConfigDict(
        extra="forbid", frozen=True, populate_by_name=True, alias_generator=to_camel
    )


class Artifact(Contract):
    format: ArtifactFormat
    object_key: UUID
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    byte_size: int = Field(strict=True, gt=0, le=2**63 - 1)


class RecommendationPins(Contract):
    recommendation_id: UUID
    evaluation_id: UUID
    group_id: UUID
    opportunity_version_id: UUID
    profile_snapshot_id: UUID
    criteria_version_id: UUID


class FactProof(Contract):
    source_fact_id: UUID
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    requirement_ids: tuple[UUID, ...]


class MissingRequirement(Contract):
    requirement_id: UUID
    statement: str = Field(min_length=1, max_length=1000)
    status: Literal["partial", "missing", "unknown"]


class RecommendationEvidence(Contract):
    pins: RecommendationPins
    facts: tuple[FactProof, ...] = Field(min_length=1)
    missing_requirements: tuple[MissingRequirement, ...]


class Registration(Contract):
    profile_snapshot_id: UUID
    opportunity_version_id: UUID | None = None
    artifacts: Annotated[tuple[Artifact, ...], Field(min_length=1, max_length=2)]

    @model_validator(mode="after")
    def distinct_artifacts(self) -> Self:
        if len({item.format for item in self.artifacts}) != len(self.artifacts):
            raise ValueError("each artifact must use a distinct format")
        if len({item.object_key for item in self.artifacts}) != len(self.artifacts):
            raise ValueError("each artifact must use a distinct object key")
        return self


class RecommendationRegistration(Registration):
    recommendation: RecommendationEvidence


class Version(Registration):
    resume_id: UUID
    version: int = Field(strict=True, gt=0)
    created_at: AwareDatetime
    recommendation: RecommendationEvidence | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class VersionPage(Contract):
    items: tuple[Version, ...]
    next_after: int | None = None


class ApprovalRequest(Contract):
    approved: Literal[True]
    pdf_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class Approval(Contract):
    approved_at: AwareDatetime
    pdf_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class ResumeExportCursor(Contract):
    resume_id: UUID
    version: int = Field(ge=1, le=2**31 - 1)


class OwnedResumeVersion(Contract):
    version: Version
    approval: Approval | None


class OwnedResumeVersionPage(Contract):
    items: tuple[OwnedResumeVersion, ...]
    next_after: ResumeExportCursor | None = None


class VersionReview(Contract):
    version: Version
    current: bool
    approval: Approval | None
    eligible_for_package: bool
