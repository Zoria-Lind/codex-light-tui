"""Regression coverage for independently running chats in one TUI."""

import asyncio
from io import StringIO
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

from rich.console import Console
from textual.events import MouseDown, MouseMove, MouseScrollUp, MouseUp
from textual.widgets import Button, Input, OptionList, Select, TextArea, Tree

from backend import CodexError, ConnectionInterrupted
import draft_store
from dialogs import Approval, McpDialog, Picker, ProjectDialog, Questions, RenameDialog, StatusDialog
from main import CodexLight
from plugins import PAGE_SIZE, Plugins
from skills import Skills
from transcript import ChatMessage, markdown


class TestApp(CodexLight):
    CSS_PATH = Path(__file__).with_name("app.tcss")

    def connect(self):
        pass

    def sync_local(self):
        pass


class TestBackend:
    shared_url = "test"
    shared_mode = True

    def __init__(self, app, rows):
        self.app = app
        self.rows = rows
        self.sent = []
        self.requests = []
        self.active = set()
        self.wait_for_history = None
        self.history_started = asyncio.Event()
        self.reject_compaction = False
        self.quota = None
        self.history = {}
        self.reject_resume = set()

    async def request(self, method, params=None):
        self.requests.append((method, params))
        if method == "model/list":
            return {"data": [
                {"model": "main-model", "displayName": "Main Model", "isDefault": True,
                 "defaultReasoningEffort": "low", "supportedReasoningEfforts": [{"reasoningEffort": "low"}]},
                {"model": "side-model", "displayName": "Side Model", "defaultReasoningEffort": "medium",
                 "supportedReasoningEfforts": [{"reasoningEffort": level} for level in ("medium", "high")]},
            ]}
        if method == "account/rateLimits/read":
            if isinstance(self.quota, Exception):
                raise self.quota
            return {"rateLimits": self.quota}
        if method == "thread/list":
            return {"data": list(self.rows.values())}
        if method == "thread/turns/list":
            return {"data": self.history.get(params["threadId"], [])}
        if method == "project/list":
            return {"data": []}
        if method == "project/create":
            return {"project": {"id": "new-project-id", **params}}
        if method == "thread/start":
            thread = {"id": "project-thread", "cwd": params["cwd"], "projectId": params.get("projectId"), "updatedAt": 1}
            self.rows[thread["id"]] = thread
            return {"thread": thread}
        tid = params["threadId"]
        if method == "thread/fork":
            branch = {**self.rows[tid], "id": f"side-{tid}", "ephemeral": params["ephemeral"]}
            self.rows[branch["id"]] = branch
            return {"thread": branch}
        if method == "thread/compact/start":
            if self.reject_compaction:
                raise CodexError("mock compaction refusal")
            await self.app.backend_event({"method": "turn/started", "params": {
                "threadId": tid, "turn": {"id": f"compact-{tid}"},
            }})
            return {}
        if method == "thread/read" and tid == "a" and self.wait_for_history is not None:
            self.history_started.set()
            await self.wait_for_history.wait()
        if method in {"thread/read", "thread/resume"}:
            if method == "thread/resume" and tid in self.reject_resume:
                raise CodexError("saved side thread unavailable")
            return {"thread": {**self.rows[tid], "status": {"type": "inactive"}}}
        if method == "turn/start":
            self.active.add(tid)
            return {"turn": {"id": f"turn-{tid}"}}
        if method == "turn/interrupt":
            self.active.remove(tid)
            await self.app.backend_event({
                "method": "turn/completed",
                "params": {"threadId": tid, "turn": {"id": params["turnId"], "status": "interrupted"}},
            })
            return {}
        if method == "thread/unsubscribe":
            assert tid not in self.active
            return {}
        raise AssertionError(method)

    async def close(self):
        pass

    async def send(self, message):
        self.sent.append(message)


async def run():
    with patch("main.read_state", return_value={}):
        app = TestApp()
    rows = {tid: {"id": tid, "name": tid, "cwd": str(Path.cwd()), "updatedAt": 1} for tid in ("a", "b")}
    backend = app.backend = TestBackend(app, rows)
    with patch("main.desktop_preferences", return_value=({}, {}, {}, [], {})):
        await exercise(app, backend, rows)


async def wait_for_dialog(app, selector):
    async with asyncio.timeout(3):
        while not (control := next(iter(app.screen.query(selector)), None)) or not control.region:
            await asyncio.sleep(0.01)
    return next(worker for worker in app.workers if worker.group == "approval")


async def run_commands():
    with patch("main.read_state", return_value={}):
        app = TestApp()
    rows = {tid: {"id": tid, "name": tid, "cwd": str(Path.cwd()), "updatedAt": 1} for tid in ("a", "b")}
    backend = app.backend = TestBackend(app, rows)
    with patch("main.desktop_preferences", return_value=({}, {}, {}, [], {})):
        async with app.run_test(size=(144, 44)) as pilot:
            app.rows = list(rows.values())
            app.connected = True
            await app.open_thread("a").wait()
            main = app.chat
            prompt = app.query_one("#prompt", TextArea)
            menu = app.query_one("#slash-commands", OptionList)
            main.attachments.append("keep.png")
            prompt.focus()
            await pilot.press("slash")
            assert menu.display and menu.option_count == 7
            await pilot.press("escape")
            assert not menu.display and prompt.text == "/"
            prompt.load_text("/c")
            await pilot.pause()
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            assert main.compacting and main.active_turn == "compact-a"
            assert main.attachments == ["keep.png"] and not prompt.text
            await app.backend_event({"method": "turn/completed", "params": {
                "threadId": "a", "turn": {"id": "compact-a", "status": "completed"},
            }})
            assert not main.busy and main.compact_status == "上下文压缩完成"
            backend.reject_compaction = True
            await app.compact_chat(main).wait()
            assert not main.busy and "mock compaction refusal" in main.compact_status

            prompt.focus()
            await pilot.press("slash", "down", "enter")
            assert app.btw.display and app.btw.prompt.has_focus
            app.btw.prompt.load_text("retained side draft")
            app.btw.prompt.move_cursor((0, len("retained side draft")))
            await pilot.press("shift+enter")
            assert app.btw.prompt.text == "retained side draft\n"
            await pilot.click("#btw-toggle")
            await pilot.pause(.25)
            await pilot.click("#btw-toggle")
            assert app.btw.display
            assert app.btw.prompt.text == "retained side draft\n"
            app.btw.prompt.clear()
            prompt.load_text("/btw side question")
            await app.action_send_prompt().wait()
            await app.btw.workers.wait_for_complete()
            side = app.btw.current
            assert side.busy and side.thread_id == "side-a"
            assert ("thread/fork", {"threadId": "a", "ephemeral": False, "excludeTurns": True}) in backend.requests
            prompt.load_text("Look at /notes/file.txt")
            await app.action_send_prompt().wait()
            assert main.busy and backend.active == {"a", "side-a"}
            await app.backend_event({"method": "item/completed", "params": {
                "threadId": "side-a", "item": {"id": "side-answer", "type": "agentMessage", "text": "only in the side panel"},
            }})
            assert side.messages == [("Codex", "only in the side panel")] and not main.messages
            sample = "**这是一段用于验证窄栏自动换行的中文。**" * 6 + " END-OF-LINE"
            await app.backend_event({"method": "item/completed", "params": {
                "threadId": "side-a", "item": {"id": "wrap-check", "type": "agentMessage", "text": sample},
            }})
            await pilot.pause()
            row = app.btw.query_one("#btw-history").children[-1]
            assert isinstance(row, ChatMessage) and row.has_class("from-codex")
            wide = row.render().plain
            await pilot.resize_terminal(95, 44)
            await pilot.pause()
            narrow = row.render().plain
            assert narrow.count("\n") > wide.count("\n") and "LINE" in narrow, (wide, narrow)
            assert not app.btw.query_one("#btw-history").show_horizontal_scrollbar
            assert any(p["input"][0]["text"].startswith("Look at /notes/file.txt")
                       for method, p in backend.requests if method == "turn/start" and p["threadId"] == "a")
            await app.open_thread("b").wait()
            assert app.btw.current is not side
            await app.open_thread("a").wait()
            assert app.btw.current is side and side.messages
    print("PASS: slash menu, compaction, BTW draft and isolation, literal slash")


