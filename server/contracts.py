"""Application contracts. Importable without HTTP, MCP or a vendor SDK."""
from __future__ import annotations

from typing import Annotated, Any, Literal
from pydantic import BaseModel, ConfigDict, Field

CONTRACT_REVISION = 1

class Contract(BaseModel):
    model_config = ConfigDict(extra='forbid', allow_inf_nan=False)

class ServiceError(Exception):
    def __init__(self, code: Literal['invalid', 'unsupported', 'forbidden', 'conflict', 'stale', 'unavailable', 'missing'], message: str):
        super().__init__(message)
        self.code = code
        self.message = message

class Caller(Contract):
    id: str = Field(min_length=1, max_length=128)

class ControlRequest(Contract):
    takeover: bool = False
    reviewed_recovery: bool = False

class MapContext(Contract):
    mid: str
    frame_id: str
    revision: dict[str, Any]

class MoveArguments(Contract):
    direction: Literal['forward', 'backward', 'turnLeft', 'turnRight', 'turnAround']
    pulses: int = Field(default=1, ge=1, le=10, strict=True)

class TurnArguments(Contract):
    direction: Literal['left', 'right']
    degrees: float = Field(gt=0, le=360)

class RoomArguments(Contract):
    rooms: list[Annotated[str, Field(min_length=1, max_length=128)]] = Field(min_length=1, max_length=256)
    count: int = Field(default=1, ge=1, strict=True)

class PointArguments(Contract):
    x: int = Field(strict=True)
    y: int = Field(strict=True)

class ModeArguments(Contract):
    mode: str = Field(min_length=1)

class EmptyArguments(Contract):
    pass

class RawArguments(Contract):
    rcp: str = Field(min_length=1, max_length=128)
    body: Any = None

class ActionBase(Contract):
    request_id: str = Field(min_length=1, max_length=128)
    expected_instance_id: str
    expected_connection_generation: int = Field(ge=0, strict=True)
    expected_map_revision: MapContext | None = None

class MoveAction(ActionBase):
    operation: Literal['move']
    arguments: MoveArguments

class TurnAction(ActionBase):
    operation: Literal['turn']
    arguments: TurnArguments

class RoomsAction(ActionBase):
    operation: Literal['clean_rooms']
    arguments: RoomArguments

class PointAction(ActionBase):
    operation: Literal['clean_at_point', 'navigate_to']
    arguments: PointArguments

class ModeAction(ActionBase):
    operation: Literal['work_mode']
    arguments: ModeArguments

class SimpleAction(ActionBase):
    operation: Literal['automatic_clean', 'return_to_station']
    arguments: EmptyArguments = Field(default_factory=EmptyArguments)

class RawAction(ActionBase):
    operation: Literal['raw']
    arguments: RawArguments

ActionRequest = Annotated[MoveAction | TurnAction | RoomsAction | PointAction | ModeAction | SimpleAction | RawAction, Field(discriminator='operation')]
ActionState = Literal['accepted', 'running', 'stopping', 'succeeded', 'failed', 'canceled', 'unknown']

class Reading(Contract):
    value: Any = None
    received_at: float | None = None
    measured_at: float | None = None
    source: str = 'driver_event'
    fresh: bool = False

class Observation(Contract):
    instance_id: str
    connection_generation: int
    sequence: int
    generated_at: float
    connected: bool
    device: dict[str, Any]
    capabilities: dict[str, Any]
    control_owner: str | None = None
    unreconciled: bool = False
    readings: dict[str, Reading]
    map: MapContext | None = None
    current_action: str | None = None
    state: dict[str, Any]

class Description(Contract):
    contract_revision: int = CONTRACT_REVISION
    instance_id: str
    brand: str
    profile: str
    policy: dict[str, Any]
    declared_capabilities: dict[str, Any]
    effective_capabilities: dict[str, Any]
    brands: list[dict[str, Any]] = Field(default_factory=list)

class ActionRecord(Contract):
    id: str
    caller_id: str
    request: ActionRequest
    state: ActionState = 'accepted'
    connection_generation: int
    created_at: float
    updated_at: float
    completed_at: float | None = None
    acknowledgement: Literal['accepted', 'rejected', 'unknown'] = 'unknown'
    observed_result: dict[str, Any] = Field(default_factory=dict)
    reason: str | None = None

class Preview(Contract):
    request: ActionRequest
    effect: str
    dispatches: bool = False

class StopResult(Contract):
    local_cancellation: bool = False
    attempted: bool
    acknowledgement: Literal['accepted', 'rejected', 'unknown'] = 'unknown'
    observed_interruption: bool = False
    effect: str = 'unknown'
    errors: list[str] = Field(default_factory=list)

class ControlResult(Contract):
    owner: str | None
    unreconciled: bool = False
