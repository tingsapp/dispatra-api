from datetime import datetime
from typing import Literal
from uuid import UUID
from pydantic import BaseModel, ConfigDict, Field
from app.schemas import Input


class CandidateMetrics(BaseModel):
    zone: str | None = None
    zone_match: bool = False
    zone_fit: Literal['RETURN_LOAD', 'BOTH', 'ONE', 'NONE'] | None = Field(default=None,
        description="The Order's first pickup and drop-off zones against the driver's, best first: RETURN_LOAD (the Route delivers in the pickup zone and the Order drops off where the vehicle parks); for a driver with a Route, BOTH (the Route already delivers in the drop-off zones and the pickup is in the driver's zones), ONE (only the drop-off zones) or NONE (the Route delivers elsewhere, so a free driver comes first); for a free driver, BOTH, ONE or NONE against where the vehicle parks and where the driver is; null when the Order has no zone. Zones come from the Order's Zone Rate Card, else the company's default Zone Rate Card")
    pickup_zone: str | None = Field(default=None, description="Name of the Order's first pickup zone")
    dropoff_zones: list[str] = Field(default_factory=list, description="Names of the Order's drop-off zones")
    late_minutes: float = Field(default=0, description='Lateness this Order adds to the Route when no on-time plan exists; drivers who arrive on time rank first')
    spread_tier: Literal[0, 1] = Field(default=0, description="1 when the company's Spread work is on and the driver has open Orders; drivers with none rank first after zone fit")
    direction: str = 'UNKNOWN'
    heading_match: Literal['SAME', 'SIDEWAYS', 'OPPOSITE'] | None = Field(default=None,
        description="The driver's Route corridor (the pickup-to-drop-off direction of its first Order over 2 km, fixed as Orders join) against the Order's: SAME within 45 degrees, OPPOSITE from 135; null with no Route, a Route of short trips, or an Order under 2 km. Ranks SAME, then null, then SIDEWAYS, then OPPOSITE")
    pickup_near: bool | None = Field(default=None, description="Pickup within 5 km of the driver or a remaining stop, or in the same Zone Rate Card zone")
    dropoff_near: bool | None = Field(default=None, description="A drop-off within 5 km of, or in the same zone as, a remaining drop-off; null without a route")
    on_the_way: bool = Field(default=False, description='Same direction with the pickup near and no drop-off off the route')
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