async def run_model_and_status():
    with patch("main.read_state", return_value={}), patch("main.desktop_preferences", return_value=({}, {}, {}, [], {})):
        app = TestApp()
        rows = {tid: {"id": tid, "name": tid, "cwd": str(Path.cwd()), "updatedAt": 1} for tid in ("a", "b")}
        backend = app.backend = TestBackend(app, rows)
        async with app.run_test(size=(144, 44)) as pilot:
            app.rows = list(rows.values())
            app.connected = True
            await app.open_thread("a").wait()
            main = app.chat
            prompt = app.query_one("#prompt", TextArea)

            async def pick(button, index, caption):
                if button.startswith("/"):
                    app.btw.prompt.load_text(button)
                    app.btw.prompt.focus()
                    await pilot.press("enter")
                else:
                    await pilot.click(button)
                async with asyncio.timeout(3):
                    while True:
                        options = next(iter(app.screen.query("#picker-options")), None)
                        if isinstance(app.screen, Picker) and options and options.has_focus:
                            break
                        await asyncio.sleep(.01)
                assert app.screen.caption == caption
                await pilot.hover("#cancel-dialog")
                await pilot.press("home", *(["down"] * index), "enter")
                await app.workers.wait_for_complete()

            async def status():
                prompt.load_text("/status")
                await app.action_send_prompt().wait()
                await app.workers.wait_for_complete()
                assert isinstance(app.screen, StatusDialog)
                detail = app.screen.query_one("#status-details").render()
                await pilot.press("escape")
                return str(detail)

            detail = await status()
            assert "共享后端" in detail and "缓存命中率 · 暂无数据" in detail and "账号额度 · 暂无数据" in detail
            assert "上下文窗口 · 暂无数据" in detail
            await pick("#model-picker", 1, "选择模型")
            assert main.model == "main-model", main.model
            await pick("#effort-picker", 1, "选择思考强度")
            assert main.effort == "low", main.effort
            await pilot.click("#btw-toggle")
            await pick("/model", 2, "BTW · 选择模型")
            await pick("/effort", 2, "BTW · 选择思考强度")
            side = app.btw.current
            assert (main.model, main.effort) == ("main-model", "low")
            assert (side.model, side.effort) == ("side-model", "high")
            await pilot.click("#btw-toggle")
            assert not app.btw.display
            await pilot.pause(.25)
            await pilot.click("#btw-toggle")
            assert app.btw.display
            await app.open_thread("b").wait()
            assert app.btw.current is not side and not app.btw.current.model
            await app.open_thread("a").wait()
            assert (app.btw.current.model, app.btw.current.effort) == ("side-model", "high")

            prompt.load_text("/btw side settings test")
            await app.action_send_prompt().wait()
            await app.btw.workers.wait_for_complete()
            prompt.load_text("main settings test")
            await app.action_send_prompt().wait()
            calls = [(p["threadId"], p["model"], p["effort"]) for method, p in backend.requests if method == "turn/start"]
            assert calls == [("side-a", "side-model", "high"), ("a", "main-model", "low")]
            assert backend.active == {"a", "side-a"}
            usage = {"last": {"inputTokens": 20, "cachedInputTokens": 5, "totalTokens": 96_000},
                     "total": {"inputTokens": 100, "cachedInputTokens": 80, "totalTokens": 600_000},
                     "modelContextWindow": None}
            async def report_usage():
                await app.backend_event({"method": "thread/tokenUsage/updated",
                                         "params": {"threadId": "a", "tokenUsage": dict(usage)}})

            await report_usage()
            assert "上下文窗口 · 已用 96,000 tokens · 上限未知" in await status()
            usage["modelContextWindow"] = 272_000
            await report_usage()
            backend.quota = {"primary": {"windowDurationMins": 300, "usedPercent": 12}}
            detail = await status()
            assert all(x in detail for x in ("Main Model", "low", "25.0%", "80.0%", "5h额度已用 12%",
                                              "上下文窗口 · 已用 96,000 / 272,000 tokens · 35.3%")), detail
            backend.quota = CodexError("quota refusal")
            detail = await status()
            assert "上次读取值" in detail and "额度刷新失败：quota refusal" in detail
            app.connected = False
            reads = sum(method == "account/rateLimits/read" for method, _ in backend.requests)
            detail = await status()
            assert "未连接" in detail and "上次读取值" in detail
            assert reads == sum(method == "account/rateLimits/read" for method, _ in backend.requests)
    print("PASS: independent BTW model and effort, settings retained, /status empty, populated, failed refresh, offline")


