from importlib.metadata import version

from .client import STALWART, StalwartClient
from .registry import ROOT, Group, _op

# ── Client singleton ──────────────────────────────────────────────────

_client: StalwartClient | None = None


def _get_client() -> StalwartClient:
    global _client
    if _client is None:
        _client = StalwartClient()
    return _client


def _ok(data):
    if data is None:
        return {"status": "ok"}
    return data


# Stalwart >= 0.16 exposes management as a generic registry of typed
# objects, each with x:{Type}/get, x:{Type}/set and (for non-singleton
# objects) x:{Type}/query under the urn:stalwart:jmap capability.

# Principal-style object types addressable through the principal helpers.
_PRINCIPAL_TYPES = {
    "account": "Account",
    "domain": "Domain",
    "tenant": "Tenant",
    "role": "Role",
    "mailingList": "MailingList",
    "apiKey": "ApiKey",
    "oauthClient": "OAuthClient",
    "appPassword": "AppPassword",
}

_QUERYABLE_TYPES = [
    "Account", "AcmeProvider", "Action", "AiModel", "Alert", "AllowedIp",
    "ApiKey", "AppPassword", "Application", "ArchivedItem", "ArfExternalReport",
    "BlockedIp", "Certificate", "ClusterNode", "ClusterRole", "Directory",
    "DkimSignature", "DmarcExternalReport", "DmarcInternalReport", "DnsServer",
    "Domain", "EventTracingLevel", "HttpLookup", "Log", "MailingList",
    "MaskedEmail", "MemoryLookupKey", "MemoryLookupKeyValue", "Metric",
    "MtaConnectionStrategy", "MtaDeliverySchedule", "MtaHook",
    "MtaInboundThrottle", "MtaMilter", "MtaOutboundThrottle", "MtaQueueQuota",
    "MtaRoute", "MtaTlsStrategy", "MtaVirtualQueue", "NetworkListener",
    "OAuthClient", "PublicKey", "QueuedMessage", "Role", "SieveSystemScript",
    "SieveUserScript", "SpamDnsblServer", "SpamFileExtension", "SpamRule",
    "SpamTag", "SpamTrainingSample", "StoreLookup", "Task", "Tenant",
    "TlsExternalReport", "TlsInternalReport", "Trace", "Tracer", "WebHook",
]

_SINGLETON_TYPES = [
    "AccountPassword", "AccountSettings", "AddressBook", "Asn",
    "Authentication", "BlobStore", "Bootstrap", "Cache", "Calendar",
    "CalendarAlarm", "CalendarScheduling", "Coordinator", "DataRetention",
    "DataStore", "DkimReportSettings", "DmarcReportSettings", "DnsResolver",
    "DsnReportSettings", "Email", "Enterprise", "FileStorage", "Http",
    "HttpForm", "Imap", "InMemoryStore", "Jmap", "Metrics", "MetricsStore",
    "MtaExtensions", "MtaInboundSession", "MtaOutboundStrategy",
    "MtaStageAuth", "MtaStageConnect", "MtaStageData", "MtaStageEhlo",
    "MtaStageMail", "MtaStageRcpt", "MtaSts", "OidcProvider",
    "ReportSettings", "Search", "SearchStore", "Security", "SenderAuth",
    "Sharing", "SieveSystemInterpreter", "SieveUserInterpreter",
    "SpamClassifier", "SpamDnsblSettings", "SpamLlm", "SpamPyzor",
    "SpamSettings", "SpfReportSettings", "SystemSettings", "TaskManager",
    "TlsReportSettings", "TracingStore", "WebDav",
]

_SLIM_PRINCIPAL = {"id", "name", "@type", "type", "description", "emailAddress", "aliases", "isEnabled"}


def _slim(item: dict, fields: set) -> dict:
    return {k: v for k, v in item.items() if k in fields}


def _slim_list(items: list, fields: set) -> list:
    return [_slim(i, fields) for i in items if isinstance(i, dict)]


def _obj(type: str) -> str:
    """Validate an object type name and return it in wire (PascalCase) form."""
    if type in _QUERYABLE_TYPES or type in _SINGLETON_TYPES:
        return type
    for t in _QUERYABLE_TYPES + _SINGLETON_TYPES:
        if t.lower() == type.lower():
            return t
    raise ValueError(f"Unknown object type {type!r}. Use ListObjectTypes to see valid types.")


