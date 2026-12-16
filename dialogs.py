from pathlib import Path

from rich.text import Text
from textual import on, work
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Label, OptionList, Select, Static

from backend import CodexError


class CancellableDialog(ModalScreen):
    BINDINGS = [("escape", "dismiss", "返回")]

    @on(Button.Pressed, "#cancel-dialog")
    def cancel_dialog(self, event):
        event.stop()
        self.dismiss()


class Settings(CancellableDialog):
    def __init__(self, permission):
        super().__init__()
        self.permission = permission

    def compose(self):
        with Vertical(classes="dialog"):
            yield Label("设置 · 会话权限")
            yield Select(
                [("沿用 Codex 设置", ""), ("只读 · 按需审批", "readOnly"),
                 ("工作区写入 · 按需审批", "workspaceWrite")],
                value=self.permission, allow_blank=False, id="permission",
            )
            with Horizontal(classes="dialog-buttons"):
                yield Button("取消", id="cancel-dialog")
                yield Button("应用", variant="primary", id="apply")

    @on(Button.Pressed, "#apply")
    def apply(self):
        self.dismiss(self.query_one("#permission", Select).value)


class Picker(CancellableDialog):
    def __init__(self, title, choices, selected):
        super().__init__()
        self.caption = title
        self.choices = choices
        self.selected = selected

    def compose(self):
        with Vertical(classes="dialog"):
            yield Label(self.caption)
            yield OptionList(*(Text(label) for label, _ in self.choices), id="picker-options")
            yield Button("取消", id="cancel-dialog")

    def on_mount(self):
        options = self.query_one(OptionList)
        options.highlighted = next((i for i, (_, value) in enumerate(self.choices) if value == self.selected), 0)
        options.focus()

    @on(OptionList.OptionSelected)
    def choose(self, event):
        self.dismiss(self.choices[event.option_index][1])


class StatusDialog(CancellableDialog):
    def __init__(self, detail):
        super().__init__()
        self.detail = detail

    def compose(self):
        with Vertical(classes="dialog"):
            yield Label("状态 · 当前主聊天")
            with VerticalScroll(classes="dialog-body"):
                yield Static(Text(self.detail), id="status-details")
            with Horizontal(classes="dialog-buttons"):
                yield Button("关闭", id="cancel-dialog", variant="primary")

    def update_detail(self, detail):
        self.query_one("#status-details", Static).update(Text(detail))


class McpDialog(CancellableDialog):
    RUNTIME = {"notStarted": "未启动", "starting": "启动中", "connected": "已连接",
               "authenticationRequired": "需要授权", "failed": "连接失败",
               "cancelled": "已取消", "disabled": "已停用"}
    AUTH = {"unknown": "未知", "unsupported": "不支持授权", "notLoggedIn": "未登录",
            "bearerToken": "Bearer Token", "oAuth": "OAuth"}

    def __init__(self, backend, thread_id):
        super().__init__()
        self.backend = backend
        self.thread_id = thread_id
        self.cursor = None

    def compose(self):
        with Vertical(classes="dialog"):
            yield Label("MCP · 服务器")
            yield Label("正在读取…", id="mcp-status", markup=False)
            with VerticalScroll(classes="dialog-body"):
                yield Static("", id="mcp-details", markup=False)
            with Horizontal(classes="dialog-buttons"):
                yield Button("下一页", id="mcp-next", disabled=True)
                yield Button("关闭", id="cancel-dialog", variant="primary")

    def on_mount(self):
        self.load_page()

    @on(Button.Pressed, "#mcp-next")
    def next_page(self, event):
        event.stop()
        self.load_page()

    async def fetch_page(self, params):
        try:
            return await self.backend.request("mcpServerStatus/list", params)
        except CodexError as error:
            if not self.thread_id or self.cursor or not str(error).startswith("thread not found:"):
                raise
            # History can be visible even when the thread has no active runtime.
            params = {key: value for key, value in params.items() if key != "threadId"}
            page = await self.backend.request("mcpServerStatus/list", params)
            self.thread_id = None
            return page

    @work(exclusive=True)
    async def load_page(self):
        notice = self.query_one("#mcp-status", Label)
        button = self.query_one("#mcp-next", Button)
        button.disabled = True
        notice.update("正在读取…")
        params = {"limit": 10, "detail": "toolsAndAuthOnly"}
        if self.thread_id:
            params["threadId"] = self.thread_id
        if self.cursor:
            params["cursor"] = self.cursor
        try:
            if not self.app.connected:
                raise CodexError("未连接")
            page = await self.fetch_page(params)
        except (CodexError, OSError, TimeoutError):
            notice.update("无法读取 MCP 状态，请检查后端连接。")
            button.label = "重试"
            button.disabled = False
            return
        rows = page["data"]
        detail = Text()
        for row in rows:
            if detail:
                detail.append("\n\n")
            detail.append(row["name"], style="bold")
            runtime = row.get("runtimeStatus")
            auth = row.get("authStatus")
            detail.append(f"\n运行 · {self.RUNTIME.get(runtime, runtime or '暂无数据')}  "
                          f"授权 · {self.AUTH.get(auth, auth or '未知')}")
            tools = row.get("tools") or {}
            if row.get("toolsError"):
                detail.append("\n工具 · 读取失败")
            else:
                detail.append(f"\n工具 · {len(tools)} 项")
                for name in sorted(tools):
                    detail.append(f"\n  {name}")
        self.query_one("#mcp-details", Static).update(detail)
        self.query_one(VerticalScroll).scroll_home(animate=False)
        scope = "当前聊天" if self.thread_id else "全局配置"
        count = f"本页 {len(rows)} 个服务器" if rows else "暂无 MCP 服务器"
        notice.update(f"{scope} · {count}")
        next_cursor = page.get("nextCursor")
        self.cursor = next_cursor if next_cursor != self.cursor else None
        button.label = "下一页"
        button.disabled = not self.cursor