async def run_mcp():
    pages = [
        {"data": [{"name": "fixture", "runtimeStatus": "connected", "authStatus": "oAuth",
                   "tools": {"lookup": {}}}], "nextCursor": "page-2"},
        CodexError("test failure"),
        {"data": [{"name": "older", "authStatus": "notLoggedIn", "toolsError": "unavailable"}]},
        {"data": []},
        CodexError("thread not found: fixture-history"),
        {"data": [{"name": "global-fixture", "authStatus": "unknown"}]},
    ]

    class McpBackend(TestBackend):
        async def request(self, method, params=None):
            if method != "mcpServerStatus/list":
                return await super().request(method, params)
            self.requests.append((method, params))
            page = pages.pop(0)
            if isinstance(page, Exception):
                raise page
            return page

    with patch("main.read_state", return_value={}):
        app = TestApp()
        app.backend = McpBackend(app, {})
        async with app.run_test(size=(95, 38)) as pilot:
            app.connected = True
            app.chat.current = {"id": "fixture-thread"}
            prompt = app.query_one("#prompt", TextArea)
            prompt.focus()
            prompt.load_text("/mc")
            await pilot.pause()
            assert app.query_one("#slash-commands", OptionList).option_count == 1
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            dialog = app.screen
            assert isinstance(dialog, McpDialog)
            assert "已连接" in str(dialog.query_one("#mcp-details").render())
            assert "lookup" in str(dialog.query_one("#mcp-details").render())
            await pilot.click("#mcp-next")
            await app.workers.wait_for_complete()
            assert "无法读取" in str(dialog.query_one("#mcp-status").render())
            assert "lookup" in str(dialog.query_one("#mcp-details").render())
            await pilot.pause(.25)
            await pilot.click("#mcp-next")
            await app.workers.wait_for_complete()
            detail = str(dialog.query_one("#mcp-details").render())
            assert all(label in detail for label in ("older", "未登录", "暂无数据", "读取失败"))
            assert dialog.query_one("#mcp-next", Button).disabled
            await pilot.press("escape")
            app.chat.current = None
            app.run_slash_command("/mcp")
            await pilot.pause()
            await app.workers.wait_for_complete()
            assert "暂无 MCP 服务器" in str(app.screen.query_one("#mcp-status").render())
            await pilot.press("escape")
            app.chat.current = {"id": "fixture-history"}
            app.run_slash_command("/mcp")
            await pilot.pause()
            await app.workers.wait_for_complete()
            assert "全局配置" in str(app.screen.query_one("#mcp-status").render())
            assert "global-fixture" in str(app.screen.query_one("#mcp-details").render())
            queries = [params for method, params in app.backend.requests if method == "mcpServerStatus/list"]
            assert [params.get("cursor") for params in queries] == [None, "page-2", "page-2", None, None, None]
            assert [params.get("threadId") for params in queries] == ["fixture-thread"] * 3 + [None, "fixture-history", None]
    print("PASS: /mcp menu, thread scope, server status, pagination, retry and empty list")


async def run_btw_resume():
    rows = {"a": {"id": "a", "name": "a", "cwd": str(Path.cwd()), "updatedAt": 1}}
    with patch("main.read_state", return_value={}), patch("main.desktop_preferences", return_value=({}, {}, {}, [], {})):
        app = TestApp()
        backend = app.backend = TestBackend(app, rows)
        async with app.run_test(size=(95, 44)) as pilot:
            app.connected = True
            await app.open_thread("a").wait()
            app.chat.model, app.chat.effort = "side-model", "high"
            await pilot.click("#btw-toggle")
            await pilot.press("slash")
            menu = app.btw.query_one("#btw-commands", OptionList)
            assert menu.display and menu.option_count == 3
            app.btw.prompt.load_text("initial side question")
            await pilot.press("enter")
            await app.btw.workers.wait_for_complete()
            assert app.btw.current.thread_id == "side-a"
            sent = next(params for method, params in backend.requests if method == "turn/start")
            assert (sent["model"], sent["effort"]) == ("side-model", "high")
            assert app.btw.settings("main-model", "", "side-model", "high")["effort"] == "low"
            app.btw.current.effort = "medium"
            app.btw.save_settings(app.btw.current)
        app = TestApp()
        backend = app.backend = TestBackend(app, rows)
        formula = r"Inline \(i^2=-1\)" + "\n\n" + r"\[\begin{aligned}x&=2\\&=1+1\end{aligned}\]"
        backend.history["side-a"] = [
            {"id": "turn-side-a", "items": [{"type": "agentMessage", "text": formula}]},
            {"id": "original-main-turn", "items": [{"type": "agentMessage", "text": "not from side"}]},
        ]
        async with app.run_test(size=(95, 44)) as pilot:
            app.connected = True
            await app.open_thread("a").wait()
            await pilot.click("#btw-toggle")
            assert app.btw.current.effort == "medium"
            app.btw.prompt.load_text("/resume")
            await pilot.press("enter")
            await app.btw.workers.wait_for_complete()
            await pilot.pause()
            assert app.btw.current.attached and app.btw.current.thread_id == "side-a"
            assert app.btw.current.messages == [("Codex", formula)]
            row = app.btw.query_one("#btw-history").children[-1]
            text = row.render().plain
            assert "i²=-1" in text and "=2" in text and "=1+1" in text and "aligned" not in text, text
            await app.load_threads().wait()
            assert all(row["id"] != "side-a" for row in app.rows)
            app.btw.disconnected()
            backend.reject_resume.add("side-a")
            app.btw.prompt.load_text("unsent side draft")
            await app.btw.resume_current(app.btw.current).wait()
            assert "saved side thread unavailable" in app.btw.current.status
            assert app.btw.prompt.text == "unsent side draft" and app.btw.current.thread_id == "side-a"
            assert not any(method == "thread/fork" for method, _ in backend.requests)
    print("PASS: inherited settings, one saved BTW branch, restored scope and displayed math")


