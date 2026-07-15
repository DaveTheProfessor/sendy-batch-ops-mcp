"""Verification-first MCP server for complete Sendy batch operations.

The server uses Sendy's public API where possible and a durable authenticated
HTTP session for the few operations Sendy does not expose publicly (list and
custom-field management plus UI verification). It never needs a browser.
"""

from __future__ import annotations

import html
import json
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse
from zoneinfo import ZoneInfo

import requests
from mcp.server.fastmcp import FastMCP


mcp = FastMCP("sendy-batch-ops")
EMAIL_RE = re.compile(r"^[^\s@/:]+@[^\s@]+\.[^\s@]+$")
STANDARD_FIELDS = [
    "store_name", "first_name", "store_type", "city", "state",
    "product_angle", "personalization_note", "faire_link", "source",
]
_SESSION = requests.Session()
_SESSION.headers.update({"User-Agent": "sendy-batch-ops-mcp/2.0"})
_COOKIE_SOURCE_LOADED = False


@dataclass(frozen=True)
class SendyConfig:
    base_url: str
    api_key: str
    default_brand_id: str
    cookie_file: str
    list_map_file: str
    campaign_ledger_file: str
    login_email: str
    login_password: str

    @classmethod
    def from_env(cls) -> "SendyConfig":
        api_key = (os.environ.get("SENDY_API_KEY") or os.environ.get("SENDY_API") or "").strip()
        if not api_key:
            raise RuntimeError("SENDY_API_KEY or SENDY_API is required")
        password = (os.environ.get("SENDY_LOGIN_PASSWORD") or "").strip()
        password_file = (os.environ.get("SENDY_LOGIN_PASSWORD_FILE") or "").strip()
        if not password and password_file:
            try:
                password = Path(password_file).read_text(encoding="utf-8-sig").strip()
            except OSError as exc:
                raise RuntimeError("Unable to read SENDY_LOGIN_PASSWORD_FILE") from exc
        return cls(
            (os.environ.get("SENDY_BASE_URL") or "").rstrip("/"),
            api_key,
            (os.environ.get("SENDY_BRAND_ID") or "1").strip(),
            (os.environ.get("SENDY_SESSION_COOKIE_FILE") or "").strip(),
            (os.environ.get("SENDY_LIST_MAP_FILE") or "").strip(),
            (os.environ.get("SENDY_CAMPAIGN_LEDGER_FILE") or "").strip(),
            (os.environ.get("SENDY_LOGIN_EMAIL") or "").strip(),
            password,
        )


