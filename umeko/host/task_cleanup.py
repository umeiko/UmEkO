"""Workspace retention for terminal machine tasks."""

import logging
import shutil

from umeko.host.file_manifest import session_root
from umeko.host.identities import now

logger = logging.getLogger(__name__)
POLICY_KEYS = {
    "auto_cleanup": "TASK_AUTO_CLEANUP",
    "machine_idle_seconds": "TASK_MACHINE_IDLE_SECONDS",
    "tmp_idle_seconds": "TASK_TMP_IDLE_SECONDS",
}


def cleanup_policy(db, settings):
    rows = db.execute("SELECT key,value FROM app_config WHERE key IN (?,?,?)", tuple(POLICY_KEYS.values()))
    values = dict(rows)
    return {
        "auto_cleanup": values.get(POLICY_KEYS["auto_cleanup"], "true") == "true",
        "machine_idle_seconds": int(values.get(POLICY_KEYS["machine_idle_seconds"], settings.machine_idle_seconds)),
        "tmp_idle_seconds": int(values.get(POLICY_KEYS["tmp_idle_seconds"], settings.tmp_idle_seconds)),
    }


def workspace_busy(tasks, row):
    session_id = row["session_id"]
    state = tasks.service.sessions.get(session_id)
    return (row["id"] in tasks._active or bool(state and state.lock.locked())
            or bool(session_id and tasks.workspace_active(session_id)))


def due_workspaces(tasks, scope):
    condition = ("session_id IS NOT NULL AND workspace_evicted_at IS NULL "
                 "AND status IN ('completed','failed','cancelled')")
    parameters = ()
    if scope == "expired":
        condition += " AND (workspace_expires_at<=? OR expires_at<=?)"
        stamp = now()
        parameters = (stamp, stamp)
    with tasks.store.connect() as db:
        return db.execute("SELECT id,session_id FROM service_tasks WHERE " + condition, parameters).fetchall()


def reclaim_workspace(tasks, candidate, scope):
    task_id, session_id = candidate["id"], candidate["session_id"]
    with tasks._lock, tasks._workspace_guard(task_id), tasks.service.session_guard(session_id):
        with tasks.store.connect() as db:
            row = db.execute("SELECT * FROM service_tasks WHERE id=?", (task_id,)).fetchone()
        stamp = now()
        if not ready_to_reclaim(row, scope, stamp) or workspace_busy(tasks, row):
            return False
        # OBS can have stale instance-local copies. The task captures its
        # metadata on the writer. A cleaner on another instance must keep it.
        if tasks.result_checkpoints is None:
            tasks.capture_files(task_id)
        tasks.service.evict_session(session_id)
        root = session_root(tasks.service.data_root, row["user_id"], session_id)
        if root is not None:
            shutil.rmtree(root)
        tasks.service.remove_script_trust(session_id)
        tasks.service._workspace_revisions.pop(session_id, None)
        forget_finished_runs(tasks, session_id)
        tasks._remove_staging(task_id)
        with tasks.store.connect() as db:
            db.execute("UPDATE service_tasks SET workspace_evicted_at=? WHERE id=?", (stamp, task_id))
        return True


def ready_to_reclaim(row, scope, stamp):
    return bool(
        row and not row["workspace_evicted_at"] and row["status"] in {"completed", "failed", "cancelled"}
        and (scope == "idle" or row["expires_at"] <= stamp
             or row["workspace_expires_at"] and row["workspace_expires_at"] <= stamp)
    )


def reclaim_workspaces(tasks, scope):
    result = {"cleaned": 0, "skipped": 0, "failed": 0}
    for candidate in due_workspaces(tasks, scope):
        try:
            reclaimed = reclaim_workspace(tasks, candidate, scope)
        except (OSError, ValueError):
            logger.exception("Unable to clean up machine workspace for task %s", candidate["id"])
            result["failed"] += 1
        else:
            result["cleaned" if reclaimed else "skipped"] += 1
    return result


def forget_finished_runs(tasks, session_id):
    for run in list(tasks.service.runs.values()):
        if run.session_id == session_id and run.finished:
            tasks.service.run_manager.forget(run.id)


def purge_expired_tasks(tasks):
    with tasks.store.connect() as db:
        rows = db.execute("SELECT id,session_id FROM service_tasks WHERE expires_at<=? "
                          "AND (workspace_evicted_at IS NOT NULL OR session_id IS NULL) "
                          "AND status IN ('completed','failed','cancelled')", (now(),)).fetchall()
    count = 0
    for row in rows:
        session_id = row["session_id"]
        with tasks._lock, tasks._workspace_guard(row["id"]), tasks.service.session_guard(session_id):
            with tasks.store.connect() as db:
                current = db.execute("SELECT * FROM service_tasks WHERE id=?", (row["id"],)).fetchone()
            if current is None or current["expires_at"] > now() or workspace_busy(tasks, current):
                continue
            if session_id and tasks.store.session_by_id(session_id):
                tasks.service.delete_session_admin(session_id)
            forget_finished_runs(tasks, session_id)
            tasks._remove_staging(row["id"])
            with tasks.store.connect() as db:
                db.execute("DELETE FROM service_tasks WHERE id=?", (row["id"],))
            count += 1
    return count
