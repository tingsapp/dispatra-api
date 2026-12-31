"""Public catalogue. Provider access is activated separately from shipping a card.

TMS order connectors (Rose Rocket, CartonCloud, Truckbase, Tailwind, AscendTMS and the legacy ones) were retired
2026-12-31; their saved rows stay in the database and are no longer listed or synced.
"""
from dataclasses import dataclass

@dataclass(frozen=True)
class Provider:
    id: str
    name: str
    initials: str
    description: str
    auth: str
    credential_fields: tuple[tuple[str, str, bool], ...] = ()

PROVIDERS = (
    Provider('samsara', 'Samsara', 'SA', 'Connect your Samsara ELD. Drivers’ hours of service are checked when matching loads.', 'bearer', (('api_key', 'Samsara API token', True),)),
)
BY_ID = {item.id: item for item in PROVIDERS}