def _query(type: str, filter: dict | None = None, sort: list | None = None,
           position: int | None = None, limit: int | None = None,
           calculate_total: bool = False) -> dict:
    if type in _SINGLETON_TYPES:
        raise ValueError(f"{type} is a singleton object type; use get with id \"singleton\"")
    args: dict = {}
    if filter is not None:
        args["filter"] = filter
    if sort is not None:
        args["sort"] = sort
    if position is not None:
        args["position"] = position
    if limit is not None:
        args["limit"] = limit
    if calculate_total:
        args["calculateTotal"] = True
    return _get_client().jmap_one(f"x:{type}/query", args)


def _get(type: str, ids: list | None, properties: list | None = None) -> dict:
    args: dict = {"ids": ids}
    if properties is not None:
        args["properties"] = properties
    return _get_client().jmap_one(f"x:{type}/get", args)


def _query_get(type: str, filter: dict | None = None, position: int | None = None,
               limit: int | None = None, properties: list | None = None) -> dict:
    q = _query(type, filter=filter, position=position, limit=limit, calculate_total=True)
    ids = q.get("ids", [])
    items = _get(type, ids, properties).get("list", []) if ids else []
    return {"total": q.get("total"), "list": items}


def _set(type: str, create: dict | None = None, update: dict | None = None,
         destroy: list | None = None) -> dict:
    args: dict = {}
    if create is not None:
        args["create"] = create
    if update is not None:
        args["update"] = update
    if destroy is not None:
        args["destroy"] = destroy
    return _get_client().jmap_one(f"x:{type}/set", args)


def _action(payload: dict) -> dict:
    """Run a one-shot server action via x:Action/set."""
    result = _set("Action", create={"a": payload})
    created = result.get("created") or {}
    not_created = result.get("notCreated") or {}
    if not_created:
        return {"status": "failed", "error": not_created.get("a")}
    return _ok(created.get("a"))


def _task(payload: dict) -> dict:
    """Schedule a server task via x:Task/set."""
    result = _set("Task", create={"t": payload})
    not_created = result.get("notCreated") or {}
    if not_created:
        return {"status": "failed", "error": not_created.get("t")}
    return _ok((result.get("created") or {}).get("t"))


# ── Groups ────────────────────────────────────────────────────────────

stalwart_read = Group(
    "stalwart_read",
    "Query Stalwart mail server data (safe, read-only).\n\n"
    "Call with operation=\"$help\" to list all available read operations.\n"
    "Otherwise pass the operation name and a JSON object with parameters.\n\n"
    "Example: stalwart_read(operation=\"$ListPrincipals\", "
    "params={\"type\": \"account\", \"limit\": 20})",
)

stalwart_write = Group(
    "stalwart_write",
    "Create or update Stalwart resources (non-destructive).\n\n"
    "Call with operation=\"$help\" to list all available write operations.\n"
    "Otherwise pass the operation name and a JSON object with parameters.\n\n"
    "Example: stalwart_write(operation=\"$CreatePrincipal\", "
    "params={\"type\": \"account\", \"object\": {\"@type\": \"User\", \"name\": \"user\"}})",
)

stalwart_delete = Group(
    "stalwart_delete",
    "Delete Stalwart resources (destructive, irreversible).\n\n"
    "Every operation here permanently removes data and requires confirm=true; "
    "a call without it is refused so a single mis-fired tool call cannot "
    "destroy anything.\n\n"
    "Call with operation=\"$help\" to list all available delete operations.\n"
    "Otherwise pass the operation name, a JSON object with parameters, and "
    "confirm=true.\n\n"
    "Example: stalwart_delete(operation=\"$DeletePrincipal\", "
    "params={\"type\": \"account\", \"id\": \"a\"}, confirm=true)",
    requires_confirm=True,
)

stalwart_admin = Group(
    "stalwart_admin",
    "Stalwart admin operations: reload, updates, diagnostics, maintenance.\n\n"
    "Call with operation=\"$help\" to list all available admin operations.\n"
    "Otherwise pass the operation name and a JSON object with parameters.\n\n"
    "Example: stalwart_admin(operation=\"$ReloadConfig\", params={})",
)


# ── ROOT ──────────────────────────────────────────────────────────────

@_op(ROOT)
def stalwart_version():
    """Get the Stalwart MCP server version and service status."""
    _get_client().get_text("/healthz/live")
    return {"mcp": version("stalwart-mcp"), "service": {"status": "ok"}}


# ── stalwart_read ─────────────────────────────────────────────────────

