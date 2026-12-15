from __future__ import annotations

import tests.gaia_test_isolation  # noqa: F401  (must stay the first import)
import asyncio
import json
import time
import unittest

from fastapi import FastAPI, HTTPException
from starlette.requests import Request

from gaia import project_service, schemas
from gaia.editor.project_locks import ProjectLockRegistry, project_locks
from gaia.routers import editor as editor_router
from tests.support import GaiaTestCase


def _make_request(
    *,
    method: str = "POST",
    path: str = "/",
    headers: dict[str, str] | None = None,
    body: bytes = b"",
) -> Request:
    raw_headers = [
        (k.lower().encode("latin-1"), v.encode("latin-1"))
        for k, v in (headers or {}).items()
    ]
    sent = False

    async def receive():
        nonlocal sent
        if sent:
            return {"type": "http.disconnect"}
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "headers": raw_headers,
    }
    return Request(scope, receive)


class TestProjectLockRegistry(unittest.TestCase):
    def test_acquire_refresh_multi_client_and_ttl_expiry(self):
        registry = ProjectLockRegistry(default_ttl_seconds=10.0)

        first = registry.acquire(101, "sin-tab-1", owner="sin", ttl_seconds=10.0)
        self.assertTrue(first["locked"])
        self.assertEqual(first["holder_count"], 1)
        self.assertEqual(first["owners"], ["sin"])
        self.assertTrue(registry.is_locked(101))

        # Second tab acquires same project -> holder_count becomes 2
        second = registry.acquire(101, "sin-tab-2", owner="sin", ttl_seconds=10.0)
        self.assertTrue(second["locked"])
        self.assertEqual(second["holder_count"], 2)

        # Releasing first tab keeps project locked for second tab
        after_first_release = registry.release(101, "sin-tab-1")
        self.assertTrue(after_first_release["locked"])
        self.assertEqual(after_first_release["holder_count"], 1)

        # Releasing second tab unlocks the project completely
        after_second_release = registry.release(101, "sin-tab-2")
        self.assertFalse(after_second_release["locked"])
        self.assertEqual(after_second_release["holder_count"], 0)
        self.assertEqual(registry.list_locks(), {})

        # TTL expiration unlocks automatically
        registry.acquire(202, "sin-tab-ttl", owner="sin", ttl_seconds=0.05)
        self.assertTrue(registry.is_locked(202))
        time.sleep(0.08)
        self.assertFalse(registry.is_locked(202))
        self.assertEqual(registry.list_locks(), {})


class TestGaiaEditorLockEndpoints(GaiaTestCase):
    def setUp(self):
        super().setUp()
        project_locks.clear()
        self.addCleanup(project_locks.clear)

    def test_fastapi_routes_build_openapi_cleanly(self):
        app = FastAPI()
        app.include_router(editor_router.router)
        schema = app.openapi()
        self.assertIn("/editor/locks", schema["paths"])
        self.assertIn("/editor/locks/{project_id}/acquire", schema["paths"])
        self.assertIn("/editor/locks/{project_id}/release", schema["paths"])
        self.assertIn("/editor/locks/events", schema["paths"])
        self.assertIn("/projects/{project_id}/editor-session", schema["paths"])

    def test_lock_acquire_list_release_and_drawer_save_guard(self):
        proj = project_service.create_project(
            self.db,
            "Locked Project",
            "project",
            self.vault.id,
            project_kind="audio",
            editor_engine="sin",
        )
        self.db.commit()

        # Initially unlocked
        self.assertEqual(editor_router.list_editor_locks(), {"locks": {}})

        # Acquire via SIN client
        acq = editor_router.acquire_editor_lock(
            proj.id,
            editor_router.ProjectLockRequest(client_id="sin-1", owner="sin"),
        )
        self.assertTrue(acq["locked"])
        self.assertEqual(acq["holder_count"], 1)
        self.assertIn(str(proj.id), editor_router.list_editor_locks()["locks"])

        # GAIA drawer save is blocked with 423 while locked
        opened = editor_router.open_editor_session(proj.id, db=self.db)
        session_req = schemas.ProjectSessionSaveRequest(
            engine="sin",
            data=opened["session_data"],
        )
        drawer_req = _make_request(
            method="PUT",
            path=f"/projects/{proj.id}/editor-session",
            headers={"X-Gaia-Editor-Origin": "gaia-drawer"},
        )
        with self.assertRaises(HTTPException) as ctx:
            editor_router.save_project_editor_session(
                proj.id,
                session_req,
                db=self.db,
                request=drawer_req,
            )
        self.assertEqual(ctx.exception.status_code, 423)

        # SIN Editor (without gaia-drawer header) can still save normally
        sin_req = _make_request(method="PUT", path=f"/projects/{proj.id}/editor-session")
        saved = editor_router.save_project_editor_session(
            proj.id,
            session_req,
            db=self.db,
            request=sin_req,
        )
        self.assertEqual(saved["status"], "saved")

        # Release via cross-origin sendBeacon style (query param + text/plain body)
        beacon_req = _make_request(
            method="POST",
            path=f"/editor/locks/{proj.id}/release",
            headers={"Content-Type": "text/plain"},
            body=b"sin-1",
        )
        rel = asyncio.run(
            editor_router.release_editor_lock(proj.id, beacon_req, client_id="sin-1")
        )
        self.assertFalse(rel["locked"])

        # Now GAIA drawer can save again
        drawer_ok = editor_router.save_project_editor_session(
            proj.id,
            session_req,
            db=self.db,
            request=drawer_req,
        )
        self.assertEqual(drawer_ok["status"], "saved")

    def test_release_via_json_body_and_text_body_fallback(self):
        editor_router.acquire_editor_lock(
            999,
            editor_router.ProjectLockRequest(client_id="sin-json", owner="sin"),
        )
        json_req = _make_request(
            method="POST",
            path="/editor/locks/999/release",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"client_id": "sin-json"}).encode("utf-8"),
        )
        rel = asyncio.run(editor_router.release_editor_lock(999, json_req, client_id=None))
        self.assertFalse(rel["locked"])

        editor_router.acquire_editor_lock(
            999,
            editor_router.ProjectLockRequest(client_id="sin-text", owner="sin"),
        )
        text_req = _make_request(
            method="POST",
            path="/editor/locks/999/release",
            headers={"Content-Type": "text/plain"},
            body=b"sin-text",
        )
        rel2 = asyncio.run(editor_router.release_editor_lock(999, text_req, client_id=None))
        self.assertFalse(rel2["locked"])