async def run_jump_latest():
    with patch("main.read_state", return_value={}):
        app = TestApp()
    rows = {"a": {"id": "a", "name": "short title", "cwd": str(Path.cwd()), "updatedAt": 1}}
    app.backend = TestBackend(app, rows)
    async with app.run_test(size=(95, 40)) as pilot:
        app.connected = True
        await app.open_thread("a").wait()
        app.set_btw_visible(True)
        messages = [("Codex", f"History line {index}") for index in range(24)]
        app.chat.messages = list(messages)
        await app.paint_history(app.chat)
        side = app.btw.current
        side.messages = list(messages)
        app.btw.threads["scroll-test-side"] = side
        app.btw.paint()
        main_log, side_log = (app.query_one(selector) for selector in ("#history", "#btw-history"))
        main_button, side_button = (app.query_one(selector) for selector in ("#history-latest", "#btw-history-latest"))
        async with asyncio.timeout(3):
            while any(not log.max_scroll_y or not log.is_vertical_scroll_end for log in (main_log, side_log)):
                await pilot.pause(.025)
        # Let the initial history paints finish their deferred scroll-to-end callbacks.
        await pilot.pause()
        assert not main_button.display and not side_button.display

        main_size, side_size = main_log.size, side_log.size
        for log in (main_log, side_log):
            log.post_message(MouseScrollUp(log, 2, 2, 0, 0, 0, False, False, False))
        async with asyncio.timeout(3):
            while any(not button.display or button.region.height != 3 for button in (main_button, side_button)):
                await pilot.pause(.025)
        assert (main_log.size, side_log.size) == (main_size, side_size)
        for button in (main_button, side_button):
            outline = [line.text for line in button.render_lines(button.region.size.region)]
            assert outline == ["╭───╮", "│ ↓ │", "╰───╯"], outline

        # Being a single line above the bottom should also preserve the reading position.
        main_log.scroll_to(y=main_log.max_scroll_y - 1, animate=False, immediate=True)
        positions = main_log.scroll_y, side_log.scroll_y
        await app.record_message("Codex", "New main reply while scrolling")
        await app.backend_event({"method": "item/completed", "params": {
            "threadId": "scroll-test-side",
            "item": {"id": "new-side-reply", "type": "agentMessage", "text": "New side reply while scrolling"},
        }})
        await pilot.pause()
        assert (main_log.scroll_y, side_log.scroll_y) == positions
        assert main_button.display and side_button.display

        assert await pilot.click(main_button)
        assert main_log.is_vertical_scroll_end and not main_button.display
        assert side_log.scroll_y == positions[1] and side_button.display
        assert await pilot.click(side_button)
        assert side_log.is_vertical_scroll_end and not side_button.display
        previous_sizes = main_log.size.height, side_log.size.height
        app.chat.live["main-preview"] = "Live main reply\n\nMore preview"
        app.live_dirty = True
        side.live["side-preview"] = "Live side reply\n\nMore preview"
        app.btw.live_dirty = True
        app.render_live()
        async with asyncio.timeout(3):
            while (main_log.size.height, side_log.size.height) == previous_sizes:
                await pilot.pause(.025)
        assert main_log.is_vertical_scroll_end and side_log.is_vertical_scroll_end
        await app.record_message("Codex", "Follow the next live reply")
        async with asyncio.timeout(3):
            while not main_log.is_vertical_scroll_end or main_button.display:
                await pilot.pause(.025)
    print("PASS: both latest buttons, wheel events, narrow layout and scroll position during replies")


async def exercise(app, backend, rows):
    async with app.run_test(size=(118, 40)) as pilot:
        app.rows = list(rows.values())
        app.connected = True
        prompt = app.query_one("#prompt", TextArea)
        await app.open_thread("a").wait()
        a = app.chat
        prompt.load_text("first")
        a.attachments.append("a.png")
        await app.action_send_prompt().wait()
        prompt.load_text("unsent A")
        a.attachments.append("draft-a.png")
        await app.open_thread("b").wait()
        b = app.chat
        prompt.load_text("second")
        b.attachments.append("b.png")
        await app.action_send_prompt().wait()
        assert backend.active == {"a", "b"} and app.subscriptions == {"a", "b"}

        await app.backend_event({"method": "item/completed", "params": {
            "threadId": "a", "item": {"id": "a-output", "type": "agentMessage", "text": "answer A"},
        }})
        questions = [
            {"id": "choice", "question": "Choose", "options": [{"label": "One"}], "isOther": True},
            {"id": "text", "question": "Explain"},
        ]
        await app.backend_event({"id": 87, "method": "item/tool/requestUserInput", "params": {
            "threadId": "a", "turnId": "turn-a", "questions": questions,
        }})
        await pilot.pause()
        assert app.chat is b and not isinstance(app.screen, Questions) and not backend.sent
        assert a.messages == [("Codex", "answer A")] and not b.messages
        assert 87 in a.requests
        await app.open_thread("a").wait()
        await pilot.pause()
        assert app.chat is a and prompt.text == "unsent A" and a.attachments == ["draft-a.png"]
        response = await wait_for_dialog(app, "#choice-0-other")
        assert isinstance(app.screen, Questions)
        await pilot.click("#choice-0-other")
        app.screen.query_one("#answer-0", Input).value = "custom"
        await pilot.press("enter")
        app.screen.query_one("#answer-1", Input).value = "reason"
        await pilot.click("#question-back")
        await pilot.click("#choice-0-0")
        await pilot.press("enter")
        await pilot.press("enter")
        await asyncio.wait_for(response.wait(), 3)
        assert backend.sent == [{"id": 87, "result": {"answers": {
            "choice": {"answers": ["One"]}, "text": {"answers": ["reason"]},
        }}}]
        assert not a.requests
        await app.backend_event({"id": 88, "method": "item/tool/requestUserInput", "params": {
            "threadId": "a", "turnId": "turn-a", "questions": [questions[0]],
        }})
        response = await wait_for_dialog(app, "#choice-0-other")
        await pilot.click("#choice-0-other")
        app.screen.query_one("#answer-0", Input).value = "custom answer"
        await pilot.press("enter")
        await asyncio.wait_for(response.wait(), 3)
        assert backend.sent[-1] == {"id": 88, "result": {"answers": {"choice": {"answers": ["custom answer"]}}}}
        await app.backend_event({"id": 89, "method": "item/permissions/requestApproval", "params": {
            "threadId": "b", "turnId": "turn-b", "permissions": {"network": {"enabled": True}},
        }})
        await pilot.pause()
        assert 89 in b.requests and len(backend.sent) == 2
        await app.stop_turn(a).wait()
        assert backend.active == {"b"} and b.active_turn == "turn-b"
        await app.open_thread("b").wait()
        response = await wait_for_dialog(app, "#decline")
        assert isinstance(app.screen, Approval)
        await pilot.press("escape")
        await asyncio.wait_for(response.wait(), 3)
        assert 89 in b.requests and len(backend.sent) == 2
        await pilot.click("#pending-request")
        response = await wait_for_dialog(app, "#decline")
        await pilot.click("#decline")
        await asyncio.wait_for(response.wait(), 3)
        assert backend.sent[-1] == {"id": 89, "result": {"permissions": {}, "scope": "turn"}}
        await app.stop_turn(b).wait()
        assert not backend.active
        starts = [params for method, params in backend.requests if method == "turn/start"]
        assert [(p["threadId"], p["input"][1]["path"]) for p in starts] == [("a", "a.png"), ("b", "b.png")]

        backend.wait_for_history = asyncio.Event()
        selection = app.open_thread("a")
        await asyncio.wait_for(backend.history_started.wait(), 2)
        assert app.chat is a and prompt.text == "unsent A"
        assert len(app.query_one("#history").children) == 1
        backend.wait_for_history.set()
        await selection.wait()

        creation = app.create_project()
        async with asyncio.timeout(3):
            while True:
                name_input = next(iter(app.screen.query("#project-name").results(Input)), None)
                if isinstance(app.screen, ProjectDialog) and name_input and name_input.region:
                    break
                await pilot.pause(.01)
        name_input.value = "Example project"
        name_input.focus()
        await pilot.press("enter")
        await asyncio.wait_for(creation.wait(), 3)
        assert app.chat.project_id == "new-project-id" and app.chat.current["id"] is None
        prompt.load_text("new project chat")
        await app.action_send_prompt().wait()
        assert app.chat.current["projectId"] == "new-project-id"
        await app.stop_turn().wait()
        await pilot.pause()
    print("PASS: parallel send, draft isolation, background questions, targeted stop, project form")


