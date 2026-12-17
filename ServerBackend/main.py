"""Projet VR API.

Required settings: PROJET_VR_API_TOKEN and PROJET_VR_OSS_BUCKET.
See .env.example for the remaining settings.
"""

import fcntl
import logging
import os
import re
import sqlite3
import stat
from contextlib import asynccontextmanager, closing
from functools import lru_cache
from hmac import compare_digest
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated
from uuid import NAMESPACE_URL, uuid5
from zipfile import BadZipFile, ZipFile

import alibabacloud_oss_v2 as oss
import anyio
from alibabacloud_credentials.client import Client as CredentialsClient
from alibabacloud_credentials.models import Config as CredentialsConfig
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from scene_catalog import create_scene_router

def required_setting(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"{name} must be set")
    return value


OSS_BUCKET = required_setting("PROJET_VR_OSS_BUCKET")
OSS_REGION = os.environ.get("PROJET_VR_OSS_REGION", "cn-beijing")
OSS_ENDPOINT = os.environ.get(
    "PROJET_VR_OSS_ENDPOINT", f"https://oss-{OSS_REGION}-internal.aliyuncs.com"
)
DATA_DIR = Path(
    os.environ.get("PROJET_VR_DATA_DIR", Path(__file__).resolve().parent / "data")
).expanduser().resolve()
DB_PATH = DATA_DIR / "jobs.sqlite3"
MAX_UPLOAD_BYTES = 1024**3
MAX_UNPACKED_BYTES = 2 * MAX_UPLOAD_BYTES
MAX_PHOTOS = 10_000
ID_PATTERN = r"^[0-9a-f]{32}$"
PHOTO_PATH = re.compile(r"images/[^/\\\x00]+\.jpe?g", re.IGNORECASE)

logger = logging.getLogger(__name__)
bearer = HTTPBearer(auto_error=False)
expected_token = required_setting("PROJET_VR_API_TOKEN").encode("utf-8")