@_op(stalwart_read)
def list_object_types():
    """List all registry object types usable with GetObjects/QueryObjects/SetObjects. Singleton types use id "singleton" and cannot be queried."""
    return {"queryable": _QUERYABLE_TYPES, "singleton": _SINGLETON_TYPES}


@_op(stalwart_read)
def get_objects(type: str, ids: list | None = None, properties: list | None = None):
    """Get registry objects of any type by id (ids=null returns all, up to server limit). For singleton types pass ids=["singleton"] or null."""
    t = _obj(type)
    if t in _SINGLETON_TYPES and not ids:
        ids = ["singleton"]
    return _ok(_get(t, ids, properties))


@_op(stalwart_read)
def query_objects(
    type: str,
    filter: dict | None = None,
    sort: list | None = None,
    position: int | None = None,
    limit: int = 20,
):
    """Query registry object ids. filter: {"prop": value} for equality or {"propIsGreaterThan": value} (also LessThan, GreaterThanOrEqual, LessThanOrEqual). sort: [{"property": "...", "isAscending": true}]."""
    return _ok(_query(_obj(type), filter=filter, sort=sort, position=position,
                      limit=limit, calculate_total=True))


@_op(stalwart_read)
def list_principals(
    type: str = "account",
    text: str | None = None,
    position: int | None = None,
    limit: int = 20,
):
    """List principals. type: account,domain,tenant,role,mailingList,apiKey,oauthClient,appPassword. text: filter."""
    obj = _PRINCIPAL_TYPES.get(type)
    if obj is None:
        raise ValueError(f"type must be one of {sorted(_PRINCIPAL_TYPES)}")
    filter = {"text": text} if text else None
    result = _query_get(obj, filter=filter, position=position, limit=limit)
    result["list"] = _slim_list(result["list"], _SLIM_PRINCIPAL)
    return result


@_op(stalwart_read)
def show_principal(id: str, type: str = "account"):
    """Get full principal details by ID. type: account,domain,tenant,role,mailingList,apiKey,oauthClient,appPassword."""
    obj = _PRINCIPAL_TYPES.get(type)
    if obj is None:
        raise ValueError(f"type must be one of {sorted(_PRINCIPAL_TYPES)}")
    return _ok(_get(obj, [id]))


@_op(stalwart_read)
def get_dns_records(domain: str):
    """Get the DNS zone (MX, SPF, DKIM, DMARC, SRV, TLSA...) Stalwart expects for a domain, as a BIND zone file."""
    q = _query("Domain", filter={"name": domain})
    ids = q.get("ids", [])
    if not ids:
        return {"status": "not_found", "domain": domain}
    got = _get("Domain", ids, ["name", "dnsZoneFile"])
    return _ok(got.get("list", [{}])[0])


@_op(stalwart_read)
def get_queue_status():
    """Get mail queue size (count of queued messages)."""
    q = _query("QueuedMessage", limit=1, calculate_total=True)
    return {"queuedMessages": q.get("total", 0)}


@_op(stalwart_read)
def list_queue_messages(
    text: str | None = None,
    position: int | None = None,
    limit: int = 20,
):
    """List queued messages. text: substring match on sender or recipient."""
    filter = {"text": text} if text else None
    return _ok(_query_get("QueuedMessage", filter=filter, position=position, limit=limit))


@_op(stalwart_read)
def show_queue_message(id: str):
    """Get full details of a queued message."""
    return _ok(_get("QueuedMessage", [id]))


@_op(stalwart_read)
def list_queued_reports(position: int | None = None, limit: int = 20):
    """List outgoing DMARC/TLS aggregate reports queued for delivery."""
    return {
        "dmarc": _query_get("DmarcInternalReport", position=position, limit=limit),
        "tls": _query_get("TlsInternalReport", position=position, limit=limit),
    }


@_op(stalwart_read)
def list_dmarc_reports(position: int | None = None, limit: int = 20):
    """List incoming DMARC reports."""
    return _ok(_query_get("DmarcExternalReport", position=position, limit=limit))


@_op(stalwart_read)
def list_tls_reports(position: int | None = None, limit: int = 20):
    """List incoming TLS reports."""
    return _ok(_query_get("TlsExternalReport", position=position, limit=limit))


@_op(stalwart_read)
def list_arf_reports(position: int | None = None, limit: int = 20):
    """List incoming ARF/abuse reports."""
    return _ok(_query_get("ArfExternalReport", position=position, limit=limit))


