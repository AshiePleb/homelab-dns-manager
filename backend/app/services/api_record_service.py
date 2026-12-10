"""Create plain DNS records (no Caddy proxy) on behalf of an API key."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import ApiKey, Domain, DNSRecord, LogLevel
from app.services.api_key_service import ensure_dns_limit
from app.services.cloudflare_service import get_cloudflare_service
from app.services.settings_service import log_activity

ALLOWED_RECORD_TYPES = {"A", "AAAA", "CNAME", "TXT"}


def _normalize_hostname(hostname: str) -> str:
    return hostname.strip().lower().rstrip(".")


def _find_domain(hostname: str, domains: list[Domain]) -> Domain | None:
    """Pick the synced zone that is the longest suffix match for hostname."""
    best: Domain | None = None
    for d in domains:
        zone = d.name.lower().rstrip(".")
        if hostname == zone or hostname.endswith(f".{zone}"):
            if best is None or len(zone) > len(best.name):
                best = d
    return best


async def create_api_dns_record(
    db: AsyncSession,
    api_key: ApiKey,
    *,
    hostname: str,
    record_type: str,
    content: str,
    proxied: bool = False,
    ttl: int = 1,
) -> DNSRecord:
    host = _normalize_hostname(hostname)
    rtype = record_type.strip().upper()
    value = content.strip()

    if not host:
        raise ValueError("hostname is required")
    if rtype not in ALLOWED_RECORD_TYPES:
        raise ValueError(f"record_type must be one of {', '.join(sorted(ALLOWED_RECORD_TYPES))}")
    if not value:
        raise ValueError("content is required")
    if (rtype == "A" and "." not in value) or (rtype == "AAAA" and ":" not in value):
        raise ValueError(f"content must be a valid {rtype} address")
    if proxied and rtype == "TXT":
        proxied = False
    if ttl < 1:
        ttl = 1

    domains = list((await db.execute(select(Domain))).scalars().all())
    domain = _find_domain(host, domains)
    if not domain:
        raise ValueError(f"No synced domain matches {host}. Sync zones in the dashboard first.")

    # Never let API keys touch the main site (apex / www) — same protection as DDNS.
    zone = domain.name.lower().rstrip(".")
    if host in (zone, f"www.{zone}"):
        raise ValueError(f"{host} is protected (main site) and cannot be changed via the API")

    duplicate = await db.execute(
        select(DNSRecord).where(
            DNSRecord.domain_id == domain.id,
            DNSRecord.hostname == host,
            DNSRecord.record_type == rtype,
        )
    )
    if duplicate.scalar_one_or_none():
        raise ValueError(f"A {rtype} record for {host} already exists")

    await ensure_dns_limit(db, api_key)

    cf = await get_cloudflare_service(db)
    if not cf:
        raise ValueError("Cloudflare is not configured")

    try:
        cf_rec = await cf.create_record(
            domain.zone_id,
            {
                "type": rtype,
                "name": host,
                "content": value,
                "ttl": ttl,
                "proxied": proxied,
            },
        )
    except Exception as e:
        raise ValueError(f"Cloudflare rejected the record: {e}") from e

    record = DNSRecord(
        domain_id=domain.id,
        api_key_id=api_key.id,
        cloudflare_record_id=cf_rec["id"],
        hostname=host,
        record_type=rtype,
        content=value,
        proxied=proxied,
        managed=False,
        app_created=True,
        ttl=ttl,
    )
    db.add(record)
    await db.flush()

    await log_activity(
        db,
        "dns",
        f"API key '{api_key.name}' created {rtype} record {host}",
        LogLevel.SUCCESS,
        details={"hostname": host, "record_type": rtype, "content": value, "api_key_id": api_key.id},
    )
    return record
