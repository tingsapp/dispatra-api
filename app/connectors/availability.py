"""Non-secret provider availability shared by owner and dispatcher."""
from sqlalchemy import select, text
from .models import ProviderControl
from .catalog import BY_ID

def enabled(db, provider: str, lock=False) -> bool:
    if lock:lock_provider(db,provider,shared=True)
    query=select(ProviderControl.enabled).where(ProviderControl.provider == provider)
    return provider in BY_ID and db.scalar(query) is True

def lock_provider(db,provider,shared=False):
    function='pg_advisory_xact_lock_shared' if shared else 'pg_advisory_xact_lock'
    db.execute(text(f'SELECT {function}(hashtextextended(:scope,0))'),{'scope':'connector-provider:'+provider})
