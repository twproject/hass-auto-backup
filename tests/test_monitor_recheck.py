import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from custom_components.auto_backup.control import BackupControl
from homeassistant.exceptions import HomeAssistantError

NOW = datetime(2026, 12, 3, 0, 27, tzinfo=timezone.utc)


class MonitorTests(IsolatedAsyncioTestCase):
    def controller(self):
        ctl = BackupControl.__new__(BackupControl)
        ctl.hass = SimpleNamespace(config=SimpleNamespace(time_zone="Europe/Rome"))
        ctl.entry = SimpleNamespace(
            options={"policy": {"enabled": True, "backup_time": "23:59"}}
        )
        ctl.history = []
        ctl.claims = {}
        ctl.alerts = {"nas_problem_since": "2026-12-03T00:10:00+00:00"}
        ctl.operation_lock = asyncio.Lock()
        ctl.stopping = False
        ctl.manager = SimpleNamespace(
            _backup_lock=asyncio.Lock(),
            _nas=SimpleNamespace(enabled=True, lock=asyncio.Lock(), check=AsyncMock()),
            nas_status={
                "status": "error",
                "last_error": "check: TimeoutError",
                "last_verified": NOW.isoformat(),
            },
        )
        ctl.save = AsyncMock()
        ctl.notify = AsyncMock()
        ctl.changed = Mock()
        return ctl

    async def tick(self, ctl):
        with (
            patch(
                "custom_components.auto_backup.control.dt_util.now", return_value=NOW
            ),
            patch("custom_components.auto_backup.control.due_slots", return_value=[]),
        ):
            await ctl.tick(None)

    async def test_recovery_is_confirmed_and_never_notified(self):
        ctl = self.controller()

        async def recover(**kwargs):
            ctl.manager.nas_status.update(status="ok", last_error=None)

        ctl.manager._nas.check.side_effect = recover
        await self.tick(ctl)
        ctl.manager._nas.check.assert_awaited_once_with(notify=False)
        ctl.notify.assert_not_awaited()
        self.assertNotIn("nas_problem_since", ctl.alerts)
        self.assertEqual(ctl.history[-1]["status"], "success")
        self.assertEqual(ctl.history[-1]["previous_error"], "check: TimeoutError")

    async def test_real_failure_notifies_with_cause_and_logs_once(self):
        ctl = self.controller()
        ctl.manager._nas.check.side_effect = HomeAssistantError("not forwarded")
        await self.tick(ctl)
        await self.tick(ctl)
        ctl.manager._nas.check.assert_awaited_once_with(notify=False)
        ctl.notify.assert_awaited_once()
        self.assertIn("TimeoutError", ctl.notify.call_args.args[0])
        self.assertEqual(len(ctl.history), 1)
        self.assertEqual(ctl.history[0]["status"], "error")

    async def test_integrity_error_is_not_silenced_by_successful_scan(self):
        ctl = self.controller()
        ctl.manager.nas_status.update(
            integrity_error=True, last_error="verify: ChecksumMismatch"
        )
        await self.tick(ctl)
        ctl.notify.assert_awaited_once()
        self.assertIn("ChecksumMismatch", ctl.notify.call_args.args[0])

    async def test_no_confirmation_before_grace_period(self):
        ctl = self.controller()
        ctl.alerts["nas_problem_since"] = "2026-12-03T00:20:00+00:00"
        await self.tick(ctl)
        ctl.manager._nas.check.assert_not_awaited()
        ctl.notify.assert_not_awaited()

    async def test_busy_backup_is_not_interrupted(self):
        ctl = self.controller()
        await ctl.manager._nas.lock.acquire()
        await self.tick(ctl)
        ctl.manager._nas.check.assert_not_awaited()
        ctl.notify.assert_not_awaited()

    async def test_error_text_cannot_disclose_sensitive_values(self):
        ctl = self.controller()
        ctl.manager.nas_status["last_error"] = (
            "check: password=secret smb://private/share"
        )
        await self.tick(ctl)
        self.assertNotIn("secret", str(ctl.history) + str(ctl.notify.call_args))
        self.assertNotIn("private", str(ctl.history) + str(ctl.notify.call_args))

    async def test_missing_checksums_still_warn_after_fresh_check(self):
        ctl = self.controller()
        ctl.manager.nas_status.update(status="missing_checksums", last_error=None)
        await self.tick(ctl)
        ctl.manager._nas.check.assert_awaited_once()
        ctl.notify.assert_awaited_once()

    async def test_scheduler_settings_are_preserved(self):
        ctl = self.controller()
        before = dict(ctl.entry.options["policy"])
        await self.tick(ctl)
        self.assertEqual(ctl.entry.options["policy"], before)