def check_local_paths():
    remote = "https://example.test/%E6%96%87%E6%A1%A3"
    with TemporaryDirectory(prefix="tui-path-") as directory:
        path = (Path(directory) / "中文 子目录" / "报告.txt").as_posix()
        for suffix in ("", " $x^2$"):
            output = StringIO()
            Console(file=output, width=200).print(markdown(f"[报告](<{path}>) [网站]({remote}){suffix}"))
            assert path in output.getvalue()
            assert remote in output.getvalue()
        image_path = Path(directory) / "中文 图片.png"
        image_path.touch()
        encoded = image_path.as_uri().removeprefix("file:///")
        with patch("main.read_state", return_value={}):
            app = TestApp()
        app.transcript_widget("Codex", f"[图片]({encoded})")
        assert Path(app.chat.images[-1]).samefile(image_path)
    print("PASS: Unicode Markdown paths and image picker destinations")


async def run_plugins():
    catalog_size = 12801
    rows = [dict(id=f"fixture-{i:03d}@test", name=f"fixture-{i:03d}", installed=False, enabled=False,
                 interface={"displayName": f"文档插件 {i:05d}"}) for i in range(catalog_size)]
    target = rows[-1]

    class PluginBackend(TestBackend):
        async def request(self, method, params=None):
            if method in {"plugin/list", "plugin/installed"}:
                catalog = [row.copy() for row in rows if method == "plugin/list" or row["installed"]]
                return {"marketplaces": [{"name": "test", "path": None, "plugins": catalog}]}
            if method == "plugin/install":
                assert params == {"pluginName": target["name"], "remoteMarketplaceName": "test"}
                target.update(installed=True, enabled=True)
                return {"appsNeedingAuth": [{"id": "demo", "name": "连接文档", "installUrl": "https://example.test/connect"}]}
            if method == "config/value/write":
                assert params["keyPath"] == f'plugins."{target["id"]}".enabled'
                target["enabled"] = params["value"]
                return {}
            if method == "plugin/uninstall":
                assert params == {"pluginId": target["id"]}
                target.update(installed=False, enabled=False)
                return {}
            if method == "plugin/read":
                return {"plugin": {"description": "详情来自后端", "apps": []}}
            return await super().request(method, params)

    async def wait_for(pilot, condition):
        async with asyncio.timeout(4):
            while not condition():
                await pilot.pause(.025)

    def approval_ready(app):
        return isinstance(app.screen, Approval) and any(button.region.width for button in app.screen.query("#accept"))

    with patch("main.read_state", return_value={}), patch("plugins.webbrowser.open") as open_url:
        app = TestApp()
        app.backend = PluginBackend(app, {})
        async with app.run_test(size=(63, 33)) as pilot:
            app.run_slash_command("/plugins")
            await wait_for(pilot, lambda: isinstance(app.screen, Plugins) and
                           any(button.region.width and not button.disabled for button in app.screen.query("#plugins-browse")))
            dialog = app.screen
            options = dialog.query_one("#plugins-options", OptionList)
            assert not options.option_count
            await pilot.click("#plugins-browse")
            await wait_for(pilot, lambda: options.option_count == PAGE_SIZE)
            await pilot.click("#plugins-next")
            assert dialog.page == 1 and options.option_count == PAGE_SIZE
            search = dialog.query_one("#plugins-search", Input)
            search.value = f"文档 {catalog_size - 1:05d}"
            await wait_for(pilot, lambda: options.option_count == 1)
            options.focus()
            await pilot.press("enter")
            await wait_for(pilot, lambda: dialog.detail_open and dialog.detail.get("description"))
            assert not dialog.query_one("#plugins-browser").display
            await pilot.press("escape")
            assert dialog.query_one("#plugins-browser").display
            await pilot.resize_terminal(110, 36)
            await wait_for(pilot, lambda: not dialog.narrow and dialog.query_one("#plugins-detail").display)
            await pilot.click("#plugins-change")
            await wait_for(pilot, lambda: approval_ready(app))
            assert await pilot.click("#accept")
            await wait_for(pilot, lambda: not dialog.busy and dialog.selected.installed)
            await pilot.click("#plugins-auth")
            await wait_for(pilot, lambda: isinstance(app.screen, Picker) and
                           any(listing.has_focus for listing in app.screen.query(OptionList)))
            await pilot.press("enter")
            await wait_for(pilot, lambda: not dialog.busy)
            open_url.assert_called_once_with("https://example.test/connect")
            await pilot.click("#plugins-change")
            await wait_for(pilot, lambda: not dialog.busy and not dialog.selected.enabled)
            await pilot.click("#plugins-remove")
            await wait_for(pilot, lambda: approval_ready(app))
            assert await pilot.click("#accept")
            await wait_for(pilot, lambda: not dialog.busy and not dialog.selected.installed)
            await pilot.press("escape")
            assert not isinstance(app.screen, Plugins)
    print("PASS: plugins search, pagination, narrow detail, install, authorization, toggle and uninstall")


