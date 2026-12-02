"""Manage skills visible to the current project through Codex App Server."""

from rich.text import Text
from textual import on, work
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import Button, Input, Label, OptionList, Static
from textual.widgets.option_list import Option

from backend import CodexError
from dialogs import CancellableDialog


SCOPES = {"user": "个人", "repo": "项目", "system": "内置", "admin": "管理员"}


def source(skill):
    return skill.get("pluginId") or SCOPES.get(skill["scope"], skill["scope"])


def status(skill):
    return "已启用" if skill["enabled"] else "已停用"


class Skills(CancellableDialog):
    BINDINGS = [Binding("escape", "back", "返回", priority=True)]

    def __init__(self, backend, cwd):
        super().__init__()
        self.backend = backend
        self.cwd = cwd
        self.catalog = {}
        self.selected_path = None
        self.narrow = False
        self.detail_open = False
        self.busy = False
        self.writing = False

    def compose(self):
        with Vertical(classes="dialog plugins-dialog"):
            with Horizontal(id="skills-header"):
                yield Label("技能", id="skills-title")
                yield Button("刷新", id="skills-refresh")
                yield Button("关闭", id="cancel-dialog")
            with Horizontal(id="skills-body"):
                with Vertical(id="skills-browser"):
                    yield Input(placeholder="搜索技能", id="skills-search")
                    yield OptionList(id="skills-options")
                with Vertical(id="skills-detail"):
                    with VerticalScroll(id="skills-about"):
                        yield Static(Text("选择技能查看详情"), id="skills-description")
                    with Horizontal(classes="plugins-actions"):
                        yield Button("返回", id="skills-back")
                        yield Button("停用", id="skills-toggle", variant="primary", disabled=True)
            yield Label("正在读取技能…", id="skills-status")

    def on_mount(self):
        self.sync_layout(self.size.width)
        self.query_one("#skills-search", Input).focus()
        self.refresh_catalog()

    def on_resize(self, event):
        if self.is_mounted:
            self.sync_layout(event.size.width)

    def sync_layout(self, width):
        self.narrow = width < 76
        self.set_class(self.narrow, "plugins-narrow")
        self.query_one("#skills-browser").display = not (self.narrow and self.detail_open)
        self.query_one("#skills-detail").display = not self.narrow or self.detail_open
        self.query_one("#skills-back").display = self.narrow

    def feedback(self, message):
        self.query_one("#skills-status", Label).update(Text(message))

    async def fetch_catalog(self, force):
        result = await self.backend.request("skills/list", {"cwds": [self.cwd], "forceReload": force})
        if not self.is_attached:
            return ""
        rows = [skill for entry in result["data"] for skill in entry["skills"]]
        rows.sort(key=lambda skill: (skill["name"].casefold(), source(skill), skill["path"]))
        self.catalog = {skill["path"]: skill for skill in rows}
        self.search()
        self.paint_detail()
        errors = [error for entry in result["data"] for error in entry["errors"]]
        return f" · {len(errors)} 个技能加载失败，刷新可重试" if errors else ""

    @work
    async def refresh_catalog(self, force=False, change=None):
        if self.busy or not self.is_attached:
            return
        self.busy = True
        self.writing = change is not None
        self.query_one("#skills-refresh", Button).disabled = True
        self.query_one("#cancel-dialog", Button).disabled = self.writing
        self.update_toggle()
        self.feedback("正在保存技能状态…" if self.writing else "正在读取技能…")
        wrote = False
        try:
            if change is not None:
                path, enabled = change
                await self.backend.request("skills/config/write", {"path": path, "enabled": enabled})
                wrote = True
            warnings = await self.fetch_catalog(force)
            if not self.is_attached:
                return
            message = f"{len(self.catalog)} 项技能"
            if change is not None:
                skill = self.catalog.get(path)
                if skill and skill["enabled"] == enabled:
                    message = f"{skill['name']} {status(skill)}"
                else:
                    message = "配置已写入，后端未确认状态生效"
            self.feedback(message + warnings)
        except CodexError as error:
            action = "保存后的状态读取" if wrote else "状态更新" if self.writing else "读取"
            if self.is_attached:
                self.feedback(f"{action}失败 · {error} · 可刷新重试")
        finally:
            self.busy = self.writing = False
            if self.is_attached:
                self.query_one("#skills-refresh", Button).disabled = False
                self.query_one("#cancel-dialog", Button).disabled = False
                self.update_toggle()

    @on(Input.Changed, "#skills-search")
    def search(self, event=None):
        terms = self.query_one("#skills-search", Input).value.casefold().split()
        options = self.query_one("#skills-options", OptionList)
        matches = []
        for path, skill in self.catalog.items():
            searchable = " ".join((skill["name"], skill["description"], source(skill), status(skill))).casefold()
            if all(term in searchable for term in terms):
                label = Text.assemble(skill["name"], (f"  {source(skill)} · {status(skill)}", "dim"))
                matches.append(Option(label, id=path))
        options.clear_options().add_options(matches or [Option("无匹配技能", disabled=True)])
        if matches:
            options.highlighted = next((i for i, option in enumerate(matches)
                                        if option.id == self.selected_path), 0)
        if event and self.selected_path and all(option.id != self.selected_path for option in matches):
            self.selected_path = None
            self.paint_detail()

    @on(Input.Submitted, "#skills-search")
    def focus_results(self):
        self.query_one("#skills-options", OptionList).focus()

    @on(OptionList.OptionSelected, "#skills-options")
    def select_skill(self, event):
        if self.writing or event.option.id not in self.catalog:
            return
        self.selected_path = event.option.id
        self.detail_open = True
        self.sync_layout(self.size.width)
        self.paint_detail()
        if self.narrow:
            self.query_one("#skills-back", Button).focus()

    def paint_detail(self):
        skill = self.catalog.get(self.selected_path)
        detail = Text("选择技能查看详情")
        if skill:
            detail = Text(skill["name"], style="bold")
            detail.append(f"\n{source(skill)} · {status(skill)}\n\n", style="dim")
            detail.append(skill["description"])
            detail.append("\n\n" + skill["path"], style="dim")
            if skill.get("pluginId"):
                detail.append("\n\n在 /plugins 管理所属插件。", style="dim")
        self.query_one("#skills-description", Static).update(detail)
        self.query_one("#skills-about", VerticalScroll).scroll_home(animate=False)
        self.update_toggle()

    def update_toggle(self):
        skill = self.catalog.get(self.selected_path)
        button = self.query_one("#skills-toggle", Button)
        button.display = bool(skill and not skill.get("pluginId"))
        button.label = "停用" if skill and skill["enabled"] else "启用"
        button.disabled = self.busy or not skill

    @on(Button.Pressed, "#skills-refresh")
    def refresh_pressed(self):
        self.refresh_catalog(force=True)

    @on(Button.Pressed, "#skills-toggle")
    def toggle(self):
        skill = self.catalog.get(self.selected_path)
        if skill and not skill.get("pluginId"):
            self.refresh_catalog(force=True, change=(skill["path"], not skill["enabled"]))

    @on(Button.Pressed, "#skills-back")
    def action_back(self):
        if self.writing:
            return
        if self.narrow and self.detail_open:
            self.detail_open = False
            self.sync_layout(self.size.width)
            self.focus_results()
        else:
            self.dismiss()