def require_token(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> None:
    if credentials is None or not compare_digest(
        credentials.credentials.encode("utf-8"), expected_token
    ):
        raise HTTPException(
            status_code=401,
            detail="Missing or invalid API token",
            headers={"WWW-Authenticate": "Bearer"},
        )


def initialize_database() -> None:
    DATA_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    with closing(sqlite3.connect(DB_PATH)) as db, db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS jobs (
                job_id TEXT PRIMARY KEY,
                scan_id TEXT NOT NULL,
                object_key TEXT NOT NULL,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS scenes (
                scene_id TEXT PRIMARY KEY NOT NULL,
                job_id TEXT UNIQUE REFERENCES jobs(job_id),
                title TEXT NOT NULL,
                object_key TEXT NOT NULL UNIQUE,
                size_bytes INTEGER NOT NULL CHECK (size_bytes > 0),
                sha256 TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    initialize_database()
    yield


app = FastAPI(
    dependencies=[Depends(require_token)],
    lifespan=lifespan,
    openapi_url=None,
)


@lru_cache(maxsize=1)
def oss_client() -> oss.Client:
    ram_role = CredentialsClient(
        CredentialsConfig(type="ecs_ram_role", disable_imds_v1=True)
    )

    def get_credentials() -> oss.credentials.Credentials:
        credential = ram_role.get_credential()
        return oss.credentials.Credentials(
            access_key_id=credential.access_key_id,
            access_key_secret=credential.access_key_secret,
            security_token=credential.security_token,
        )

    config = oss.config.load_default()
    config.region = OSS_REGION
    config.endpoint = OSS_ENDPOINT
    config.credentials_provider = oss.credentials.CredentialsProviderFunc(
        func=get_credentials
    )
    return oss.Client(config)


def find_job(job_id: str) -> dict[str, str] | None:
    with closing(sqlite3.connect(DB_PATH)) as db:
        db.row_factory = sqlite3.Row
        row = db.execute(
            """SELECT job_id AS jobId, scan_id AS scanId, status,
                      created_at AS createdAt
               FROM jobs WHERE job_id = ?""",
            (job_id,),
        ).fetchone()
    return dict(row) if row is not None else None


def existing_job(job_id: str, scan_id: str) -> dict[str, str] | None:
    job = find_job(job_id)
    if job is not None and job["scanId"] != scan_id:
        raise HTTPException(409, "Idempotency-Key already belongs to another scan")
    return job


def validate_archive(path: Path) -> None:
    try:
        with ZipFile(path) as archive:
            entries = archive.infolist()
            if not 1 <= len(entries) <= MAX_PHOTOS:
                raise HTTPException(422, "ZIP must contain 1 to 10000 photos")
            if sum(entry.file_size for entry in entries) > MAX_UNPACKED_BYTES:
                raise HTTPException(413, "Uncompressed ZIP exceeds 2 GiB")

            names = set()
            for entry in entries:
                name = entry.filename.casefold()
                if (
                    not PHOTO_PATH.fullmatch(entry.orig_filename)
                    or entry.file_size == 0
                    or entry.flag_bits & 1
                    or stat.S_ISLNK(entry.external_attr >> 16)
                    or name in names
                ):
                    raise HTTPException(422, "ZIP must contain distinct JPEG files in images/")
                names.add(name)
    except BadZipFile as exc:
        raise HTTPException(422, "Request body is not a valid ZIP file") from exc


def store_upload(path: Path, job_id: str, scan_id: str) -> dict[str, str]:
    # A bounded set of locks serializes concurrent retries, even across processes.
    lock_path = DATA_DIR / f"upload-{job_id[:2]}.lock"
    with lock_path.open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        job = existing_job(job_id, scan_id)
        if job is not None:
            return job

        validate_archive(path)
        object_key = f"scans/{job_id}/input.zip"
        try:
            oss_client().put_object_from_file(
                oss.PutObjectRequest(
                    bucket=OSS_BUCKET,
                    key=object_key,
                    content_type="application/zip",
                ),
                str(path),
            )
        except Exception as exc:
            logger.exception("OSS upload failed for job %s", job_id)
            raise HTTPException(502, "Could not save scan to OSS") from exc

        with closing(sqlite3.connect(DB_PATH)) as db, db:
            db.execute(
                "INSERT INTO jobs (job_id, scan_id, object_key, status) VALUES (?, ?, ?, ?)",
                (job_id, scan_id, object_key, "queued"),
            )
        return {"jobId": job_id, "scanId": scan_id, "status": "queued"}


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/jobs", status_code=202)
async def upload_scan(
    request: Request,
    scan_id: Annotated[str, Header(alias="X-Scan-Id", pattern=ID_PATTERN)],
    idempotency_key: Annotated[
        str, Header(alias="Idempotency-Key", pattern=ID_PATTERN)
    ],
):
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip()
    if content_type.lower() != "application/zip":
        raise HTTPException(415, "Content-Type must be application/zip")

    # The same client key always maps to the same database row and OSS object.
    job_id = uuid5(NAMESPACE_URL, f"projet-vr/jobs/{idempotency_key}").hex
    job = await run_in_threadpool(existing_job, job_id, scan_id)
    if job is not None:
        return {"jobId": job["jobId"], "scanId": job["scanId"], "status": job["status"]}

    with TemporaryDirectory(prefix="scan-", dir=DATA_DIR) as directory:
        path = Path(directory) / "input.zip"
        received = 0
        async with await anyio.open_file(path, "wb") as writer:
            async for chunk in request.stream():
                received += len(chunk)
                if received > MAX_UPLOAD_BYTES:
                    raise HTTPException(413, "ZIP exceeds 1 GiB")
                if chunk:
                    await writer.write(chunk)

        job = await run_in_threadpool(store_upload, path, job_id, scan_id)
    return {"jobId": job["jobId"], "scanId": job["scanId"], "status": job["status"]}


@app.get("/jobs/{job_id}")
def get_job(job_id: str):
    job = find_job(job_id)
    if job is None:
        raise HTTPException(404, "Job not found")
    return job


app.include_router(
    create_scene_router(DB_PATH, OSS_BUCKET, oss_client, require_token)
)
