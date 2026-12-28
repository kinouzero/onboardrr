"""Terminal dialogs and keyboard-searchable action picker."""

import sqlite3
import unicodedata
from typing import ClassVar

from textual import on
from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Label, OptionList, Select, Static
from textual.widgets.option_list import Option

from .inventory import NAS_PROFILE, PROFILE, PROFILES, SERVER_PROFILE
from .sudo_input import MAX_PASSWORD_BYTES

PROFILE_LABELS = {PROFILE: "Raspberry Pi", NAS_PROFILE: "NAS", SERVER_PROFILE: "Linux server"}


class SudoPasswordField(Input):
    def action_copy(self) -> None:
        pass

    def action_cut(self) -> None:
        self.delete_selection()


PROMPT_LABELS = {
    "ssh-password": "Initial SSH password",
    "sudo-password": "Host sudo password",
    "wifi-ssid": "Wi-Fi SSID",
    "wifi-passphrase": "Wi-Fi passphrase",
}


class ExecutionPrompt(ModalScreen[str | None]):
    BINDINGS: ClassVar[list[BindingType]] = [Binding("escape", "dismiss(None)", "Cancel", show=False)]

    def __init__(self, field):
        super().__init__()
        self.field = field

    def compose(self) -> ComposeResult:
        label = PROMPT_LABELS[self.field]
        secret = self.field != "wifi-ssid"
        with Vertical(classes="dialog"):
            yield Label(label, classes="dialog-title")
            yield SudoPasswordField(password=secret, max_length=MAX_PASSWORD_BYTES, id="execution-input")
            with Horizontal(classes="dialog-buttons"):
                yield Button("Cancel", id="cancel-prompt")
                yield Button("Continue", id="submit-prompt", variant="primary")

    def on_mount(self):
        self.query_one("#execution-input", Input).focus()

    @on(Button.Pressed, "#cancel-prompt")
    def cancel_prompt(self):
        self.dismiss(None)

    @on(Input.Submitted, "#execution-input")
    @on(Button.Pressed, "#submit-prompt")
    def submit_prompt(self):
        field = self.query_one("#execution-input", Input)
        if field.value and not any(character in field.value for character in "\r\n\0"):
            value = field.value
            field.clear()
            self.dismiss(value)


class ConfirmScreen(ModalScreen[bool]):
    BINDINGS: ClassVar[list[BindingType]] = [Binding("escape", "dismiss(False)", "Cancel", show=False)]

    def __init__(self, message, *, title="Confirm command", confirm_label="Run"):
        super().__init__()
        self.message = message
        self.title_text = title
        self.confirm_label = confirm_label

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Label(self.title_text, classes="dialog-title")
            yield Static(self.message, markup=False, classes="command-preview")
            with Horizontal(classes="dialog-buttons"):
                yield Button("Cancel", id="cancel")
                yield Button(self.confirm_label, id="confirm", variant="warning")

    def on_mount(self):
        self.query_one("#cancel", Button).focus()

    def on_button_pressed(self, event: Button.Pressed):
        self.dismiss(event.button.id == "confirm")


class AddDeviceScreen(ModalScreen[str | None]):
    BINDINGS: ClassVar[list[BindingType]] = [Binding("escape", "dismiss(None)", "Cancel", show=False)]

    def __init__(self, inventory):
        super().__init__()
        self.inventory = inventory

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Label("Add host", classes="dialog-title")
            yield Input(placeholder="Name · e.g. ichigo", id="name")
            yield Input(placeholder="SSH address · defaults to <name>.local", id="host")
            yield Input(placeholder="SSH username", id="user")
            yield Input(value="22", placeholder="SSH port", id="port", type="integer")
            yield Select([(PROFILE_LABELS[profile], profile) for profile in PROFILES],
                         value=PROFILE, allow_blank=False, id="profile")
            yield Static("", id="add-error", markup=False)
            with Horizontal(classes="dialog-buttons"):
                yield Button("Add", id="save", variant="primary")
                yield Button("Cancel", id="cancel")

    def on_mount(self):
        self.query_one("#name", Input).focus()

    @on(Input.Submitted)
    def next_field(self, event):
        fields = {"name": "host", "host": "user", "user": "port", "port": "profile"}
        self.query_one(f"#{fields[event.input.id]}").focus()

    def on_button_pressed(self, event: Button.Pressed):
        if event.button.id == "cancel":
            self.dismiss(None)
            return
        name, host, user = (self.query_one(f"#{field}", Input).value.strip() for field in ("name", "host", "user"))
        if not name or not user:
            self.query_one("#add-error", Static).update("Enter the host name and SSH username.")
            return
        try:
            item = self.inventory.add(
                name,
                host or None,
                user,
                int(self.query_one("#port", Input).value),
                self.query_one("#profile", Select).value,
            )
        except (OSError, ValueError, sqlite3.Error) as error:
            self.query_one("#add-error", Static).update(str(error))
        else:
            self.dismiss(item["name"])