class PathDialog(CancellableDialog):
    def __init__(self, root, images, mode):
        super().__init__()
        self.root = Path(root)
        self.images = images
        self.mode = mode

    def compose(self):
        with Vertical(classes="dialog"):
            yield Label({"attach": "添加文件或图片", "image": "打开本地图片", "project": "新聊天的项目目录"}[self.mode])
            yield Input(placeholder="粘贴路径", id="path", value=str(self.root) if self.mode == "project" else "")
            if self.mode == "image" and self.images:
                yield Select([(Path(path).name, path) for path in self.images], prompt="从聊天中选择图片", id="images")
            yield Label("", id="path-error")
            with Horizontal(classes="dialog-buttons"):
                yield Button("取消", id="cancel-dialog")
                yield Button("确定", variant="primary", id="confirm")

    @on(Select.Changed, "#images")
    def choose_image(self, event):
        if isinstance(event.value, str):
            self.query_one("#path", Input).value = event.value

    @on(Button.Pressed, "#confirm")
    @on(Input.Submitted, "#path")
    def confirm(self):
        raw = self.query_one("#path", Input).value.strip().strip('"')
        try:
            if not raw:
                raise ValueError
            path = (self.root / Path(raw).expanduser()).resolve(strict=True)
            if self.mode == "project" and not path.is_dir():
                raise ValueError
            if self.mode != "project" and not path.is_file():
                raise ValueError
            if self.mode == "image" and path.suffix.lower() not in {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}:
                raise ValueError
        except (OSError, ValueError, RuntimeError):
            self.query_one("#path-error", Label).update("请输入有效的本地路径。")
            return
        self.dismiss(str(path))


class RenameDialog(CancellableDialog):
    def __init__(self, title, save_title):
        super().__init__()
        self.original_title = title
        self.save_title = save_title
        self.saving = False

    def compose(self):
        with Vertical(classes="dialog"):
            yield Label("重命名对话")
            yield Input(self.original_title, placeholder="新标题", id="rename-title")
            yield Label("", id="rename-error")
            with Horizontal(classes="dialog-buttons"):
                yield Button("取消", id="cancel-dialog")
                yield Button("保存", id="rename-save", variant="primary")

    async def action_dismiss(self, result=None):
        if not self.saving:
            await super().action_dismiss(result)

    @on(Input.Submitted, "#rename-title")
    @on(Button.Pressed, "#rename-save")
    @work
    async def save(self):
        if self.saving or not self.is_attached:
            return
        title = self.query_one("#rename-title", Input)
        error = self.query_one("#rename-error", Label)
        name = title.value.strip()
        if not name:
            error.update("请输入新标题。")
            title.focus()
            return
        self.saving = True
        save = self.query_one("#rename-save", Button)
        cancel = self.query_one("#cancel-dialog", Button)
        title.disabled = save.disabled = cancel.disabled = True
        error.update("正在保存…")
        try:
            await self.save_title(name)
        except (CodexError, OSError) as failure:
            error.update(Text(f"改名失败 · {failure}"))
        else:
            self.dismiss()
        finally:
            self.saving = False
            if self.is_attached:
                title.disabled = save.disabled = cancel.disabled = False
                title.focus()


class Approval(ModalScreen):
    BINDINGS = [("escape", "leave", "返回")]

    def __init__(self, title, detail, can_accept, *, defer=False):
        super().__init__()
        self.title_text = title
        self.detail = detail
        self.can_accept = can_accept
        self.defer = defer

    def compose(self):
        with Vertical(classes="dialog"):
            yield Label(self.title_text)
            with VerticalScroll(classes="dialog-body"):
                yield Static(Text(self.detail))
            with Horizontal(classes="dialog-buttons"):
                if self.defer:
                    yield Button("稍后", id="defer")
                yield Button("拒绝", id="decline")
                yield Button("允许本次", variant="warning", id="accept", disabled=not self.can_accept)

    @on(Button.Pressed)
    def decide(self, event):
        self.dismiss(event.button.id)

    def action_leave(self):
        self.dismiss("defer" if self.defer else "decline")


