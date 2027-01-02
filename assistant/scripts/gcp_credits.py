#!/usr/bin/env python3
"""Warn when remaining Google Cloud trial credits fall below the threshold.

Balances are read by the dedicated `gcp-credits` sidecar containers in the
same Oracle k3s pod (signed-in Cloud Console browser sessions) and exposed on
the shared pod loopback at http://127.0.0.1:9320/credits (primary) and
http://127.0.0.1:9322/credits (second account). This module runs in the
proactive worker and handles state, alerts, and daily reports.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import attention  # noqa: E402
from assistant_common import (  # noqa: E402
    STATE_DIR,
    TIMEZONE,
    atomic_write_json,
    load_json,
    log,
    parse_datetime,
    utc_now,
)

THRESHOLD = float(os.environ.get("GCP_CREDITS_THRESHOLD", "50"))
COOLDOWN_MINUTES = int(os.environ.get("GCP_CREDITS_COOLDOWN_MINUTES", "720"))
REPORT_HOUR = int(os.environ.get("GCP_CREDITS_REPORT_HOUR", "9"))
HISTORY_DAYS = int(os.environ.get("GCP_CREDITS_HISTORY_DAYS", "14"))
BASELINE_TOLERANCE_MINUTES = int(
    os.environ.get("GCP_CREDITS_BASELINE_TOLERANCE_MINUTES", "180")
)
STATE_FILE = "gcp-credits.json"
HISTORY_FILE = "gcp-credits-history.json"
SNAPSHOTS_FILE = "gcp-credits-snapshots.json"
BURN_WINDOW_DAYS = 7
BURN_MIN_SPAN_HOURS = 1
CREDIT_BURN_MAX_ACCOUNTS = 4
DEFAULT_BILLING_ACCOUNT = "01B052-8966BC-5C53DA"
DEFAULT_PROJECT = "robust-helix-466315-c6"
CONSOLE_URL = (
    f"https://console.cloud.google.com/billing/{DEFAULT_BILLING_ACCOUNT}/credits"
    f"?project={DEFAULT_PROJECT}"
)
CREDITS_URL = os.environ.get(
    "GCP_CREDITS_URL", "http://127.0.0.1:9320/credits"
)
CREDITS_TIMEOUT_SECONDS = float(
    os.environ.get("GCP_CREDITS_TIMEOUT_SECONDS", "120")
)
SCRAPER_MODE = "scraper"
API_MODES = ("api", "bigquery")
GCP_SCOPE = "https://www.googleapis.com/auth/cloud-platform"
GCP_OAUTH_TOKEN_URL = "https://oauth2.googleapis.com/token"
CLOUD_BILLING_API_URL = "https://cloudbilling.googleapis.com/v1"
BIGQUERY_API_URL = "https://bigquery.googleapis.com/bigquery/v2"
_TOKEN_CACHE: dict[str, tuple[str, float]] = {}
GCP_LOW_ATTENTION_SOURCE = "gcp_credits:low"
GCP_LOGIN_ATTENTION_SOURCE = "gcp_credits:login"
GCP_LOW_ATTENTION_ID = "gcp-credits-low"
LOGIN_ERROR_RE = re.compile(
    r"sign[ -]?in|signed[ -]?out|session|log[ -]?in|auth|expired|cookie|profile|credential",
    re.IGNORECASE,
)


class GcpApiError(RuntimeError):
    """HTTP error returned by a GCP REST API."""

    def __init__(self, message: str, *, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


class GcpBackfillPendingError(RuntimeError):
    """BigQuery billing export table does not exist yet during initial backfill."""


def _login_attention_items(accounts: list[dict]) -> list[dict]:
    items: list[dict] = []
    for index, account in enumerate(accounts):
        if not isinstance(account, dict):
            continue
        if _account_mode(account) != SCRAPER_MODE:
            # API/BigQuery accounts never prompt for a browser sign-in.
            continue
        error = str(account.get("error") or "").strip()
        if not error or not LOGIN_ERROR_RE.search(error):
            continue
        account_id = str(
            account.get("id") or f"account-{index + 1}"
        ).strip() or f"account-{index + 1}"
        label = _account_label(account, index)
        link = str(account.get("console_url") or "").strip()
        if not link.startswith(("http://", "https://")) or attention.is_tracker_url(
            link
        ):
            link = attention.GENERIC_GCP_BILLING_URL
        items.append(
            {
                "id": f"gcp-credits-login-{account_id}",
                "category": "Logins / Human Gates",
                "title": f"GCP credits sign-in needed: {label}",
                "detail": error,
                "url": link,
                "severity": "urgent",
                "source": GCP_LOGIN_ATTENTION_SOURCE,
                "notify": True,
            }
        )
    return items


def _low_attention_item(payload: dict, threshold: float) -> dict:
    views = _account_views(payload)
    mixed = _is_mixed_currency(payload, views)
    if mixed:
        totals = payload.get("totals_by_currency")
        if not isinstance(totals, dict):
            totals = _totals_by_currency_from_views(views)
        summary = "Remaining: " + " + ".join(
            format_money(float(value), currency)
            for currency, value in sorted(totals.items())
        )
    else:
        total = float(payload.get("total_remaining") or 0)
        currency = str(payload.get("currency") or "")
        summary = (
            f"{format_money(total, currency)} left, below the "
            f"${threshold:g} threshold"
        )
    account_parts: list[str] = []
    if len(views) > 1 or mixed:
        for index, account in enumerate(views):
            if account.get("error") or account.get("total_remaining") is None:
                continue
            try:
                account_total = float(account.get("total_remaining") or 0)
            except (TypeError, ValueError):
                continue
            account_parts.append(
                f"{_account_label(account, index)}: "
                f"{format_money(account_total, str(account.get('currency') or ''))}"
            )
    detail = summary
    if account_parts:
        detail += " · " + " · ".join(account_parts)
    url = str(payload.get("console_url") or "").strip()
    if not url.startswith(("http://", "https://")):
        url = next(
            (
                str(account.get("console_url") or "").strip()
                for account in views
                if str(account.get("console_url") or "").strip().startswith(
                    ("http://", "https://")
                )
            ),
            "",
        )
    return {
        "id": GCP_LOW_ATTENTION_ID,
        "category": "Quota / Health Warnings",
        "title": "GCP credits low",
        "detail": detail,
        "url": url,
        "severity": "urgent",
        "source": GCP_LOW_ATTENTION_SOURCE,
        "notify": True,
    }


def _reconcile_attention(
    *,
    low_item: dict | None,
    login_items: list[dict],
    now: datetime,
    reconcile_low: bool = True,
) -> bool:
    ok = True
    if reconcile_low:
        try:
            attention.reconcile_source(
                GCP_LOW_ATTENTION_SOURCE,
                [low_item] if low_item is not None else [],
                state_dir=STATE_DIR,
                now=now,
            )
        except Exception as error:
            log(f"gcp-credits attention low reconcile failed: {error}")
            ok = False
    try:
        attention.reconcile_source(
            GCP_LOGIN_ATTENTION_SOURCE,
            login_items,
            state_dir=STATE_DIR,
            now=now,
        )
    except Exception as error:
        log(f"gcp-credits attention login reconcile failed: {error}")
        ok = False
    return ok


def _console_url(billing_account: str, project: str = "") -> str:
    billing = str(billing_account or "").strip()
    if not billing:
        return ""
    url = f"https://console.cloud.google.com/billing/{billing}/credits"
    project = str(project or "").strip()
    if project:
        url += "?project=" + urllib.parse.quote(project)
    return url


def _account_mode(item: dict | None) -> str:
    if not isinstance(item, dict):
        return SCRAPER_MODE
    mode = str(item.get("mode") or SCRAPER_MODE).strip().lower()
    return mode or SCRAPER_MODE


def _normalize_target(
    raw_target, index: int, default_mode: str = SCRAPER_MODE
) -> dict | None:
    if isinstance(raw_target, str):
        raw_target = {"url": raw_target}
    if not isinstance(raw_target, dict):
        return None
    mode = str(
        raw_target.get("mode") or default_mode or SCRAPER_MODE
    ).strip().lower()
    target = {
        "id": str(raw_target.get("id") or f"account-{index + 1}"),
        "label": str(raw_target.get("label") or f"Account {index + 1}"),
        "url": str(raw_target.get("url") or ""),
        "billing_account": str(raw_target.get("billing_account") or ""),
        "project": str(raw_target.get("project") or ""),
        "mode": mode or SCRAPER_MODE,
    }
    for key in ("grants", "bigquery", "currency", "console_url"):
        if key in raw_target:
            target[key] = raw_target[key]
    return target


def _load_credit_config_document() -> tuple[dict, list, str] | None:
    path = os.environ.get("GCP_CREDITS_CONFIG_PATH", "").strip()
    raw = ""
    if path:
        try:
            raw = Path(path).read_text(encoding="utf-8")
        except OSError as error:
            raise RuntimeError(
                f"GCP_CREDITS_CONFIG_PATH is not readable: {error}"
            ) from error
    else:
        raw = os.environ.get("GCP_CREDITS_CONFIG_JSON", "").strip()
    if not raw:
        return None
    try:
        document = json.loads(raw)
    except json.JSONDecodeError as error:
        raise RuntimeError(f"gcp-credits config is invalid JSON: {error}") from error
    if not isinstance(document, dict):
        raise RuntimeError("gcp-credits config must be a JSON object")
    accounts = document.get("accounts")
    if accounts is None:
        accounts = document.get("targets")
    if not isinstance(accounts, list) or not accounts:
        raise RuntimeError("gcp-credits config has no accounts")
    default_mode = (
        str(document.get("mode") or SCRAPER_MODE).strip().lower()
        or SCRAPER_MODE
    )
    return document, accounts, default_mode


def load_targets() -> list[dict]:
    """Return configured credit targets.

    GCP_CREDITS_CONFIG_PATH (or GCP_CREDITS_CONFIG_JSON) enables the
    declarative config with per-account modes ("scraper", "api", or
    "bigquery") and static grant metadata. Legacy GCP_CREDITS_TARGETS and
    GCP_CREDITS_URL remain scraper-only fallbacks.
    """
    config = _load_credit_config_document()
    if config is not None:
        _, accounts, default_mode = config
        targets: list[dict] = []
        for index, item in enumerate(accounts):
            target = _normalize_target(item, index, default_mode)
            if target is None:
                continue
            if target["mode"] == SCRAPER_MODE and not target["url"]:
                target["url"] = CREDITS_URL
            targets.append(target)
        if not targets:
            raise RuntimeError("gcp-credits config has no usable accounts")
        return targets
    raw = os.environ.get("GCP_CREDITS_TARGETS", "").strip()
    if raw:
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as error:
            raise RuntimeError(f"GCP_CREDITS_TARGETS is invalid JSON: {error}") from error
        targets = []
        if isinstance(parsed, list):
            for index, item in enumerate(parsed):
                target = _normalize_target(item, index, SCRAPER_MODE)
                if target is None:
                    continue
                if target["mode"] == SCRAPER_MODE and not target["url"]:
                    continue
                targets.append(target)
        if targets:
            return targets
    return [
        {
            "id": "primary",
            "label": "Primary",
            "url": CREDITS_URL,
            "billing_account": DEFAULT_BILLING_ACCOUNT,
            "project": DEFAULT_PROJECT,
            "mode": SCRAPER_MODE,
        }
    ]


def fetch_local_credits(
    url: str | None = None, timeout: float | None = None
) -> dict:
    target = url or CREDITS_URL
    limit = CREDITS_TIMEOUT_SECONDS if timeout is None else timeout
    request = urllib.request.Request(
        target, headers={"Accept": "application/json"}
    )
    try:
        with urllib.request.urlopen(request, timeout=limit) as response:
            body = response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as error:
        detail = ""
        try:
            detail = error.read().decode("utf-8", errors="replace")
        except OSError:
            pass
        try:
            payload = json.loads(detail)
        except json.JSONDecodeError:
            payload = None
        if isinstance(payload, dict) and isinstance(payload.get("accounts"), list):
            return payload
        if isinstance(payload, dict) and payload.get("error"):
            raise RuntimeError(str(payload["error"])) from error
        snippet = " ".join(detail.split())[:300]
        raise RuntimeError(
            f"gcp-credits service returned HTTP {error.code}: {snippet or error.reason}"
        ) from error
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        reason = getattr(error, "reason", error)
        raise RuntimeError(
            f"gcp-credits service unreachable at {target}: {reason}"
        ) from error
    try:
        return json.loads(body)
    except json.JSONDecodeError as error:
        raise RuntimeError("gcp-credits returned invalid JSON") from error


def fetch_credits(fetch_fn=None, *, url: str | None = None) -> dict:
    payload = fetch_fn() if fetch_fn is not None else fetch_local_credits(url)
    if not isinstance(payload, dict):
        raise RuntimeError("gcp-credits returned a non-object response")
    if payload.get("error"):
        raise RuntimeError(str(payload["error"]))
    if isinstance(payload.get("accounts"), list):
        if not payload["accounts"]:
            raise RuntimeError("gcp-credits response has no accounts")
        return payload
    if payload.get("total_remaining") is None:
        raise RuntimeError("gcp-credits response is missing total_remaining")
    return payload


_BILLING_ACCOUNT_ID_RE = re.compile(
    r"^[A-Z0-9]{6}-[A-Z0-9]{6}-[A-Z0-9]{6}$", re.IGNORECASE
)
_BQ_PROJECT_RE = re.compile(r"^[a-z][a-z0-9-]{4,62}$")
_BQ_DATASET_RE = re.compile(r"^[A-Za-z0-9_]{1,1024}$")
_BQ_TABLE_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_-]{0,1023}$")
_BQ_COLUMN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_BQ_MATCH_FIELDS = {
    "id": "id",
    "name": "name",
    "full_name": "full_name",
    "type": "type",
}


def _base64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _der_tlv(data: bytes, offset: int) -> tuple[int, bytes, int]:
    if offset + 2 > len(data):
        raise ValueError("truncated DER")
    tag = data[offset]
    length = data[offset + 1]
    cursor = offset + 2
    if length & 0x80:
        count = length & 0x7F
        if count == 0 or cursor + count > len(data):
            raise ValueError("unsupported DER length")
        length = int.from_bytes(data[cursor : cursor + count], "big")
        cursor += count
    end = cursor + length
    if end > len(data):
        raise ValueError("truncated DER value")
    return tag, data[cursor:end], end


def _parse_rsa_private_key(pem: str) -> tuple[int, int, int]:
    """Return (modulus, public_exponent, private_exponent) from a PEM RSA key."""
    lines = [line.strip() for line in str(pem or "").splitlines()]
    body: list[str] = []
    inside = False
    is_pkcs8 = False
    for line in lines:
        if line.startswith("-----BEGIN ") and "PRIVATE KEY-----" in line:
            inside = True
            is_pkcs8 = "RSA PRIVATE KEY" not in line
            continue
        if line.startswith("-----END "):
            break
        if inside and line:
            body.append(line)
    if not body:
        raise ValueError("RSA private key PEM is missing")
    try:
        der = base64.b64decode("".join(body))
    except Exception as error:
        raise ValueError("RSA private key PEM is invalid base64") from error
    tag, sequence, _ = _der_tlv(der, 0)
    if tag != 0x30:
        raise ValueError("RSA private key is not a DER sequence")
    inner = sequence
    if is_pkcs8:
        tag, _version, pos = _der_tlv(inner, 0)
        if tag != 0x02:
            raise ValueError("PKCS#8 version missing")
        tag, _algorithm, pos = _der_tlv(inner, pos)
        if tag != 0x30:
            raise ValueError("PKCS#8 algorithm missing")
        tag, private_octets, _ = _der_tlv(inner, pos)
        if tag != 0x04:
            raise ValueError("PKCS#8 private key missing")
        tag, inner, _ = _der_tlv(private_octets, 0)
        if tag != 0x30:
            raise ValueError("PKCS#8 RSA key is not a sequence")
    tag, _version, pos = _der_tlv(inner, 0)
    if tag != 0x02:
        raise ValueError("RSA key version missing")
    tag, n_bytes, pos = _der_tlv(inner, pos)
    if tag != 0x02:
        raise ValueError("RSA modulus missing")
    tag, e_bytes, pos = _der_tlv(inner, pos)
    if tag != 0x02:
        raise ValueError("RSA public exponent missing")
    tag, d_bytes, pos = _der_tlv(inner, pos)
    if tag != 0x02:
        raise ValueError("RSA private exponent missing")
    return (
        int.from_bytes(n_bytes, "big", signed=False),
        int.from_bytes(e_bytes, "big", signed=False),
        int.from_bytes(d_bytes, "big", signed=False),
    )


def _rsa_sign_sha256(pem: str, message: bytes) -> bytes:
    modulus, _exponent, private = _parse_rsa_private_key(pem)
    if modulus <= 0 or private <= 0:
        raise ValueError("RSA key is invalid")
    digest = hashlib.sha256(message).digest()
    digest_info = (
        bytes.fromhex("3031300d060960864801650304020105000420") + digest
    )
    size = (modulus.bit_length() + 7) // 8
    if size < len(digest_info) + 11:
        raise ValueError("RSA key is too small for RS256")
    encoded = (
        b"\x00\x01"
        + b"\xff" * (size - len(digest_info) - 3)
        + b"\x00"
        + digest_info
    )
    signature = pow(int.from_bytes(encoded, "big"), private, modulus)
    return signature.to_bytes(size, "big")


def _load_gcp_credentials() -> dict:
    raw = os.environ.get("GCP_CREDITS_ADC_JSON", "").strip()
    if raw:
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as error:
            raise RuntimeError("GCP_CREDITS_ADC_JSON is invalid JSON") from error
        if not isinstance(data, dict):
            raise RuntimeError("GCP_CREDITS_ADC_JSON must be a JSON object")
        return data
    path = (
        os.environ.get("GCP_CREDITS_CREDENTIALS_PATH", "").strip()
        or os.environ.get("GOOGLE_APPLICATION_CREDENTIALS", "").strip()
    )
    if not path:
        path = str(
            Path.home() / ".config/gcloud/application_default_credentials.json"
        )
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError as error:
        raise RuntimeError(
            "GCP API credentials not configured "
            "(set GCP_CREDITS_ADC_JSON or GOOGLE_APPLICATION_CREDENTIALS)"
        ) from error
    except OSError as error:
        raise RuntimeError(f"GCP API credentials unreadable: {error}") from error
    except json.JSONDecodeError as error:
        raise RuntimeError("GCP API credentials JSON is invalid") from error
    if not isinstance(data, dict):
        raise RuntimeError("GCP API credentials must be a JSON object")
    return data


def _credential_cache_key(credentials: dict) -> str:
    return hashlib.sha256(
        json.dumps(
            credentials, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
    ).hexdigest()


def _oauth_token_request(
    form: dict, *, token_uri: str = GCP_OAUTH_TOKEN_URL
) -> dict:
    data = urllib.parse.urlencode(form).encode("utf-8")
    request = urllib.request.Request(
        token_uri,
        data=data,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            payload = json.loads(
                response.read().decode("utf-8", errors="replace")
            )
    except urllib.error.HTTPError as error:
        detail = ""
        try:
            parsed = json.loads(error.read().decode("utf-8", errors="replace"))
            if isinstance(parsed, dict):
                detail = str(
                    parsed.get("error_description")
                    or parsed.get("error")
                    or ""
                )
        except Exception:
            detail = ""
        raise RuntimeError(
            f"GCP OAuth token request failed: HTTP {error.code}"
            + (f" ({detail[:160]})" if detail else "")
        ) from error
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        reason = getattr(error, "reason", error)
        raise RuntimeError(f"GCP OAuth token request failed: {reason}") from error
    except json.JSONDecodeError as error:
        raise RuntimeError("GCP OAuth token response was invalid JSON") from error
    if not isinstance(payload, dict) or not payload.get("access_token"):
        raise RuntimeError("GCP OAuth token response is missing access_token")
    return payload


def _get_gcp_access_token() -> tuple[str, str]:
    credentials = _load_gcp_credentials()
    cache_key = _credential_cache_key(credentials)
    now = time.time()
    cached = _TOKEN_CACHE.get(cache_key)
    cred_type = str(credentials.get("type") or "").strip()
    if cached and cached[1] > now + 60:
        return cached[0], cred_type
    if cred_type == "authorized_user":
        if any(
            not credentials.get(key)
            for key in ("client_id", "client_secret", "refresh_token")
        ):
            raise RuntimeError("authorized_user credentials are incomplete")
        payload = _oauth_token_request(
            {
                "client_id": credentials["client_id"],
                "client_secret": credentials["client_secret"],
                "refresh_token": credentials["refresh_token"],
                "grant_type": "refresh_token",
            }
        )
    elif cred_type == "service_account":
        client_email = str(credentials.get("client_email") or "").strip()
        private_key = str(credentials.get("private_key") or "")
        if not client_email or not private_key:
            raise RuntimeError("service_account credentials are incomplete")
        token_uri = str(
            credentials.get("token_uri") or GCP_OAUTH_TOKEN_URL
        ).strip()
        header = {"alg": "RS256", "typ": "JWT"}
        if credentials.get("private_key_id"):
            header["kid"] = str(credentials["private_key_id"])
        issued_at = int(now)
        claims = {
            "iss": client_email,
            "scope": GCP_SCOPE,
            "aud": token_uri,
            "iat": issued_at,
            "exp": issued_at + 3600,
        }
        signing_input = (
            _base64url(
                json.dumps(header, separators=(",", ":")).encode("utf-8")
            )
            + "."
            + _base64url(
                json.dumps(claims, separators=(",", ":")).encode("utf-8")
            )
        ).encode("ascii")
        try:
            signature = _rsa_sign_sha256(private_key, signing_input)
        except ValueError as error:
            raise RuntimeError(
                f"service_account private key is invalid: {error}"
            ) from error
        assertion = (
            signing_input.decode("ascii") + "." + _base64url(signature)
        )
        payload = _oauth_token_request(
            {
                "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                "assertion": assertion,
            },
            token_uri=token_uri,
        )
    else:
        raise RuntimeError(
            f"unsupported GCP credential type: {cred_type or 'missing'}"
        )
    token = str(payload["access_token"])
    try:
        expires_in = float(payload.get("expires_in") or 3600)
    except (TypeError, ValueError):
        expires_in = 3600.0
    _TOKEN_CACHE.clear()
    _TOKEN_CACHE[cache_key] = (token, now + max(60.0, expires_in))
    return token, cred_type


def _gcp_json_request(
    url: str,
    *,
    token: str,
    method: str = "GET",
    payload: dict | None = None,
    headers: dict | None = None,
    timeout: float = 45,
) -> dict:
    request_headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    }
    if headers:
        request_headers.update(headers)
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        request_headers["Content-Type"] = "application/json"
    request = urllib.request.Request(
        url, data=data, headers=request_headers, method=method
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as error:
        message = ""
        try:
            parsed = json.loads(
                error.read().decode("utf-8", errors="replace")
            )
            if isinstance(parsed, dict):
                err = parsed.get("error")
                if isinstance(err, dict):
                    message = str(err.get("message") or err.get("status") or "")
                elif isinstance(err, str):
                    message = err
        except Exception:
            message = ""
        raise GcpApiError(
            f"GCP API HTTP {error.code}"
            + (f": {message[:300]}" if message else ""),
            status_code=error.code,
        ) from error
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        reason = getattr(error, "reason", error)
        raise RuntimeError(f"GCP API request failed: {reason}") from error
    if not body.strip():
        return {}
    try:
        parsed = json.loads(body)
    except json.JSONDecodeError as error:
        raise RuntimeError("GCP API returned invalid JSON") from error
    if not isinstance(parsed, dict):
        raise RuntimeError("GCP API returned a non-object response")
    return parsed


def _parse_non_negative_float(value, field: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError) as error:
        raise RuntimeError(f"{field} must be a number") from error
    if not math.isfinite(number) or number < 0:
        raise RuntimeError(f"{field} must be a non-negative finite number")
    return number


def _validate_api_target(target: dict) -> dict:
    mode = _account_mode(target)
    if mode not in API_MODES:
        raise RuntimeError(f"unsupported gcp-credits mode: {mode}")
    bigquery = target.get("bigquery")
    if not isinstance(bigquery, dict):
        if mode == "api":
            raise RuntimeError(
                "gcp-credits mode 'api' requires a 'bigquery' billing export "
                "source; public Cloud Billing and Budgets APIs do not expose "
                "promo credit balances or expiries"
            )
        raise RuntimeError("gcp-credits api/bigquery account requires bigquery config")
    project = str(bigquery.get("project") or "").strip()
    dataset = str(bigquery.get("dataset") or "").strip()
    table = str(bigquery.get("table") or "").strip()
    if not _BQ_PROJECT_RE.match(project):
        raise RuntimeError("bigquery.project is invalid")
    job_project = str(bigquery.get("job_project") or "").strip() or project
    if not _BQ_PROJECT_RE.match(job_project):
        raise RuntimeError("bigquery.job_project is invalid")
    if not _BQ_DATASET_RE.match(dataset):
        raise RuntimeError("bigquery.dataset is invalid")
    if not _BQ_TABLE_RE.match(table):
        raise RuntimeError("bigquery.table is invalid")
    credits_column = str(bigquery.get("credits_column") or "credits").strip()
    if not _BQ_COLUMN_RE.match(credits_column):
        raise RuntimeError("bigquery.credits_column is invalid")
    quota_project = str(bigquery.get("quota_project") or "").strip()
    if quota_project and not _BQ_PROJECT_RE.match(quota_project):
        raise RuntimeError("bigquery.quota_project is invalid")
    location = str(bigquery.get("location") or "").strip()
    if location and not re.match(r"^[A-Za-z0-9_-]{2,32}$", location):
        raise RuntimeError("bigquery.location is invalid")
    account_baseline = _utc_datetime(bigquery.get("baseline_at"))
    grants_raw = target.get("grants")
    if not isinstance(grants_raw, list) or not grants_raw:
        raise RuntimeError("gcp-credits api/bigquery account requires grants")
    grants: list[dict] = []
    seen_ids: set[str] = set()
    for index, raw_grant in enumerate(grants_raw):
        if not isinstance(raw_grant, dict):
            raise RuntimeError(f"grant {index + 1} must be an object")
        grant_id = (
            str(raw_grant.get("id") or f"grant-{index + 1}").strip()
            or f"grant-{index + 1}"
        )
        if grant_id in seen_ids:
            raise RuntimeError(f"duplicate grant id: {grant_id}")
        seen_ids.add(grant_id)
        display_name = str(raw_grant.get("display_name") or grant_id)
        has_value = raw_grant.get("value") is not None
        has_remaining = raw_grant.get("remaining") is not None
        if not has_value and not has_remaining:
            raise RuntimeError(f"grant {grant_id} needs value or remaining")
        value = (
            _parse_non_negative_float(
                raw_grant.get("value"), f"grant {grant_id} value"
            )
            if has_value
            else None
        )
        remaining = (
            _parse_non_negative_float(
                raw_grant.get("remaining"), f"grant {grant_id} remaining"
            )
            if has_remaining
            else value
        )
        if value is None:
            value = remaining
        start_time = _utc_datetime(raw_grant.get("start_time"))
        end_time = _utc_datetime(
            raw_grant.get("end_time")
            or raw_grant.get("expires_at")
            or raw_grant.get("expiry")
        )
        baseline_at = _utc_datetime(
            raw_grant.get("remaining_at")
            or raw_grant.get("baseline_at")
            or account_baseline
        )
        if baseline_at is None:
            baseline_at = start_time
        if baseline_at is None:
            raise RuntimeError(
                f"grant {grant_id} needs remaining_at, baseline_at, or start_time"
            )
        match = raw_grant.get("match")
        if match is None:
            match = {}
            for source_key, match_key in (
                ("credit_id", "id"),
                ("credit_name", "name"),
                ("credit_full_name", "full_name"),
                ("credit_type", "type"),
            ):
                if raw_grant.get(source_key):
                    match[match_key] = raw_grant[source_key]
        if not isinstance(match, dict):
            raise RuntimeError(f"grant {grant_id} match must be an object")
        normalized_match: dict[str, list[str]] = {}
        for key in _BQ_MATCH_FIELDS:
            if key not in match or match[key] in (None, ""):
                continue
            raw_values = match[key]
            values = raw_values if isinstance(raw_values, list) else [raw_values]
            cleaned: list[str] = []
            for item in values:
                text = str(item).strip()
                if text and text not in cleaned:
                    cleaned.append(text)
            if cleaned:
                normalized_match[key] = cleaned
        if not normalized_match:
            raise RuntimeError(
                f"grant {grant_id} needs a match filter (id/name/full_name/type) "
                "or credit_id/credit_name/credit_full_name/credit_type"
            )
        grants.append(
            {
                "id": grant_id,
                "display_name": display_name,
                "value": value,
                "remaining": remaining,
                "baseline_at": baseline_at,
                "start_time": start_time,
                "end_time": end_time,
                "match": normalized_match,
                "active": raw_grant.get("active") is not False,
            }
        )
    return {
        "mode": mode,
        "billing_account": str(target.get("billing_account") or "").strip(),
        "project": str(target.get("project") or "").strip(),
        "currency": str(target.get("currency") or "").strip(),
        "console_url": str(target.get("console_url") or "").strip(),
        "bigquery": {
            "project": project,
            "job_project": job_project,
            "dataset": dataset,
            "table": table,
            "credits_column": credits_column,
            "quota_project": quota_project,
            "location": location,
        },
        "grants": grants,
    }


def _billing_account_metadata(billing_account: str, token: str) -> dict:
    account_id = str(billing_account or "").strip()
    if not _BILLING_ACCOUNT_ID_RE.match(account_id):
        raise RuntimeError("billing_account must be a 6-6-6 billing account ID")
    payload = _gcp_json_request(
        f"{CLOUD_BILLING_API_URL}/billingAccounts/"
        + urllib.parse.quote(account_id, safe=""),
        token=token,
    )
    return {
        "currency": str(payload.get("currencyCode") or "").strip(),
        "open": payload.get("open"),
    }


def _sql_timestamp_literal(value: datetime) -> str:
    return (
        "TIMESTAMP('"
        + value.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S+00:00")
        + "')"
    )


def _build_bigquery_query(parsed: dict) -> tuple[str, list[dict], list[str]]:
    bigquery = parsed["bigquery"]
    grants = parsed["grants"]
    table_ref = (
        f"`{bigquery['project']}.{bigquery['dataset']}.{bigquery['table']}`"
    )
    credits_column = bigquery["credits_column"]
    parameters: list[dict] = []
    param_counter = 0

    def add_string_param(value: str) -> str:
        nonlocal param_counter
        name = f"p{param_counter}"
        param_counter += 1
        parameters.append(
            {
                "name": name,
                "parameterType": {"type": "STRING"},
                "parameterValue": {"value": value},
            }
        )
        return name

    earliest = min(grant["baseline_at"] for grant in grants)
    select_parts: list[str] = []
    aliases: list[str] = []
    for index, grant in enumerate(grants):
        conditions = [
            "t.`usage_start_time` >= "
            + _sql_timestamp_literal(grant["baseline_at"])
        ]
        for key, column_name in _BQ_MATCH_FIELDS.items():
            values = grant["match"].get(key)
            if not values:
                continue
            column = f"c.`{column_name}`"
            if len(values) == 1:
                placeholder = add_string_param(values[0])
                conditions.append(f"{column} = @{placeholder}")
            else:
                placeholders = [add_string_param(value) for value in values]
                conditions.append(
                    f"{column} IN ({', '.join('@' + p for p in placeholders)})"
                )
        alias = f"g{index}"
        select_parts.append(
            "IFNULL(SUM(CASE WHEN "
            + " AND ".join(conditions)
            + f" THEN -c.`amount` ELSE 0 END), 0) AS `{alias}`"
        )
        aliases.append(alias)
    sql = (
        "SELECT\n  "
        + ",\n  ".join(select_parts)
        + f"\nFROM {table_ref} AS t, UNNEST(t.`{credits_column}`) AS c\n"
        + "WHERE t.`usage_start_time` >= " + _sql_timestamp_literal(earliest)
    )
    return sql, parameters, aliases


def _bigquery_rows(response: dict) -> list[dict]:
    schema = response.get("schema")
    fields: list[str] = []
    if isinstance(schema, dict) and isinstance(schema.get("fields"), list):
        for field in schema["fields"]:
            if isinstance(field, dict) and field.get("name"):
                fields.append(str(field["name"]))
    rows: list[dict] = []
    raw_rows = response.get("rows")
    if not isinstance(raw_rows, list):
        return rows
    for raw_row in raw_rows:
        cells = raw_row.get("f") if isinstance(raw_row, dict) else None
        if not isinstance(cells, list):
            continue
        row: dict = {}
        for index, cell in enumerate(cells):
            if index >= len(fields):
                break
            row[fields[index]] = cell.get("v") if isinstance(cell, dict) else None
        rows.append(row)
    return rows


def _bigquery_query(
    sql: str,
    parameters: list[dict],
    *,
    project: str,
    job_project: str = "",
    token: str,
    quota_project: str = "",
    location: str = "",
) -> list[dict]:
    if not _BQ_PROJECT_RE.match(str(project or "")):
        raise RuntimeError("bigquery.project is invalid")
    job_project = str(job_project or project or "").strip() or project
    if not _BQ_PROJECT_RE.match(job_project):
        raise RuntimeError("bigquery.job_project is invalid")
    project_path = urllib.parse.quote(job_project, safe="")
    headers: dict[str, str] = {}
    if quota_project:
        headers["x-goog-user-project"] = quota_project
    payload: dict = {
        "query": sql,
        "useLegacySql": False,
        "timeoutMs": 30000,
        "maxResults": 100,
    }
    if parameters:
        payload["queryParameters"] = parameters
    if location:
        payload["location"] = location
    response = _gcp_json_request(
        f"{BIGQUERY_API_URL}/projects/{project_path}/queries",
        token=token,
        method="POST",
        payload=payload,
        headers=headers,
    )
    job_id = ""
    job_location = location
    if isinstance(response.get("jobReference"), dict):
        job_id = str(response["jobReference"].get("jobId") or "")
        job_location = str(
            response["jobReference"].get("location") or job_location
        )
    if response.get("jobComplete") is False and job_id:
        for _ in range(10):
            query = {"timeoutMs": 10000, "maxResults": 100}
            if job_location:
                query["location"] = job_location
            response = _gcp_json_request(
                f"{BIGQUERY_API_URL}/projects/{project_path}/queries/"
                + urllib.parse.quote(job_id, safe="")
                + "?"
                + urllib.parse.urlencode(query),
                token=token,
                headers=headers,
            )
            if response.get("jobComplete") is not False:
                break
            time.sleep(1)
        else:
            raise RuntimeError("BigQuery query did not complete in time")
    rows = _bigquery_rows(response)
    page_token = response.get("pageToken")
    while page_token and job_id:
        query = {
            "timeoutMs": 10000,
            "maxResults": 100,
            "pageToken": str(page_token),
        }
        if job_location:
            query["location"] = job_location
        response = _gcp_json_request(
            f"{BIGQUERY_API_URL}/projects/{project_path}/queries/"
            + urllib.parse.quote(job_id, safe="")
            + "?"
            + urllib.parse.urlencode(query),
            token=token,
            headers=headers,
        )
        rows.extend(_bigquery_rows(response))
        page_token = response.get("pageToken")
    return rows


def _error_status_code(error: Exception) -> int | None:
    status = getattr(error, "status_code", None)
    if isinstance(status, int):
        return status
    match = re.search(r"\bHTTP\s+(\d{3})\b", str(error))
    return int(match.group(1)) if match else None


def _is_bigquery_table_missing(error: Exception) -> bool:
    message = str(error)
    lowered = message.lower()
    if "was not found" in lowered or "not found: table" in lowered:
        return True
    if _error_status_code(error) == 404 or "HTTP 404" in message:
        return "not found" in lowered or "table" in lowered
    return False


def _is_backfill_pending_error(error: Exception) -> bool:
    if isinstance(error, GcpBackfillPendingError):
        return True
    lowered = str(error).lower()
    return (
        "backfill pending" in lowered
        or "not populated yet" in lowered
        or _is_bigquery_table_missing(error)
    )


def fetch_api_credits(
    target: dict, *, now: datetime | None = None
) -> dict:
    """Compute live credit balances from declarative grants plus BigQuery export.

    Public Cloud Billing and Budgets APIs expose account metadata and budget
    config only; promo credit remaining balances and expiries are not exposed.
    BigQuery billing export exposes per-line-item credit consumption
    (`credits.amount` and credit identifiers), so each declarative grant starts
    from its captured baseline remaining balance and subtracts live consumption
    since that baseline timestamp.
    """
    now_dt = _utc_datetime(now) or utc_now()
    parsed = _validate_api_target(target)
    token, credential_type = _get_gcp_access_token()
    currency = parsed["currency"]
    billing_account = parsed["billing_account"]
    if parsed["mode"] == "api":
        if not billing_account:
            raise RuntimeError("gcp-credits api mode requires billing_account")
        metadata = _billing_account_metadata(billing_account, token)
        account_currency = str(metadata.get("currency") or "").strip()
        if account_currency:
            if currency and currency.upper() != account_currency.upper():
                raise RuntimeError(
                    "configured currency does not match billing account currency"
                )
            currency = account_currency
    elif not currency and billing_account:
        metadata = _billing_account_metadata(billing_account, token)
        currency = str(metadata.get("currency") or "").strip()
    if not currency:
        raise RuntimeError("gcp-credits account currency is required")
    bigquery = parsed["bigquery"]
    quota_project = bigquery.get("quota_project") or (
        bigquery["project"] if credential_type == "authorized_user" else ""
    )
    sql, parameters, aliases = _build_bigquery_query(parsed)
    try:
        rows = _bigquery_query(
            sql,
            parameters,
            project=bigquery["project"],
            job_project=bigquery.get("job_project") or bigquery["project"],
            token=token,
            quota_project=quota_project,
            location=bigquery.get("location") or "",
        )
    except RuntimeError as error:
        if _is_bigquery_table_missing(error):
            raise GcpBackfillPendingError(
                "BigQuery billing export table is not populated yet "
                "(backfill pending): "
                f"{bigquery['project']}.{bigquery['dataset']}.{bigquery['table']}"
            ) from error
        raise
    row = rows[0] if rows else {}
    credits: list[dict] = []
    total_remaining = 0.0
    for index, grant in enumerate(parsed["grants"]):
        try:
            consumed = float(row.get(aliases[index]) or 0.0)
        except (TypeError, ValueError):
            consumed = 0.0
        if not math.isfinite(consumed):
            consumed = 0.0
        remaining = grant["remaining"] - consumed
        if remaining < 0:
            remaining = 0.0
        if grant["value"] and remaining > grant["value"]:
            remaining = grant["value"]
        remaining = round(remaining, 6)
        total_remaining += remaining
        credit = {
            "name": grant["id"],
            "display_name": grant["display_name"],
            "remaining": remaining,
            "value": grant["value"],
            "currency": currency,
            "active": bool(grant.get("active", True)),
        }
        if grant["start_time"] is not None:
            credit["start_time"] = grant["start_time"].isoformat()
        if grant["end_time"] is not None:
            credit["end_time"] = grant["end_time"].isoformat()
        credits.append(credit)
    console_url = parsed["console_url"] or _console_url(
        billing_account, parsed["project"]
    )
    return {
        "ok": True,
        "checked_at": now_dt.isoformat(),
        "currency": currency,
        "total_remaining": round(total_remaining, 6),
        "credits": credits,
        "console_url": console_url,
        "billing_account": billing_account,
        "project": parsed["project"],
    }


def format_money(amount: float, currency: str = "") -> str:
    code = str(currency or "").upper()
    symbol = {"EUR": "€", "GBP": "£", "USD": "$", "SGD": "$"}.get(code, "$")
    text = f"{symbol}{float(amount):,.2f}"
    if code and code != "USD":
        text += f" {code}"
    return text


def credit_label(credit: dict) -> str:
    name = str(credit.get("display_name") or "").strip()
    if name.startswith("GCP Free Credit"):
        return "Welcome credit"
    if name.startswith("Google Developer Program"):
        return "Google Developer Program"
    name = re.sub(r"\s*-\s*CREDIT_TYPE_[A-Z0-9_]+$", "", name)
    return name or "Credit"


def short_date(value) -> str:
    parsed = parse_datetime(value)
    if parsed is None:
        return ""
    return f"{parsed.day} {parsed.strftime('%b %Y')}"


def credit_lines(payload: dict) -> list[str]:
    currency = str(payload.get("currency") or "")
    lines: list[str] = []
    credits = payload.get("credits")
    if not isinstance(credits, list):
        return lines
    for credit in credits:
        if not isinstance(credit, dict):
            continue
        try:
            remaining = float(credit.get("remaining") or 0)
        except (TypeError, ValueError):
            continue
        if credit.get("active") is False or remaining <= 0:
            continue
        line = f"- {credit_label(credit)}: {format_money(remaining, currency)}"
        try:
            original = float(credit.get("value") or 0)
        except (TypeError, ValueError):
            original = 0
        if original > 0:
            line += f" of {format_money(original, currency)}"
        expires = short_date(credit.get("end_time"))
        if expires:
            line += f" (expires {expires})"
        lines.append(line)
    return lines


def _account_views(payload: dict) -> list[dict]:
    raw = payload.get("accounts")
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, dict)]
    return [payload]


def _account_label(account: dict, index: int = 0) -> str:
    return str(
        account.get("label")
        or account.get("id")
        or account.get("billing_account")
        or f"Account {index + 1}"
    )


def _totals_by_currency_from_views(views: list[dict]) -> dict[str, float]:
    totals: dict[str, float] = {}
    for account in views:
        if account.get("error") or account.get("total_remaining") is None:
            continue
        try:
            total = float(account.get("total_remaining"))
        except (TypeError, ValueError):
            continue
        currency = str(account.get("currency") or "")
        totals[currency] = round(totals.get(currency, 0.0) + total, 6)
    return totals


def _is_mixed_currency(payload: dict, views: list[dict]) -> bool:
    if payload.get("mixed_currency") is True:
        return True
    if isinstance(payload.get("totals_by_currency"), dict):
        currencies = [str(key or "") for key in payload["totals_by_currency"].keys()]
        return len(currencies) > 1
    if len(views) > 1 and payload.get("total_remaining") is None:
        return len(_totals_by_currency_from_views(views)) > 1
    return False


def build_alert(payload: dict, threshold: float) -> str:
    threshold_text = f"${threshold:g}"
    views = _account_views(payload)
    mixed = _is_mixed_currency(payload, views)
    if mixed:
        low_accounts = [
            index
            for index, account in enumerate(views)
            if account.get("total_remaining") is not None
            and float(account["total_remaining"]) < threshold
        ]
        lines = [
            f"**GCP credits low** — {len(low_accounts)} of {len(views)} accounts "
            f"below the {threshold_text} threshold."
        ]
        links: list[str] = []
        for index, account in enumerate(views):
            label = _account_label(account, index)
            account_currency = str(account.get("currency") or "")
            marker = "⚠️ " if index in low_accounts else ""
            try:
                account_total = float(account.get("total_remaining") or 0)
                lines.append(
                    f"{marker}**{label}**: "
                    f"{format_money(account_total, account_currency)} remaining"
                )
            except (TypeError, ValueError):
                lines.append(f"**{label}**: balance unavailable")
            lines.extend(credit_lines(account))
            link = str(account.get("console_url") or payload.get("console_url") or "")
            if link.startswith("https://") and link not in links:
                links.append(link)
        for link in links:
            lines.append(f"[Open billing credits]({link})")
        return "\n".join(lines)
    total = float(payload["total_remaining"])
    currency = str(payload.get("currency") or "")
    money = format_money(total, currency)
    if len(views) <= 1:
        lines = [
            f"**GCP credits low** — {money} left, below the {threshold_text} threshold."
        ]
        lines.extend(credit_lines(views[0] if views else payload))
        link = str(payload.get("console_url") or CONSOLE_URL)
        if link.startswith("https://"):
            lines.append(f"[Open billing credits]({link})")
        return "\n".join(lines)
    lines = [
        f"**GCP credits low** — {money} left across {len(views)} accounts, "
        f"below the {threshold_text} threshold."
    ]
    links: list[str] = []
    for index, account in enumerate(views):
        label = _account_label(account, index)
        account_currency = str(account.get("currency") or currency)
        try:
            account_total = float(account.get("total_remaining") or 0)
            lines.append(
                f"**{label}**: {format_money(account_total, account_currency)} remaining"
            )
        except (TypeError, ValueError):
            lines.append(f"**{label}**: balance unavailable")
        lines.extend(credit_lines(account))
        link = str(account.get("console_url") or payload.get("console_url") or "")
        if link.startswith("https://") and link not in links:
            links.append(link)
    for link in links:
        lines.append(f"[Open billing credits]({link})")
    return "\n".join(lines)


def build_daily_report(
    payload: dict,
    threshold: float,
    now: datetime,
    baseline_total: float | dict,
) -> str:
    local_now = now.astimezone(TIMEZONE)
    views = _account_views(payload)
    mixed = _is_mixed_currency(payload, views)
    lines = [
        f"**GCP credits daily report** — "
        f"{local_now.day} {local_now.strftime('%b %Y')}",
    ]
    if mixed:
        totals = payload.get("totals_by_currency")
        if not isinstance(totals, dict):
            totals = _totals_by_currency_from_views(views)
        summary = " + ".join(
            format_money(float(value), currency)
            for currency, value in sorted(totals.items())
        )
        lines.append(f"Remaining: **{summary}**")
        if isinstance(baseline_total, dict):
            changes = []
            for currency, value in sorted(totals.items()):
                previous = baseline_total.get(currency)
                if previous is None:
                    continue
                try:
                    previous_float = float(previous)
                    current_float = float(value)
                except (TypeError, ValueError):
                    continue
                change = previous_float - current_float
                if change >= 0:
                    changes.append(
                        f"{currency or 'credits'}: "
                        f"{format_money(change, currency)} drained "
                        f"(from {format_money(previous_float, currency)})"
                    )
                else:
                    changes.append(
                        f"{currency or 'credits'}: "
                        f"{format_money(-change, currency)} increased "
                        f"(from {format_money(previous_float, currency)})"
                    )
            if changes:
                lines.append("24h change: " + " · ".join(changes))
        for index, account in enumerate(views):
            label = _account_label(account, index)
            account_currency = str(account.get("currency") or "")
            try:
                account_total = float(account.get("total_remaining") or 0)
                lines.append(
                    f"**{label}**: "
                    f"{format_money(account_total, account_currency)} remaining"
                )
            except (TypeError, ValueError):
                lines.append(f"**{label}**: balance unavailable")
            lines.extend(credit_lines(account))
        if any(
            account.get("total_remaining") is not None
            and float(account["total_remaining"]) < threshold
            for account in views
        ):
            lines.append(f"⚠️ At least one account is below the ${threshold:g} alert threshold.")
        return "\n".join(lines)
    total = float(payload["total_remaining"])
    currency = str(payload.get("currency") or "")
    lines.append(f"Remaining: **{format_money(total, currency)}**")
    change = float(baseline_total) - total
    if change >= 0:
        lines.append(
            f"Previous day drain: **{format_money(change, currency)}** "
            f"(from {format_money(baseline_total, currency)} 24h ago)"
        )
    else:
        lines.append(
            f"Credits increased: **{format_money(-change, currency)}** "
            f"(from {format_money(baseline_total, currency)} 24h ago)"
        )
    if len(views) <= 1:
        lines.extend(credit_lines(views[0] if views else payload))
    else:
        for index, account in enumerate(views):
            label = _account_label(account, index)
            account_currency = str(account.get("currency") or currency)
            try:
                account_total = float(account.get("total_remaining") or 0)
                lines.append(
                    f"**{label}**: {format_money(account_total, account_currency)} remaining"
                )
            except (TypeError, ValueError):
                lines.append(f"**{label}**: balance unavailable")
            lines.extend(credit_lines(account))
    if total < threshold:
        lines.append(f"⚠️ Below the ${threshold:g} alert threshold.")
    return "\n".join(lines)


def load_history(state_dir: Path | str | None = None) -> list[dict]:
    base = Path(state_dir) if state_dir is not None else STATE_DIR
    data = load_json(base / HISTORY_FILE, [])
    if isinstance(data, dict):
        data = data.get("samples", [])
    if not isinstance(data, list):
        return []
    samples = []
    for item in data:
        if not isinstance(item, dict):
            continue
        stamp = parse_datetime(item.get("at"))
        if stamp is None:
            continue
        raw_totals = item.get("totals_by_currency")
        if isinstance(raw_totals, dict):
            totals: dict[str, float] = {}
            for currency, value in raw_totals.items():
                try:
                    totals[str(currency or "")] = round(float(value), 6)
                except (TypeError, ValueError):
                    continue
            if totals:
                samples.append(
                    {
                        "at": stamp.isoformat(),
                        "totals_by_currency": totals,
                        "currency": "MIXED",
                    }
                )
            continue
        try:
            total = float(item.get("total"))
        except (TypeError, ValueError):
            continue
        samples.append(
            {
                "at": stamp.isoformat(),
                "total": total,
                "currency": str(item.get("currency") or ""),
            }
        )
    samples.sort(key=lambda item: item["at"])
    return samples


def record_history_sample(
    samples: list[dict], current: datetime, total: float, currency: str
) -> list[dict]:
    cutoff = current - timedelta(days=HISTORY_DAYS)
    kept = [
        sample
        for sample in samples
        if (parse_datetime(sample.get("at")) or current) >= cutoff
    ]
    kept.append(
        {
            "at": current.isoformat(),
            "total": round(float(total), 6),
            "currency": currency,
        }
    )
    kept.sort(key=lambda item: item["at"])
    return kept


def record_mixed_history_sample(
    samples: list[dict], current: datetime, totals_by_currency: dict[str, float]
) -> list[dict]:
    cutoff = current - timedelta(days=HISTORY_DAYS)
    kept = [
        sample
        for sample in samples
        if isinstance(sample.get("totals_by_currency"), dict)
        and (parse_datetime(sample.get("at")) or current) >= cutoff
    ]
    kept.append(
        {
            "at": current.isoformat(),
            "totals_by_currency": {
                str(currency or ""): round(float(total), 6)
                for currency, total in totals_by_currency.items()
            },
            "currency": "MIXED",
        }
    )
    kept.sort(key=lambda item: item["at"])
    return kept


def _utc_datetime(value) -> datetime | None:
    parsed = parse_datetime(value)
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def load_account_snapshots(
    state_dir: Path | str | None = None,
) -> list[dict]:
    """Load timestamped per-account balances; tolerate missing/corrupt files."""
    base = Path(state_dir) if state_dir is not None else STATE_DIR
    data = load_json(base / SNAPSHOTS_FILE, {})
    if isinstance(data, dict):
        raw = data.get("samples", [])
    elif isinstance(data, list):
        raw = data
    else:
        return []
    if not isinstance(raw, list):
        return []
    samples: list[dict] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        stamp = _utc_datetime(item.get("at"))
        if stamp is None:
            continue
        account_id = str(
            item.get("account_id") or item.get("id") or ""
        ).strip()
        if not account_id:
            continue
        raw_balance = (
            item.get("total_remaining")
            if "total_remaining" in item
            else item.get("balance")
        )
        try:
            balance = float(raw_balance)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(balance):
            continue
        samples.append(
            {
                "at": stamp.isoformat(),
                "account_id": account_id,
                "currency": str(item.get("currency") or ""),
                "total_remaining": round(balance, 6),
            }
        )
    samples.sort(key=lambda item: (item["at"], item["account_id"]))
    return samples


def record_account_snapshots(
    samples: list[dict],
    current: datetime,
    accounts: list[dict],
) -> list[dict]:
    """Merge one timestamped balance sample per successful account."""
    now_dt = _utc_datetime(current) or current
    cutoff = now_dt - timedelta(days=HISTORY_DAYS)
    kept: list[dict] = []
    for sample in samples or []:
        if not isinstance(sample, dict):
            continue
        stamp = _utc_datetime(sample.get("at"))
        if stamp is None or stamp < cutoff:
            continue
        account_id = str(sample.get("account_id") or "").strip()
        if not account_id:
            continue
        try:
            balance = float(sample.get("total_remaining"))
        except (TypeError, ValueError):
            continue
        if not math.isfinite(balance):
            continue
        kept.append(
            {
                "at": stamp.isoformat(),
                "account_id": account_id,
                "currency": str(sample.get("currency") or ""),
                "total_remaining": round(balance, 6),
            }
        )
    for index, account in enumerate(accounts or []):
        if not isinstance(account, dict):
            continue
        if account.get("error") or account.get("total_remaining") is None:
            continue
        try:
            balance = float(account.get("total_remaining"))
        except (TypeError, ValueError):
            continue
        if not math.isfinite(balance):
            continue
        account_id = (
            str(account.get("id") or f"account-{index + 1}").strip()
            or f"account-{index + 1}"
        )
        entry = {
            "at": now_dt.isoformat(),
            "account_id": account_id,
            "currency": str(account.get("currency") or ""),
            "total_remaining": round(balance, 6),
        }
        kept = [
            sample
            for sample in kept
            if not (
                sample["account_id"] == account_id
                and sample["at"] == entry["at"]
            )
        ]
        kept.append(entry)
    kept.sort(key=lambda item: (item["at"], item["account_id"]))
    return kept


def _record_account_snapshots(accounts: list[dict], current: datetime) -> None:
    try:
        samples = record_account_snapshots(
            load_account_snapshots(), current, accounts
        )
        if samples:
            atomic_write_json(
                STATE_DIR / SNAPSHOTS_FILE,
                {"version": 1, "samples": samples},
            )
    except Exception as error:
        log(f"gcp-credits snapshot history failed: {error}")


def account_expiry(account: dict) -> datetime | None:
    """Return the earliest expiry among active, non-empty credits."""
    if not isinstance(account, dict):
        return None
    candidates: list[datetime] = []
    credits = account.get("credits")
    if isinstance(credits, list):
        for credit in credits:
            if not isinstance(credit, dict):
                continue
            if credit.get("active") is False:
                continue
            try:
                remaining = float(credit.get("remaining") or 0)
            except (TypeError, ValueError):
                remaining = 0.0
            if remaining <= 0:
                continue
            stamp = _utc_datetime(credit.get("end_time"))
            if stamp is not None:
                candidates.append(stamp)
    if not candidates:
        for key in ("expiry", "expires_at", "end_time"):
            stamp = _utc_datetime(account.get(key))
            if stamp is not None:
                candidates.append(stamp)
    return min(candidates) if candidates else None


def _credit_expiry_buckets(
    account: dict, remaining: float
) -> list[tuple[datetime | None, float]]:
    """Return active positive credit buckets as (expiry, remaining)."""
    if not isinstance(account, dict):
        return []
    buckets: list[tuple[datetime | None, float]] = []
    credits = account.get("credits")
    if isinstance(credits, list):
        for credit in credits:
            if not isinstance(credit, dict):
                continue
            if credit.get("active") is False:
                continue
            try:
                amount = float(credit.get("remaining") or 0)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(amount) or amount <= 0:
                continue
            stamp = _utc_datetime(credit.get("end_time"))
            buckets.append((stamp, amount))
    if not buckets:
        fallback: datetime | None = None
        for key in ("expiry", "expires_at", "end_time"):
            stamp = _utc_datetime(account.get(key))
            if stamp is not None:
                fallback = stamp
                break
        if math.isfinite(remaining) and remaining > 0:
            buckets.append((fallback, remaining))
        return buckets
    if not any(stamp is not None for stamp, _ in buckets):
        for key in ("expiry", "expires_at", "end_time"):
            fallback = _utc_datetime(account.get(key))
            if fallback is not None:
                buckets = [
                    (fallback, amount) for _, amount in buckets
                ]
                break
    return buckets


def _format_bucket_amount(amount: float) -> str:
    try:
        value = float(amount)
    except (TypeError, ValueError):
        value = 0.0
    return f"{value:,.2f}"


_BILLING_ID_RE = re.compile(
    r"\b[A-Za-z0-9]{6}-[A-Za-z0-9]{6}-[A-Za-z0-9]{6}\b"
)
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_MULTI_ACCOUNT_LABEL_ALIASES = {
    "primary": "Primary",
    "account 1": "Primary",
    "account-1": "Primary",
    "secondary": "Secondary",
    "second account": "Secondary",
    "account 2": "Secondary",
    "account-2": "Secondary",
}


def _safe_account_label(account: dict, index: int, multiple: bool) -> str:
    if not multiple:
        return "GCP"
    raw = str(account.get("label") or "").strip()
    account_id = str(account.get("id") or "").strip()
    alias = _MULTI_ACCOUNT_LABEL_ALIASES.get(raw.lower())
    if alias:
        return alias
    if not raw:
        alias = _MULTI_ACCOUNT_LABEL_ALIASES.get(account_id.lower())
        if alias:
            return alias
        if account_id.lower().startswith("account-"):
            suffix = account_id.split("-", 1)[1].strip()
            if suffix:
                return f"Account {suffix}"
        return f"Account {index + 1}"
    if (
        _EMAIL_RE.search(raw)
        or _BILLING_ID_RE.search(raw)
        or "://" in raw
        or len(raw) > 32
    ):
        alias = _MULTI_ACCOUNT_LABEL_ALIASES.get(account_id.lower())
        if alias:
            return alias
        return f"Account {index + 1}"
    return re.sub(r"\s+", " ", raw).strip()[:32] or f"Account {index + 1}"


def _format_credit_amount(amount: float, currency: str = "") -> str:
    code = str(currency or "").strip().upper()
    try:
        value = float(amount)
    except (TypeError, ValueError):
        value = 0.0
    text = f"{value:,.2f}"
    return f"{code} {text}" if code else text


def _format_burn_span_hint(span_days: float) -> str:
    hours = max(0.0, float(span_days or 0.0) * 24.0)
    if hours >= 24.0:
        return ""
    if abs(hours - round(hours)) < 0.05:
        return f"{int(round(hours))}h est"
    return f"{math.floor(hours * 10) / 10:.1f}h est"


def _burn_points_for_account(
    samples: list[dict],
    account_id: str,
    currency: str,
    now_dt: datetime,
) -> list[tuple[datetime, float]]:
    cutoff = now_dt - timedelta(days=BURN_WINDOW_DAYS)
    by_stamp: dict[str, tuple[datetime, float]] = {}
    for sample in samples or []:
        if not isinstance(sample, dict):
            continue
        if str(sample.get("account_id") or "") != account_id:
            continue
        stamp = _utc_datetime(sample.get("at"))
        if stamp is None or stamp < cutoff or stamp > now_dt:
            continue
        sample_currency = str(sample.get("currency") or "").strip().upper()
        if currency and sample_currency and sample_currency != currency.upper():
            continue
        try:
            balance = float(sample.get("total_remaining"))
        except (TypeError, ValueError):
            continue
        if not math.isfinite(balance):
            continue
        by_stamp[stamp.isoformat()] = (stamp, balance)
    return sorted(by_stamp.values(), key=lambda pair: pair[0])


def _legacy_burn_points(
    legacy_samples: list[dict],
    currency: str,
    currency_account_count: int,
    now_dt: datetime,
) -> list[tuple[datetime, float]]:
    """Derive a single-account series from legacy combined history."""
    if not currency or currency_account_count != 1:
        return []
    cutoff = now_dt - timedelta(days=BURN_WINDOW_DAYS)
    by_stamp: dict[str, tuple[datetime, float]] = {}
    target = currency.upper()
    for sample in legacy_samples or []:
        if not isinstance(sample, dict):
            continue
        stamp = _utc_datetime(sample.get("at"))
        if stamp is None or stamp < cutoff or stamp > now_dt:
            continue
        raw_totals = sample.get("totals_by_currency")
        value = None
        if isinstance(raw_totals, dict):
            for key, raw_value in raw_totals.items():
                if str(key or "").strip().upper() == target:
                    value = raw_value
                    break
        else:
            if str(sample.get("currency") or "").strip().upper() != target:
                continue
            value = sample.get("total")
        try:
            balance = float(value)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(balance):
            continue
        by_stamp[stamp.isoformat()] = (stamp, balance)
    return sorted(by_stamp.values(), key=lambda pair: pair[0])


def _burn_estimate(
    points: list[tuple[datetime, float]], *, now_dt: datetime
) -> dict:
    cutoff = now_dt - timedelta(days=BURN_WINDOW_DAYS)
    filtered = [
        (stamp, balance)
        for stamp, balance in points
        if stamp is not None and cutoff <= stamp <= now_dt
    ]
    if len(filtered) < 2:
        return {
            "status": "collecting",
            "daily_burn": None,
            "span_days": 0.0,
            "points": len(filtered),
        }
    filtered.sort(key=lambda pair: pair[0])
    earliest = filtered[0][0]
    latest = filtered[-1][0]
    span_seconds = (latest - earliest).total_seconds()
    if span_seconds < BURN_MIN_SPAN_HOURS * 3600:
        return {
            "status": "collecting",
            "daily_burn": None,
            "span_days": max(0.0, span_seconds / 86400.0),
            "points": len(filtered),
        }
    spent = 0.0
    for (_, previous_balance), (_, current_balance) in zip(
        filtered, filtered[1:]
    ):
        drop = previous_balance - current_balance
        if drop > 0:
            # Top-ups / balance increases are ignored instead of producing
            # negative burn; monotonic spend still reflects real consumption.
            spent += drop
    daily_burn = spent / (span_seconds / 86400.0)
    if daily_burn < 0 or abs(daily_burn) < 1e-9:
        daily_burn = 0.0
    return {
        "status": "known",
        "daily_burn": daily_burn,
        "span_days": span_seconds / 86400.0,
        "points": len(filtered),
    }


def _credit_accounts(state: dict) -> list[dict]:
    if not isinstance(state, dict):
        return []
    raw = state.get("accounts")
    if isinstance(raw, list) and raw:
        return [item for item in raw if isinstance(item, dict)]
    if state.get("total_remaining") is not None:
        return [state]
    return []


def _credit_burn_line(
    account: dict,
    index: int,
    *,
    multiple: bool,
    snapshots: list[dict],
    legacy_samples: list[dict],
    currency_account_count: int,
    now_dt: datetime,
) -> str | None:
    if not isinstance(account, dict):
        return None
    if account.get("error") or account.get("total_remaining") is None:
        return None
    try:
        remaining = float(account.get("total_remaining"))
    except (TypeError, ValueError):
        return None
    if not math.isfinite(remaining):
        return None
    currency = str(account.get("currency") or "")
    label = _safe_account_label(account, index, multiple)
    expiry = account_expiry(account)
    parts = [f"{label}: {_format_credit_amount(remaining, currency)}"]
    expired = expiry is not None and expiry <= now_dt
    expiry_date = (
        expiry.astimezone(timezone.utc).date().isoformat()
        if expiry is not None
        else ""
    )
    if expiry is not None:
        parts.append(
            f"expired {expiry_date}" if expired else f"exp {expiry_date}"
        )
    if expired:
        return " · ".join(parts)
    if remaining <= 0.0:
        parts.append("depleted")
        return " · ".join(parts)

    buckets = _credit_expiry_buckets(account, remaining)
    earliest_balance = remaining
    later_balance = 0.0
    if buckets:
        at_earliest = [
            amount
            for stamp, amount in buckets
            if expiry is not None and stamp == expiry
        ]
        if at_earliest:
            earliest_balance = sum(at_earliest)
            later_balance = sum(
                amount
                for stamp, amount in buckets
                if not (expiry is not None and stamp == expiry)
            )
        else:
            earliest_balance = sum(amount for _, amount in buckets)
    if expiry is not None and later_balance > 0.0:
        parts[-1] = (
            f"exp {expiry_date} "
            f"({_format_bucket_amount(earliest_balance)}, "
            f"+{_format_bucket_amount(later_balance)} later)"
        )

    account_id = str(account.get("id") or "primary").strip() or "primary"
    points = _burn_points_for_account(
        snapshots, account_id, currency, now_dt
    )
    if not points:
        points = _legacy_burn_points(
            legacy_samples, currency, currency_account_count, now_dt
        )
    estimate = _burn_estimate(points, now_dt=now_dt)
    if estimate["status"] != "known":
        parts.append("collecting")
        return " · ".join(parts)

    burn = float(estimate["daily_burn"] or 0.0)
    rate_label = f"{_format_credit_amount(burn, currency)}/day"
    span_hint = _format_burn_span_hint(float(estimate.get("span_days") or 0.0))
    if span_hint:
        rate_label += f" ({span_hint})"
    parts.append(rate_label)
    if expiry is None:
        return " · ".join(parts)
    if burn <= 0.0:
        if earliest_balance <= 0.0:
            parts.append("depleted")
        else:
            parts.append("✓ lasts past expiry (no burn)")
        return " · ".join(parts)
    days_until_expiry = (expiry - now_dt).total_seconds() / 86400.0
    if earliest_balance <= 0.0:
        projected = now_dt
    else:
        projected = now_dt + timedelta(days=earliest_balance / burn)
    if projected >= expiry:
        surplus = max(0.0, earliest_balance - burn * days_until_expiry)
        parts.append(
            f"✓ lasts past expiry "
            f"(+{_format_credit_amount(surplus, currency)} left)"
        )
    else:
        days_short = max(
            1,
            math.ceil(
                (expiry - projected).total_seconds() / 86400.0 - 1e-9
            ),
        )
        projected_date = projected.astimezone(timezone.utc).date().isoformat()
        parts.append(f"⚠ runs out {projected_date} ({days_short}d short)")
    return " · ".join(parts)


def credit_burn_lines(
    state: dict,
    *,
    now: datetime | None = None,
    snapshots: list[dict] | None = None,
    legacy_history: list[dict] | None = None,
) -> list[str]:
    """Render compact per-account GCP burn/runway lines for the dashboard."""
    if not isinstance(state, dict):
        return []
    now_dt = _utc_datetime(now) or utc_now()
    snapshot_list = snapshots if isinstance(snapshots, list) else []
    legacy_list = legacy_history if isinstance(legacy_history, list) else []
    accounts = _credit_accounts(state)
    if not accounts:
        return []
    multiple = len(accounts) > 1
    currency_counts: dict[str, int] = {}
    for account in accounts:
        if not isinstance(account, dict):
            continue
        if account.get("error") or account.get("total_remaining") is None:
            continue
        code = str(account.get("currency") or "").strip().upper()
        if code:
            currency_counts[code] = currency_counts.get(code, 0) + 1
    lines: list[str] = []
    for index, account in enumerate(accounts):
        if len(lines) >= CREDIT_BURN_MAX_ACCOUNTS:
            break
        currency = str(account.get("currency") or "").strip().upper()
        line = _credit_burn_line(
            account,
            index,
            multiple=multiple,
            snapshots=snapshot_list,
            legacy_samples=legacy_list,
            currency_account_count=currency_counts.get(currency, 0),
            now_dt=now_dt,
        )
        if line:
            lines.append(line)
    return lines


def credit_burn_lines_for_state_dir(
    state_dir: Path | str | None = None,
    *,
    now: datetime | None = None,
) -> list[str]:
    """Load state/snapshot files safely and return dashboard burn lines."""
    try:
        base = Path(state_dir) if state_dir is not None else STATE_DIR
        state = load_json(base / STATE_FILE, {})
        if not isinstance(state, dict) or not state:
            return []
        snapshots = load_account_snapshots(base)
        legacy = load_history(base)
        return credit_burn_lines(
            state,
            now=now,
            snapshots=snapshots,
            legacy_history=legacy,
        )
    except Exception as error:
        log(f"gcp-credits dashboard burn lines failed: {error}")
        return []


def baseline_sample(
    samples: list[dict], current: datetime
) -> dict | None:
    target = current - timedelta(hours=24)
    tolerance = timedelta(minutes=BASELINE_TOLERANCE_MINUTES)
    best = None
    best_delta = None
    for sample in samples:
        stamp = parse_datetime(sample.get("at"))
        if stamp is None:
            continue
        delta = abs(stamp - target)
        if delta > tolerance:
            continue
        if best_delta is None or delta < best_delta:
            best = sample
            best_delta = delta
    return best


def evaluate(
    *,
    total: float,
    threshold: float,
    now: datetime,
    previous_alert: datetime | None,
    previously_below: bool,
    cooldown_minutes: int = COOLDOWN_MINUTES,
) -> tuple[bool, str]:
    if total >= threshold:
        return False, f"{total:.2f} at or above {threshold:g}"
    if not previously_below or previous_alert is None:
        return True, f"{total:.2f} below {threshold:g}"
    elapsed = (now - previous_alert).total_seconds() / 60
    if elapsed >= cooldown_minutes:
        return True, f"{total:.2f} below {threshold:g} (reminder)"
    return False, f"cooldown ({elapsed:.0f}/{cooldown_minutes} min)"


def evaluate_accounts(
    *,
    accounts: list[dict],
    threshold: float,
    now: datetime,
    previous_alert: datetime | None,
    previously_below: bool,
    cooldown_minutes: int = COOLDOWN_MINUTES,
) -> tuple[bool, str]:
    low_labels: list[str] = []
    for index, account in enumerate(accounts):
        if account.get("error") or account.get("total_remaining") is None:
            continue
        try:
            total = float(account.get("total_remaining"))
        except (TypeError, ValueError):
            continue
        if total < threshold:
            low_labels.append(
                f"{_account_label(account, index)} "
                f"{format_money(total, str(account.get('currency') or ''))}"
            )
    if not low_labels:
        return False, f"all accounts at or above {threshold:g}"
    detail = ", ".join(low_labels)
    if not previously_below or previous_alert is None:
        return True, f"{detail} below {threshold:g}"
    elapsed = (now - previous_alert).total_seconds() / 60
    if elapsed >= cooldown_minutes:
        return True, f"{detail} below {threshold:g} (reminder)"
    return False, f"cooldown ({elapsed:.0f}/{cooldown_minutes} min)"


def _account_from_payload(
    target: dict, payload: dict, checked_at: str
) -> dict:
    billing = str(
        payload.get("billing_account") or target.get("billing_account") or ""
    )
    project = str(payload.get("project") or target.get("project") or "")
    console_url = str(payload.get("console_url") or "")
    if not console_url:
        console_url = _console_url(billing, project)
    return {
        "id": str(target.get("id") or "primary"),
        "label": str(target.get("label") or target.get("id") or "Primary"),
        "mode": _account_mode(target),
        "billing_account": billing,
        "project": project,
        "checked_at": payload.get("checked_at") or checked_at,
        "currency": str(payload.get("currency") or ""),
        "total_remaining": float(payload["total_remaining"]),
        "credits": payload.get("credits")
        if isinstance(payload.get("credits"), list)
        else [],
        "console_url": console_url,
        "error": None,
    }


def _error_account(target: dict, checked_at: str, error: Exception) -> dict:
    billing = str(target.get("billing_account") or "")
    project = str(target.get("project") or "")
    account = {
        "id": str(target.get("id") or "account"),
        "label": str(target.get("label") or target.get("id") or "Account"),
        "mode": _account_mode(target),
        "billing_account": billing,
        "project": project,
        "checked_at": checked_at,
        "currency": "",
        "total_remaining": None,
        "credits": [],
        "console_url": _console_url(billing, project),
        "error": str(error),
    }
    if _is_backfill_pending_error(error):
        account["backfill_pending"] = True
    return account


def _combine_accounts(accounts: list[dict], checked_at: str) -> dict:
    successes = [
        account
        for account in accounts
        if not account.get("error") and account.get("total_remaining") is not None
    ]
    error_lines = [
        f"{account.get('label') or account.get('id') or 'Account'}: {account.get('error')}"
        for account in accounts
        if account.get("error")
    ]
    if not successes:
        return {
            "total_remaining": None,
            "currency": "",
            "totals_by_currency": {},
            "mixed_currency": False,
            "credits": [],
            "console_url": "",
            "errors": error_lines,
            "checked_at": checked_at,
        }
    totals_by_currency: dict[str, float] = {}
    for account in successes:
        currency = str(account.get("currency") or "")
        totals_by_currency[currency] = round(
            totals_by_currency.get(currency, 0.0)
            + float(account.get("total_remaining") or 0),
            6,
        )
    mixed = len(totals_by_currency) > 1
    if mixed:
        currency = ""
        total = None
    else:
        currency = next(iter(totals_by_currency.keys()), "")
        total = next(iter(totals_by_currency.values()), 0.0)
    if len(accounts) == 1:
        credits = list(successes[0].get("credits") or [])
    else:
        credits = []
        for account in successes:
            for credit in account.get("credits") or []:
                if isinstance(credit, dict):
                    item = dict(credit)
                    item["account_id"] = account.get("id")
                    item["account_label"] = account.get("label")
                    credits.append(item)
    return {
        "total_remaining": total,
        "currency": currency,
        "totals_by_currency": totals_by_currency,
        "mixed_currency": mixed,
        "credits": credits,
        "console_url": str(successes[0].get("console_url") or ""),
        "errors": error_lines,
        "checked_at": str(successes[0].get("checked_at") or checked_at),
    }


def run_once(
    *,
    now: datetime | None = None,
    fetch_fn=None,
    notify_fn=None,
    dry_run: bool = False,
    threshold: float | None = None,
    cooldown_minutes: int | None = None,
    targets: list | None = None,
) -> dict:
    current = now or utc_now()
    if current.tzinfo is None:
        current = current.replace(tzinfo=TIMEZONE)
    threshold = THRESHOLD if threshold is None else float(threshold)
    cooldown = COOLDOWN_MINUTES if cooldown_minutes is None else int(cooldown_minutes)
    path = STATE_DIR / STATE_FILE
    previous = load_json(path, {})
    if not isinstance(previous, dict):
        previous = {}
    state: dict = {
        "checked_at": current.isoformat(),
        "currency": previous.get("currency"),
        "total_remaining": None,
        "credits": [],
        "accounts": [],
        "threshold": threshold,
        "cooldown_minutes": cooldown,
        "below_threshold": bool(previous.get("below_threshold", False)),
        "alert": False,
        "reason": "",
        "errors": [],
        "last_alert_at": previous.get("last_alert_at"),
        "last_alert_total": previous.get("last_alert_total"),
        "last_report_date": previous.get("last_report_date"),
        "last_report_at": previous.get("last_report_at"),
        "last_report_drain": previous.get("last_report_drain"),
        "report_sent": False,
    }
    legacy_single = fetch_fn is not None and targets is None
    if legacy_single:
        try:
            payload = fetch_credits(fetch_fn)
            target = {
                "id": "primary",
                "label": "Primary",
                "url": CREDITS_URL,
                "billing_account": DEFAULT_BILLING_ACCOUNT,
                "project": DEFAULT_PROJECT,
                "mode": SCRAPER_MODE,
            }
            accounts = [
                _account_from_payload(target, payload, current.isoformat())
            ]
        except Exception as error:
            state["reason"] = "credit check failed"
            state["errors"].append(str(error))
            log(f"gcp-credits: check failed: {error}")
            if not dry_run:
                atomic_write_json(path, state)
            return state
    else:
        resolved_targets = targets if targets is not None else load_targets()
        accounts = []
        for index, raw_target in enumerate(resolved_targets):
            target = _normalize_target(raw_target, index, SCRAPER_MODE)
            if target is None:
                continue
            if target["mode"] == SCRAPER_MODE and not target["url"]:
                target["url"] = CREDITS_URL
            try:
                mode = _account_mode(target)
                if mode in API_MODES:
                    payload = fetch_api_credits(target, now=current)
                elif mode != SCRAPER_MODE:
                    raise RuntimeError(f"unsupported gcp-credits mode: {mode}")
                elif fetch_fn is not None:
                    payload = fetch_credits(lambda t=target: fetch_fn(t))
                else:
                    payload = fetch_credits(url=target["url"])
                accounts.append(
                    _account_from_payload(target, payload, current.isoformat())
                )
            except Exception as error:
                accounts.append(
                    _error_account(target, current.isoformat(), error)
                )
                log(
                    f"gcp-credits: {target['label']} check failed: {error}"
                )
    state["accounts"] = accounts
    combined = _combine_accounts(accounts, current.isoformat())
    successes = [
        account
        for account in accounts
        if not account.get("error") and account.get("total_remaining") is not None
    ]
    if not successes:
        if accounts and all(
            account.get("backfill_pending") for account in accounts
        ):
            state["reason"] = "bigquery export backfill pending"
        else:
            state["reason"] = "credit check failed"
        state["errors"] = combined["errors"] or ["credit check failed"]
        log(f"gcp-credits: check failed: {'; '.join(state['errors'])}")
        if not dry_run:
            _reconcile_attention(
                low_item=None,
                login_items=_login_attention_items(accounts),
                now=current,
                reconcile_low=False,
            )
        if not dry_run:
            atomic_write_json(path, state)
        return state

    if not dry_run:
        # Record per-account snapshots even on partial checks so one signed-out
        # account cannot freeze the burn-rate history of healthy accounts.
        _record_account_snapshots(accounts, current)

    total = (
        None
        if combined["total_remaining"] is None
        else float(combined["total_remaining"])
    )
    currency = str(combined["currency"] or "")
    mixed = bool(combined["mixed_currency"])
    state.update(
        {
            "currency": currency,
            "total_remaining": total,
            "totals_by_currency": combined["totals_by_currency"],
            "mixed_currency": mixed,
            "credits": combined["credits"],
            "accounts": accounts,
            "errors": combined["errors"],
            "console_url": combined["console_url"] or CONSOLE_URL,
            "source_checked_at": combined["checked_at"],
        }
    )
    if combined["errors"]:
        # Preserve the last known balances, but do not record a misleading
        # combined history point or fire low-balance alerts while an account
        # is unavailable (for example, a signed-out browser profile).
        state["below_threshold"] = bool(previous.get("below_threshold", False))
        state["reason"] = (
            f"partial credit check ({len(successes)} of {len(accounts)} accounts ok)"
        )
        log(f"gcp-credits: {state['reason']}: {'; '.join(combined['errors'])}")
        if not dry_run:
            _reconcile_attention(
                low_item=None,
                login_items=_login_attention_items(accounts),
                now=current,
                reconcile_low=False,
            )
        if not dry_run:
            atomic_write_json(path, state)
        return state

    if mixed:
        below = any(
            float(account.get("total_remaining") or 0) < threshold
            for account in accounts
            if not account.get("error") and account.get("total_remaining") is not None
        )
    else:
        below = total is not None and total < threshold
    state["below_threshold"] = below
    alert_payload = {
        "total_remaining": total,
        "currency": currency,
        "totals_by_currency": combined["totals_by_currency"],
        "mixed_currency": mixed,
        "credits": combined["credits"],
        "accounts": accounts,
        "console_url": combined["console_url"] or CONSOLE_URL,
    }
    low_item = _low_attention_item(alert_payload, threshold) if below else None
    store_ok = True
    if not dry_run:
        store_ok = _reconcile_attention(
            low_item=low_item,
            login_items=_login_attention_items(accounts),
            now=current,
            reconcile_low=True,
        )
    if mixed:
        samples = record_mixed_history_sample(
            load_history(), current, combined["totals_by_currency"]
        )
    else:
        samples = record_history_sample(load_history(), current, float(total), currency)
    if not dry_run:
        atomic_write_json(STATE_DIR / HISTORY_FILE, samples)
    previous_alert = parse_datetime(state.get("last_alert_at"))
    previously_below = bool(previous.get("below_threshold", False))
    if mixed:
        alert, reason = evaluate_accounts(
            accounts=accounts,
            threshold=threshold,
            now=current,
            previous_alert=previous_alert,
            previously_below=previously_below,
            cooldown_minutes=cooldown,
        )
    else:
        alert, reason = evaluate(
            total=float(total),
            threshold=threshold,
            now=current,
            previous_alert=previous_alert,
            previously_below=previously_below,
            cooldown_minutes=cooldown,
        )
    state["reason"] = reason
    if alert:
        text = build_alert(alert_payload, threshold)
        if dry_run:
            print(f"[dry-run gcp-credits] {text}")
            ok = True
        elif notify_fn is not None:
            ok = bool(notify_fn(text, priority="urgent")) and store_ok
        else:
            ok = store_ok
        state["alert"] = bool(ok)
        if ok:
            state["last_alert_at"] = current.isoformat()
            state["last_alert_total"] = total
            state["last_alert_text"] = text
        else:
            state["errors"].append("notification failed")
    else:
        log(f"gcp-credits: {reason}")
    local_now = current.astimezone(TIMEZONE)
    local_date = local_now.date().isoformat()
    report_enabled = os.environ.get(
        "GCP_CREDITS_DAILY_REPORT", ""
    ).strip().lower() in {"1", "true", "yes", "on"}
    if (
        local_now.hour >= REPORT_HOUR
        and state.get("last_report_date") != local_date
    ):
        if not report_enabled:
            log("gcp-credits: daily report suppressed (dashboard-only)")
            state["report_suppressed"] = True
        else:
            baseline = baseline_sample(samples, current)
            if baseline is None:
                log("gcp-credits: daily report waiting for 24h history")
            else:
                baseline_total = (
                    baseline.get("totals_by_currency")
                    if mixed
                    else float(baseline["total"])
                )
                report_text = build_daily_report(
                    alert_payload, threshold, current, baseline_total
                )
                if dry_run:
                    print(f"[dry-run gcp-report] {report_text}")
                    report_ok = True
                elif notify_fn is not None:
                    report_ok = bool(
                        notify_fn(report_text, priority="normal")
                    ) and store_ok
                else:
                    try:
                        attention.upsert_item(
                            {
                                "id": f"gcp-credits-daily-{local_date}",
                                "category": "Updates",
                                "title": (
                                    "GCP credits daily report — "
                                    f"{local_now.day} {local_now.strftime('%b %Y')}"
                                ),
                                "detail": report_text,
                                "url": str(
                                    alert_payload.get("console_url") or ""
                                ),
                                "severity": "normal",
                                "source": "gcp_credits:report",
                                "notify": False,
                            },
                            state_dir=STATE_DIR,
                            now=current,
                            ttl=2 * 24 * 3600,
                        )
                        report_ok = store_ok
                    except Exception as error:
                        log(f"gcp-credits report attention upsert failed: {error}")
                        report_ok = False
                state["report_sent"] = bool(report_ok)
                if report_ok:
                    state["last_report_date"] = local_date
                    state["last_report_at"] = current.isoformat()
                    if mixed:
                        state["last_report_drain"] = None
                        state["last_report_totals_by_currency"] = (
                            combined["totals_by_currency"]
                        )
                    else:
                        state["last_report_drain"] = float(baseline_total) - float(total)
                    state["last_report_text"] = report_text
                else:
                    state["errors"].append("daily report notification failed")
    if not dry_run:
        atomic_write_json(path, state)
    return state


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--threshold", type=float, default=THRESHOLD)
    parser.add_argument("--cooldown", type=int, default=COOLDOWN_MINUTES)
    args = parser.parse_args(argv)
    state = run_once(
        dry_run=args.dry_run,
        threshold=args.threshold,
        cooldown_minutes=args.cooldown,
    )
    print(json.dumps(state, indent=2, ensure_ascii=False))
    return 1 if state["errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