def _sendy_hostname(cfg: SendyConfig | None = None) -> str:
    cfg = cfg or SendyConfig.from_env()
    if not cfg.base_url:
        raise RuntimeError("SENDY_BASE_URL is required")
    parsed = urlparse(cfg.base_url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise RuntimeError("SENDY_BASE_URL must be an absolute HTTP(S) URL")
    return parsed.hostname.lower()


def _brand(value: str = "") -> str:
    brand_id = (value or SendyConfig.from_env().default_brand_id).strip()
    if not brand_id.isdigit():
        raise ValueError("brand_id must be numeric")
    return brand_id


def _load_session_cookies() -> str:
    global _COOKIE_SOURCE_LOADED
    if _COOKIE_SOURCE_LOADED:
        return "memory"
    _COOKIE_SOURCE_LOADED = True
    cfg = SendyConfig.from_env()
    hostname = _sendy_hostname(cfg)
    raw_header = (os.environ.get("SENDY_SESSION_COOKIE") or "").strip()
    if raw_header:
        for part in raw_header.split(";"):
            if "=" in part:
                name, value = part.strip().split("=", 1)
                _SESSION.cookies.set(name, value, domain=hostname, path="/")
        return "environment"
    if not cfg.cookie_file:
        return "none"
    path = Path(cfg.cookie_file)
    if not path.exists():
        return "missing-file"
    try:
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
        cookies = payload.get("result", {}).get("cookies", payload.get("cookies", []))
        for item in cookies:
            name, value = str(item.get("name", "")), str(item.get("value", ""))
            domain = str(item.get("domain", hostname)).lstrip(".").lower()
            if name and value and (domain == hostname or hostname.endswith("." + domain)):
                _SESSION.cookies.set(name, value, domain=domain, path=str(item.get("path", "/")))
        return "file"
    except (OSError, ValueError, TypeError) as exc:
        raise RuntimeError("Unable to load the configured Sendy session cookie file") from exc


def _save_session_cookies() -> None:
    cfg = SendyConfig.from_env()
    hostname = _sendy_hostname(cfg)
    if not cfg.cookie_file:
        return
    path = Path(cfg.cookie_file)
    payload = {
        "result": {
            "cookies": [
                {"name": c.name, "value": c.value, "domain": c.domain, "path": c.path}
                for c in _SESSION.cookies
                if c.domain.lstrip(".").lower() == hostname
            ]
        }
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_suffix(path.suffix + ".tmp")
        temp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        temp.replace(path)
    except OSError:
        # A read-only cookie source is still usable for the current process.
        pass


def _looks_logged_out(response: requests.Response) -> bool:
    final_path = response.url.lower().split("?", 1)[0]
    location = response.headers.get("Location", "").lower()
    return (
        final_path.endswith("/login")
        or final_path.endswith("/login.php")
        or "/login" in location
        or "/includes/login/main.php" in response.text
        or bool(re.search(r"window\.location\s*=\s*[\"'][^\"']*/login(?:\?|[\"'])", response.text, re.I))
        or "incorrect password" in response.text.lower()
    )


def _login(brand_id: str) -> None:
    cfg = SendyConfig.from_env()
    if not cfg.login_email or not cfg.login_password:
        raise RuntimeError(
            "Sendy session is expired and automatic login is not configured; "
            "set SENDY_LOGIN_EMAIL and SENDY_LOGIN_PASSWORD through the OpenClaw secret provider"
        )
    response = _SESSION.post(
        urljoin(cfg.base_url + "/", "includes/login/main.php"),
        data={"email": cfg.login_email, "password": cfg.login_password, "redirect": f"app?i={brand_id}"},
        timeout=60,
        allow_redirects=True,
    )
    response.raise_for_status()
    if _looks_logged_out(response) or "incorrect password" in response.text.lower():
        raise RuntimeError("Automatic Sendy login failed")
    _save_session_cookies()


def _session_request(
    method: str,
    path: str,
    *,
    brand_id: str,
    data: dict[str, Any] | None = None,
    allow_redirects: bool = True,
) -> requests.Response:
    _load_session_cookies()
    cfg = SendyConfig.from_env()
    url = urljoin(cfg.base_url + "/", path.lstrip("/"))
    response = _SESSION.request(method, url, data=data, timeout=60, allow_redirects=allow_redirects)
    response.raise_for_status()
    if _looks_logged_out(response):
        _login(brand_id)
        response = _SESSION.request(method, url, data=data, timeout=60, allow_redirects=allow_redirects)
        response.raise_for_status()
        if _looks_logged_out(response):
            raise RuntimeError(f"Sendy session is not authorized for brand {brand_id}")
    _save_session_cookies()
    return response


def _read_state(path_value: str) -> dict[str, Any]:
    if not path_value:
        return {}
    path = Path(path_value)
    if not path.exists():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
        return payload if isinstance(payload, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_state(path_value: str, payload: dict[str, Any]) -> None:
    if not path_value:
        return
    path = Path(path_value)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
    temp.replace(path)


def _list_state_key(brand_id: str, list_name: str) -> str:
    return f"{brand_id}:{list_name}"


def _get_list_state(brand_id: str, list_name: str) -> dict[str, Any]:
    cfg = SendyConfig.from_env()
    return _read_state(cfg.list_map_file).get(_list_state_key(brand_id, list_name), {})


def _update_list_state(brand_id: str, list_name: str, **values: Any) -> dict[str, Any]:
    cfg = SendyConfig.from_env()
    state = _read_state(cfg.list_map_file)
    key = _list_state_key(brand_id, list_name)
    current = state.get(key, {})
    current.update(values)
    state[key] = current
    _write_state(cfg.list_map_file, state)
    return current


def _api_post(path: str, data: dict[str, Any]) -> str:
    cfg = SendyConfig.from_env()
    response = requests.post(
        urljoin(cfg.base_url + "/", path.lstrip("/")),
        data=data,
        headers={"User-Agent": "sendy-batch-ops-mcp/2.0"},
        timeout=60,
    )
    response.raise_for_status()
    return response.text.strip()


def _lists(brand_id: str) -> list[dict[str, str]]:
    cfg = SendyConfig.from_env()
    raw = _api_post("/api/lists/get-lists.php", {"api_key": cfg.api_key, "brand_id": brand_id})
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RuntimeError("Sendy returned an invalid list response") from exc
    values = payload.values() if isinstance(payload, dict) else payload
    return [
        {"name": str(item["name"]), "id": str(item["id"])}
        for item in values
        if isinstance(item, dict) and item.get("name") and item.get("id")
    ]


def _normalize_emails(emails: list[str]) -> list[str]:
    clean = [email.strip().lower() for email in emails if email and email.strip()]
    if not clean:
        raise ValueError("At least one email is required")
    if len(clean) > 500:
        raise ValueError("At most 500 emails may be processed per call")
    invalid = [email for email in clean if not EMAIL_RE.fullmatch(email)]
    if invalid:
        raise ValueError(f"Invalid email address(es): {', '.join(invalid[:5])}")
    if len(set(clean)) != len(clean):
        raise ValueError("Duplicate emails supplied; correct the batch before importing or scheduling")
    return clean


def _subscription_status(list_id: str, email: str) -> str:
    cfg = SendyConfig.from_env()
    return _api_post("/api/subscribers/subscription-status.php", {
        "api_key": cfg.api_key, "list_id": list_id, "email": email,
    })


def _active_count(list_id: str) -> int | None:
    cfg = SendyConfig.from_env()
    value = _api_post("/api/subscribers/active-subscriber-count.php", {
        "api_key": cfg.api_key, "list_id": list_id,
    })
    return int(value) if value.isdigit() else None


def _verify(list_id: str, emails: list[str]) -> dict[str, Any]:
    clean = _normalize_emails(emails)
    statuses = {email: _subscription_status(list_id, email) for email in clean}
    missing = [email for email, status in statuses.items() if status.lower() != "subscribed"]
    active = _active_count(list_id)
    return {
        "list_id": list_id,
        "batch_count": len(clean),
        "active_count": active,
        "subscribed_count": len(clean) - len(missing),
        "missing": missing,
        "verified": not missing and active == len(clean),
    }


def _ui_list_id(brand_id: str, list_name: str) -> str:
    mapped = str(_get_list_state(brand_id, list_name).get("ui_list_id", ""))
    if mapped.isdigit():
        return mapped
    page = _session_request("GET", f"/list?i={brand_id}", brand_id=brand_id).text
    pattern = re.compile(
        rf"subscribers\?i={re.escape(brand_id)}&(?:amp;)?l=(\d+)[^>]*>\s*{re.escape(html.escape(list_name))}\s*</a>",
        re.IGNORECASE,
    )
    match = pattern.search(page)
    if not match:
        raise RuntimeError(
            f"Could not find UI list id for '{list_name}' in brand {brand_id}; "
            "the list predates the MCP state map and Sendy's UI response is protected"
        )
    ui_id = match.group(1)
    _update_list_state(brand_id, list_name, ui_list_id=ui_id)
    return ui_id


def _existing_custom_fields(brand_id: str, ui_list_id: str) -> set[str]:
    page = _session_request("GET", f"/custom-fields?i={brand_id}&l={ui_list_id}", brand_id=brand_id).text
    fields = set(re.findall(r"Confirm delete ([^?\"<]+)\?", page, flags=re.IGNORECASE))
    return {html.unescape(item).strip() for item in fields}


def _ensure_fields(brand_id: str, list_name: str, fields: list[str]) -> dict[str, Any]:
    ui_list_id = _ui_list_id(brand_id, list_name)
    requested = [field.strip() for field in fields if field and field.strip()]
    if len(requested) != len(set(requested)):
        raise ValueError("Duplicate custom-field names supplied")
    list_state = _get_list_state(brand_id, list_name)
    existing = set(list_state.get("fields", []))
    if not existing:
        try:
            existing = _existing_custom_fields(brand_id, ui_list_id)
        except RuntimeError:
            existing = set()
    created: list[str] = []
    for field in requested:
        if len(field) >= 30:
            raise ValueError(f"Custom field must be shorter than 30 characters: {field}")
        if field in existing:
            continue
        response = _session_request(
            "POST",
            "/includes/list/add-custom-field.php",
            brand_id=brand_id,
            data={"c_field": field, "c_type": "Text", "id": brand_id, "list": ui_list_id},
            allow_redirects=False,
        )
        if response.status_code not in {200, 302, 303}:
            raise RuntimeError(f"Sendy rejected custom field '{field}'")
        created.append(field)
        existing.add(field)
    _update_list_state(brand_id, list_name, fields=sorted(existing), ui_list_id=ui_list_id)
    try:
        final = _existing_custom_fields(brand_id, ui_list_id)
        if final:
            existing = final
            _update_list_state(brand_id, list_name, fields=sorted(existing))
    except RuntimeError:
        pass
    missing = [field for field in requested if field not in existing]
    if missing:
        raise RuntimeError(f"Required custom fields are not evidenced: {', '.join(missing)}")
    return {"ui_list_id": ui_list_id, "required": requested, "created": created, "verified": True}


def _parse_future_schedule(value: str, timezone_name: str) -> datetime:
    """Parse supported Sendy schedule formats and reject past/immediate sends."""
    try:
        zone = ZoneInfo(timezone_name)
    except Exception as exc:
        raise ValueError(f"Invalid schedule timezone: {timezone_name}") from exc
    parsed = None
    for pattern in (
        "%Y-%m-%d %H:%M", "%b %d %Y %I:%M%p", "%B %d %Y %I:%M%p",
        "%a, %b %d, %Y %I:%M%p",
    ):
        try:
            parsed = datetime.strptime(value.strip(), pattern).replace(tzinfo=zone)
            break
        except ValueError:
            continue
    if parsed is None:
        raise ValueError("schedule_date_time must use YYYY-MM-DD HH:MM or Mon DD YYYY H:MMPM")
    if parsed <= datetime.now(zone):
        raise ValueError("schedule_date_time must be a real future time; immediate or past sends are refused")
    return parsed


def _selected_options(page: str, select_id: str) -> list[dict[str, str]]:
    select = re.search(
        rf'<select\b[^>]*\bid=["\']{re.escape(select_id)}["\'][^>]*>(.*?)</select>',
        page,
        flags=re.I | re.S,
    )
    if not select:
        return []
    selected: list[dict[str, str]] = []
    for attributes, body in re.findall(r"<option\b([^>]*)>(.*?)</option>", select.group(1), re.I | re.S):
        if not re.search(r"\bselected(?:\s*=|\s|$)", attributes, re.I):
            continue
        value = re.search(r'\bvalue=["\']([^"\']*)["\']', attributes, re.I)
        quantity = re.search(r'\bdata-quantity=["\']([^"\']*)["\']', attributes, re.I)
        selected.append({
            "value": html.unescape(value.group(1)) if value else "",
            "name": " ".join(html.unescape(re.sub(r"<[^>]+>", " ", body)).split()),
            "quantity": html.unescape(quantity.group(1)) if quantity else "",
        })
    return selected


def _campaign_row(
    brand_id: str,
    title: str,
    expected_list_id: str = "",
    expected_schedule: str = "",
) -> dict[str, Any] | None:
    """Read and, when expectations are supplied, verify a live Sendy campaign row."""
    cfg = SendyConfig.from_env()
    ledger = _read_state(cfg.campaign_ledger_file)
    recorded = ledger.get(f"{brand_id}:{title}")
    page = _session_request("GET", f"/app?i={brand_id}", brand_id=brand_id).text
    if "</html>" not in page.lower():
        return None
    matching_row = None
    for row in re.findall(r"<tr\b[^>]*>.*?</tr>", page, re.I | re.S):
        row_plain = " ".join(html.unescape(re.sub(r"<[^>]+>", " ", row)).split())
        if title in row_plain:
            matching_row = row
            break
    if matching_row is None:
        return None
    row_plain = " ".join(html.unescape(re.sub(r"<[^>]+>", " ", matching_row)).split())
    status = next((s for s in ("Scheduled", "Sent", "Draft") if s.lower() in row_plain.lower()), "Unknown")
    campaign_match = re.search(r"send-to\?i=\d+(?:&amp;|&)c=(\d+)", matching_row, re.I)
    schedule_match = re.search(r'title=["\']Scheduled on (.*?) \(([^()]+)\)["\']', matching_row, re.I)
    result: dict[str, Any] = {
        "title": title,
        "status": status,
        "campaign_id": campaign_match.group(1) if campaign_match else "",
        "source": "live-sendy-page",
        "verified": False,
    }
    if isinstance(recorded, dict):
        result["recorded"] = recorded
    if schedule_match:
        result["scheduled_display"] = html.unescape(schedule_match.group(1))
        result["scheduled_timezone"] = html.unescape(schedule_match.group(2))
    if not expected_list_id and not expected_schedule:
        return result
    if status != "Scheduled" or not campaign_match or not schedule_match:
        result["verification_error"] = "Campaign is not a fully evidenced Scheduled row"
        return result
    list_item = next((item for item in _lists(brand_id) if item["id"] == expected_list_id), None)
    if not list_item:
        result["verification_error"] = "Expected recipient list is not present in this brand"
        return result
    expected_ui_id = _ui_list_id(brand_id, list_item["name"])
    send_page = _session_request(
        "GET", f"/send-to?i={brand_id}&c={campaign_match.group(1)}", brand_id=brand_id,
    ).text
    included = _selected_options(send_page, "email_list")
    excluded = _selected_options(send_page, "email_list_exclude")
    result["recipient_lists"] = included
    if [item["value"] for item in included] != [expected_ui_id] or excluded:
        result["verification_error"] = "Live campaign recipients do not match the one expected dedicated list"
        return result
    timezone_name = schedule_match.group(2)
    try:
        live_time = _parse_future_schedule(html.unescape(schedule_match.group(1)), timezone_name)
        expected_time = _parse_future_schedule(expected_schedule, timezone_name)
    except ValueError as exc:
        result["verification_error"] = str(exc)
        return result
    if live_time != expected_time:
        result["verification_error"] = "Live scheduled time does not match the requested scheduled time"
        return result
    result["list_id"] = expected_list_id
    result["list_name"] = list_item["name"]
    result["scheduled_iso"] = live_time.isoformat()
    result["verified"] = True
    return result


def _record_campaign(brand_id: str, title: str, payload: dict[str, Any]) -> None:
    cfg = SendyConfig.from_env()
    ledger = _read_state(cfg.campaign_ledger_file)
    ledger[f"{brand_id}:{title}"] = payload
    _write_state(cfg.campaign_ledger_file, ledger)


@mcp.tool()
def sendy_health(brand_ids: list[str] = []) -> dict[str, Any]:
    """Check API and authenticated-session health without changing Sendy."""
    cookie_source = _load_session_cookies()
    cfg = SendyConfig.from_env()
    results: dict[str, Any] = {}
    requested_brands = brand_ids or [cfg.default_brand_id]
    for value in requested_brands:
        brand_id = _brand(value)
        lists = _lists(brand_id)
        response = _session_request("GET", f"/list?i={brand_id}", brand_id=brand_id)
        results[brand_id] = {"api": True, "session": not _looks_logged_out(response), "list_count": len(lists)}
    return {
        "healthy": all(item["api"] and item["session"] for item in results.values()),
        "brands": results,
        "cookie_source": cookie_source,
        "automatic_login_configured": bool(cfg.login_email and cfg.login_password),
    }


@mcp.tool()
def sendy_list_lists(brand_id: str = "", name_contains: str = "") -> list[dict[str, str]]:
    """Return Sendy lists for a brand. This action is read-only."""
    lists = _lists(_brand(brand_id))
    needle = name_contains.strip().lower()
    return [item for item in lists if needle in item["name"].lower()]


@mcp.tool()
def sendy_verify_membership(list_id: str, emails: list[str]) -> dict[str, Any]:
    """Prove that every unique batch email is subscribed and active count exactly matches."""
    return _verify(list_id, emails)


@mcp.tool()
def sendy_create_dedicated_list(brand_id: str, list_name: str, confirm_create: bool = False) -> dict[str, str]:
    """Create or reuse one exact-name, single-opt-in dedicated Sendy list."""
    if not confirm_create:
        raise ValueError("Set confirm_create=true to create a Sendy list")
    brand = _brand(brand_id)
    name = list_name.strip()
    if not name or len(name) > 120:
        raise ValueError("List name must be between 1 and 120 characters")
    existing = next((item for item in _lists(brand) if item["name"] == name), None)
    if existing:
        state = _get_list_state(brand, name)
        result = {**existing, "brand_id": brand, "state": "existing"}
        if state.get("ui_list_id"):
            result["ui_list_id"] = str(state["ui_list_id"])
        return result
    response = _session_request(
        "POST", "/includes/subscribers/import-add.php", brand_id=brand,
        data={"list_name": name, "opt_in": "0", "app": brand},
        allow_redirects=False,
    )
    location = response.headers.get("Location", "")
    ui_match = re.search(r"[?&]l=(\d+)", location)
    ui_list_id = ui_match.group(1) if ui_match else ""
    for _ in range(12):
        created = next((item for item in _lists(brand) if item["name"] == name), None)
        if created:
            state = _update_list_state(
                brand,
                name,
                encrypted_list_id=created["id"],
                ui_list_id=ui_list_id,
                fields=[],
            )
            result = {**created, "brand_id": brand, "state": "created"}
            if state.get("ui_list_id"):
                result["ui_list_id"] = str(state["ui_list_id"])
            return result
        time.sleep(1)
    raise RuntimeError(f"Sendy did not return newly created list '{name}' for brand {brand}")


@mcp.tool()
def sendy_ensure_custom_fields(
    brand_id: str, list_name: str, fields: list[str] = STANDARD_FIELDS, confirm_change: bool = False,
) -> dict[str, Any]:
    """Create any missing required custom fields and verify that all are present."""
    if not confirm_change:
        raise ValueError("Set confirm_change=true to create missing custom fields")
    return _ensure_fields(_brand(brand_id), list_name.strip(), fields)


@mcp.tool()
def sendy_import_batch(list_id: str, subscribers: list[dict[str, str]], confirm_import: bool = False) -> dict[str, Any]:
    """Idempotently import a clean batch, including all supplied custom fields, then verify it."""
    if not confirm_import:
        raise ValueError("Set confirm_import=true to import subscribers")
    emails = _normalize_emails([row.get("email", "") for row in subscribers])
    cfg = SendyConfig.from_env()
    by_email = {row["email"].strip().lower(): row for row in subscribers}
    for email in emails:
        if _subscription_status(list_id, email).lower() == "subscribed":
            continue
        row = by_email[email]
        reserved = {"email", "name"}
        fields = {key: str(value or "") for key, value in row.items() if key not in reserved}
        response = _api_post("/subscribe", {
            "api_key": cfg.api_key,
            "list": list_id,
            "email": email,
            "name": row.get("name") or row.get("first_name") or row.get("store_name") or "",
            "boolean": "true",
            "silent": "true",
            **fields,
        })
        if response.lower() not in {"1", "true", "already subscribed."}:
            raise RuntimeError(f"Sendy rejected subscriber {email}: {response}")
    return _verify(list_id, emails)


@mcp.tool()
def sendy_prepare_verified_batch(
    brand_id: str,
    list_name: str,
    subscribers: list[dict[str, str]],
    required_fields: list[str] = STANDARD_FIELDS,
    confirm_changes: bool = False,
) -> dict[str, Any]:
    """Create/reuse the dedicated list, ensure fields, import, and verify exact membership."""
    if not confirm_changes:
        raise ValueError("Set confirm_changes=true to create the list/fields and import the batch")
    created = sendy_create_dedicated_list(brand_id, list_name, True)
    fields = _ensure_fields(_brand(brand_id), list_name, required_fields)
    verification = sendy_import_batch(created["id"], subscribers, True)
    if not verification["verified"]:
        raise RuntimeError("Batch verification failed after import")
    return {"list": created, "custom_fields": fields, "verification": verification}


@mcp.tool()
def sendy_schedule_verified_campaign(
    brand_id: str,
    list_id: str,
    emails: list[str],
    title: str,
    subject: str,
    plain_text: str,
    html_text: str,
    schedule_date_time: str,
    confirm_schedule: bool = False,
    reply_to: str = "",
    from_name: str = "",
    from_email: str = "",
    query_string: str = "",
) -> dict[str, Any]:
    """Idempotently schedule only after exact verification, then verify the live Sendy row."""
    if not confirm_schedule:
        raise ValueError("Set confirm_schedule=true to schedule a campaign")
    if not all([title.strip(), subject.strip(), plain_text.strip(), html_text.strip(), schedule_date_time.strip()]):
        raise ValueError("Title, subject, plain_text, html_text, and schedule_date_time are required")
    brand = _brand(brand_id)
    timezone_name = os.environ.get("SENDY_TIMEZONE", "America/New_York")
    _parse_future_schedule(schedule_date_time, timezone_name)
    verification = _verify(list_id, emails)
    if not verification["verified"]:
        raise RuntimeError("Refusing to schedule: exact membership and active-count verification failed")
    existing = _campaign_row(brand, title, list_id, schedule_date_time)
    if existing:
        if not existing.get("verified"):
            raise RuntimeError(
                "A campaign with this title exists, but its live recipient list/time proof does not match: "
                + existing.get("verification_error", "unknown mismatch")
            )
        return {"scheduled": True, "state": "existing", "verification": verification, "campaign": existing}
    cfg = SendyConfig.from_env()
    sender_name = from_name or os.environ.get("SENDY_FROM_NAME", "")
    sender_email = from_email or os.environ.get("SENDY_FROM_EMAIL", "")
    sender_reply = reply_to or os.environ.get("SENDY_REPLY_TO", "")
    if not all([sender_name, sender_email, sender_reply]):
        raise ValueError("from_name, from_email, and reply_to are required")
    response = _api_post("/api/campaigns/create.php", {
        "api_key": cfg.api_key,
        "from_name": sender_name,
        "from_email": sender_email,
        "reply_to": sender_reply,
        "title": title,
        "subject": subject,
        "plain_text": plain_text,
        "html_text": html_text,
        "list_ids": list_id,
        "brand_id": brand,
        "track_opens": "1",
        "track_clicks": "1",
        "send_campaign": "1",
        "schedule_date_time": schedule_date_time,
        "schedule_timezone": timezone_name,
        "query_string": query_string,
    })
    if "campaign scheduled" not in response.lower():
        raise RuntimeError(f"Sendy did not confirm scheduling: {response}")
    _record_campaign(brand, title, {
        "title": title,
        "status": "Scheduled",
        "schedule_date_time": schedule_date_time,
        "list_id": list_id,
        "verification_source": "sendy-api-confirmation",
    })
    campaign = None
    for _ in range(12):
        campaign = _campaign_row(brand, title, list_id, schedule_date_time)
        if campaign and campaign.get("verified"):
            break
        time.sleep(1)
    if not campaign or not campaign.get("verified"):
        detail = campaign.get("verification_error", "campaign row not found") if campaign else "campaign row not found"
        raise RuntimeError(f"Sendy accepted the campaign, but exact live list/time/status proof failed: {detail}")
    return {
        "scheduled": True,
        "state": "created",
        "brand_id": brand,
        "list_id": list_id,
        "schedule_date_time": schedule_date_time,
        "sendy_response": response,
        "verification": verification,
        "campaign": campaign,
    }


def main() -> None:
    """Run the MCP server over stdio."""
    mcp.run()


if __name__ == "__main__":
    main()