@_op(stalwart_read)
def list_dkim_signatures(domain_id: str | None = None, limit: int = 20):
    """List DKIM signatures. Get includes the computed publicKey (DNS TXT value)."""
    filter = {"domainId": domain_id} if domain_id else None
    return _ok(_query_get("DkimSignature", filter=filter, limit=limit))


@_op(stalwart_read)
def list_logs(position: int | None = None, limit: int = 20):
    """List server logs."""
    return _ok(_query_get("Log", position=position, limit=limit))


@_op(stalwart_read)
def list_metrics(limit: int = 20):
    """List telemetry metrics (enterprise edition only)."""
    return _ok(_query_get("Metric", limit=limit))


@_op(stalwart_read)
def list_traces(position: int | None = None, limit: int = 20):
    """List telemetry traces (enterprise edition only)."""
    return _ok(_query_get("Trace", position=position, limit=limit))


@_op(stalwart_read)
def show_trace(id: str):
    """Get full trace details by ID (enterprise edition only)."""
    return _ok(_get("Trace", [id]))


@_op(stalwart_read)
def list_tasks(position: int | None = None, limit: int = 20):
    """List scheduled/running server tasks."""
    return _ok(_query_get("Task", position=position, limit=limit))


@_op(stalwart_read)
def list_deleted_messages(position: int | None = None, limit: int = 20):
    """List archived (deleted) items available for restore (enterprise edition only). Account-scoped unless the token can impersonate."""
    return _ok(_query_get("ArchivedItem", position=position, limit=limit))


@_op(stalwart_read)
def list_blocked_ips(limit: int = 50):
    """List blocked IP addresses/networks."""
    return _ok(_query_get("BlockedIp", limit=limit))


# ── stalwart_write ────────────────────────────────────────────────────

@_op(stalwart_write)
def set_objects(
    type: str,
    create: dict | None = None,
    update: dict | None = None,
):
    """Create or update registry objects of any type (standard JMAP set). create: {clientId: {object}}. update: {id: {patch}} — patch keys may be JSON-pointer paths. Singleton types use id "singleton"."""
    return _ok(_set(_obj(type), create=create, update=update))


@_op(stalwart_write)
def create_principal(type: str, object: dict):
    """Create a principal. type: account,domain,tenant,role,mailingList,apiKey,oauthClient. object: full body, e.g. account {"@type": "User", "name": "user", "domainId": "...", "credentials": [...]}; domain {"name": "example.com"}. ApiKey/AppPassword creation returns the secret ONCE."""
    obj = _PRINCIPAL_TYPES.get(type)
    if obj is None:
        raise ValueError(f"type must be one of {sorted(_PRINCIPAL_TYPES)}")
    result = _set(obj, create={"new": object})
    not_created = result.get("notCreated") or {}
    if not_created:
        return {"status": "failed", "error": not_created.get("new")}
    return _ok((result.get("created") or {}).get("new"))


@_op(stalwart_write)
def update_principal(id: str, update: dict, type: str = "account"):
    """Update a principal. update: partial object; keys may be JSON-pointer paths like "quotas/storage"."""
    obj = _PRINCIPAL_TYPES.get(type)
    if obj is None:
        raise ValueError(f"type must be one of {sorted(_PRINCIPAL_TYPES)}")
    result = _set(obj, update={id: update})
    not_updated = result.get("notUpdated") or {}
    if not_updated:
        return {"status": "failed", "error": not_updated.get(id)}
    return {"status": "ok", "updated": id}


@_op(stalwart_write)
def start_queue():
    """Resume mail queue processing."""
    return _action({"@type": "ResumeMtaQueue"})


@_op(stalwart_write)
def stop_queue():
    """Pause mail queue processing."""
    return _action({"@type": "PauseMtaQueue"})


@_op(stalwart_write)
def reschedule_message(id: str, next_retry: str | None = None):
    """Reschedule a queued message. next_retry: ISO timestamp (default: now)."""
    from datetime import datetime, timezone

    when = next_retry or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    result = _set("QueuedMessage", update={id: {"nextRetry": when}})
    not_updated = result.get("notUpdated") or {}
    if not_updated:
        return {"status": "failed", "error": not_updated.get(id)}
    return {"status": "ok", "rescheduled": id}


