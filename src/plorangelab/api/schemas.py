"""Define Pydantic request and response models for the API.

Provides validation and serialization contracts for analysis sessions,
player ranges, boards, filters, equity calculations, and user authentication.

Equity streaming models describe server-sent events (SSE).
"""

from __future__ import annotations

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, SecretStr

from plorangelab.equity.results import StopReason
from plorangelab.services.equity_job import JobStatus
from plorangelab.types import Mode


class ModeRequest(BaseModel):
    mode: Mode


class BoardRequest(BaseModel):
    """Request to update or clear the shared community board.

    A null board clears the current board and returns players to
    preflop. Non-null board strings are validated and encoded by
    the range-management layer.
    """

    board: str | None


class EquityDetails(BaseModel):
    """Describe the execution method and diagnostics of an equity result.

    Includes the calculation method, optional Monte Carlo statistics,
    sampling information, and the reason execution stopped.

    Fields that do not apply to a particular calculation method
    are represented by None.
    """

    method: Literal["exact", "monte-carlo"]
    margins_of_error: dict[int, float | None] | None
    simulations: int | None
    attempts: int | None
    stop_reason: StopReason | None
    sampler: Literal["rejection", "importance"] | None
    effective_samples: float | None


class RangeRequest(BaseModel):
    hands: str


class EquityRequest(BaseModel):
    """Specify requested equity calculation precision.

    The target margin of error must be greater than zero and at
    most 0.005. It is used by the equity engine when performing
    Monte Carlo calculations.
    """

    target_moe: float = Field(gt=0, le=0.005)


class EquityResponse(BaseModel):
    """Return calculated equities mapped to their player slot indices.

    The equities dictionary contains only participating players,
    using their zero-based slot indices as keys.

    Execution details describe the calculation method and
    available diagnostics.
    """

    equities: dict[int, float]
    details: EquityDetails


class RangeResponse(BaseModel):
    hands: int


class WorkspaceResponse(BaseModel):
    workspace_id: str


class FilterCreateRequest(BaseModel):
    expression: str = Field(min_length=1)
    name: str | None = None
    path: tuple[str, ...] = ()


class GroupCreateRequest(BaseModel):
    name: str = Field(min_length=1)
    path: tuple[str, ...] = ()


class SetActiveRequest(BaseModel):
    active: bool


class FilterInfoResponse(BaseModel):
    type: Literal["filter"]
    name: str
    expression: str
    coverage: float
    active: bool


class FilterGroupInfoResponse(BaseModel):
    """Represent a filter group and its recursively nested children.

    The filters dictionary maps child names to either individual
    filter metadata or nested group metadata.

    The type field distinguishes groups from individual filters
    when interpreting the serialized tree.
    """

    type: Literal["group"]
    name: str
    coverage: float
    active: bool
    filters: dict[str, FilterInfoResponse | FilterGroupInfoResponse]


class PlayerFilterSnapshotResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    base_hands: int
    filtered_hands: int
    filtered_coverage: float
    filters: dict[str, FilterInfoResponse | FilterGroupInfoResponse]


class BoardResponse(BaseModel):
    """Return current-street snapshots for all six player slots.

    Snapshots include base and filtered hand counts, weighted coverage
    relative to the current street's base range, and the complete
    filter tree.

    Player slot order is preserved, with None for empty slots.
    """

    players: list[PlayerFilterSnapshotResponse | None]


class EquityDetailsSSE(BaseModel):
    """Describe the execution method and diagnostics of an equity result
    or intermediate progress.

    Includes the calculation method, equities, optional Monte Carlo statistics,
    sampling information, and the reason execution stopped.

    Fields that do not apply to a particular calculation method
    are represented by None.
    """

    model_config = ConfigDict(from_attributes=True)

    equities: dict[int, float]
    method: Literal["exact", "monte-carlo"]
    margins_of_error: dict[int, float | None] | None
    simulations: int | None
    attempts: int | None
    stop_reason: StopReason | None
    sampler: Literal["rejection", "importance"] | None
    effective_samples: float | None


class EquityStreamEvent(BaseModel):
    job_id: str
    status: JobStatus
    error: str | None = None
    details: EquityDetailsSSE | None = None


class EquityResponseSSE(BaseModel):
    status: Literal["starting", "cancelling"]
    job_id: str


class RegisterUserRequest(BaseModel):
    """Validate registration credentials before passing them to the service.

    Passwords use SecretStr to mask their representation. Usernames are
    normalized by the service rather than this model.
    """

    username: str = Field(
        min_length=3,
        max_length=32,
        pattern=r"^[a-zA-Z0-9_]+$",
    )
    password: SecretStr = Field(
        min_length=8,
        max_length=128,
    )


class LoginRequest(BaseModel):
    """Validate login credentials without applying registration password rules.

    Non-empty passwords shorter than the registration minimum are accepted
    for verification. Passwords are not normalized.
    """

    username: str = Field(
        min_length=3,
        max_length=32,
        pattern=r"^[a-zA-Z0-9_]+$",
    )
    password: SecretStr = Field(
        min_length=1,
        max_length=128,
    )


class CurrentUserResponse(BaseModel):
    """Return the user ID associated with a valid authentication session."""

    user_id: UUID
