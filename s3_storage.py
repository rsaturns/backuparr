"""Cloud Storage's shared rclone S3 driver."""
import hashlib
import ipaddress
import json
import re
from urllib.parse import urlsplit

import rclone_util
import s3_aws
import s3_backblaze
import s3_cloudflare
import s3_minio
import s3_other
import s3_wasabi


PROVIDERS = {
    "aws": s3_aws.PROVIDER,
    "backblaze": s3_backblaze.PROVIDER,
    "cloudflare": s3_cloudflare.PROVIDER,
    "wasabi": s3_wasabi.PROVIDER,
    "minio": s3_minio.PROVIDER,
    "other": s3_other.PROVIDER,
}
SETTING_FIELDS = ("provider", "endpoint", "region", "bucket", "prefix", "access_key_id", "secret_access_key")
CONNECTION_FIELDS = ("provider", "endpoint", "access_key_id")
RCLONE_TYPE = "s3"
DEFAULT_PREFIX = "Backuparr"
_REMOTE = re.compile(re.escape(rclone_util.S3_REMOTE_PREFIX) + r"[0-9a-f]{24}")
_BUCKET = re.compile(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]")
_REGION = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
# A region that's only signed with, not part of a hostname: each server names
# its own, and the case counts (RegionOne, my_region).
_SIGNING_REGION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}")
_AWS_HOST_LABEL = re.compile(r"[a-z0-9-]+")
_AWS_REGION = re.compile(r"[a-z]{2}(?:-[a-z]+)+-[0-9]+")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
# What rclone.conf can't hold. A value that starts with """ makes the whole
# file unreadable, for every destination. One in """, or with a backtick or
# %(name)s anywhere in it, is read back as something else.
_NOT_SAVED = ("`", '"""', "%(")
# One part of a hostname. Docker names can have underscores.
_HOST_LABEL = re.compile(r"[a-z0-9_-]{1,63}")


class S3StorageError(RuntimeError):
    pass


def _relative_prefix(prefix):
    # Without pasted slashes, or the spaces the web UI leaves out too.
    return prefix.strip(" /")


def _lower_scheme(endpoint):
    """rclone only knows a lowercase http:// or https://, and puts https://
    in front of any other (Http:// from a phone's keyboard)."""
    scheme, sep, rest = endpoint.partition("://")
    return f"{scheme.lower()}{sep}{rest}" if sep else endpoint


def merge_settings(saved, edits):
    """Normalize pasted names and require a fresh secret when the connection changes."""
    if isinstance(edits.get("endpoint"), str):
        edits = {**edits, "endpoint": _lower_scheme(edits["endpoint"])}
    merged = {**saved, **edits}
    if "secret_access_key" not in edits and (
        any(key in edits and edits[key] != saved.get(key) for key in CONNECTION_FIELDS)
        or _endpoint(merged) != _endpoint(saved)
    ):
        merged["secret_access_key"] = ""
    if "bucket" in merged:
        merged["bucket"] = _bucket_name(merged)
    if isinstance(edits.get("prefix"), str):
        merged["prefix"] = _relative_prefix(edits["prefix"])
    return merged


def _valid_host(host):
    """A hostname, or an IPv4 or IPv6 address. host is urlsplit's: lowercase,
    without an IPv6 address's brackets."""
    if ":" in host:
        try:
            return "%" not in host and bool(ipaddress.IPv6Address(host))
        except ValueError:
            return False
    return all(_HOST_LABEL.fullmatch(label) for label in host.removesuffix(".").split("."))


def _valid_endpoint(value, allow_http):
    if not value.isascii() or any(c.isspace() for c in value) or any(c in value for c in "\\?#"):
        return False
    try:
        url = urlsplit(value)
        return (url.scheme in (("http", "https") if allow_http else ("https",))
                and url.hostname and _valid_host(url.hostname)
                and url.username is None and url.path in ("", "/")
                and (url.port is None or url.port > 0))
    except ValueError:
        return False


def _endpoint(cfg):
    provider = PROVIDERS.get(cfg.get("provider"), {})
    endpoint = _lower_scheme(cfg.get("endpoint", "")) if "endpoint" in provider else ""
    if not endpoint and "regional_host" in provider:
        region = cfg.get("region") or provider["default_region"]
        if region == provider["default_region"]:
            return provider["endpoint"]
        return f'https://s3.{region}.{provider["regional_host"]}'
    return endpoint


def _region(cfg, endpoint):
    provider = PROVIDERS[cfg["provider"]]
    if "region" in provider and cfg.get("region"):
        return cfg["region"]
    if endpoint and cfg["provider"] == "aws":
        region = _aws_region(urlsplit(endpoint).hostname)
        if region:
            return region
    if endpoint and "regional_host" in provider:
        host = urlsplit(endpoint).hostname
        match = re.fullmatch(rf"s3\.({_REGION.pattern})\.{re.escape(provider['regional_host'])}", host)
        if match:
            return match[1]
    return provider.get("default_region", "")


def _bucket_name(cfg):
    bucket = cfg.get("bucket", "")
    if cfg.get("provider") == "backblaze" and bucket.isascii():
        return bucket.lower()
    return bucket


