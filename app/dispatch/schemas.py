from datetime import datetime
from typing import Literal
from uuid import UUID
from pydantic import BaseModel, ConfigDict, Field
from app.schemas import Input


class CandidateMetrics(BaseModel):
    awaiting_duty: bool = False
    zone: str | None = None
    zone_match: bool = False
    home_zone_match: bool | None = Field(default=None,
        description='Morning pass for a Zone Rate Card Order: whether the vehicle parks in the zone of its first pickup; null when the rule does not apply')
    direction: str = 'UNKNOWN'
    heading_match: Literal['SAME', 'SIDEWAYS', 'OPPOSITE'] | None = Field(default=None,
        description="The driver's travel (toward the end of their remaining stops, else GPS heading) against the Order's pickup-to-drop-off direction; null when parked with no route or for a trip under 2 km")
    pickup_near: bool | None = Field(default=None, description="Pickup within 5 km of the driver or a remaining stop, or in the same Zone Rate Card zone")
    dropoff_near: bool | None = Field(default=None, description="A drop-off within 5 km of, or in the same zone as, a remaining drop-off; null without a route")
    on_the_way: bool = Field(default=False, description='Same direction with the pickup near and no drop-off off the route: ranked first unless it adds 15+ minutes more than the quickest driver')
    worked_minutes: float = 0
    remaining_minutes: float = 0
    completed_orders: int = 0
    workload_ratio: float = 0
    live_insertion: bool = False
    road_verified: bool = False
    extra_minutes: float = Field(description='Estimated extra fleet driving: trip to pickup plus the Order, or the increase of a planned Route')
    extra_wait_minutes: float = Field(default=0, description='Additional idle wait time between stops introduced when joining a Route')
    deadhead_km: float | None = Field(description='Straight-line distance from the driver to the first pickup')
    position: Literal['GPS', 'PARKING', 'HOME'] | None = Field(description='GPS or vehicle parking address; HOME is retained only for historical decisions')
    route_orders: int = Field(description='Orders already on the planned Route this Order would join')
    slack_minutes: int | None = Field(description='Minutes between planned delivery and the earliest delivery deadline')
    preferred: bool
    exact_vehicle_type: bool


class Candidate(BaseModel):
    driver_id: UUID
    driver_name: str
    driver_number: str
    vehicle_id: UUID
    vehicle_name: str
    route_id: UUID | None
    route_version: int | None = None
    planned_at: datetime
    first_arrival: datetime
    metrics: CandidateMetrics
    facts: list[str]
    score: float
    reason: str


class Exclusion(BaseModel):
    driver_id: UUID
    driver_name: str
    driver_number: str
    reason: str


class DecisionView(BaseModel):
    """One Dispatch agent evaluation. Travel is the built-in estimate; assignment re-checks with road travel."""
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    version: int
    order_id: UUID
    order_version: int
    mode: Literal['AUTO', 'MANUAL']
    status: Literal['SUGGESTED', 'ASSIGNED', 'NO_CANDIDATE']
    ranked_by: Literal['AI', 'RULES']
    summary: str
    candidates: list[Candidate] = Field(description='Feasible drivers, best first')
    excluded: list[Exclusion] = Field(description='Drivers that failed a hard check, with the reason')
    driver_id: UUID | None
    decided_by: UUID | None = Field(description='Dispatcher who asked or approved; null when the agent assigned in AUTO mode')
    error_code: str | None = Field(description='Why AI ranking was unavailable and rules were used')
    created_at: datetime


class DecisionApproval(Input):
    version: int = Field(ge=1)
    driver_id: UUID
