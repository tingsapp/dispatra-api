"""Explicit, additive company seed: settings and the standard equipment list. Never reads browser storage.

Local-delivery rate cards, service levels, accessorials and package types were retired 2026-12-31."""
import argparse
import json
from pathlib import Path
from uuid import uuid5, NAMESPACE_URL
from sqlalchemy import select
from sqlalchemy.orm import Session
from app.database import engine, context
from app.models import Organization, User
from app.services import audit
from .models import Catalog, Settings
from .schemas import SettingsData, CatalogData, default_work_hours
from .common import company_lock

SEED = json.loads((Path(__file__).parent / 'seeds/demo_equipment_v1.json').read_text())


def stable_id(org, source):
    # The namespace keeps the ids earlier seeds gave, so a reseed finds what is there.
    return uuid5(NAMESPACE_URL, f'dispatra:{org}:pricing-v1:{source}')


def seed_company(db, actor, organization=None):
    organization = organization or db.get(Organization, actor.organization_id)
    from types import SimpleNamespace
    company_lock(db, SimpleNamespace(organization_id=organization.id))
    org_id = organization.id
    if not db.scalar(select(Settings).where(Settings.organization_id == org_id)):
        tax = SEED['billing']['companyTax']
        data = SettingsData(company_name=organization.name, work_hours=default_work_hours(),
            gst_enabled=tax['enabled'], gst_percent=tax['ratePercent'],
            provincial_enabled=tax['provincialEnabled'], provincial_percent=tax['provincialRatePercent'],
            maximum_active_orders=SEED['billing']['dispatch']['maxActiveOrdersPerDriver'])
        db.add(Settings(id=stable_id(org_id, 'settings'), organization_id=org_id, data=data.model_dump(mode='json')))
    created = 0
    for source in SEED['catalogue']['vehicles']:
        code = source.get('code', source['id'])
        if db.scalar(select(Catalog.id).where(Catalog.organization_id == org_id, Catalog.code == code, Catalog.kind == 'VEHICLE_TYPE')):
            continue
        equipment = [item.upper().replace(' ', '_') for item in source.get('equipment', [])] or (['LIFTGATE'] if source.get('hasLiftgate') else [])
        data = CatalogData(name=source['name'], description=source.get('description', ''), payload_kg=source['payloadCapacityKg'],
            volume_m3=source.get('cargoVolumeCbm'), length_cm=source.get('cargoLengthCm'), width_cm=source.get('cargoWidthCm'),
            height_cm=source.get('cargoHeightCm'), pallet_capacity=source['palletCapacity'], equipment=equipment,
            road_profile=source['roadProfile'])
        db.add(Catalog(id=stable_id(org_id, source['id']), organization_id=org_id, kind='VEHICLE_TYPE', code=code,
            active=source['active'], data=data.model_dump(mode='json')))
        created += 1
    db.flush()
    audit(db, actor, 'company.seeded', org_id, org_id)
    return {'seed_version': SEED['version'], 'created': created}


def main():
    parser = argparse.ArgumentParser(description='Add the standard equipment list to one existing company without overwriting edits.')
    parser.add_argument('--company', required=True)
    args = parser.parse_args()
    with Session(engine) as db, db.begin():
        org = db.scalar(select(Organization).where(Organization.slug == args.company))
        if not org: parser.error('Company does not exist; create it through the platform API first.')
        context(db, org.id)
        actor = db.scalar(select(User).where(User.organization_id == org.id, User.role == 'DISPATCHER', User.active.is_(True)))
        if not actor: parser.error('Company has no active dispatcher.')
        print(json.dumps(seed_company(db, actor, org)))


if __name__ == '__main__': main()