@_op(stalwart_write)
def reschedule_messages(text: str | None = None, limit: int = 100):
    """Bulk reschedule queued messages for immediate retry. text: substring match on sender or recipient."""
    from datetime import datetime, timezone

    filter = {"text": text} if text else None
    ids = _query("QueuedMessage", filter=filter, limit=limit).get("ids", [])
    if not ids:
        return {"status": "ok", "rescheduled": 0}
    when = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    result = _set("QueuedMessage", update={i: {"nextRetry": when} for i in ids})
    return {"status": "ok", "rescheduled": len(result.get("updated") or {}),
            "failed": list((result.get("notUpdated") or {}).keys())}


@_op(stalwart_write)
def generate_dkim(domain_id: str):
    """Generate/rotate DKIM keys for a domain (schedules a DkimManagement task)."""
    return _task({"@type": "DkimManagement", "domainId": domain_id})


@_op(stalwart_write)
def publish_dns(domain_id: str, renew_certificate: bool = False):
    """Publish/refresh a domain's DNS records through the configured DNS provider (schedules a DnsManagement task)."""
    return _task({
        "@type": "DnsManagement",
        "domainId": domain_id,
        "updateRecords": True,
        "onSuccessRenewCertificate": renew_certificate,
    })


@_op(stalwart_write)
def train_spam(message: str, account_id: str | None = None):
    """Train the spam classifier with a spam message (raw RFC 5322). account_id: per-account model."""
    blob = _get_client().upload(message.encode(), "message/rfc822")
    body: dict = {"blobId": blob["blobId"], "isSpam": True, "deleteAfterUse": True}
    if account_id is not None:
        body["accountId"] = account_id
    return _set("SpamTrainingSample", create={"s": body})


@_op(stalwart_write)
def train_ham(message: str, account_id: str | None = None):
    """Train the spam classifier with a ham (not spam) message (raw RFC 5322). account_id: per-account model."""
    blob = _get_client().upload(message.encode(), "message/rfc822")
    body: dict = {"blobId": blob["blobId"], "isSpam": False, "deleteAfterUse": True}
    if account_id is not None:
        body["accountId"] = account_id
    return _set("SpamTrainingSample", create={"s": body})


@_op(stalwart_write)
def classify_spam(
    message: str,
    remote_ip: str | None = None,
    ehlo_domain: str | None = None,
    authenticated_as: str | None = None,
    is_tls: bool | None = None,
    env_from: str | None = None,
    env_rcpt_to: list | None = None,
):
    """Test spam classification for a message (dry run)."""
    payload: dict = {"@type": "ClassifySpam", "message": message}
    if remote_ip is not None:
        payload["remoteIp"] = remote_ip
    if ehlo_domain is not None:
        payload["ehloDomain"] = ehlo_domain
    if authenticated_as is not None:
        payload["authenticatedAs"] = authenticated_as
    if is_tls is not None:
        payload["isTls"] = is_tls
    if env_from is not None:
        payload["envFrom"] = env_from
    if env_rcpt_to is not None:
        payload["envRcptTo"] = env_rcpt_to
    return _action(payload)


@_op(stalwart_write)
def restore_deleted_messages(ids: list):
    """Restore archived (deleted) items by id (enterprise edition only)."""
    result = _set("ArchivedItem", update={i: {"status": "requestRestore"} for i in ids})
    return {"status": "ok", "restoring": list((result.get("updated") or {}).keys()),
            "failed": result.get("notUpdated") or {}}


@_op(stalwart_write)
def change_password(current_secret: str, secret: str):
    """Change the authenticated account's password. current_secret is always required (admins reset OTHER users via UpdatePrincipal on credentials)."""
    result = _set("AccountPassword",
                  update={"singleton": {"currentSecret": current_secret, "secret": secret}})
    not_updated = result.get("notUpdated") or {}
    if not_updated:
        return {"status": "failed", "error": not_updated.get("singleton")}
    return {"status": "ok"}


@_op(stalwart_write)
def block_ip(address: str, reason: str | None = None, expires_at: str | None = None):
    """Block an IP address or CIDR. Follow with ReloadBlockedIps (admin) to apply cluster-wide."""
    body: dict = {"address": address}
    if reason is not None:
        body["reason"] = reason
    if expires_at is not None:
        body["expiresAt"] = expires_at
    return _ok(_set("BlockedIp", create={"b": body}))


# ── stalwart_delete ───────────────────────────────────────────────────