class ProjectDialog(CancellableDialog):
    def __init__(self, directory, sections=()):
        super().__init__()
        self.directory = str(directory)
        self.sections = sections

    def compose(self):
        with Vertical(classes="dialog"):
            yield Label("新建本地 Codex 项目")
            yield Input(placeholder="项目名称", id="project-name")
            yield Input(placeholder="现有目录路径", id="project-path", value=self.directory)
            if self.sections:
                yield Select([("放入「项目」", ""), *self.sections], value="", allow_blank=False,
                             id="project-section")
            yield Label("", id="path-error")
            with Horizontal(classes="dialog-buttons"):
                yield Button("取消", id="cancel-dialog")
                yield Button("创建", id="create-project", variant="primary")

    @on(Input.Submitted)
    @on(Button.Pressed, "#create-project")
    def submit(self):
        name = self.query_one("#project-name", Input).value.strip()
        directory = self.query_one("#project-path", Input).value.strip().strip('"')
        try:
            if not name or not directory:
                raise ValueError
            path = Path(directory).expanduser().resolve(strict=True)
            if not path.is_dir():
                raise ValueError
        except (OSError, ValueError, RuntimeError):
            self.query_one("#path-error", Label).update("请输入项目名称和有效的本地目录。")
            return
        section = self.query_one("#project-section", Select).value if self.sections else ""
        self.dismiss((name, str(path), section))


class Questions(CancellableDialog):
    def __init__(self, questions):
        super().__init__()
        self.questions = questions
        self.step = 0
        self.selected = {}

    def compose(self):
        with Vertical(classes="dialog"):
            yield Label("", id="question-progress")
            with VerticalScroll(classes="dialog-body"):
                for index, question in enumerate(self.questions):
                    with Vertical(id=f"question-{index}", classes="question-page"):
                        yield Static(Text(question["question"]))
                        options = question.get("options") or []
                        for number, option in enumerate(options):
                            detail = option.get("description") or ""
                            yield Button(Text(option["label"] + (f" ? {detail}" if detail else "")),
                                         id=f"choice-{index}-{number}", classes="answer-choice")
                        if options and question.get("isOther"):
                            yield Button("其他", id=f"choice-{index}-other", classes="answer-choice")
                        if not options or question.get("isOther"):
                            yield Input(placeholder="输入你的回答", id=f"answer-{index}",
                                        password=bool(question.get("isSecret")))
            yield Label("", id="question-error")
            with Horizontal(classes="dialog-buttons"):
                yield Button("稍后", id="cancel-dialog")
                yield Button("上一步", id="question-back")
                yield Button("下一步", id="question-next", variant="primary")

    def on_mount(self):
        self.render_step()

    def render_step(self):
        self.query_one("#question-progress", Label).update(f"Codex 提问 · {self.step + 1}/{len(self.questions)}")
        self.query_one("#question-back", Button).disabled = self.step == 0
        next_button = self.query_one("#question-next", Button)
        next_button.label = "提交" if self.step + 1 == len(self.questions) else "下一步"
        self.query_one("#question-error", Label).update("")
        for index, question in enumerate(self.questions):
            self.query_one(f"#question-{index}").display = index == self.step
            answer = next(self.query(f"#answer-{index}").results(Input), None)
            if answer:
                answer.display = not question.get("options") or self.selected.get(index) == "other"
        choices = self.query_one(f"#question-{self.step}").query(Button)
        answer = next(self.query(f"#answer-{self.step}").results(Input), None)
        if answer is not None and answer.display:
            answer.focus()
        elif self.selected.get(self.step) is not None:
            next_button.focus()
        elif choices:
            choices.first().focus()

    @on(Button.Pressed, ".answer-choice")
    def choose(self, event):
        index, choice = event.button.id.split("-")[1:]
        self.selected[int(index)] = choice
        for button in self.query_one(f"#question-{index}").query(Button):
            button.variant = "success" if button is event.button else "default"
        self.render_step()

    @on(Button.Pressed, "#question-back")
    def back(self):
        self.step -= 1
        self.render_step()

    def answer_for(self, index):
        options = self.questions[index].get("options") or []
        chosen = self.selected.get(index)
        if not options or chosen == "other":
            return self.query_one(f"#answer-{index}", Input).value.strip()
        if chosen is not None:
            return options[int(chosen)]["label"]
        return ""

    @on(Button.Pressed, "#question-next")
    @on(Input.Submitted)
    def answer(self):
        if not self.answer_for(self.step):
            self.query_one("#question-error", Label).update("请选择一个选项或填写答案。")
            return
        if self.step + 1 < len(self.questions):
            self.step += 1
            self.render_step()
            return
        self.dismiss({question["id"]: {"answers": [self.answer_for(index)]}
                      for index, question in enumerate(self.questions)})
