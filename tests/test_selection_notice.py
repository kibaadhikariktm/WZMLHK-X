"""Test successful selection message cleanup without Telegram or engine RPCs."""
import ast
import unittest
from html import escape
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

ROOT = Path(__file__).resolve().parents[1]


class SelectionNoticeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.prompt = NS(id=10)
        self.confirmation = NS(id=11)
        self.session = NS(token="abcdefghijkl123", confirmed=False, gid="test")
        self.listener = NS(selection_session=self.session, selection_pending=True)
        self.task = NS(listener=self.listener, queued=False)
        self.query = NS(data="btsel done test abcdefghijkl", message=self.prompt,
                        from_user=NS(id=42), answer=AsyncMock())
        self.env = dict(
            get_task_by_gid=AsyncMock(return_value=self.task),
            allowed=lambda *_: True,
            confirm=AsyncMock(return_value=(177, 131)),
            send_message=AsyncMock(return_value=self.confirmation),
            send_status_message=AsyncMock(),
            delete_message=AsyncMock(),
            get_readable_file_size=lambda _: "131.16GB",
            escape=escape, LOGGER=Mock(),
        )
        path = ROOT / "bot/modules/file_selector.py"
        node = next(n for n in ast.parse(path.read_text()).body
                    if getattr(n, "name", None) == "confirm_selection")
        node.decorator_list = []
        exec(compile(ast.Module(body=[node], type_ignores=[]), str(path), "exec"), self.env)

    async def test_resumed_confirmation_deleted_after_status(self):
        async def update(_):
            self.env["confirm"].assert_awaited_once()
            self.env["delete_message"].assert_not_awaited()
        self.env["send_status_message"].side_effect = update
        await self.env["confirm_selection"](None, self.query)
        self.assertIn("Download resumed.", self.env["send_message"].await_args.args[1])
        self.env["delete_message"].assert_awaited_once_with(self.prompt, self.confirmation)

    async def test_queued_confirmation_also_replaced_by_status(self):
        self.task.queued = True
        await self.env["confirm_selection"](None, self.query)
        self.assertIn("Waiting in download queue.", self.env["send_message"].await_args.args[1])
        self.env["delete_message"].assert_awaited_once_with(self.prompt, self.confirmation)

    async def test_confirmation_error_remains_visible(self):
        self.env["confirm"].side_effect = ValueError("Selection changed")
        await self.env["confirm_selection"](None, self.query)
        self.assertIn("Selection not started:", self.env["send_message"].await_args.args[1])
        self.env["send_status_message"].assert_not_awaited()
        self.env["delete_message"].assert_not_awaited()

    async def test_status_error_still_cleans_success_message(self):
        self.env["send_status_message"].side_effect = RuntimeError("Status unavailable")
        with self.assertRaises(RuntimeError):
            await self.env["confirm_selection"](None, self.query)
        self.env["delete_message"].assert_awaited_once_with(self.prompt, self.confirmation)


if __name__ == "__main__":
    unittest.main()
