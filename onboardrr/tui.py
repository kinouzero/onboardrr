"""Interactive terminal workbench for the existing Onboardrr CLI."""

import asyncio
import codecs
import json
import os
import re
import shlex
import sqlite3
import sys
from collections import deque
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from time import monotonic
from typing import ClassVar

from rich.text import Text
from textual import on
from textual.app import App, ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import (
    Button,
    Checkbox,
    DataTable,
    Footer,
    Input,
    Label,
    Log,
    ProgressBar,
    Select,
    SelectionList,
    Static,
    Switch,
)

from . import automatic
from .dns_discovery import discover_dns
from .inventory import NAS_PROFILE, Inventory
from .primary_storage import storage_endpoint
from .progress import EVENT_FD
from .runs import NAS_STEPS, STEPS, ResourceKind, RunStore
from .sudo_input import MAX_PASSWORD_BYTES, encode_password, password_pipe
from .tui_actions import (
    ACTION_FIELDS,
    ACTION_HINTS,
    ACTIONS,
    AUTO_ACTIONS,
    COMPACT_SECTION_LABELS,
    CONFIRM,
    DEVICELESS,
    FIELDS,
    GUIDE,
    INSTALL_GROUPS,
    PREPARATION_ACTIONS,
    ROUTER_ACTIONS,
    SECTIONS,
    SSH_TRUST_ACTIONS,
    SUDO_ACTIONS,
    USB_ACTIONS,
    Action as Action,
    auto_checklist,
    command_args,
    has_option,
    install_components,
)
from .tui_dialogs import (
    PROFILE_LABELS,
    PROMPT_LABELS,
    ActionPalette,
    AddDeviceScreen,
    ConfirmScreen,
    DeviceProfileScreen,
    ExecutionPrompt,
    SudoPasswordField,
)
from .tui_results import command_outcome, parse_report
from .tui_theme import GRAPHITE, IVORY, system_theme

CUSTOM_SSH_KEY = "custom"
OUTPUT_LIMIT = 96_000
DISPLAY_LINE_LIMIT = 4096
RESULT_LIMIT = 4 * 1024 * 1024
ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))")
CONTROLS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def clean_output(value):
    return CONTROLS.sub("", ANSI.sub("", value.replace("\r\n", "\n").replace("\r", "\n")))


def write_log(log, content):
    if not content:
        return
    # Textual measures the entire unfinished line on each write. Wrap only the
    # display so large single-line JSON reports stay intact for parsing.
    remaining = DISPLAY_LINE_LIMIT - (len(log.lines[-1]) if log.lines else 0)
    if len(content) > remaining:
        parts = []
        for line in content.split("\n"):
            while len(line) > remaining:
                parts.append(line[:remaining])
                line = line[remaining:]
                remaining = DISPLAY_LINE_LIMIT
            parts.append(line)
            remaining = DISPLAY_LINE_LIMIT
        content = "\n".join(parts)
    follow = not log.lines or log.is_vertical_scroll_end
    top = log.scroll_offset.y
    newlines = content.count("\n")
    dropped = max(0, (len(log.lines) or 1) + newlines - log.max_lines) if log.max_lines else 0
    if newlines >= 32:
        # Batch large bursts so Textual measures widths off the UI thread.
        # Finish the previous line first and retain an empty tail after a newline.
        if log.lines:
            first, _, content = content.partition("\n")
            if first:
                log.write(first, scroll_end=False)
        log.write_lines([content + "\n"], scroll_end=False)
    else:
        log.write(content, scroll_end=False)
    if dropped:
        # Log.write computes its height before enforcing max_lines. Leaving the
        # old extent makes the newest lines scroll out of sight into blank space.
        log.virtual_size = log.virtual_size.with_height(log.line_count)
        log.refresh()
    if follow:
        log.scroll_end(animate=False, immediate=True, x_axis=False)
    elif dropped:
        log.scroll_to(y=max(0, top - dropped), animate=False, immediate=True)


def periphery_path_defaults(name, host):
    export = f"/onboardrr-{name}"
    return {
        "cifs-source": f"//{host}/compose",
        "nfs-source": f"{host}:{export}",
        "nfs-export": export,
    }


@dataclass
class Execution:
    number: int
    title: str
    started: float
    output: str = ""
    status: str = "Running"
    detail: str = ""
    stdout: str | None = None
    stderr: str = ""
    allow_prompts: bool = False
    completed: int = 0
    total: int = 1
    step: str = "Starting command"
    step_done: bool = False
    ended: bool = False


