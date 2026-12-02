"""Browse and manage plugins through the connected Codex App Server."""

from dataclasses import dataclass
import json
import os
from urllib.parse import quote, urlencode, urlsplit
import webbrowser

from rich.text import Text
from textual import on, work
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import Button, Input, Label, OptionList, Static
from textual.widgets.option_list import Option

from backend import CodexError
from dialogs import Approval, CancellableDialog, Picker


PAGE_SIZE = 40


@dataclass(frozen=True)
class Plugin:
    summary: dict
    marketplace: str
    source_label: str
    marketplace_path: str | None

    @property
    def id(self):
        return self.summary["id"]

    @property
    def interface(self):
        return self.summary.get("interface") or {}

    @property
    def name(self):
        return self.interface.get("displayName") or self.summary["name"]

    @property
    def description(self):
        return self.interface.get("shortDescription") or ""

    @property
    def installed(self):
        return self.summary["installed"]

    @property
    def enabled(self):
        return self.summary["enabled"]

    @property
    def restricted(self):
        return self.summary.get("disabledReason") or self.summary.get("installPolicy") == "NOT_AVAILABLE"

    @property
    def workspace_managed(self):
        return self.summary.get("installPolicySource") == "WORKSPACE_SETTING"

    @property
    def status(self):
        if self.installed:
            return "已启用" if self.enabled else "已停用"
        return "不可安装" if self.restricted else "可安装"

    def locator(self):
        source = ({"marketplacePath": self.marketplace_path} if self.marketplace_path
                  else {"remoteMarketplaceName": self.marketplace})
        return {"pluginName": self.summary["name"], **source}

    def matches(self, terms):
        fields = (self.name, self.id, self.source_label, self.description, *(self.summary.get("keywords") or ()))
        searchable = " ".join(fields).casefold()
        return all(term in searchable for term in terms)