class DeviceProfileScreen(ModalScreen[str | None]):
    BINDINGS: ClassVar[list[BindingType]] = [Binding("escape", "dismiss(None)", "Cancel", show=False)]

    def __init__(self, inventory, device):
        super().__init__()
        self.inventory = inventory
        self.device = device

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Label(f"Edit profile for {self.device['name']}", classes="dialog-title")
            yield Select([(PROFILE_LABELS[profile], profile) for profile in PROFILES],
                         value=self.device["profile"], allow_blank=False, id="profile")
            yield Static("", id="profile-error", markup=False)
            with Horizontal(classes="dialog-buttons"):
                yield Button("Save", id="save-profile", variant="primary")
                yield Button("Cancel", id="cancel-profile")

    def on_button_pressed(self, event: Button.Pressed):
        if event.button.id == "cancel-profile":
            self.dismiss(None)
            return
        try:
            item = self.inventory.set_profile(self.device["name"], self.query_one("#profile", Select).value)
        except (OSError, ValueError, sqlite3.Error) as error:
            self.query_one("#profile-error", Static).update(str(error))
        else:
            self.dismiss(item["name"])


def search_key(text):
    """Match Wi-Fi, wifi and equivalent accented spellings."""
    return "".join(char for char in unicodedata.normalize("NFKD", text.casefold()) if char.isalnum())


class ActionPalette(ModalScreen[str | None]):
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("escape", "dismiss(None)", "Close", show=False),
        Binding("up", "previous_option", "Previous", show=False),
        Binding("down", "next_option", "Next", show=False),
    ]

    def __init__(self, actions):
        super().__init__()
        self.entries = [(key, label, search_key(f"{label} {key}")) for key, label in actions]

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog", id="palette"):
            yield Label("Search actions", classes="dialog-title")
            yield Input(placeholder="e.g. compose, install, history…", id="palette-search")
            yield OptionList(id="palette-actions")
            yield Static("No matching action. Try a different search.", id="palette-empty")
            yield Label("↑ ↓  Choose    Enter  Open    Esc  Close", id="palette-help")

    def on_mount(self):
        self.query_one("#palette-search", Input).focus()
        self.show_matches("")

    def show_matches(self, query):
        words = [search_key(word) for word in query.split()]
        options = self.query_one("#palette-actions", OptionList)
        options.set_options(Option(label, id=key) for key, label, index in self.entries
                            if all(word in index for word in words))
        options.highlighted = 0 if options.option_count else None
        options.scroll_home(animate=False)
        self.query_one("#palette-empty").display = not options.option_count
        options.display = bool(options.option_count)

    @on(Input.Changed, "#palette-search")
    def filter_actions(self, event):
        self.show_matches(event.value)

    def action_previous_option(self):
        self.query_one("#palette-actions", OptionList).action_cursor_up()

    def action_next_option(self):
        self.query_one("#palette-actions", OptionList).action_cursor_down()

    @on(Input.Submitted, "#palette-search")
    def accept_search(self):
        option = self.query_one("#palette-actions", OptionList).highlighted_option
        if option is not None:
            self.dismiss(option.id)

    @on(OptionList.OptionSelected, "#palette-actions")
    def accept_option(self, event):
        self.dismiss(event.option_id)
