"""MinIO may be hosted locally and defaults to the us-east-1 region."""

PROVIDER = {
    "label": "MinIO",
    "backend": "Minio",
    "icon": "minio.svg",
    "icon_dark": "minio-dark.svg",
    "endpoint": "http://minio:9000",
    "region": True,
    "default_region": "us-east-1",
    "allow_http": True,
}