class Plugins(CancellableDialog):
    BINDINGS = [Binding("escape", "back", "返回", priority=True)]

    def __init__(self, backend, cwd):
        super().__init__()
        self.backend = backend
        self.cwd = cwd
        self.catalog = []
        self.results = []
        self.page = 0
        self.installed_only = True
        self.selected = None
        self.detail = {}
        self.pending_auth = {}
        self.busy = False
        self.locked = False
        self.narrow = False
        self.detail_open = False

    def compose(self):
        with Vertical(classes="dialog plugins-dialog"):
            with Horizontal(id="plugins-header"):
                yield Label("插件", id="plugins-title")
                yield Button("刷新", id="plugins-refresh")
                yield Button("关闭", id="cancel-dialog")
            with Horizontal(id="plugins-body"):
                with Vertical(id="plugins-browser"):
                    with Horizontal(classes="plugins-actions"):
                        yield Button("已安装", id="plugins-installed", classes="plugin-tab-active")
                        yield Button("浏览", id="plugins-browse")
                    yield Input(placeholder="搜索插件", id="plugins-search")
                    yield OptionList(id="plugins-options")
                    with Horizontal(classes="plugins-actions"):
                        yield Button("‹", id="plugins-prev", tooltip="上一页")
                        yield Label("", id="plugins-count")
                        yield Button("›", id="plugins-next", tooltip="下一页")
                with Vertical(id="plugins-detail"):
                    with VerticalScroll(id="plugins-about"):
                        yield Static(Text("选择插件查看详情"), id="plugins-description")
                    with Horizontal(classes="plugins-actions"):
                        yield Button("返回", id="plugins-back")
                        yield Button("安装", id="plugins-change", variant="primary", disabled=True)
                        yield Button("卸载", id="plugins-remove", disabled=True)
                        yield Button("授权", id="plugins-auth", disabled=True)
            yield Label("正在读取插件…", id="plugins-status")

    def on_mount(self):
        self.sync_layout(self.size.width)
        self.query_one("#plugins-search", Input).focus()
        self.refresh_catalog()

    def on_resize(self, event):
        if self.is_mounted:
            self.sync_layout(event.size.width)

    def sync_layout(self, width):
        self.narrow = width < 76
        self.set_class(self.narrow, "plugins-narrow")
        self.query_one("#plugins-browser").display = not (self.narrow and self.detail_open)
        self.query_one("#plugins-detail").display = not self.narrow or self.detail_open
        self.query_one("#plugins-back").display = self.narrow

    def status(self, message):
        self.query_one("#plugins-status", Label).update(Text(message))

    def set_busy(self, busy, *, lock_close=False):
        self.busy = busy
        self.locked = busy and lock_close
        if not self.is_attached:
            return
        self.query_one("#plugins-refresh", Button).disabled = busy
        self.query_one("#cancel-dialog", Button).disabled = self.locked
        for tab in ("plugins-installed", "plugins-browse"):
            self.query_one(f"#{tab}", Button).disabled = busy
        self.update_actions()

    async def fetch_catalog(self, force=False):
        params = {"cwds": [self.cwd]}
        if self.installed_only:
            response = await self.backend.request("plugin/installed", params)
        else:
            response = await self.backend.request("plugin/list", {**params, "forceRefetch": force})
        self.catalog = [
            Plugin(row, market["name"], (market.get("interface") or {}).get("displayName") or market["name"], market.get("path"))
            for market in response["marketplaces"] for row in market["plugins"]
        ]
        self.catalog.sort(key=lambda plugin: (not plugin.installed, plugin.name.casefold(), plugin.id))
        if self.selected:
            self.selected = next((row for row in self.catalog if row.id == self.selected.id), None)
            self.detail = {}
            self.paint_detail()
        self.status("部分插件来源加载失败，可刷新重试。" if response.get("marketplaceLoadErrors") else "")
        self.filter_catalog()

    @work(group="plugins-catalog")
    async def refresh_catalog(self, force=False):
        if self.busy:
            return
        self.set_busy(True)
        self.status("正在读取插件…")
        try:
            await self.fetch_catalog(force)
            if self.pending_auth:
                result = await self.backend.request("app/installed", {})
                connected = {app["id"] for app in result.get("apps", []) if app.get("callable")}
                self.pending_auth = {key: pending for key, apps in self.pending_auth.items()
                                     if (pending := [app for app in apps if app["id"] not in connected])}
                self.paint_detail()
        except CodexError as error:
            self.status(f"读取失败 · {error}")
        finally:
            self.set_busy(False)

    def filter_catalog(self):
        terms = self.query_one("#plugins-search", Input).value.casefold().split()
        self.results = [plugin for plugin in self.catalog
                        if (not self.installed_only or plugin.installed) and (not terms or plugin.matches(terms))]
        self.page = 0
        self.paint_page()

    def paint_page(self):
        options = self.query_one("#plugins-options", OptionList)
        start = self.page * PAGE_SIZE
        visible = self.results[start:start + PAGE_SIZE]
        options.clear_options().add_options(
            Option(Text.assemble(plugin.name, ("  " + plugin.status, "dim"))) for plugin in visible
        )
        if visible:
            options.highlighted = 0
        total = len(self.results)
        self.query_one("#plugins-count", Label).update(f"{start + 1}–{start + len(visible)} / {total}" if total else "无匹配插件")
        self.query_one("#plugins-prev", Button).disabled = self.page == 0
        self.query_one("#plugins-next", Button).disabled = start + PAGE_SIZE >= total

    @on(Input.Changed, "#plugins-search")
    def search(self):
        self.filter_catalog()

    @on(Input.Submitted, "#plugins-search")
    def focus_results(self):
        self.query_one("#plugins-options", OptionList).focus()

    @on(OptionList.OptionSelected, "#plugins-options")
    def select_plugin(self, event):
        if self.busy:
            return
        self.selected = self.results[self.page * PAGE_SIZE + event.option_index]
        self.detail = {}
        self.detail_open = True
        self.sync_layout(self.size.width)
        self.paint_detail()
        if self.narrow:
            self.query_one("#plugins-back", Button).focus()
        self.load_detail(self.selected)

    @work(exclusive=True, group="plugins-detail")
    async def load_detail(self, plugin):
        try:
            result = await self.backend.request("plugin/read", plugin.locator())
        except CodexError:
            return  # The catalog still supplies a description and install status.
        if self.selected is plugin:
            self.detail = result["plugin"]
            self.paint_detail()

    def paint_detail(self):
        plugin = self.selected
        details = Text("选择插件查看详情")
        if plugin:
            details = Text(plugin.name, style="bold")
            details.append(f"\n{plugin.source_label} · {plugin.status}", style="dim")
            if description := (self.detail.get("description") or plugin.interface.get("longDescription") or plugin.description):
                details.append("\n\n" + description)
            if apps := self.detail.get("apps"):
                details.append("\n\n账户连接 · " + "、".join(app["name"] for app in apps), style="dim")
            if plugin.restricted:
                details.append("\n\n此插件受来源或工作区限制。")
            elif plugin.workspace_managed and plugin.installed:
                details.append("\n\n启用状态由工作区管理。")
            if plugin.id in self.pending_auth:
                details.append("\n\n需要连接账户后才能使用相关功能。")
            elif plugin.summary.get("authPolicy") == "ON_USE":
                details.append("\n\n首次使用时可能需要连接账户。", style="dim")
        self.query_one("#plugins-description", Static).update(details)
        self.query_one("#plugins-about", VerticalScroll).scroll_home(animate=False)
        self.update_actions()

    def update_actions(self):
        plugin = self.selected
        main = self.query_one("#plugins-change", Button)
        main.label = ("停用" if plugin.enabled else "启用") if plugin and plugin.installed else (
            "桌面安装" if plugin and plugin.summary.get("mustShowInstallationInterstitial") else "安装")
        main.disabled = (self.busy or not plugin or bool(plugin.restricted and not plugin.enabled)
                         or bool(plugin.installed and plugin.workspace_managed))
        self.query_one("#plugins-remove", Button).disabled = self.busy or not plugin or not plugin.installed
        self.query_one("#plugins-auth", Button).disabled = self.busy or not plugin or not plugin.installed

    def action_back(self):
        if self.locked:
            return
        if self.narrow and self.detail_open:
            self.detail_open = False
            self.sync_layout(self.size.width)
            self.query_one("#plugins-options", OptionList).focus()
        else:
            self.dismiss()

    @on(Button.Pressed)
    def handle_button(self, event):
        button = event.button.id
        if button in {"plugins-installed", "plugins-browse"}:
            if self.busy or self.installed_only == (button == "plugins-installed"):
                return
            self.installed_only = button == "plugins-installed"
            for tab in ("plugins-installed", "plugins-browse"):
                self.query_one(f"#{tab}").set_class(tab == button, "plugin-tab-active")
            self.catalog = []
            self.selected = None
            self.detail = {}
            self.paint_detail()
            self.filter_catalog()
            self.refresh_catalog()
        elif button in {"plugins-prev", "plugins-next"}:
            self.page += 1 if button == "plugins-next" else -1
            self.paint_page()
            self.query_one("#plugins-options", OptionList).focus()
        elif button == "plugins-back":
            self.action_back()
        elif button == "plugins-refresh":
            self.refresh_catalog(force=True)
        elif button in {"plugins-change", "plugins-remove", "plugins-auth"} and self.selected and not self.busy:
            if button == "plugins-auth":
                self.authorize(self.selected)
            else:
                self.change_plugin(self.selected, remove=button == "plugins-remove")

    @work(group="plugins-actions")
    async def change_plugin(self, plugin, remove=False):
        if self.busy:
            return
        self.set_busy(True, lock_close=True)
        try:
            action = "卸载" if remove else "停用" if plugin.enabled else "启用" if plugin.installed else "安装"
            if not remove and not plugin.installed and plugin.summary.get("mustShowInstallationInterstitial"):
                name = quote(plugin.summary["name"], safe="")
                query = urlencode({"marketplace": plugin.marketplace})
                os.startfile(f"codex://plugins/install/{name}?{query}")
                self.status("请在官方桌面端完成安装确认，再回来刷新。")
                return
            if remove or not plugin.installed:
                detail = f"{plugin.name}\n来源 · {plugin.source_label}"
                if await self.app.push_screen_wait(Approval(f"{action}插件", detail, True)) != "accept":
                    return
            self.status(f"正在{action} {plugin.name}…")
            if remove:
                await self.backend.request("plugin/uninstall", {"pluginId": plugin.id})
                self.pending_auth.pop(plugin.id, None)
            elif plugin.installed:
                await self.backend.request("config/value/write", {
                    "keyPath": f"plugins.{json.dumps(plugin.id, ensure_ascii=False)}.enabled",
                    "value": not plugin.enabled,
                    "mergeStrategy": "upsert",
                })
            else:
                result = await self.backend.request("plugin/install", plugin.locator())
                if result.get("appsNeedingAuth"):
                    self.pending_auth[plugin.id] = result["appsNeedingAuth"]
            try:
                await self.fetch_catalog()
            except CodexError as error:
                self.selected = None
                self.paint_detail()
                self.status(f"操作已返回，状态读取失败 · {error}")
                return
            self.selected = next((row for row in self.catalog if row.id == plugin.id), None)
            self.paint_detail()
            installed = bool(self.selected and self.selected.installed)
            verified = (not installed if remove else installed and
                        (not plugin.installed or self.selected.enabled != plugin.enabled))
            self.status(f"{action}完成" if verified else "后端未确认状态变更，可刷新核对。")
        except (CodexError, OSError) as error:
            self.status(f"操作失败 · {error}")
        finally:
            self.set_busy(False)

    @work(group="plugins-actions")
    async def authorize(self, plugin):
        if self.busy:
            return
        self.set_busy(True)
        try:
            apps = self.pending_auth.get(plugin.id)
            if not apps:
                apps = self.detail.get("apps")
                if apps is None:
                    result = await self.backend.request("plugin/read", plugin.locator())
                    apps = result["plugin"].get("apps", [])
            choices = []
            for app in apps:
                url = app.get("installUrl") or ""
                parsed = urlsplit(url)
                if parsed.scheme == "https" and parsed.hostname and not (parsed.username or parsed.password):
                    choices.append((f"{app['name']} · {parsed.hostname}", url))
            if not choices:
                self.status("此插件没有可打开的账户授权链接。")
                return
            url = await self.app.push_screen_wait(Picker("连接账户", choices, None))
            if url:
                opened = webbrowser.open(url)
                self.status("请在浏览器完成授权，再回到这里刷新。" if opened else "未能启动浏览器，可重试授权。")
        except (CodexError, OSError, ValueError) as error:
            self.status(f"无法打开授权 · {error}")
        finally:
            self.set_busy(False)
