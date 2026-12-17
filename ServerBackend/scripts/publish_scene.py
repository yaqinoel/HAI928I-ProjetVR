"""Publish one SPZ from an ECS instance using its OSS RAM role."""

import argparse
import gzip
import hashlib
import re
import sqlite3
import struct
from contextlib import closing
from pathlib import Path

import alibabacloud_oss_v2 as oss

from main import DB_PATH, OSS_BUCKET, initialize_database, oss_client

SCENE_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")


def inspect_spz(path: Path) -> tuple[int, str]:
    if path.suffix.lower() != ".spz":
        raise ValueError("The scene must be a .spz file.")

    with path.open("rb") as model:
        signature = model.read(2)
        model.seek(0)
        legacy = signature == b"\x1f\x8b"
        if legacy:
            with gzip.GzipFile(fileobj=model) as compressed:
                header = compressed.read(16)
        else:
            header = model.read(32)

        if len(header) != (16 if legacy else 32) or header[:4] != b"NGSP":
            raise ValueError("The file does not have a supported SPZ header.")
        version, points = struct.unpack_from("<II", header, 4)
        if version not in ((1, 2, 3) if legacy else (4,)) or points == 0:
            raise ValueError("The SPZ header contains an unsupported version or no points.")

        model.seek(0, 2)
        size = model.tell()
        model.seek(0)
        return size, hashlib.file_digest(model, "sha256").hexdigest()


def oss_error_code(error: oss.exceptions.OperationError) -> str | None:
    cause = error.unwrap()
    return cause.code if isinstance(cause, oss.exceptions.ServiceError) else None


def upload_and_verify(path: Path, key: str, size: int, sha256: str) -> None:
    client = oss_client()
    request = oss.GetObjectRequest(bucket=OSS_BUCKET, key=key)
    try:
        stored = client.get_object(request)
    except oss.exceptions.OperationError as error:
        if oss_error_code(error) != "NoSuchKey":
            raise
        try:
            client.put_object_from_file(
                oss.PutObjectRequest(
                    bucket=OSS_BUCKET,
                    key=key,
                    content_type="application/octet-stream",
                    forbid_overwrite=True,
                ),
                str(path),
            )
        except oss.exceptions.OperationError as error:
            if oss_error_code(error) != "FileAlreadyExists":
                raise
        stored = client.get_object(request)

    with stored.body as body:
        if stored.content_length != size:
            raise ValueError("The OSS object size does not match the SPZ file.")
        digest = hashlib.sha256()
        for chunk in body.iter_bytes(block_size=1024 * 1024):
            digest.update(chunk)
    if digest.hexdigest() != sha256:
        raise ValueError("The OSS object digest does not match the SPZ file.")


def scene_exists(
    db: sqlite3.Connection,
    scene_id: str,
    expected: tuple[str | None, str, str, int, str],
) -> bool:
    job_id = expected[0]
    row = db.execute(
        """SELECT job_id, title, object_key, size_bytes, sha256
           FROM scenes WHERE scene_id = ?""",
        (scene_id,),
    ).fetchone()
    if row is not None and row != expected:
        raise ValueError(f"Scene {scene_id} is already registered with different metadata.")

    if job_id is not None:
        if db.execute("SELECT 1 FROM jobs WHERE job_id = ?", (job_id,)).fetchone() is None:
            raise ValueError(f"Unknown reconstruction job: {job_id}")
        other_scene = db.execute(
            "SELECT scene_id FROM scenes WHERE job_id = ? AND scene_id != ?",
            (job_id, scene_id),
        ).fetchone()
        if other_scene is not None:
            raise ValueError(f"Job {job_id} already has a published scene.")
    return row is not None


def publish_scene(path: Path, scene_id: str, title: str, job_id: str | None) -> None:
    if not SCENE_ID.fullmatch(scene_id):
        raise ValueError("Scene ID must contain 1–63 lowercase letters, digits or hyphens.")
    if not title.strip():
        raise ValueError("A scene title is required.")

    size, sha256 = inspect_spz(path)
    key = f"scenes/{scene_id}/scene.spz"
    metadata = (job_id, title.strip(), key, size, sha256)
    initialize_database()
    with closing(sqlite3.connect(DB_PATH)) as db:
        db.execute("PRAGMA foreign_keys = ON")
        scene_exists(db, scene_id, metadata)
        upload_and_verify(path, key, size, sha256)

        with db:
            db.execute("BEGIN IMMEDIATE")
            if not scene_exists(db, scene_id, metadata):
                db.execute(
                    """INSERT INTO scenes
                       (scene_id, job_id, title, object_key, size_bytes, sha256)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (scene_id, *metadata),
                )
            if job_id is not None:
                db.execute("UPDATE jobs SET status = ? WHERE job_id = ?", ("ready", job_id))

    print(f"Published {scene_id}: {size} bytes, SHA-256 {sha256}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", type=Path, help="Local SPZ file")
    parser.add_argument("--scene-id", required=True, help="Stable scene ID")
    parser.add_argument("--title", required=True, help="Title displayed in Unity")
    parser.add_argument("--job-id", help="Existing reconstruction job to mark ready")
    args = parser.parse_args()
    try:
        publish_scene(args.file, args.scene_id, args.title, args.job_id)
    except (OSError, EOFError, ValueError, sqlite3.Error) as error:
        parser.exit(1, f"Could not publish scene: {error}\n")
    except oss.exceptions.OperationError as error:
        code = oss_error_code(error) or type(error).__name__
        parser.exit(1, f"Could not publish scene through OSS: {code}\n")


if __name__ == "__main__":
    main()
