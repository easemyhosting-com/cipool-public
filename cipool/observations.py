"""Publish allowlisted capacity observations through FleetHub's reporting contract."""
import datetime
import hashlib
import ipaddress
import json
import re
import urllib.error
import urllib.parse
import urllib.request


RESOURCE_ID = re.compile(r"[A-Za-z0-9_.:-]{1,256}")
EXPIRY_SECONDS = 600


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def endpoint(base_url):
    try:
        url = urllib.parse.urlsplit(base_url)
        host = url.hostname
        url.port  # Validate the parsed port.
        if not host or url.username is not None or url.password is not None or url.query or url.fragment:
            raise ValueError
        if url.scheme == "http":
            if host != "localhost" and not ipaddress.ip_address(host).is_loopback:
                raise ValueError
        elif url.scheme != "https":
            raise ValueError
    except (TypeError, ValueError):
        raise ValueError("FleetHub URL must use HTTPS or loopback HTTP, without credentials or query parameters") from None
    return url.geturl().rstrip("/") + "/api/observations"


def _reports(db, mappings, now, freshness_s):
    if not isinstance(mappings, dict) or not mappings:
        raise ValueError("map at least one cipool machine to a FleetHub resource ID")
    if any(not isinstance(value, str) or not RESOURCE_ID.fullmatch(value) for value in mappings.values()):
        raise ValueError("invalid FleetHub resource ID in machine mapping")
    if len(set(mappings.values())) != len(mappings):
        raise ValueError("each FleetHub resource ID must map to one cipool machine")

    machines = {row["name"]: row for row in db.q("""SELECT name,online,capacity_checked_at,
        ram_total_mib,ram_available_mib FROM machines""")}
    if set(mappings) - machines.keys():
        raise ValueError("FleetHub mapping contains an unknown cipool machine")
    for name, resource_id in sorted(mappings.items()):
        machine = machines[name]
        sampled = machine["capacity_checked_at"]
        total, available = machine["ram_total_mib"], machine["ram_available_mib"]
        if (not machine["online"] or sampled is None or not 0 <= now - sampled <= min(freshness_s, EXPIRY_SECONDS - 1)
                or total is None or available is None or not 0 <= available <= total):
            continue
        stamp = datetime.datetime.fromtimestamp(sampled, datetime.timezone.utc).replace(microsecond=0)
        yield {
            "resourceId": resource_id, "source": "external_agent",
            "observedAt": stamp.isoformat(), "expiresAt": (stamp + datetime.timedelta(seconds=EXPIRY_SECONDS)).isoformat(),
            "facts": {"metrics": {"memoryUsedBytes": (total - available) * 1024 * 1024}},
        }


def publish(db, config, now, freshness_s, key=None, opener=None):
    """Return per-report HTTP statuses and a skipped count. None means preview."""
    url = endpoint(config.get("url", ""))
    mappings = config.get("machines", {})
    reports = list(_reports(db, mappings, now, freshness_s))
    if key is None:
        return [None] * len(reports), len(mappings) - len(reports)
    if not key or any(not 33 <= ord(char) <= 126 for char in key):
        raise ValueError("configure a valid FleetHub observation credential")
    client = opener or urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    statuses = []
    for report in reports:
        payload = json.dumps(report, sort_keys=True, separators=(",", ":")).encode()
        request = urllib.request.Request(url, data=payload, method="POST", headers={
            "Authorization": f"Bearer {key}", "Content-Type": "application/json",
            "Idempotency-Key": "cipool:" + hashlib.sha256(payload).hexdigest(),
        })
        try:
            with client.open(request, timeout=10) as response:
                statuses.append(response.status)
        except urllib.error.HTTPError as error:
            with error:
                statuses.append(error.code)
        except (OSError, ValueError):
            statuses.append(0)
    return statuses, len(mappings) - len(reports)