def validation_error(cfg, required=True):
    """Why these settings can't be used. Switched off (not required), they
    only have to be text: the card hides its fields, so anything else wrong
    in them would stop every Settings save with no way to see it. Switching
    it on checks them all."""
    for key in SETTING_FIELDS:
        value = cfg.get(key, "")
        if not isinstance(value, str) or _CONTROL.search(value):
            return f"Cloud Storage: {key} must be single-line text"
    if not required:
        return None
    provider = PROVIDERS.get(cfg.get("provider"))
    if not provider:
        return "Cloud Storage: choose a supported storage provider"
    endpoint = cfg.get("endpoint")
    if "endpoint" in provider:
        if endpoint and not _valid_endpoint(endpoint, provider.get("allow_http")):
            return "Cloud Storage: enter the S3 API endpoint URL without credentials, a path, or a query"
        if not endpoint and not provider.get("endpoint_optional"):
            return "Cloud Storage: the endpoint URL is required for this provider"
        if endpoint:
            # http:// is for a server of your own.
            url = urlsplit(endpoint)
            if url.scheme == "http" and _is_aws_s3_endpoint(url.hostname.removesuffix(".")):
                return "Cloud Storage: use https:// for an Amazon endpoint"
    region = cfg.get("region")
    if "region" in provider:
        # AWS's, Backblaze's and Wasabi's regions make the hostname when
        # there's no endpoint.
        in_hostname = "regional_host" in provider or not endpoint
        if region and not (_REGION if in_hostname else _SIGNING_REGION).fullmatch(region):
            return "Cloud Storage: enter a valid region"
    bucket = _bucket_name(cfg)
    if not _BUCKET.fullmatch(bucket) or ".." in bucket:
        return "Cloud Storage: enter an S3 bucket name (3-63 lowercase letters, digits, dots or hyphens)"
    prefix = _relative_prefix(cfg.get("prefix", ""))
    if prefix and (any(part in ("", ".", "..") for part in prefix.split("/")) or any(c in prefix for c in "\\:")):
        return "Cloud Storage: enter a relative path prefix with non-empty folder names"
    for key, label in (("access_key_id", "access key ID"), ("secret_access_key", "secret access key")):
        value = cfg.get(key, "")
        if not value or any(c.isspace() for c in value):
            return f"Cloud Storage: enter a valid {label}"
        if any(text in value for text in _NOT_SAVED):
            return f'Cloud Storage: a backtick, """ or %( can\'t be used in the {label}'
    return None


def _is_aws_s3_endpoint(host):
    """Recognize AWS S3 endpoints by walking the hostname's labels once."""
    host = host.removesuffix(".cn")
    service = host.removesuffix(".amazonaws.com")
    if service == host:
        return False
    for label in reversed(service.split(".")):
        if not _AWS_HOST_LABEL.fullmatch(label):
            return False
        if label == "s3" or (label.startswith("s3-") and len(label) > 3):
            return True
    return False


def _aws_region(host):
    """The region in an AWS S3 hostname (s3.<region>, s3.dualstack.<region>,
    the older s3-<region>), or None. It's after the service's name or part of
    it, so a bucket in front of that isn't taken for one."""
    if not _is_aws_s3_endpoint(host):
        return None
    for label in reversed(host.removesuffix(".cn").removesuffix(".amazonaws.com").split(".")):
        region = label.removeprefix("s3-")
        if _AWS_REGION.fullmatch(region):
            return region
        if label == "s3" or label.startswith("s3-"):
            return None
    return None


def _options(cfg):
    error = validation_error(cfg)
    if error:
        raise S3StorageError(error)
    provider = PROVIDERS[cfg["provider"]]
    endpoint = _endpoint(cfg)
    backend = provider["backend"]
    if cfg["provider"] == "aws" and endpoint and not _is_aws_s3_endpoint(urlsplit(endpoint).hostname):
        # Compatible servers may need path-style requests and lack AWS-specific features.
        backend = s3_other.PROVIDER["backend"]
    return {
        "provider": backend,
        "endpoint": endpoint,
        "region": _region(cfg, endpoint),
        "access_key_id": cfg["access_key_id"],
        "secret_access_key": cfg["secret_access_key"],
        "env_auth": "false",
        "no_check_bucket": "true",  # use an existing bucket with bucket-scoped credentials
    }


def _remote_name(cfg, options):
    # A saved provider or endpoint change must never send an operation still
    # holding the previous root to the new storage. Keys can rotate in place.
    target = [cfg["provider"], options["endpoint"], options["region"], _bucket_name(cfg)]
    digest = hashlib.sha256(json.dumps(target).encode()).hexdigest()[:24]
    return f"{rclone_util.S3_REMOTE_PREFIX}{digest}"


def managed_remote(name):
    return _REMOTE.fullmatch(name) is not None


def backup_target(cfg):
    prefix = _relative_prefix(cfg.get("prefix") or "") or DEFAULT_PREFIX
    return f"{_bucket_name(cfg)}/{prefix}"


def _hide_keys(name, options):
    rclone_util.hide_in_errors(name, (options["access_key_id"], options["secret_access_key"]))


def remote_root(cfg):
    options = _options(cfg)
    name = _remote_name(cfg, options)
    # Every command on this destination gets its path here, so none can
    # start before its errors leave these out.
    _hide_keys(name, options)
    return f"{name}:{backup_target(cfg)}"


def sync_rclone_remote(cfg, remotes):
    """Sync the saved target. Old roots fail closed after a target change."""
    name = None
    if cfg.get("enabled") and not validation_error(cfg):
        fields = _options(cfg)
        name = _remote_name(cfg, fields)
        # A run that already has its path uses new keys as soon as they're
        # saved here, without asking for the path again.
        _hide_keys(name, fields)
        remote = remotes.get(name, {})
        if remote.get("type") != RCLONE_TYPE or any(str(remote.get(k, "")) != v for k, v in fields.items()):
            rclone_util.config_set(name, RCLONE_TYPE, fields, force=True)
    for old in remotes:
        if old != name and managed_remote(old):
            rclone_util.config_delete(old)


def test_connection(cfg):
    fields = _options(cfg)
    root = f"backuparr_s3_test:{backup_target(cfg)}"
    rclone_util.check_bucket(root, fields)