async def run_skills():
    repo_skill = dict(name="duplicate", scope="repo", path="C:/fixture/.agents/skills/duplicate/SKILL.md",
                      description="项目专用", enabled=True)
    user_skill = dict(name="duplicate", scope="user", path="C:/fixture/home/skills/duplicate/SKILL.md",
                      description="个人可用", enabled=True)
    plugin_skill = dict(name="bundled", scope="user", path="C:/fixture/plugin/SKILL.md",
                        description="随插件提供", enabled=True, pluginId="fixture@test")
    rows = [repo_skill, user_skill, plugin_skill]

    class SkillBackend(TestBackend):
        fail_next_list = False
        fail_next_write = False

        async def request(self, method, params=None):
            if method == "skills/list":
                assert params["cwds"] == [str(Path.cwd())]
                if self.fail_next_list:
                    self.fail_next_list = False
                    assert params["forceReload"]
                    raise CodexError("fixture list failed")
                return {"data": [{"skills": [row.copy() for row in rows], "errors": []}]}
            if method == "skills/config/write":
                assert params["path"] == user_skill["path"]
                if self.fail_next_write:
                    self.fail_next_write = False
                    raise CodexError("fixture write failed")
                user_skill["enabled"] = params["enabled"]
                return {"effectiveEnabled": user_skill["enabled"]}
            return await super().request(method, params)

    with patch("main.read_state", return_value={}):
        app = TestApp()
        app.backend = SkillBackend(app, {})
        async with app.run_test(size=(65, 34)) as pilot:
            app.run_slash_command("/skills")
            await pilot.pause()
            dialog = app.screen
            assert isinstance(dialog, Skills) and not dialog.busy
            browser = dialog.query_one("#skills-browser")
            options = dialog.query_one("#skills-options", OptionList)
            search = dialog.query_one("#skills-search", Input)
            search.value = "duplicate 个人"
            await pilot.pause()
            assert options.option_count == 1
            await pilot.press("enter", "enter")
            assert dialog.selected_path == user_skill["path"] and not browser.display
            app.backend.fail_next_write = True
            await pilot.click("#skills-toggle")
            await pilot.pause()
            assert user_skill["enabled"] and "fixture write failed" in str(dialog.query_one("#skills-status").content)
            dialog.query_one("#skills-toggle", Button).press()
            await pilot.pause()
            assert not dialog.catalog[user_skill["path"]]["enabled"] and repo_skill["enabled"]
            await pilot.press("escape")
            assert browser.display and app.screen is dialog

            await pilot.resize_terminal(110, 36)
            search.value = "随插件"
            await pilot.pause()
            options.focus()
            await pilot.press("enter")
            assert browser.display and dialog.query_one("#skills-detail").display
            assert not dialog.query_one("#skills-toggle").display
            app.backend.fail_next_list = True
            await pilot.click("#skills-refresh")
            await pilot.pause()
            assert len(dialog.catalog) == 3 and "fixture list failed" in str(dialog.query_one("#skills-status").content)
            dialog.query_one("#skills-refresh", Button).press()
            await pilot.pause()
            assert "fixture list failed" not in str(dialog.query_one("#skills-status").content)
            await pilot.press("escape")
            assert app.screen is not dialog
    print("PASS: skills search, narrow back, exact-path toggle, plugin ownership and failure recovery")


async def run_rename():
    rows = {tid: {"id": tid, "name": tid, "cwd": str(Path.cwd()), "updatedAt": 1} for tid in ("a", "b")}
    saving = asyncio.Event()
    release = asyncio.Event()

    class RenameBackend(TestBackend):
        async def request(self, method, params=None):
            if method != "thread/name/set":
                return await super().request(method, params)
            tid, name = params["threadId"], params["name"]
            assert tid == "a"
            if name == "被拒绝的标题":
                raise CodexError("fixture rejected")
            if name == "切换中保存":
                saving.set()
                await release.wait()
            rows[tid]["name"] = name
            return {}

    with patch("main.read_state", return_value={}):
        app = TestApp()
        app.backend = RenameBackend(app, rows)
        async with app.run_test(size=(120, 36)) as pilot:
            app.rows = [dict(row) for row in rows.values()]
            app.connected = True
            await app.open_thread("a").wait()
            prompt = app.query_one("#prompt", TextArea)
            prompt.load_text("/rename 被拒绝的标题")
            await app.action_send_prompt().wait()
            await app.workers.wait_for_complete()
            assert prompt.text == "/rename 被拒绝的标题" and rows["a"]["name"] == "a"

            prompt.load_text("/rename")
            await app.action_send_prompt().wait()
            await pilot.pause()
            assert isinstance(app.screen, RenameDialog)
            assert app.screen.query_one("#rename-title", Input).value == "a"
            await pilot.press("escape")
            assert rows["a"]["name"] == "a" and not isinstance(app.screen, RenameDialog)

            app.run_slash_command("/rename")
            await pilot.pause()
            title = app.screen.query_one("#rename-title", Input)
            title.value = "被拒绝的标题"
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            assert isinstance(app.screen, RenameDialog) and title.value == "被拒绝的标题"
            title.value = "中文标题"
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert not isinstance(app.screen, RenameDialog)
            assert str(app.query_one("#thread-title").content) == "中文标题"
            assert next(row["name"] for row in app.rows if row["id"] == "a") == "中文标题"

            prompt.load_text("/rename 切换中保存")
            await app.action_send_prompt().wait()
            await saving.wait()
            await app.open_thread("b").wait()
            prompt.load_text("另一条聊天的草稿")
            release.set()
            await app.workers.wait_for_complete()
            assert rows["a"]["name"] == "切换中保存" and rows["b"]["name"] == "b"
            assert prompt.text == "另一条聊天的草稿"
            await app.open_thread("a").wait()
            assert str(app.query_one("#thread-title").content) == "切换中保存" and not prompt.text
            assert not any(method == "turn/start" for method, _ in app.backend.requests)
    print("PASS: rename modal, cancellation, failure retention and target isolation")


async def run_panel_widths():
    with TemporaryDirectory() as folder, patch("main.STATE_PATH", Path(folder) / "ui.json"):
        app = TestApp()
        async with app.run_test(size=(150, 45)) as pilot:
            app.set_btw_visible(True)
            await pilot.pause()
            left, right = (app.query_one(key) for key in ("#sidebar", "#btw-panel"))
            for key, delta, widths in (("#sidebar-divider", 13, (48, 45)),
                                       ("#btw-panel-divider", 10, (48, 35))):
                divider = app.query_one(key)
                x, y = divider.region.offset
                await pilot.mouse_down(divider, offset=(0, 2))
                await pilot.hover(offset=(x + delta, y + 2))
                assert (left.region.width, right.region.width) == widths
                await pilot.mouse_up(offset=(x + delta, y + 2))
            app.action_sidebar()
            app.set_btw_visible(False)
            assert not any(app.query_one(key).display for key in ("#sidebar-divider", "#btw-panel-divider"))
            app.action_search()
            app.set_btw_visible(True)
            await pilot.resize_terminal(65, 40)
            await pilot.pause()
            actions = app.query_one("#sidebar-project-actions")
            create = app.query_one("#new-project", Button)
            assert actions.has_class("stacked") and create.region.width == actions.content_size.width
            await pilot.resize_terminal(80, 40)
            await pilot.pause()
            narrow = (left.region.width, app.query_one("#main").region.width, right.region.width)
            assert narrow[0] < 48 and narrow[2] < 35 and narrow[1] >= 16, narrow
            await pilot.resize_terminal(150, 45)
            await pilot.pause()
            assert (left.region.width, right.region.width) == (48, 35)
            assert not actions.has_class("stacked")
        reopened = TestApp()
        async with reopened.run_test(size=(150, 45)) as pilot:
            reopened.set_btw_visible(True)
            await pilot.pause()
            assert reopened.query_one("#sidebar").region.width == 48
            assert reopened.query_one("#btw-panel").region.width == 35
    print("PASS: independent divider drags, collapse, narrow layout and restart")