@_op(stalwart_delete)
def delete_principal(id: str, type: str = "account"):
    """Delete a principal. Irreversible (account deletion is scheduled server-side)."""
    obj = _PRINCIPAL_TYPES.get(type)
    if obj is None:
        raise ValueError(f"type must be one of {sorted(_PRINCIPAL_TYPES)}")
    result = _set(obj, destroy=[id])
    not_destroyed = result.get("notDestroyed") or {}
    if not_destroyed:
        return {"status": "failed", "error": not_destroyed.get(id)}
    return {"status": "ok", "destroyed": id}


@_op(stalwart_delete)
def destroy_objects(type: str, ids: list):
    """Destroy registry objects of any type by id. Irreversible."""
    result = _set(_obj(type), destroy=ids)
    return {"destroyed": result.get("destroyed") or [],
            "failed": result.get("notDestroyed") or {}}


@_op(stalwart_delete)
def delete_queue_message(id: str):
    """Delete a single queued message."""
    result = _set("QueuedMessage", destroy=[id])
    not_destroyed = result.get("notDestroyed") or {}
    if not_destroyed:
        return {"status": "failed", "error": not_destroyed.get(id)}
    return {"status": "ok", "deleted": id}


@_op(stalwart_delete)
def delete_queue_messages(text: str | None = None, limit: int = 100):
    """Bulk delete queued messages by filter text."""
    filter = {"text": text} if text else None
    ids = _query("QueuedMessage", filter=filter, limit=limit).get("ids", [])
    if not ids:
        return {"status": "ok", "deleted": 0}
    result = _set("QueuedMessage", destroy=ids)
    return {"status": "ok", "deleted": len(result.get("destroyed") or []),
            "failed": list((result.get("notDestroyed") or {}).keys())}


# ── stalwart_admin ────────────────────────────────────────────────────

@_op(stalwart_admin)
def reload_config():
    """Reload server configuration."""
    return _action({"@type": "ReloadSettings"})


@_op(stalwart_admin)
def reload_certificates():
    """Reload TLS certificates from their configured sources."""
    return _action({"@type": "ReloadTlsCertificates"})


@_op(stalwart_admin)
def reload_lookup_stores():
    """Reload lookup stores."""
    return _action({"@type": "ReloadLookupStores"})


@_op(stalwart_admin)
def reload_blocked_ips():
    """Reload the blocked-IP list cluster-wide (run after BlockIp)."""
    return _action({"@type": "ReloadBlockedIps"})


@_op(stalwart_admin)
def update_apps():
    """Update the web admin UI and spam filter rules to the latest versions."""
    return _action({"@type": "UpdateApps"})


@_op(stalwart_admin)
def invalidate_caches(negative_only: bool = False):
    """Invalidate server caches."""
    return _action({"@type": "InvalidateNegativeCaches" if negative_only else "InvalidateCaches"})


@_op(stalwart_admin)
def validate_dmarc(
    remote_ip: str,
    ehlo_domain: str,
    mail_from: str,
    message: str | None = None,
):
    """Validate DMARC for a message. Returns SPF, DKIM, ARC, DMARC and ipRev results."""
    payload: dict = {
        "@type": "TroubleshootDmarc",
        "remoteIp": remote_ip,
        "ehloDomain": ehlo_domain,
        "mailFrom": mail_from,
    }
    if message is not None:
        payload["message"] = message
    return _action(payload)


@_op(stalwart_admin)
def run_maintenance(
    kind: str = "store",
    maintenance_type: str | None = None,
    account_id: str | None = None,
):
    """Run a maintenance task. kind: store, account, spam-filter. maintenance_type: server-defined maintenance operation name."""
    if kind == "store":
        payload: dict = {"@type": "StoreMaintenance"}
    elif kind == "account":
        payload = {"@type": "AccountMaintenance"}
        if account_id is not None:
            payload["accountId"] = account_id
    elif kind == "spam-filter":
        payload = {"@type": "SpamFilterMaintenance"}
    else:
        raise ValueError("kind must be store, account, or spam-filter")
    if maintenance_type is not None:
        payload["maintenanceType"] = maintenance_type
    return _task(payload)


@_op(stalwart_admin)
def get_delivery_token():
    """Get a short-lived token for the live delivery-test SSE stream."""
    return _ok(_get_client().get("/api/token/delivery"))


@_op(stalwart_admin)
def get_metrics_token():
    """Get a short-lived token for live metrics streaming (enterprise edition only)."""
    return _ok(_get_client().get("/api/token/metrics"))


@_op(stalwart_admin)
def get_tracing_token():
    """Get a short-lived token for live trace streaming (enterprise edition only)."""
    return _ok(_get_client().get("/api/token/tracing"))
