"""Linux deep application control (AT-SPI2 UI accessibility + D-Bus MPRIS2)."""

from paradox.apps.atspi_bridge import (
    click_app_element,
    focus_desktop_window,
    inspect_app_ui,
    list_desktop_windows,
    type_into_app_element,
    window_action,
)
from paradox.apps.cli_anything import (
    get_cli_hub_info,
    install_cli_anything,
    list_installed_cli_anything,
    run_cli_anything,
    search_cli_hub,
)
from paradox.apps.mpris import control_media, list_media_players

__all__ = [
    "list_desktop_windows",
    "focus_desktop_window",
    "inspect_app_ui",
    "click_app_element",
    "type_into_app_element",
    "window_action",
    "list_media_players",
    "control_media",
    "list_installed_cli_anything",
    "search_cli_hub",
    "get_cli_hub_info",
    "install_cli_anything",
    "run_cli_anything",
]
