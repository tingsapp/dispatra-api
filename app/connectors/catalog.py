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
    kind: str = 'eld'
    credential_fields: tuple[tuple[str, str, bool], ...] = ()

PROVIDERS = (
    Provider('samsara', 'Samsara', 'SA', 'Connect your Samsara ELD. Drivers’ hours of service are checked when matching loads.', 'bearer', 'eld', (('api_key', 'Samsara API token', True),)),
    # A stand-in board with invented loads (github.com/tingsapp/test-loadboard) for trying the load board flow before a
    # real board account exists. It speaks the same connector contract a real board will.
    Provider('testboard', 'Test Load Board', 'TLB', 'Invented loads for trying the load board flow. Loads found near your trucks appear on the Monitor as drafts.', 'api_key', 'load_board',
        (('base_url', 'Board address', False), ('api_key', 'API key', True))),
)
LOAD_BOARDS = tuple(item.id for item in PROVIDERS if item.kind == 'load_board')
BY_ID = {item.id: item for item in PROVIDERS}
