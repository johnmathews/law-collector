"""Fixtures for tests against the local Garage (the Compose stack: `make up`).

Stack convention (plan §10): connect at the `Settings` defaults, skip when Garage is
unreachable, and fail instead when `LAWC_REQUIRE_STACK=1` (CI sets it). The variable is
read at import time, because the root conftest strips every `LAWC_*` variable before
each test runs.

Each test writes under its own prefix, `w4-tests/<uuid>/`, and the fixture deletes only
the objects under that prefix afterwards. The developer's snapshots are never touched.
"""

import os
import uuid
from collections.abc import Iterator

import boto3
import pytest
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from lawc.blobstore import S3BlobStore
from lawc.config import Settings

REQUIRE_STACK = os.environ.get("LAWC_REQUIRE_STACK") == "1"
TEST_PREFIX_ROOT = "w4-tests/"


def _unavailable(reason: str) -> None:
    message = f"Garage is not available at the settings defaults ({reason}); run `make up`"
    if REQUIRE_STACK:
        pytest.fail(f"LAWC_REQUIRE_STACK=1 but {message}")
    pytest.skip(message)


@pytest.fixture
def garage_store() -> Iterator[S3BlobStore]:
    settings = Settings(_env_file=None)
    probe = boto3.client(
        "s3",
        endpoint_url=settings.s3_endpoint_url,
        region_name=settings.s3_region,
        aws_access_key_id=settings.s3_access_key_id,
        aws_secret_access_key=settings.s3_secret_access_key.get_secret_value(),
        config=Config(connect_timeout=2, read_timeout=5, retries={"max_attempts": 1}),
    )
    try:
        probe.head_bucket(Bucket=settings.s3_bucket)
    except (BotoCoreError, ClientError) as error:
        _unavailable(f"{type(error).__name__}: {error}")

    prefix = f"{TEST_PREFIX_ROOT}{uuid.uuid4().hex}/"
    store = S3BlobStore.from_settings(settings, prefix=prefix)
    try:
        yield store
    finally:
        listed = probe.list_objects_v2(Bucket=settings.s3_bucket, Prefix=prefix)
        for item in listed.get("Contents", []):
            key = item.get("Key", "")
            if key.startswith(prefix):
                probe.delete_object(Bucket=settings.s3_bucket, Key=key)