async def run_copy_selection():
    with patch("main.read_state", return_value={}), patch("main.copy_clipboard") as clipboard:
        app = TestApp()
        async with app.run_test(size=(120, 36)) as pilot:
            cases = (
                ("    中文  标题    \r\n \t\r\n\t正文 \n", "    中文  标题\r\n\r\n\t正文\n"),
                ("  缩进\t中间\t", "  缩进\t中间"),
            )
            for selected, expected in cases:
                with patch.object(app.screen, "get_selected_text", return_value=selected):
                    await pilot.press("ctrl+c")
                    await app.workers.wait_for_complete()
                clipboard.assert_awaited_once_with(expected)
                clipboard.reset_mock()
    print("PASS: clipboard strips trailing horizontal whitespace and preserves line breaks and indentation")


async def run_long_paste():
    from threading import Event
    from unittest.mock import Mock

    from textual.drivers import win32
    from textual.events import Paste
    from terminal_input import UnicodeEventMonitor

    body = "中" * 1017 + "🙂\n" + "中文及符号 <>&\n" * 8_000 + "末尾🙂"
    wire = ("\x1b[200~" + body + "\x1b[201~").encode("utf-16-le")
    offset = 0
    finished = Event()
    events = []

    def read_input(console, records, limit, count):
        nonlocal offset
        chunk = wire[offset:offset + limit * 2]
        for index in range(0, len(chunk), 2):
            record = records._obj[index // 2]
            record.EventType = 1
            record.Event.KeyEvent.bKeyDown = True
            record.Event.KeyEvent.uChar.UnicodeChar = chr(int.from_bytes(chunk[index:index + 2], "little"))
        count._obj.value = len(chunk) // 2
        offset += len(chunk)
        if offset == len(wire):
            finished.set()
        return True

    # The high surrogate is exactly the last UTF-16 code unit in the first read.
    app_log = Mock()
    monitor = UnicodeEventMonitor(asyncio.get_running_loop(), app_log, finished, events.append)
    with patch.object(win32, "GetStdHandle", return_value=1), patch.object(win32, "wait_for_handles", return_value=0), \
            patch.object(win32.KERNEL32, "ReadConsoleInputW", side_effect=read_input):
        monitor.run()
    app_log.log.error.assert_not_called()
    assert [event.text for event in events if isinstance(event, Paste)] == [body]

    with patch("main.read_state", return_value={}), patch("main.read_clipboard", return_value=(None, body)), \
            patch("composer.read_clipboard", return_value=(None, body)) as side_clipboard:
        app = TestApp()
        async with app.run_test(size=(120, 40)) as pilot:
            app.chat.current = {"id": "test-thread"}
            app.btw.parent_id = "test-thread"
            app.set_btw_visible(True)
            with patch.object(app, "save_draft"), patch.object(app, "action_send_prompt") as send, \
                    patch.object(app.btw.prompt, "submit_message") as send_btw:
                for prompt in (app.query_one("#prompt"), app.btw.prompt):
                    prompt.focus()
                    await pilot.pause()
                    await app.on_event(Paste(body))
                    await pilot.pause()
                    assert prompt.text == body
                    prompt.clear()
                app.query_one("#prompt").focus()
                await pilot.press("ctrl+v")
                await app.workers.wait_for_complete()
                assert app.query_one("#prompt").text == body
                app.query_one("#prompt").clear()
                await pilot.click("#paste-image")
                await app.workers.wait_for_complete()
                assert app.query_one("#prompt").text == body
                app.btw.prompt.focus()
                await pilot.press("alt+ctrl+v")
                await app.workers.wait_for_complete()
                side_clipboard.assert_awaited_once_with(allow_text=True, allow_image=False)
                assert app.btw.prompt.text == body
                send.assert_not_called()
                send_btw.assert_not_called()
    print("PASS: long Unicode paste across console reads, both composers, and Windows clipboard shortcut")


async def run_long_user_messages():
    panels = (
        ("#history", "中文开头保留\n" + "完整一行\n" * 3_000 + "全文末尾保留"),
        ("#btw-history", "支线开头保留" + "中文自动换行" * 100 + "支线末尾保留"),
    )
    with patch("main.read_state", return_value={}), patch("main.copy_clipboard") as clipboard:
        app = TestApp()
        async with app.run_test(size=(120, 40)) as pilot:
            app.set_btw_visible(True)
            for selector, body in panels:
                log = app.query_one(selector)
                item = {"type": "userMessage", "content": [{"type": "text", "text": body}]}
                await log.mount(app.transcript_widget(*app.item_text(item)))
                await pilot.pause()
                row = log.children[-1]
                assert row.render().plain.splitlines()[1].startswith(body[:6])
                assert len(row.render().plain.splitlines()) == 6
                assert "展开全文" in row.render().plain
                await pilot.click(row, offset=(2, 2))
                assert row.render().plain.partition("\n")[2] == body

                # Use the normal App event path so mouse-up may also generate a Click.
                x, y = row.region.offset
                for event, dx, button in ((MouseDown, 2, 1), (MouseMove, 10, 0), (MouseUp, 10, 1)):
                    await app.on_event(event(app, x + dx, y + 2, 0, 0, button, False, False, False))
                    await pilot.pause()
                assert row.expanded
                await pilot.press("ctrl+c")
                await app.workers.wait_for_complete()
                clipboard.assert_awaited_once_with(body[:5])
                clipboard.reset_mock()

                # Collapse while the message's first lines are above the viewport.
                await log.mount(*(app.transcript_widget("Codex", f"后续回复 {index}") for index in range(16)))
                log.scroll_to(y=12, animate=False, immediate=True)
                await pilot.pause()
                visible_y = max(log.content_region.y - row.region.y, 1)
                assert row.region.y < log.content_region.y
                await pilot.click(row, offset=(2, visible_y))
                assert not row.expanded and "展开全文" in row.render().plain
                assert row.region.y >= log.content_region.y

            log = app.query_one("#history")
            await log.mount(app.transcript_widget("你", "短消息\n" * 7 + "第八行"),
                            app.transcript_widget("Codex", "普通回复\n\n" * 12))
            await pilot.pause()
            short, reply = list(log.children)[-2:]
            assert "展开全文" not in short.render().plain and "第八行" in short.render().plain
            assert "展开全文" not in reply.render().plain
    print("PASS: long user messages fold in main and BTW, retain all text, and preserve drag-to-copy")


async def run_project_sections():
    empty = {"id": "empty", "name": "空分区", "itemKeys": []}
    desktop = {"id": "desktop", "name": "桌面分区", "itemKeys": ["codex:project:existing"]}
    sections = [empty, desktop]
    preferences = ({}, {}, {}, sections, {})
    projects = {"existing": {"id": "existing", "name": "已有项目", "roots": [{"path": str(Path.cwd())}]}}

    class ProjectBackend(TestBackend):
        async def request(self, method, params=None):
            if method == "project/create":
                assert "sectionId" not in params
                projects["created"] = {"id": "created", **params}
                return {"project": projects["created"]}
            if method == "project/list":
                return {"data": list(projects.values())}
            return await super().request(method, params)

    def locate(app, project_id):
        tree = app.query_one("#tree", Tree)
        return next(node for group in tree.root.children for node in group.children
                    if (node.data or {}).get("key") == project_id)

    async def mounted(pilot, app, selector):
        async with asyncio.timeout(3):
            while not (widget := next(iter(app.screen.query(selector)), None)) or not widget.region:
                await pilot.pause(.02)
            return widget

    async def select_move(pilot, app, project_id):
        app.query_one("#tree", Tree).move_cursor(locate(app, project_id))
        await pilot.pause()
        button = app.query_one("#move-project", Button)
        assert not button.disabled
        async with asyncio.timeout(2):
            while button.has_class("-active"):
                await pilot.pause(.02)
        assert await pilot.click("#move-project")
        return await mounted(pilot, app, "#picker-options")

    with TemporaryDirectory() as directory, patch("main.STATE_PATH", Path(directory) / ".ui-state.json") as path, \
            patch("main.desktop_preferences", return_value=preferences):
        app = TestApp()
        app.backend = ProjectBackend(app, {})
        async with app.run_test(size=(120, 36)) as pilot:
            app.connected = True
            await app.load_threads(refresh_projects=True).wait()
            assert locate(app, "existing").parent.data["section"] == "desktop"
            create = app.create_project()
            name = await mounted(pilot, app, "#project-name")
            name.value = "新项目"
            app.screen.query_one("#project-section", Select).value = "empty"
            name.focus()
            await pilot.press("enter")
            await create.wait()
            await app.workers.wait_for_complete()
            assert locate(app, "created").parent.data["section"] == "empty"

            options = await select_move(pilot, app, "existing")
            options.highlighted = 1
            with patch("main.write_state", side_effect=OSError("fixture state write failed")):
                await pilot.press("enter")
                await app.workers.wait_for_complete()
            assert locate(app, "existing").parent.data["section"] == "desktop"
            assert "fixture state write failed" in str(app.query_one("#status").content)

            options = await select_move(pilot, app, "existing")
            options.highlighted = 1
            await pilot.press("enter")
            await app.workers.wait_for_complete()
            assert locate(app, "existing").parent.data["section"] == "empty"
            assert path.is_file()

        reopened = TestApp()
        reopened.backend = ProjectBackend(reopened, {})
        async with reopened.run_test(size=(120, 36)) as pilot:
            reopened.connected = True
            await reopened.load_threads(refresh_projects=True).wait()
            assert locate(reopened, "created").parent.data["section"] == "empty"
            assert locate(reopened, "existing").parent.data["section"] == "empty"
            options = await select_move(pilot, reopened, "existing")
            options.highlighted = 0
            await pilot.press("enter")
            await reopened.workers.wait_for_complete()
            assert locate(reopened, "existing").parent.data["section"] == "projects"
            reopened.sidebar_preferences = ({}, {}, {}, [desktop], {})
            reopened.draw_tree()
            assert locate(reopened, "created").parent.data["section"] == "projects"
    print("PASS: project assignment, empty section, existing move, failed save, restart and deleted section")


async def run_draft_recovery():
    folder = draft_store.PATH.parent
    rows = {"a": {"id": "a", "name": "已有聊天", "cwd": str(folder), "updatedAt": 1}}
    attachment = folder / "练习.txt"
    attachment.write_text("fixture", encoding="utf-8")

    class RecoveryBackend(TestBackend):
        reject = False

        async def request(self, method, params=None):
            if method == "turn/start" and self.reject:
                raise ConnectionInterrupted("fixture disconnect")
            return await super().request(method, params)

    def client():
        app = TestApp()
        app.connected = True
        app.backend = RecoveryBackend(app, rows)
        return app

    first = client()
    async with first.run_test() as pilot:
        await first.open_thread("a").wait()
        prompt = first.query_one("#prompt", TextArea)
        prompt.load_text("历史聊天的草稿")
        await pilot.pause(.65)
        assert draft_store.read()["drafts"]['["thread", "a"]']["text"] == prompt.text
        await first.new_draft(str(folder), "project-a")
        prompt.load_text("新项目里的草稿")
        first.chat.attachments.append(str(attachment))
        assert first.save_draft(first.chat)
        await first.new_draft(str(folder), "project-b")
        assert not prompt.text and not first.chat.attachments
        await first.new_draft(str(folder), "project-a")
        assert prompt.text == "新项目里的草稿"
        prompt.load_text("退出前刚补的一句")
        with patch("main.STATE_PATH", folder / "ui.json"):
            await first.action_close_client()
    attachment.unlink()
    second = client()
    async with second.run_test() as pilot:
        await second.restore_last_chat()
        prompt = second.query_one("#prompt", TextArea)
        assert second.chat.project_id == "project-a" and prompt.text == "退出前刚补的一句"
        assert "文件缺失" in str(second.query_one("#attachments").content)
        await second.action_send_prompt().wait()
        assert not any(method == "thread/start" for method, _ in second.backend.requests)
        attachment.write_text("fixture", encoding="utf-8")
        second.backend.reject = True
        await second.action_send_prompt().wait()
        assert prompt.text == "退出前刚补的一句"
        state = draft_store.read()
        assert state["last"] == ["thread", "project-thread"]
        assert len(state["drafts"]) == 2
    third = client()
    async with third.run_test() as pilot:
        await third.restore_last_chat()
        prompt = third.query_one("#prompt", TextArea)
        assert prompt.text == "退出前刚补的一句" and third.chat.attachments == [str(attachment)]
        assert not any(method == "turn/start" for method, _ in third.backend.requests)
        await third.action_send_prompt().wait()
        assert not prompt.text and not third.chat.attachments and len(draft_store.read()["drafts"]) == 1
        await third.open_thread("a").wait()
        assert prompt.text == "历史聊天的草稿"
    print("PASS: draft autosave, restart, project isolation, missing files, uncertain and confirmed sends")


if __name__ == "__main__":
    launcher = Path(__file__).with_name("main.py")
    result = subprocess.run(
        [sys.executable, str(launcher), "--help"],
        capture_output=True, text=True, check=True, timeout=10,
    )
    assert "Codex Light TUI" in result.stdout and "--handoff-ready" in result.stdout
    check_local_paths()
    for case in (run, run_commands, run_model_and_status, run_btw_resume, run_jump_latest,
                 run_plugins, run_skills, run_rename, run_copy_selection, run_long_user_messages,
                 run_project_sections, run_draft_recovery, run_panel_widths, run_long_paste, run_mcp):
        with TemporaryDirectory(prefix="tui-test-") as isolated, \
                patch("btw_state.INDEX_PATH", Path(isolated) / "btw.json"), \
                patch("draft_store.PATH", Path(isolated) / "draft.json"):
            asyncio.run(asyncio.wait_for(case(), 20))
