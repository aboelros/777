"""Regression & contract tests for PROD-RELEASE-028A/028B Celery architecture & safe-startup gate."""

from pathlib import Path
from unittest.mock import AsyncMock, patch
import asyncio
import warnings
import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
COMPOSE_FILE = REPO_ROOT / "docker-compose.prod.yml"
ENV_PROD_EXAMPLE = REPO_ROOT / "backend" / ".env.production.example"


def _load_compose() -> dict:
    return yaml.safe_load(COMPOSE_FILE.read_text(encoding="utf-8"))


def test_queue_routing_completeness_and_safe_probe_default():
    """Production queues cover all task_routes, while initial worker defaults fail-closed to celery_probe."""
    from app.core.config import Settings
    from app.workers.celery_app import (
        CELERY_PROBE_QUEUE,
        CELERY_PRODUCTION_QUEUES,
        celery_app,
    )

    routed_queues = {cfg["queue"] for cfg in celery_app.conf.task_routes.values()}
    assert routed_queues.issubset(set(CELERY_PRODUCTION_QUEUES))
    assert "celery" in CELERY_PRODUCTION_QUEUES
    assert CELERY_PROBE_QUEUE not in routed_queues
    assert CELERY_PROBE_QUEUE not in CELERY_PRODUCTION_QUEUES

    compose = _load_compose()
    worker_cmd = compose["services"]["celery"]["command"].strip()
    assert worker_cmd.startswith("sh -c "), "Worker command must invoke sh -c so CELERY_WORKER_QUEUES expands at runtime"
    assert " -B " not in f" {worker_cmd} "
    assert " worker " in f" {worker_cmd} "
    assert '"$${CELERY_WORKER_QUEUES:-celery_probe}"' in worker_cmd

    assert Settings(ENVIRONMENT="development").CELERY_WORKER_QUEUES == "celery_probe"
    env_text = ENV_PROD_EXAMPLE.read_text(encoding="utf-8")
    assert "CELERY_WORKER_QUEUES=celery_probe" in env_text


def test_compose_interpolates_celery_worker_queues_for_container_shell(tmp_path):
    """Docker Compose config must interpolate $$ -> $ so container shell receives ${CELERY_WORKER_QUEUES:-celery_probe}."""
    import os
    import shutil
    import subprocess

    # Render the committed Compose contract with template env files, never local credentials.
    compose_copy = tmp_path / "docker-compose.prod.yml"
    shutil.copy2(COMPOSE_FILE, compose_copy)
    for service in ("backend", "whatsapp-gateway"):
        env_dir = tmp_path / service
        env_dir.mkdir()
        shutil.copy2(REPO_ROOT / service / ".env.production.example", env_dir / ".env.production")

    res = subprocess.run(
        ["docker", "compose", "-f", str(compose_copy), "config"],
        capture_output=True,
        text=True,
        check=True,
    )
    rendered = yaml.safe_load(res.stdout)
    cmd = rendered["services"]["celery"]["command"]
    if isinstance(cmd, list):
        assert cmd[:2] == ["sh", "-c"]
        shell_expr = cmd[2].strip()
    else:
        assert cmd.strip().startswith("sh -c ")
        shell_expr = cmd.strip()

    assert '"$${CELERY_WORKER_QUEUES:-celery_probe}"' in shell_expr
    container_shell_expr = shell_expr.replace("$$", "$")
    assert '"${CELERY_WORKER_QUEUES:-celery_probe}"' in container_shell_expr

    sh_bin = shutil.which("sh")
    if sh_bin:
        for val, expected in [("celery_probe", "celery_probe"), ("", "celery_probe"), (None, "celery_probe")]:
            env = os.environ.copy()
            if val is None:
                env.pop("CELERY_WORKER_QUEUES", None)
            else:
                env["CELERY_WORKER_QUEUES"] = val
            out = subprocess.check_output(
                [sh_bin, "-c", 'printf "%s" "${CELERY_WORKER_QUEUES:-celery_probe}"'],
                env=env,
                text=True,
            )
            assert out == expected


