import sqlite3
from contextlib import closing

import alibabacloud_oss_v2 as oss
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse


def create_scene_router(db_path, bucket, oss_client, require_token):
    router = APIRouter(dependencies=[Depends(require_token)])

    @router.get("/scenes")
    def list_scenes():
        with closing(sqlite3.connect(db_path)) as db:
            rows = db.execute("""
                SELECT scene_id, title, size_bytes, sha256
                FROM scenes
                ORDER BY created_at DESC, scene_id
            """).fetchall()

        return {
            "scenes": [
                {
                    "sceneId": scene_id,
                    "title": title,
                    "format": "spz",
                    "sizeBytes": size_bytes,
                    "sha256": sha256,
                    "assetPath": f"/scenes/{scene_id}/asset",
                }
                for scene_id, title, size_bytes, sha256 in rows
            ]
        }

    @router.get("/scenes/{scene_id}/asset")
    def download_scene(scene_id: str):
        with closing(sqlite3.connect(db_path)) as db:
            scene = db.execute(
                "SELECT object_key, size_bytes FROM scenes WHERE scene_id = ?",
                (scene_id,),
            ).fetchone()

        if scene is None:
            raise HTTPException(404, "Scene not found")

        object_key, size_bytes = scene
        try:
            result = oss_client().get_object(
                oss.GetObjectRequest(bucket=bucket, key=object_key)
            )
        except oss.exceptions.OperationError as error:
            raise HTTPException(502, "Scene asset unavailable") from error

        if result.content_length != size_bytes:
            result.body.close()
            raise HTTPException(502, "Scene asset size does not match the catalog")

        def read_chunks():
            with result.body as body:
                for chunk in body.iter_bytes(block_size=1024 * 1024):
                    yield chunk

        return StreamingResponse(
            read_chunks(),
            media_type="application/octet-stream",
            headers={
                "Content-Length": str(size_bytes),
                "Content-Disposition": 'attachment; filename="scene.spz"',
                "Cache-Control": "private",
            },
        )

    return router