class OnboardrrApp(App):
    TITLE = "Onboardrr"
    CSS_PATH = "tui.tcss"
    VERTICAL_BREAKPOINTS = [(0, "short"), (26, "tall")]
    ENABLE_COMMAND_PALETTE = False
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("f1", "command_help", "Help"),
        Binding("f2", "add_device", "Add"),
        Binding("f3", "focus_hosts", "Hosts"),
        Binding("f5", "refresh_hosts", "Refresh", show=False),
        Binding("f6", "focus_output", "Results"),
        Binding("f7", "cycle_theme", "Theme"),
        Binding("ctrl+p", "open_palette", "Commands"),
        Binding("escape", "back", "Back", show=False),
        Binding("f10", "leave", "Quit"),
        Binding("ctrl+q", "leave", "Quit", show=False, priority=True),
        Binding("ctrl+c", "leave", "Quit", show=False, priority=True),
    ]

    def __init__(self, database):
        super().__init__()
        self.register_theme(GRAPHITE)
        self.register_theme(IVORY)
        self.theme = GRAPHITE.name
        self.theme_override = None
        self.database = database
        self.inventory = Inventory(database)
        self.runs = RunStore(database)
        self.devices = {}
        self.storage = None
        self.device_name = None
        self.section = "dashboard"
        self.wizard_stage = 0
        self.selected_action = "open"
        self.command_keys = ()
        self.recommended = "open"
        self.advanced = False
        self.show_all_steps = False
        self.executions = deque(maxlen=20)
        self.sequence = 0
        self.active = None
        self.viewing = None
        self.auto_selection = None
        self.compose_source_host = None
        self.usb_source_host = None
        self.compose_workspace = None

    def compose(self) -> ComposeResult:
        ssh_directory = Path.home() / ".ssh"
        public_keys = sorted(path for path in ssh_directory.glob("*.pub") if path.is_file())
        key_options = [(Text(clean_output(path.name).replace("\n", " ")), str(path)) for path in public_keys]
        key_options.append(("Other file…", CUSTOM_SSH_KEY))
        configured_key = os.environ.get("ONBOARDRR_TUI_PUBLIC_KEY", "")
        configured_path = Path(configured_key).expanduser() if configured_key else None
        default_key = ssh_directory / "id_ed25519.pub"
        if configured_path is not None:
            selected_key = str(configured_path) if configured_path in public_keys else CUSTOM_SSH_KEY
        elif default_key in public_keys:
            selected_key = str(default_key)
        elif len(public_keys) == 1:
            selected_key = str(public_keys[0])
        else:
            selected_key = Select.NULL if public_keys else CUSTOM_SSH_KEY
        known_hosts = os.environ.get("ONBOARDRR_TUI_KNOWN_HOSTS", "")
        with Horizontal(id="topbar"):
            yield Label("ONBOARDRR", id="brand")
            yield Button("Commands  ^P", id="search-actions")
            yield Button("Home", id="home")
        with Horizontal(id="workspace"):
            with Vertical(id="sidebar"):
                yield Label("Hosts", classes="section-title", id="host-count")
                yield DataTable(id="hosts", cursor_type="row", show_header=False, cursor_foreground_priority="renderable")
                yield Button("+ Add", id="add-host", variant="primary")
                yield Button("Edit profile", id="edit-host-profile")
            with Vertical(id="main"):
                yield Static("", id="device-summary", markup=False)
                with Horizontal(id="sections"):
                    for name, (label, _) in SECTIONS.items():
                        if name == "dashboard":
                            continue
                        button = Button(label, id=f"section-{name}", classes="section-tab")
                        button.tooltip = label
                        yield button
                with VerticalScroll(id="dashboard"):
                    yield Static("", id="dashboard-host", markup=False)
                    yield Static("", id="dashboard-address", markup=False)
                    with Vertical(id="host-checkpoint"):
                        yield Label("Provisioning", classes="section-title")
                        yield Static("", id="dashboard-checkpoint", markup=False)
                        yield Static("", id="dashboard-hint", markup=False)
                    yield Button("Add host", id="start-add", variant="primary")
                    with Horizontal(id="dashboard-actions", classes="button-row"):
                        yield Button("Resume", id="dashboard-guide", variant="primary")
                        yield Button("Wizard", id="dashboard-wizard")
                        yield Button("Compose", id="dashboard-compose")
                        yield Button("Maintenance", id="dashboard-maintenance")
                        yield Button("History", id="dashboard-history")
                    with Vertical(id="dashboard-storage-card"):
                        yield Label("Storage", classes="section-title")
                        yield Static("", id="dashboard-storage", markup=False)
                with VerticalScroll(id="controls"):
                    yield Static("", id="checkpoint", markup=False)
                    yield Static("", id="wizard-position", markup=False)
                    with Vertical(id="action-picker"):
                        yield Select([(ACTIONS["open"].label, "open")], value="open", allow_blank=False, id="command")
                        yield Static("", id="guide-hint", markup=False)
                        yield Button("Install SSH key", id="start-ssh")
                        yield Static("", id="action-hint", markup=False)
                        yield Static("", id="component-count", markup=False)
                        yield SelectionList[str](id="auto-components")
                    yield Static("", id="wizard-review", markup=False)
                    with Vertical(id="action-config"):
                        yield Button("Load Compose files", id="load-compose-files")
                        yield Static("", id="compose-workspace", markup=False)
                        yield SelectionList[str](id="compose-files")
                        yield Static("", id="periphery-paths", markup=False)
                        yield Select([("2.4 GHz (2G)", "2G"), ("5 GHz (5G)", "5G")],
                                     prompt="Wi-Fi band", id="wifi-band")
                        yield Button("Load USB devices", id="load-usb-devices")
                        yield Select([], prompt="Select a USB volume", id="usb-device")
                        yield Button("Detect DNS servers", id="detect-dns")
                        yield Static("", id="dns-detection", markup=False)
                        with Vertical(id="command-arguments"):
                            yield Input(id="argument")
                            yield Select([], prompt="Select a NAS from the inventory", id="storage-nas")
                            for name, (_, placeholder) in FIELDS.items():
                                yield Input(id=name, placeholder=placeholder)
                        with Vertical(id="ssh-fields"):
                            with Vertical(id="ssh-key-fields"):
                                yield Label("SSH public key")
                                yield Select(key_options, value=selected_key, prompt="Select a key",
                                             allow_blank=bool(public_keys), id="ssh-key")
                                yield Input(value=configured_key if selected_key == CUSTOM_SSH_KEY else "",
                                            id="public-key", placeholder="Public key path (.pub)")
                            yield Input(value=known_hosts, id="known-hosts", placeholder="known_hosts · SSH default")
                        yield Checkbox("Delete backups for removed sources", id="portabase-purge")
                        yield Input(id="options", placeholder="CLI options", max_length=4096)
                        yield SudoPasswordField(id="sudo-password", password=True, max_length=MAX_PASSWORD_BYTES,
                                                placeholder="Host sudo password · optional")
                        with Horizontal(id="mode"):
                            yield Switch(id="interactive")
                            yield Label("Terminal", id="interactive-label")
                yield Static("", id="form-error", markup=False)
                with Horizontal(id="wizard-nav", classes="button-row"):
                    yield Button("Back", id="wizard-back")
                    yield Button("Advanced options", id="wizard-options")
                    yield Button("Continue", id="wizard-next", variant="primary")
                with Horizontal(id="buttons", classes="button-row"):
                    yield Button("Back", id="wizard-review-back")
                    yield Button("Run", id="run", variant="primary")
                    yield Button("Apply", id="apply", variant="warning")
                    yield Button("Options", id="advanced-options")
                    yield Button("Other steps", id="other-steps")
                with Vertical(id="results"):
                    with Horizontal(id="result-bar"):
                        yield Button("Back to actions", id="back-to-action")
                        yield Select([], prompt="Session runs", id="execution")
                    yield Static("Results appear here.", id="status", markup=False)
                    yield Static("", id="result-detail", markup=False)
                    with Horizontal(classes="progress-row"):
                        yield Static("Overall", id="overall-caption", classes="progress-caption", markup=False)
                        yield ProgressBar(total=1, show_eta=False, id="overall-progress")
                    with Horizontal(classes="progress-row"):
                        yield Static("Current step", id="step-caption", classes="progress-caption", markup=False)
                        yield ProgressBar(total=None, show_eta=False, show_percentage=False, id="step-progress")
                    yield Log(id="output", max_lines=1600, highlight=True)
        yield Footer()

    async def on_mount(self):
        table = self.query_one("#hosts", DataTable)
        table.add_column("Name")
        table.add_column("Profile", key="profile")
        self.refresh_hosts()
        self.theme_changed_signal.subscribe(self, self.refresh_profile_colors)
        (table if self.device_name else self.query_one("#start-add", Button)).focus()
        await self.sync_system_theme()
        if sys.platform == "darwin":
            self.set_interval(2, self.sync_system_theme)

    async def sync_system_theme(self):
        if self.theme_override is None:
            detected_theme = await asyncio.to_thread(system_theme)
            if self.theme_override is None and detected_theme is not None:
                self.theme = detected_theme

    async def action_cycle_theme(self):
        self.theme_override = {
            None: GRAPHITE.name, GRAPHITE.name: IVORY.name, IVORY.name: None,
        }[self.theme_override]
        if self.theme_override is None:
            self.theme = GRAPHITE.name
            await self.sync_system_theme()
            label = "System" if sys.platform == "darwin" else "Graphite by default"
        else:
            self.theme = self.theme_override
            label = "Graphite" if self.theme == GRAPHITE.name else "Ivory"
        self.notify(f"Theme · {label}")

    def on_resize(self, event):
        base_screen = self.screen_stack[0]
        narrow = event.size.width < 92
        base_screen.set_class(narrow, "narrow")
        base_screen.set_class(event.size.height < 30, "compact")
        compact_tabs = event.size.width - (2 if narrow else 33) < 70
        base_screen.query_one("#dashboard-maintenance", Button).label = "Maint." if compact_tabs else "Maintenance"
        for button in base_screen.query("#sections Button"):
            name = button.id.removeprefix("section-")
            label = SECTIONS[name][0]
            if compact_tabs:
                label = COMPACT_SECTION_LABELS.get(name, label)
            button.label = label

    def action_refresh_hosts(self):
        self.refresh_hosts(self.device_name)

    def check_action(self, action, parameters):
        return not (isinstance(self.screen, ModalScreen) and action in {
            "command_help", "add_device", "focus_hosts", "refresh_hosts", "focus_output", "back", "open_palette",
        })

    def refresh_hosts(self, preferred=None):
        table = self.query_one("#hosts", DataTable)
        table.clear()
        previous = self.devices.get(self.device_name)
        self.devices = {item["name"]: item for item in self.inventory.list()}
        self.query_one("#host-count", Label).update(f"Hosts · {len(self.devices)}")
        storage = storage_endpoint(self.database, allow_pending=True)
        picker = self.query_one("#storage-nas", Select)
        selected = picker.value
        if self.storage != storage:
            self.storage = storage
            self.device_name = None
            selected = storage.name if storage.user else Select.NULL
        nas_hosts = {name: device for name, device in self.devices.items() if device["profile"] == NAS_PROFILE}
        picker.set_options([(f"{name} · {device['host']}", name) for name, device in nas_hosts.items()])
        picker.disabled = not nas_hosts
        picker.value = selected if selected in nas_hosts else Select.NULL
        for device in self.devices.values():
            table.add_row(device["name"], self.profile_text(device), key=device["name"])
        name = preferred if preferred in self.devices else next(iter(self.devices), None)
        if name:
            table.move_cursor(row=list(self.devices).index(name))
        self.select_host(name, reset=previous != self.devices.get(name))

    def profile_text(self, device, *, cursor=False):
        profile = device["profile"]
        label = Text(PROFILE_LABELS[profile])
        if profile == NAS_PROFILE and self.storage.user and device["name"] == self.storage.name:
            label.append(" ")
            color = "#87e8dd" if self.current_theme.dark != cursor else "#145d59"
            label.append("[Primary]", style=color)
        return label

    def refresh_primary_row(self, screen):
        if self.storage.user and (primary := self.devices.get(self.storage.name)):
            table = screen.query_one("#hosts", DataTable)
            cursor = table.cursor_row == table.get_row_index(primary["name"])
            table.update_cell(primary["name"], "profile", self.profile_text(primary, cursor=cursor))

    def refresh_profile_colors(self, _theme):
        screen = self.screen_stack[0]
        self.refresh_primary_row(screen)
        device = self.devices.get(self.device_name)
        self.render_profile_details(screen, device)
        if device and self.section == "automatic":
            self.render_wizard_heading(screen, device)

    @on(DataTable.RowHighlighted, "#hosts")
    def highlight_host(self, event):
        name = event.row_key.value
        # A table rebuild can queue highlights for rows the cursor has already left.
        if (name != self.device_name and name in self.devices
                and event.data_table.cursor_row == event.data_table.get_row_index(name)):
            self.select_host(name)

    @on(DataTable.RowSelected, "#hosts")
    def open_host(self, event):
        if event.row_key.value in self.devices:
            if self.device_name != event.row_key.value:
                self.select_host(event.row_key.value)
            self.navigate("guide")

    def select_host(self, name, *, reset=False):
        changed = reset or name != self.device_name
        if changed:
            # A reused inventory name can now point at another endpoint or profile.
            self.auto_selection = self.compose_source_host = self.usb_source_host = None
            self.compose_workspace = None
            self.show_all_steps = False
            self.wizard_stage = 0
            self.advanced = False
            defaults = periphery_path_defaults(name, self.storage.mount_host) if name else {}
            for field in ("options", "sudo-password", *FIELDS):
                self.query_one(f"#{field}", Input).value = defaults.get(field, "")
            self.query_one("#argument", Input).value = "zero" if self.selected_action in {"pangolin", "routes"} else ""
            self.query_one("#interactive", Switch).value = False
            self.query_one("#portabase-purge", Checkbox).value = False
            self.query_one("#wifi-band", Select).clear()
        self.device_name = name
        device = self.devices.get(name)
        if not device and self.section not in {"advanced", "maintenance"}:
            self.section = "dashboard"
        self.refresh_primary_row(self.default_screen)
        self.render_profile_details(self.default_screen, device)
        self.query_one("#dashboard-host", Static).update(name or "Your hosts")
        self.query_one("#edit-host-profile", Button).disabled = not device
        self.query_one("#start-add", Button).display = not device
        self.query_one("#dashboard-actions", Horizontal).display = bool(device)
        self.query_one("#dashboard-storage-card", Vertical).display = bool(device)
        self.query_one("#dashboard-storage", Static).update(
            f"{self.storage.name} · Primary NAS" if self.storage.user
            else "Primary NAS is unset"
        )
        self.refresh_checkpoint()
        self.show_section(reset=changed)

    def render_profile_details(self, screen, device):
        address = screen.query_one("#dashboard-address", Static)
        address.display = bool(device)
        summary = "No host selected"
        if device:
            profile = self.profile_text(device)
            summary = Text.assemble(
                f"{device['name']}  ·  ", profile, f"  ·  {device['ssh_user']}@{device['host']}:{device['ssh_port']}"
            )
            address.update(Text.assemble(profile, f" · {device['host']}"))
        screen.query_one("#device-summary", Static).update(summary)

    def refresh_checkpoint(self, *, follow=False):
        run = self.runs.latest(self.device_name) if self.device_name else None
        device = self.devices.get(self.device_name)
        previous = self.recommended
        if not device:
            self.recommended = "open"
            title, hint = "Add your first host", "Enter its profile and SSH details to get started."
        elif not run:
            self.recommended = "open"
            title, hint = "Start provisioning", "Start a run to track checks and resume from your last checkpoint."
        elif run["next_step"] is None:
            self.recommended = "current"
            title, hint = "Provisioning complete", "Open History to see the run, or choose a maintenance action."
        else:
            step = run["next_step"]
            stages = NAS_STEPS if device["profile"] == NAS_PROFILE else STEPS
            title, self.recommended, hint = GUIDE[step]
            if step == "nas-prepare" and not self.runs.component_completed(run["id"], "system"):
                title, self.recommended = "Prepare QTS and Entware", "prepare"
                hint = "Set up Entware and Python, then continue to Docker and Compose."
            elif device["profile"] == NAS_PROFILE:
                if (step == "komodo-registration" and os.environ.get("ONBOARDRR_BAO_URL")
                        and not self.runs.component_completed(run["id"], "openbao-agent")):
                    title, self.recommended = "Configure the OpenBao agent", "openbao-agent"
                    hint = "Deploy the agent through Container Station to fetch Compose variables."
                elif step == "periphery":
                    hint = "Check Container Station's local storage and connect Periphery to Komodo."
            if step == "komodo-stacks":
                resources = self.runs.show(run["id"])["resources"]
                if not any(item["kind"] == ResourceKind.PANGOLIN_SITE for item in resources):
                    title, self.recommended = "Create the Pangolin site", "pangolin"
                    hint = "Apply the Newt enrollment to provision its credentials before deploying the stacks."
                else:
                    remaining = [key for key in automatic.BASELINE_COMPONENTS
                                 if not self.runs.component_completed(run["id"], key)]
                    if remaining:
                        self.recommended = remaining[0]
                        title = ACTIONS[self.recommended].label
            state = "Resume at step" if run["status"] == "failed" else "Step"
            title = f"{state} {stages.index(step) + 1}/{len(stages)} · {title}"
        self.query_one("#checkpoint", Static).update(title)
        self.query_one("#guide-hint", Static).update(hint)
        self.query_one("#dashboard-checkpoint", Static).update(title)
        self.query_one("#dashboard-hint", Static).update(hint)
        self.query_one("#dashboard-guide", Button).label = {
            "open": "Start", "current": "View run",
        }.get(self.recommended, "Resume")
        if follow and self.section == "guide" and self.selected_action == previous:
            self.show_section(reset=True)

    def available_actions(self, section):
        """Use the same profile and inventory restrictions in menus and search."""
        device = self.devices.get(self.device_name)
        has_nas = not self.query_one("#storage-nas", Select).disabled
        return tuple(key for key in SECTIONS[section][1]
                     if (has_nas if key == "storage-nas"
                         else key in DEVICELESS or (device and device["profile"] in ACTIONS[key].profiles)))

    def show_section(self, *, reset=False, action=None):
        device = self.devices.get(self.device_name)
        self.default_screen.set_class(self.section == "dashboard", "dashboard-view")
        keys = self.available_actions(self.section)
        for name in SECTIONS:
            if name == "dashboard":
                continue
            button = self.query_one(f"#section-{name}", Button)
            button.set_class(name == self.section, "selected")
            button.disabled = not device and name not in {"dashboard", "advanced", "maintenance"}

        guide = self.section == "guide"
        control = self.query_one("#command", Select)
        manual = guide and bool(device) and self.show_all_steps
        self.query_one("#checkpoint", Static).display = guide and not manual
        other = self.query_one("#other-steps", Button)
        other.display = guide and bool(device)
        other.label = "Resume" if manual else "Steps"
        control.display = bool(keys) and (manual or self.section in {"automatic", "maintenance", "history"})
        if not keys:
            self.update_controls("open")
            self.render_wizard()
            return
        default = self.recommended if guide else keys[0]
        if self.section == "maintenance" and device and device["profile"] == NAS_PROFILE:
            default = "wud"
        if action not in keys:
            action = self.selected_action if not reset and self.selected_action in keys else default
        if self.command_keys != keys:
            labels = {"auto-install": "Install", "auto-uninstall": "Uninstall"}
            control.set_options([(labels.get(key, ACTIONS[key].label), key) for key in keys])
            self.command_keys = keys
        control.value = action
        self.update_controls(action)
        self.render_wizard()
        if reset:
            self.query_one("#controls", VerticalScroll).scroll_home(animate=False)

    @on(Button.Pressed, ".section-tab")
    def change_section(self, event):
        self.navigate(event.button.id.removeprefix("section-"))

    def navigate(self, section, action=None):
        self.default_screen.remove_class("output-focus")
        self.section = section
        self.advanced = False
        self.show_all_steps = section == "guide" and action is not None
        self.wizard_stage = 0
        self.show_section(reset=True, action=action)
        if section == "dashboard" and self.device_name:
            self.query_one("#hosts", DataTable).focus()
        elif action is None and section in {"maintenance", "history"}:
            self.query_one("#command", Select).focus()
        else:
            self.focus_action()

    @on(Button.Pressed, "#dashboard-actions Button")
    def choose_dashboard_action(self, event):
        section, action = {
            "dashboard-guide": ("guide", None),
            "dashboard-wizard": ("automatic", None),
            "dashboard-compose": ("maintenance", "compose"),
            "dashboard-maintenance": ("maintenance", None),
            "dashboard-history": ("history", "history"),
        }[event.button.id]
        self.navigate(section, action)

    def render_wizard(self):
        stages = ("components", "settings", "review")
        automatic_view = self.section == "automatic" and self.selected_action in AUTO_ACTIONS
        for index, stage in enumerate(stages):
            self.default_screen.set_class(automatic_view and index == self.wizard_stage, f"wizard-{stage}")
        if not automatic_view:
            return
        device = self.devices[self.device_name]
        self.render_wizard_heading(self.default_screen, device)
        self.query_one("#wizard-next", Button).label = "Review" if self.wizard_stage else "Continue"
        self.update_component_count()
        if self.wizard_stage == 2:
            selected = set(self.query_one("#auto-components", SelectionList).selected)
            operation = "Installation" if self.selected_action == "auto-install" else "Removal"
            lines = [f"{device['ssh_user']}@{device['host']}:{device['ssh_port']}",
                     f"{operation} · {len(selected)} selected · Preview to check before applying"]
            if self.selected_action == "auto-install" and "usb-storage" in selected:
                lines.append(f"USB volume · {self.query_one('#usb-device', Select).value}")
            lines.append("")
            lines.extend(f"• {label}" for label, key, _ in auto_checklist(self.selected_action, device) if key in selected)
            self.query_one("#wizard-review", Static).update("\n".join(lines))

    @on(SelectionList.SelectedChanged, "#auto-components")
    def update_component_count(self):
        items = self.query_one("#auto-components", SelectionList)
        self.query_one("#component-count", Static).update(
            f"{len(items.selected)} of {items.option_count} selected  ·  Space to toggle"
        )

    def render_wizard_heading(self, screen, device):
        labels = ("Components", "Settings", "Review")
        identity = Text()
        if self.wizard_stage:
            operation = "Install" if self.selected_action == "auto-install" else "Uninstall"
            identity.append(f"{operation} · ")
        identity.append(f"{device['name']} · ")
        identity.append_text(self.profile_text(device))
        identity.append("\n" + "  →  ".join(
            f"[{label}]" if index == self.wizard_stage else label for index, label in enumerate(labels)
        ))
        screen.query_one("#wizard-position", Static).update(identity)

    @on(Button.Pressed, "#wizard-back, #wizard-next, #wizard-review-back")
    def change_wizard_stage(self, event):
        self.move_wizard(forward=event.button.id == "wizard-next")

    def move_wizard(self, *, forward):
        selected = self.query_one("#auto-components", SelectionList).selected
        if forward and self.wizard_stage == 0:
            if not selected:
                self.set_form_error("Select at least one component.")
                return
            if "zerobyte-purge" in selected and "zerobyte" not in selected:
                self.set_form_error("Select Disconnect from Zerobyte before deleting its archives.")
                return
        if forward and self.wizard_stage == 1 and self.selected_action == "auto-install":
            band = self.query_one("#wifi-band", Select)
            options = self.query_one("#options", Input)
            if "wifi" in selected and band.value is Select.NULL:
                try:
                    flags = {token.partition("=")[0] for token in shlex.split(options.value)} if options.display else set()
                except ValueError as error:
                    self.set_form_error(str(error))
                    options.focus()
                    return
                if not has_option(flags, "--wifi-band"):
                    self.set_form_error("Choose a Wi-Fi band before reviewing the installation.")
                    band.focus()
                    return
            volume = self.query_one("#usb-device", Select)
            if "usb-storage" in selected and volume.value is Select.NULL:
                self.set_form_error("Load USB devices and select a volume.")
                (volume if volume.display else self.query_one("#load-usb-devices", Button)).focus()
                return
        self.set_form_error()
        if not forward and self.wizard_stage == 0:
            self.navigate("dashboard")
            return
        self.wizard_stage += 1 if forward else -1
        self.render_wizard()
        self.query_one("#controls", VerticalScroll).scroll_home(animate=False)
        self.focus_action()

    @on(Button.Pressed, "#search-actions")
    def action_open_palette(self):
        entries = [("dashboard", "Home"), ("add", "Add host")]
        if self.device_name:
            entries.extend((
                ("guide", "Resume provisioning"),
                ("auto-install", "Install components"),
                ("auto-uninstall", "Uninstall components"),
                ("compose", ACTIONS["compose"].label),
                ("history", "View history"),
                ("edit-profile", "Edit host profile"),
            ))
        entries.append(("maintenance", "Maintenance"))
        entries.append(("advanced", "Run a CLI command"))
        actions = dict(entries)
        for section in ("maintenance", "history", "guide"):
            for key in self.available_actions(section):
                actions.setdefault(key, ACTIONS[key].label)
        self.push_screen(ActionPalette(actions.items()), self.choose_palette_action)

    def choose_palette_action(self, action):
        if action == "add":
            self.action_add_device()
        elif action == "edit-profile":
            self.edit_device_profile()
        elif action:
            if action in SECTIONS and action != "history":
                self.navigate(action)
            else:
                section = next((name for name in ("automatic", "maintenance", "history", "guide")
                                if action in self.available_actions(name)), None)
                if section is None:
                    return
                self.navigate(section, action)

    @on(Select.Changed, "#storage-nas")
    def update_storage_address(self):
        self.query_one("#storage-ipv4", Input).clear()

    @on(Button.Pressed, "#other-steps")
    def toggle_steps(self):
        self.show_all_steps = not self.show_all_steps
        self.show_section(reset=not self.show_all_steps)
        if self.show_all_steps:
            self.query_one("#controls", VerticalScroll).scroll_home(animate=False)
            self.query_one("#command", Select).focus()
        else:
            self.focus_action()

    @on(Button.Pressed, "#start-ssh")
    def choose_ssh_install(self):
        self.show_all_steps = True
        self.show_section(action="bootstrap")
        self.focus_action()

    @on(Select.Changed, "#command")
    def change_command(self, event):
        control = self.query_one("#command", Select)
        if (event.value in ACTIONS and event.value != self.selected_action and control.display
                and event.value == control.value):
            self.update_controls(event.value)

    def refresh_periphery_paths(self):
        widget = self.query_one("#periphery-paths", Static)
        widget.display = self.selected_action == "verify-mounts" and bool(self.device_name)
        if widget.display:
            name = self.device_name
            widget.update(f"Compose · ~/.docker/compose/compose.baseline.yml\n"
                          f"Local Docker volume · {name}_periphery_data")

    @on(Select.Changed, "#ssh-key")
    def change_ssh_key(self, event):
        fields = self.query_one("#ssh-key-fields", Vertical)
        custom = self.query_one("#public-key", Input)
        custom.display = fields.display and event.value == CUSTOM_SSH_KEY
        self.set_form_error()
        if custom.display and event.select.has_focus:
            custom.focus()

    def set_form_error(self, message=""):
        error = self.query_one("#form-error", Static)
        error.update(message)
        error.display = bool(message)

    def update_controls(self, key):
        action = ACTIONS[key]
        changed = key != self.selected_action
        if changed and self.selected_action == "router-dns":
            self.workers.cancel_group(self, "dns-detection")
            self.query_one("#detect-dns", Button).disabled = False
        self.selected_action = key
        self.set_form_error()
        self.refresh_periphery_paths()
        if changed:
            self.advanced = False
        device = self.devices.get(self.device_name)
        available = bool(device) or key in DEVICELESS
        automated = key in AUTO_ACTIONS and bool(device)
        components = self.query_one("#auto-components", SelectionList)
        components.display = automated
        compose_files = self.query_one("#compose-files", SelectionList)
        if not self.device_name or self.compose_source_host != self.device_name:
            if compose_files.option_count:
                compose_files.clear_options()
            self.compose_workspace = None
        self.query_one("#load-compose-files", Button).display = key == "compose"
        compose_files.display = bool(key == "compose" and self.compose_workspace and compose_files.option_count)
        workspace_info = self.query_one("#compose-workspace", Static)
        workspace_info.display = bool(key == "compose" and self.compose_workspace)
        workspace_info.update(
            (self.compose_workspace + (" · No Compose files" if not compose_files.option_count else ""))
            if self.compose_workspace else ""
        )
        if automated and self.auto_selection != (self.device_name, key):
            components.clear_options()
            components.add_options(auto_checklist(key, device))
            components.highlighted = 0 if components.option_count else None
            self.auto_selection = (self.device_name, key)
        self.query_one("#wifi-band", Select).display = available and (
            key == "wifi" or key == "auto-install" and "wifi" in components.selected
        )
        usb = available and (key in USB_ACTIONS or key == "auto-install" and "usb-storage" in components.selected)
        usb_picker = self.query_one("#usb-device", Select)
        if not self.device_name or self.usb_source_host != self.device_name:
            usb_picker.set_options([])
            self.usb_source_host = None
        self.query_one("#load-usb-devices", Button).display = bool(usb)
        usb_picker.display = bool(usb and self.usb_source_host)
        guided = self.section == "guide" and (not device or key == self.recommended)
        self.query_one("#guide-hint", Static).display = guided
        self.query_one("#start-ssh", Button).display = guided and available and key == "preflight"
        action_hint = self.query_one("#action-hint", Static)
        hint = ACTION_HINTS.get(key, "") if not guided else ""
        action_hint.update(hint)
        action_hint.display = bool(hint)
        argument = self.query_one("#argument", Input)
        argument.display = bool(action.field)
        field_changed = argument.placeholder != action.field
        if field_changed:
            argument.value = "zero" if key in {"pangolin", "routes"} else ""
        argument.placeholder = action.field
        self.query_one("#detect-dns", Button).display = key == "router-dns"
        self.query_one("#dns-detection", Static).display = key == "router-dns"
        if key == "router-dns" and field_changed:
            self.detect_dns()
        self.query_one("#storage-nas", Select).display = key == "storage-nas"

        nas_ssh = device and device["profile"] == NAS_PROFILE and (
            key in PREPARATION_ACTIONS or key in INSTALL_GROUPS or key in automatic.LEGACY_MONITORING or key == "register"
        )
        fields = ACTION_FIELDS.get(key, ())
        if key == "auto-install" and usb:
            fields += ("usb-mount-point",)
        if device and device["profile"] == NAS_PROFILE:
            fields = tuple(field for field in fields if field not in {"cifs-source", "nfs-source", "nfs-export"})
        if key == "auto-uninstall":
            selected = components.selected
            if "goku-mounts" in selected and device and device["profile"] != NAS_PROFILE:
                fields += ("cifs-source", "nfs-source")
            fields += tuple(field for choice, field in (
                ("ssh", "fallback-public-key"), ("files", "goku-compose-root"), ("purge", "goku-data-root"),
            ) if choice in selected)
        for name in FIELDS:
            self.query_one(f"#{name}", Input).display = name in fields
        self.query_one("#command-arguments", Vertical).display = available and bool(argument.display or fields)

        purge = self.query_one("#portabase-purge", Checkbox)
        purge.display = available and key == "portabase-sync"
        if changed:
            purge.value = False
        options = self.query_one("#options", Input)
        if changed:
            options.value = ""
        supports_options = key not in {"current", "history", "open", "unregister", "unregister-passkey", *ROUTER_ACTIONS}
        options.display = available and (key == "free" or self.advanced and supports_options)
        options.placeholder = ("e.g. list or run list ichigo" if key == "free"
                               else action.options or "Command options")
        needs_key = action.needs_key or nas_ssh or automated
        self.query_one("#ssh-key-fields", Vertical).display = bool(needs_key)
        key_selection = self.query_one("#ssh-key", Select)
        self.query_one("#public-key", Input).display = bool(needs_key and key_selection.value == CUSTOM_SSH_KEY)
        known_hosts = self.advanced and (needs_key or key in SSH_TRUST_ACTIONS)
        self.query_one("#known-hosts", Input).display = known_hosts
        self.query_one("#ssh-fields", Vertical).display = available and bool(needs_key or known_hosts)
        mode = self.query_one("#interactive", Switch)
        password = self.query_one("#sudo-password", Input)
        if changed:
            mode.value = False
            password.clear()
        password.display = available and key in SUDO_ACTIONS
        self.query_one("#mode", Horizontal).display = available and (
            key == "free" or self.advanced and supports_options and key not in SUDO_ACTIONS and key != "bootstrap"
        )
        self.query_one("#interactive-label", Label).update("Allow credential prompts")

        self.query_one("#buttons", Horizontal).set_class(not available, "unavailable")
        run = self.query_one("#run", Button)
        run.label = {
            "open": "Start provisioning",
            "bootstrap": "Install key",
            "stage": "Stage files",
            "history": "View history",
            "current": "View run",
            "router-pair": "Pair router",
        }.get(key, "Preview" if action.apply else "Run")
        apply_button = self.query_one("#apply", Button)
        apply_button.display = bool(action.apply)
        apply_button.label = {
            "preflight": "Verify SSH", "auto-install": "Install selection", "auto-uninstall": "Uninstall selection",
            "compose": "Apply and deploy",
            "storage-nas": "Use this NAS",
            "router-dns": "Apply DNS servers",
            "usb-storage": "Mount USB volume", "unmount-usb": "Unmount USB volume", "format-usb": "Format as ext4",
            "wifi-sync": "Sync IP and stacks",
        }.get(key, "Apply")
        advanced_button = self.query_one("#advanced-options", Button)
        advanced_button.display = supports_options and key != "free" and not automated
        advanced_button.label = "Hide" if self.advanced else "Options"
        self.query_one("#wizard-options", Button).label = "Hide options" if self.advanced else "Options"

    @on(SelectionList.SelectedChanged, "#auto-components")
    def change_auto_components(self):
        if self.selected_action in AUTO_ACTIONS:
            self.update_controls(self.selected_action)

    @on(Button.Pressed, "#advanced-options, #wizard-options")
    def toggle_options(self):
        self.advanced = not self.advanced
        self.update_controls(self.selected_action)
        if self.advanced:
            self.query_one("#options", Input).focus()

    def selected_public_key(self):
        value = self.query_one("#ssh-key", Select).value
        if value == CUSTOM_SSH_KEY:
            return self.query_one("#public-key", Input).value.strip()
        return value if isinstance(value, str) else ""

    @on(Button.Pressed, "#detect-dns")
    def detect_dns(self):
        button = self.query_one("#detect-dns", Button)
        if button.disabled or self.selected_action != "router-dns":
            return
        button.disabled = True
        self.query_one("#dns-detection", Static).update("Checking inventory hosts for DNS…")
        scan = partial(self.load_dns_servers, self.query_one("#argument", Input).value)
        self.run_worker(scan, group="dns-detection")

    async def load_dns_servers(self, original):
        button = self.query_one("#detect-dns", Button)
        status = self.query_one("#dns-detection", Static)
        argument = self.query_one("#argument", Input)
        try:
            servers = (await asyncio.to_thread(discover_dns, self.database))["servers"]
        except (OSError, ValueError, sqlite3.Error) as error:
            status.update(f"DNS detection failed · {error}")
        else:
            if servers:
                status.update("Detected · " + ", ".join(f"{server['host']} ({server['address']})" for server in servers))
                if self.selected_action == "router-dns" and argument.value == original:
                    argument.value = ",".join(server["address"] for server in servers)
            else:
                status.update("No DNS servers detected on inventory hosts.")
        button.disabled = False

    def validate_form_target(self, device):
        """A command resolves its device by name again, including after a modal confirmation."""
        if device and self.inventory.get(device["name"]) != device:
            raise ValueError("Host settings changed. Press F5 and review the selection.")

    @on(Button.Pressed, "#load-compose-files")
    def load_compose_files(self):
        if self.active:
            self.notify("A command is already running.", severity="warning")
            return
        try:
            device = self.devices.get(self.device_name)
            self.validate_form_target(device)
            args = command_args(
                "compose", device, "--list-files",
                public_key=self.selected_public_key(), known_hosts=self.query_one("#known-hosts", Input).value.strip(),
            )
        except (OSError, ValueError, sqlite3.Error) as error:
            self.set_form_error(str(error))
            return
        self.launch(args, False)

    @on(Button.Pressed, "#load-usb-devices")
    def load_usb_devices(self):
        if self.active:
            return
        try:
            device = self.devices.get(self.device_name)
            self.validate_form_target(device)
            args = command_args(
                "usb-storage", device, "",
                public_key=self.selected_public_key(), known_hosts=self.query_one("#known-hosts", Input).value.strip(),
            )
        except (OSError, ValueError, sqlite3.Error) as error:
            self.set_form_error(str(error))
            return
        self.launch(args, False)

    @on(Button.Pressed, "#add-host, #start-add")
    def add_host(self):
        self.action_add_device()

    @on(Button.Pressed, "#edit-host-profile")
    def edit_device_profile(self):
        device = self.devices.get(self.device_name)
        if not device:
            return
        if self.active:
            self.notify("A command is already running.", severity="warning")
            return

        def after_edit(name):
            if name:
                self.refresh_hosts(name)

        self.push_screen(DeviceProfileScreen(self.inventory, device), after_edit)

    def action_add_device(self):
        def after_add(name):
            if name:
                self.section = "guide"
                self.action_close_results()
                self.refresh_hosts(name)
                self.focus_action()
        self.push_screen(AddDeviceScreen(self.inventory), after_add)

    def focus_action(self):
        if self.section == "dashboard":
            self.query_one("#dashboard-guide" if self.device_name else "#start-add", Button).focus()
            return
        if self.section == "automatic" and self.wizard_stage != 1:
            self.query_one("#auto-components" if self.wizard_stage == 0 else "#run").focus()
            return
        key_selection = self.query_one("#ssh-key", Select)
        if self.query_one("#ssh-key-fields", Vertical).display and key_selection.value is Select.NULL:
            key_selection.focus()
            return
        for selector in ("#argument", "#public-key"):
            field = self.query_one(selector, Input)
            if field.display and not field.value:
                field.focus(scroll_visible=True)
                return
        if self.selected_action == "compose":
            files = self.query_one("#compose-files", SelectionList)
            (files if files.display else self.query_one("#load-compose-files", Button)).focus()
            return
        if self.selected_action == "storage-nas":
            self.query_one("#storage-nas", Select).focus()
            return
        if self.query_one("#wifi-band", Select).display:
            self.query_one("#wifi-band", Select).focus()
            return
        if self.query_one("#load-usb-devices", Button).display:
            volumes = self.query_one("#usb-device", Select)
            (volumes if volumes.display else self.query_one("#load-usb-devices", Button)).focus()
            return
        options = self.query_one("#options", Input)
        if options.display and not options.value:
            options.focus()
            return
        button = self.query_one("#wizard-next" if self.section == "automatic" else "#run", Button)
        if not button.disabled:
            button.focus()

    @on(Button.Pressed, "#home")
    def action_focus_hosts(self):
        self.navigate("dashboard")

    def action_focus_output(self):
        if self.screen.has_class("output-focus"):
            self.action_close_results()
        else:
            self.open_results()

    def open_results(self):
        self.screen.add_class("output-focus")
        self.query_one("#output", Log).focus()

    @on(Button.Pressed, "#back-to-action")
    def action_close_results(self):
        if self.screen.has_class("output-focus"):
            self.screen.remove_class("output-focus")
            self.focus_action()

    def action_back(self):
        if self.screen.has_class("output-focus"):
            self.action_close_results()
        elif self.section == "automatic":
            self.move_wizard(forward=False)
        elif self.section != "dashboard":
            self.navigate("dashboard")

    def action_command_help(self):
        if not self.active:
            self.launch([*ACTIONS[self.selected_action].command, "--help"], False)

    def action_leave(self):
        if self.active:
            self.notify("Wait for the current command to finish.", severity="warning")
        else:
            self.exit()

    @on(Button.Pressed, "#run, #apply")
    def submit(self, event):
        if self.active:
            self.notify("A command is already running.", severity="warning")
            return
        key = self.selected_action
        device = self.devices.get(self.device_name)
        apply = event.button.id == "apply"
        latest = self.runs.latest(self.device_name) if key in {"current", "auto-install"} and device else None
        custom = self.query_one("#options", Input)
        options = custom.value if custom.display else ""
        mode = self.query_one("#interactive", Switch)
        mode_visible = self.query_one("#mode", Horizontal).display
        sudo_field = self.query_one("#sudo-password", Input)
        sudo_secret = (sudo_field.value or None) if sudo_field.display else None
        format_target = None
        try:
            self.set_form_error()
            if key == "storage-nas":
                picker = self.query_one("#storage-nas", Select)
                device = self.devices.get(picker.value)
                if not device or device["profile"] != NAS_PROFILE:
                    picker.focus()
                    self.set_form_error("Select a NAS from the list.")
                    return
            flags = {token.partition("=")[0] for token in shlex.split(options)}
            if key == "portabase-sync":
                if has_option(flags, "--purge-backups"):
                    raise ValueError("Use the Portabase backup deletion checkbox.")
                if self.query_one("#portabase-purge", Checkbox).value:
                    options += " --purge-backups"
            if sudo_secret is not None:
                encode_password(sudo_secret)
                if "--ask-become-pass" not in flags:
                    options += " --ask-become-pass"
            if key == "compose":
                files = self.query_one("#compose-files", SelectionList).selected
                if not files or not self.compose_workspace:
                    raise ValueError("Load the Compose files and select which ones to update.")
                if has_option(flags, "--file", "--list-files", "--workspace", "--all", "--refresh", "--files-only"):
                    raise ValueError("Use the file picker to choose Compose files.")
                options += " --workspace " + shlex.quote(self.compose_workspace)
                options += "".join(" " + shlex.quote("--file=" + path) for path in files)
            selected = self.query_one("#auto-components", SelectionList).selected if key in AUTO_ACTIONS else []
            if key in AUTO_ACTIONS:
                if not selected:
                    raise ValueError("Select at least one component.")
                if has_option(flags, "--select"):
                    raise ValueError("Use the checklist to choose components.")
                if key == "auto-uninstall" and "zerobyte-purge" in selected and "zerobyte" not in selected:
                    raise ValueError("Select Disconnect from Zerobyte before deleting its archives.")
                if key == "auto-install":
                    groups = [tuple(install_components(choice, device)) for choice in selected]
                    if not all(groups):
                        raise ValueError("A selected component is unavailable for this profile. Refresh the host list.")
                    selected = [component for group in groups for component in group]
                options += "".join(f" --select {shlex.quote(component)}" for component in selected)
            if key == "wifi" or (key == "auto-install" and "wifi" in selected):
                band = self.query_one("#wifi-band", Select).value
                band_flag = "--band" if key == "wifi" else "--wifi-band"
                if isinstance(band, str) and band_flag not in flags:
                    options += f" {band_flag} " + shlex.quote(band)
            if key in USB_ACTIONS or "usb-storage" in selected:
                choice = self.query_one("#usb-device", Select).value
                if has_option(flags, "--usb-device", "--confirm-device"):
                    raise ValueError("Use the USB volume picker.")
                if not isinstance(choice, str) and (apply or "usb-storage" in selected):
                    raise ValueError("Load USB devices and select a volume.")
                if isinstance(choice, str):
                    options += " --usb-device " + shlex.quote(choice)
                    if apply and key == "format-usb":
                        format_target = choice
            for name, (flag, _) in FIELDS.items():
                field = self.query_one(f"#{name}", Input)
                if flag not in flags and field.display and field.value.strip():
                    options += " " + flag + " " + shlex.quote(field.value.strip())
            args = command_args(
                key, device, options, apply=apply,
                argument=self.query_one("#argument", Input).value.strip(),
                public_key=self.selected_public_key(),
                known_hosts=self.query_one("#known-hosts", Input).value.strip(),
                run_id=latest["id"] if latest else "",
            )
        except ValueError as error:
            self.set_form_error(str(error))
            self.focus_action()
            return
        interactive = (
            (mode_visible and mode.value)
            or args[0] == "bootstrap-key"
            or (key == "auto-install" and apply and "ssh" in selected
                and (not latest or latest["next_step"] == "ssh"))
            or (args[0] == "preflight" and "--use-key" not in args)
            or (args[0] == "wifi" and not {"--disable", "--sync"}.intersection(args) and "--apply" in args
                and not os.environ.get("ONBOARDRR_BAO_URL"))
            or ("--ask-become-pass" in args and sudo_secret is None)
        )

        def launch_if_confirmed(confirmed):
            if not confirmed:
                return
            if key not in DEVICELESS:
                try:
                    self.validate_form_target(device)
                except (OSError, ValueError, sqlite3.Error) as error:
                    self.set_form_error(str(error))
                    return
            launch_options = {"sudo_secret": sudo_secret} if sudo_secret is not None else {}
            self.launch(args, interactive, **launch_options)

        if format_target is not None:
            message = (f"Onboardrr will unmount this volume on {device['name']}, erase all data, "
                       f"and mount it as ext4.\n\n{format_target}")
            args.extend(("--confirm-device", format_target))
            dialog = ConfirmScreen(message, title="Format USB volume?", confirm_label="Format as ext4")
        elif apply and key == "portabase-sync" and "--purge-backups" in args:
            dialog = ConfirmScreen(
                f"Delete the backups of retired databases previously managed by Onboardrr on {device['name']}?",
                title="Delete retired backups?", confirm_label="Delete backups")
        elif apply and key in {"platform-sync", "auto-install"} and has_option(flags, "--activate-pg18"):
            dialog = ConfirmScreen(
                f"Start only the approved missing PostgreSQL 18 databases on {device['name']}? "
                "Confirm the data has been restored, the previous writer is isolated and authority is verified.",
                title="Confirm database activation", confirm_label="Start databases")
        elif apply and key == "retire-agent-credentials":
            dialog = ConfirmScreen(
                f"Revoke the managed Compose and Komodo SecretIDs for {device['name']}? "
                "The agents will need new credentials to sign in again. Existing tokens remain valid.",
                title="Revoke agent credentials?", confirm_label="Revoke credentials")
        elif apply and key == "auto-uninstall":
            title, label = "Uninstall components?", "Uninstall"
            warnings = [f"Remove the selected components from {device['name']}?"]
            if set(selected).intersection(automatic.CRITICAL_RETIREMENT):
                title, label = "Retire critical services?", "Retire selection"
                warnings.append(f"Archive critical definitions and remove stopped containers on {device['name']}. "
                                "Data volumes will be kept.")
            if "zerobyte-purge" in selected:
                title, label = "Delete Zerobyte archives?", "Delete archives"
                warnings.append("Delete local Zerobyte archives and dedicated snapshots. "
                                "Shared snapshots keep their retention policy.")
            warnings.extend(f"• {automatic.UNINSTALL[choice][0]}" for choice in selected)
            dialog = ConfirmScreen("\n".join(warnings), title=title, confirm_label=label)
        elif (apply and key != "auto-install") or key in CONFIRM:
            dialog = ConfirmScreen(shlex.join(["onboardrr", *args]))
        else:
            launch_if_confirmed(True)
            return
        self.push_screen(dialog, launch_if_confirmed)

    def launch(self, args, interactive, *, sudo_secret=None):
        if sudo_secret is not None and "--apply" in args:
            self.query_one("#sudo-password", Input).value = ""
        self.sequence += 1
        title = clean_output(shlex.join(args))
        job = Execution(self.sequence, title, monotonic(), allow_prompts=interactive,
                        step=ACTIONS[self.selected_action].label)
        self.executions.appendleft(job)
        self.active = job
        self.show_execution(job)
        self.open_results()
        self.update_execution_list()
        self.query_one("#run", Button).disabled = True
        self.query_one("#apply", Button).disabled = True
        launcher = Path(sys.argv[0])
        if getattr(sys, "frozen", False):
            executable = [sys.executable]
        elif launcher.name == "onboardrr" and launcher.is_file():
            executable = [str(launcher.resolve())]
        else:
            executable = [sys.executable, "-u", "-m", "onboardrr"]
        argv = [*executable, "--database", str(self.database), "--verbose", *args]
        self.run_worker(self.execute(job, argv, args, sudo_secret=sudo_secret), exit_on_error=False)

    def show_execution(self, job):
        self.viewing = job
        output = self.query_one("#output", Log)
        output.clear()
        write_log(output, job.output)
        self.render_status(job)

    def update_execution_list(self):
        selector = self.query_one("#execution", Select)
        selector.set_options([(Text(f"{job.number} · {job.title}"), job.number) for job in self.executions])
        if self.viewing:
            selector.value = self.viewing.number

    @on(Select.Changed, "#execution")
    def select_execution(self, event):
        job = next((item for item in self.executions if item.number == event.value), None)
        if job and job is not self.viewing:
            self.show_execution(job)

    def render_status(self, job):
        screen = self.screen_stack[0]
        status = screen.query_one("#status", Static)
        # The session selector already carries the command. Reserve this row
        # for the outcome and keep long argument lists available on hover.
        status.update(clean_output(job.status))
        status.tooltip = Text(job.title)
        screen.query_one("#execution", Select).tooltip = status.tooltip
        status.set_class(job.status.startswith(("Failed", "Action required")), "failed")
        status.set_class(job.status.startswith("Done"), "finished")
        detail = screen.query_one("#result-detail", Static)
        detail.display = bool(job.detail)
        detail.update(job.detail)
        detail.tooltip = Text(job.detail) if job.detail else None
        self.render_progress(job)

    def render_progress(self, job):
        screen = self.screen_stack[0]
        screen.query_one("#overall-caption", Static).update(f"Overall · {job.completed}/{job.total}")
        screen.query_one("#overall-progress", ProgressBar).update(total=job.total, progress=job.completed)
        caption = screen.query_one("#step-caption", Static)
        caption.update(job.step)
        caption.tooltip = Text(job.step)
        step = screen.query_one("#step-progress", ProgressBar)
        step.update(total=1 if job.step_done or job.ended else None, progress=int(job.step_done))

    def append_output(self, job, text):
        content = clean_output(text)
        if not content:
            return ""
        job.output = (job.output + content)[-OUTPUT_LIMIT:]
        if self.viewing is job:
            write_log(self.screen_stack[0].query_one("#output", Log), content)
        return content

    async def execute(self, job, argv, args, *, sudo_secret=None):
        target = self.devices.get(self.device_name)
        try:
            with password_pipe(sudo_secret) as descriptor:
                options = {}
                if descriptor is not None:
                    argc = len(args)
                    argv = [*argv[:-argc], "--sudo-password-fd", str(descriptor), *argv[-argc:]]
                    options = {"pass_fds": (descriptor,)}
                code = await self.run_captured(job, argv, **options)
        except (OSError, RuntimeError, ValueError) as error:
            self.append_output(job, f"\n{error}\n")
            code = 1
        finally:
            self.active = None
            self.query_one("#run", Button).disabled = False
            self.query_one("#apply", Button).disabled = False
        elapsed = monotonic() - job.started
        result = parse_report(job.stdout, job.output)
        job.stdout = None
        help_requested = any(flag in args for flag in ("-h", "--help"))
        usb_host = args[:2] == ["usb-storage", self.device_name]
        scan_usb = (usb_host and not help_requested and "--apply" not in args
                    and not any(arg.partition("=")[0] == "--usb-device" for arg in args))
        scan_compose = (args[:2] == ["compose-update", self.device_name] and "--list-files" in args
                        and not help_requested)
        summary, detail = command_outcome(code, result, GUIDE, help_requested=help_requested,
                                          scan_usb=scan_usb, scan_compose=scan_compose, detail=job.detail)
        if (scan_usb or scan_compose) and summary.startswith("Done") and (
            target != self.devices.get(self.device_name) or result.get("device", self.device_name) != self.device_name
        ):
            summary, detail = "Action required", "The host changed. Reload the selection before continuing."
        job.step_done = code == 0 and summary.startswith("Done")
        if not job.step_done and (scan_usb or scan_compose):
            if scan_usb:
                self.usb_source_host = None
            else:
                self.compose_source_host = None
                self.compose_workspace = None
            self.update_controls(self.selected_action)
        if detail:
            job.detail = clean_output(detail)
        if isinstance(result, dict):
            if (scan_usb and job.step_done and (self.selected_action in USB_ACTIONS
                    or (self.selected_action == "auto-install"
                        and "usb-storage" in self.query_one("#auto-components", SelectionList).selected))):
                volumes = result["usb_devices"]
                selector = self.query_one("#usb-device", Select)
                selector.set_options([
                    (Text(clean_output(f"{disk['size']} · {disk['label'] or disk['path'].rsplit('/', 1)[-1]} · "
                                       f"{disk['filesystem'] or 'unformatted'}{' · mounted' if disk['mountpoints'] else ''}")),
                     disk["path"])
                    for disk in volumes
                ])
                self.usb_source_host = self.device_name if volumes else None
                self.update_controls(self.selected_action)
                if volumes:
                    self.action_close_results()
                    selector.focus()
            if usb_host and result.get("status") in (
                "formatted", "format-incomplete", "unmounted", "already-unmounted",
            ):
                self.usb_source_host = None
                self.update_controls(self.selected_action)
            if scan_compose and job.step_done and self.selected_action == "compose":
                selector = self.query_one("#compose-files", SelectionList)
                previous = set(selector.selected) if self.compose_workspace == result["workspace"] else set()
                self.compose_source_host = self.device_name
                self.compose_workspace = result["workspace"]
                selector.clear_options()
                selector.add_options((Text(path), path, path in previous) for path in result["files"])
                selector.highlighted = 0 if selector.option_count else None
                self.update_controls("compose")
                self.action_close_results()
                if selector.option_count:
                    selector.focus()
            version = result.get("core_version")
            if (code == 0 and not detail and args[:3] == ["komodo", "register", self.device_name]
                    and "--apply" not in args and isinstance(version, str)):
                self.query_one("#version", Input).value = version
                job.detail = f"Detected Komodo version · {version}"
        fallback = "See the command output above."
        if code and (not job.detail or job.detail.endswith(fallback)):
            diagnostics = job.stderr or job.output
            reason = next((line.removeprefix("onboardrr: ") for line in reversed(diagnostics.splitlines())
                           if line.startswith("onboardrr: ")), "")
            if reason:
                job.detail = job.detail.removesuffix(fallback) + reason
        job.stderr = ""
        job.status = f"{summary} · {elapsed:.1f} s"
        job.ended = True
        if job.step_done:
            job.completed = job.total
        if self.viewing is job:
            self.render_status(job)
        if args[0] in {"add", "set-host", "set-profile"} or (
            args[0] == "set-storage-nas" and code == 0 and "--apply" in args
        ):
            if args[0] == "set-profile":
                self.auto_selection = None
            self.refresh_hosts(self.device_name)
        else:
            self.refresh_checkpoint(follow=True)
            if (code == 0 and self.section == "guide" and args[:2] == ["bootstrap-key", self.device_name]
                    and self.selected_action == "bootstrap"):
                self.show_section(reset=True)

    async def consume_events(self, job, reader, input_pipe):
        while line := await reader.readline():
            try:
                event = json.loads(line)
            except (ValueError, RecursionError):
                raise ValueError("Invalid terminal event.") from None
            if not isinstance(event, dict) or not isinstance(event.get("event"), str) or not event["event"]:
                raise ValueError("Invalid terminal event.")
            kind = event["event"]
            if kind == "input":
                field = event.get("field")
                if (not isinstance(field, str) or field not in PROMPT_LABELS
                        or input_pipe is None or input_pipe.is_closing()):
                    raise ValueError("This command requires a credential prompt.")
                answer = await self.push_screen_wait(ExecutionPrompt(field))
                if answer is None:
                    input_pipe.close()
                else:
                    input_pipe.write((answer + "\n").encode())
                    await input_pipe.drain()
            elif kind == "overall":
                total, completed = event.get("total"), event.get("completed")
                if type(total) is not int or type(completed) is not int:
                    raise ValueError("Invalid terminal progress event.")
                if 0 <= completed <= total and total > 0:
                    job.total, job.completed = total, completed
            elif kind == "step":
                if not isinstance(event.get("label"), str):
                    raise ValueError("Invalid terminal step event.")
                job.step = clean_output(event["label"]).strip()
                job.step_done = event.get("done") is True
            if self.viewing is job:
                self.render_progress(job)

    async def run_captured(self, job, argv, *, pass_fds=()):
        result = []
        result_size = 0
        job.stdout = ""

        async def consume(stream, *, structured):
            nonlocal result_size
            decoder = codecs.getincrementaldecoder("utf-8")("replace")
            while True:
                chunk = await stream.read(65536)
                content = decoder.decode(chunk, final=not chunk)
                displayed = self.append_output(job, content)
                if structured:
                    result_size += len(content)
                    if result_size <= RESULT_LIMIT:
                        result.append(content)
                else:
                    job.stderr = (job.stderr + displayed)[-OUTPUT_LIMIT:]
                if not chunk:
                    return

        read_fd, write_fd = os.pipe()
        with os.fdopen(read_fd, "rb") as stream:
            event_reader = asyncio.StreamReader()
            transport = None
            try:
                transport, _ = await asyncio.get_running_loop().connect_read_pipe(
                    lambda: asyncio.StreamReaderProtocol(event_reader), stream,
                )
                process = await asyncio.create_subprocess_exec(
                    *argv, stdin=asyncio.subprocess.PIPE if job.allow_prompts else asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                    env={**os.environ, EVENT_FD: str(write_fd), "PYTHONUNBUFFERED": "1"},
                    pass_fds=(*pass_fds, write_fd),
                )
            except BaseException:
                if transport is not None:
                    transport.close()
                raise
            finally:
                os.close(write_fd)

            tasks = [
                asyncio.create_task(consume(process.stdout, structured=True)),
                asyncio.create_task(consume(process.stderr, structured=False)),
                asyncio.create_task(self.consume_events(job, event_reader, process.stdin)),
            ]
            try:
                await asyncio.gather(*tasks)
                if result_size <= RESULT_LIMIT:
                    job.stdout = "".join(result)
                else:
                    job.detail = "Result is too large to display in full."
                return await process.wait()
            finally:
                transport.close()
                if process.stdin is not None:
                    process.stdin.close()
                if process.returncode is None:
                    try:
                        process.terminate()
                    except ProcessLookupError:
                        pass
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                await process.wait()