def test_isolated_probe_task_is_registered_and_side_effect_free():
    """Probe task must be registered, unrouted to business queues, and return ok with zero side effects."""
    from app.workers.celery_app import celery_app
    from app.workers.tasks.core import probe

    assert "app.workers.tasks.probe" in celery_app.tasks
    assert "app.workers.tasks.probe" not in celery_app.conf.task_routes
    assert probe.run() == {"status": "ok", "queue": "celery_probe"}


def test_task_routes_match_registered_names_and_resolve_queues():
    """All exact task_routes keys must match registered tasks and resolve to intended queues."""
    from app.workers.celery_app import celery_app
    import app.workers.tasks.core  # noqa: F401
    import app.workers.tasks.ai_tasks  # noqa: F401

    routes = celery_app.conf.task_routes
    assert "app.workers.tasks.generate_ai_response" not in routes
    assert "app.workers.tasks.train_model" not in routes

    for key in routes:
        if "*" not in key:
            assert key in celery_app.tasks, f"Route key '{key}' is not a registered task"

    expected = {
        "app.workers.tasks.send_message_task": "messages",
        "app.workers.tasks.core.generate_ai_response": "ai",
        "app.workers.tasks.core.train_model": "training",
        "app.workers.tasks.sync_shopify_orders": "sync",
        "app.workers.tasks.generate_daily_reports": "reports",
    }
    router = celery_app.amqp.router
    for task_name, expected_queue in expected.items():
        assert task_name in celery_app.tasks
        routed = router.route({}, task_name)
        assert routed["queue"].name == expected_queue


def test_worker_and_beat_separation_and_fail_closed_disable():
    """Worker and Beat must be separate services, with Beat disabled by default."""
    from app.core.config import Settings

    compose = _load_compose()
    services = compose["services"]
    assert "celery" in services
    assert "celery-beat" in services

    worker = services["celery"]
    beat = services["celery-beat"]
    assert worker["container_name"] == "automio-celery"
    assert beat["container_name"] == "automio-celery-beat"
    assert "beat" in beat.get("profiles", [])
    assert " worker " not in f" {beat['command']} "
    assert " beat " in f" {beat['command']} "
    assert "ENABLE_CELERY_BEAT" in beat["command"]

    assert Settings(ENVIRONMENT="development").ENABLE_CELERY_BEAT is False
    env_text = ENV_PROD_EXAMPLE.read_text(encoding="utf-8")
    assert "ENABLE_CELERY_BEAT=false" in env_text


def test_database_task_after_return_awaits_async_close_on_success_failure_retry():
    """DatabaseTask.after_return must await AsyncSession.close() without warnings and reset _db."""
    from app.workers.tasks.core import DatabaseTask

    task = DatabaseTask()
    for status in ("SUCCESS", "FAILURE", "RETRY"):
        closed = {"done": False}

        class FakeAsyncSession:
            async def close(self):
                await asyncio.sleep(0)
                closed["done"] = True

        task._db = FakeAsyncSession()
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            task.after_return(status, None, "tid", (), {}, None)
        unawaited = [w for w in caught if "was never awaited" in str(w.message)]
        assert not unawaited
        assert closed["done"] is True
        assert task._db is None


def test_periodic_tasks_and_send_message_enforce_emergency_stop():
    """Outbound-capable periodic tasks and send_message_task must halt when Emergency Stop=1."""
    from app.workers.celery_app import celery_app
    from app.workers.tasks.core import (
        poll_ai_dispatch_outbox,
        process_message_queue,
        send_message_task,
    )
    import app.workers.tasks.ai_tasks  # noqa: F401

    for name, entry in celery_app.conf.beat_schedule.items():
        assert entry["task"] in celery_app.tasks, name

    with patch("app.services.emergency_stop.is_emergency_stop_active", AsyncMock(return_value=True)):
        res_q = process_message_queue.run()
        assert res_q["status"] == "halted"
        assert res_q["reason"] == "global_emergency_stop"

        res_outbox = poll_ai_dispatch_outbox.run()
        assert res_outbox["halted"] == 1
        assert res_outbox["dispatched"] == 0

        res_send = send_message_task.run("00000000-0000-0000-0000-000000000001", "00000000-0000-0000-0000-000000000002")
        assert res_send["status"] == "halted"
        assert res_send["reason"] == "global_emergency_stop"
