"""CRM adapters (section 8). Local (crm_records table + CSV export) is the default and the only one wired.

HubSpot and Pipedrive adapters are written but not enabled: set CRM_PROVIDER=hubspot|pipedrive and the
token env var (HUBSPOT_TOKEN / PIPEDRIVE_TOKEN, plus PIPEDRIVE_DOMAIN optionally) when the connector is
ready. Without a token they raise NotConfigured; tokens are never logged or stored."""
from __future__ import annotations

from datetime import datetime, timezone

from .base import STAGES, CRMError, CRMProvider, NotConfigured  # noqa: F401


def now_iso() -> str:
    try:
        from .. import clock
        return clock.now_iso()
    except Exception:   # clock not built yet (parallel build) -> real UTC time
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def now_dt() -> datetime:
    try:
        from .. import clock
        return clock.now()
    except Exception:
        return datetime.now(timezone.utc)


def remote_allowed() -> bool:
    """An outside CRM is only written from the two real databases: data/leads.db (real) and data/dummy.db
    (demo data, labelled "[Demo]" in the CRM). The offline demo, tests and any temp database use the local CRM,
    so fake companies never reach Zoho."""
    from ... import config as core, dataset
    if core.DEMO:
        return False
    try:
        db_path = core.DB_PATH.resolve()
        return db_path in (dataset.REAL_DB.resolve(), dataset.DUMMY_DB.resolve())
    except OSError:
        return False


def get_provider(name: str | None = None) -> CRMProvider:
    from .. import config
    if name is None:   # the configured CRM: outside CRMs only from the real/dummy databases
        name = (config.CRM_PROVIDER or "local").strip().lower()
        if name != "local" and not remote_allowed():
            name = "local"
    name = name.strip().lower()
    if name == "hubspot":
        from .hubspot import HubSpotCRM
        return HubSpotCRM()
    if name == "pipedrive":
        from .pipedrive import PipedriveCRM
        return PipedriveCRM()
    if name == "zoho":
        from .zoho import ZohoCRM
        return ZohoCRM()
    from .local import LocalCRM
    return LocalCRM()
