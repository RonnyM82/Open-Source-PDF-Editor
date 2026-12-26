"""Find controls by name through Windows UI Automation.

Read-only: this module LOCATES things; ``winput`` does the clicking, so every
action is still a real mouse or keyboard event. Works on any program that
exposes accessibility (Qt, Win32 dialogs, Acrobat, browsers).
"""

from __future__ import annotations

import time
from collections.abc import Iterator

import comtypes
import comtypes.client

comtypes.client.GetModule("UIAutomationCore.dll")
from comtypes.gen import UIAutomationClient as _uia  # noqa: E402

_client = comtypes.client.CreateObject(_uia.CUIAutomation, interface=_uia.IUIAutomation)

_TYPES = {
    name.removeprefix("UIA_").removesuffix("ControlTypeId"): value
    for name, value in vars(_uia).items()
    if name.startswith("UIA_") and name.endswith("ControlTypeId")
}
_TYPE_NAMES = {value: name for name, value in _TYPES.items()}


class Element:
    """One control. Properties are read live; a vanished control reads empty."""

    def __init__(self, raw) -> None:
        self.raw = raw

    def _get(self, attribute: str, default):
        try:
            value = getattr(self.raw, attribute)
        except (comtypes.COMError, OSError):
            return default
        return default if value is None else value

    @property
    def name(self) -> str:
        return self._get("CurrentName", "")

    @property
    def help(self) -> str:
        """Tooltip or description, whichever the program exposes."""
        text = self._get("CurrentHelpText", "")
        if text:
            return text
        try:
            return self.raw.GetCurrentPropertyValue(30159) or ""  # FullDescription
        except (comtypes.COMError, OSError):
            return ""

    @property
    def type(self) -> str:
        return _TYPE_NAMES.get(self._get("CurrentControlType", 0), "?")

    @property
    def cls(self) -> str:
        return self._get("CurrentClassName", "")

    @property
    def id(self) -> str:
        return self._get("CurrentAutomationId", "")

    @property
    def enabled(self) -> bool:
        return bool(self._get("CurrentIsEnabled", 0))

    @property
    def focused(self) -> bool:
        return bool(self._get("CurrentHasKeyboardFocus", 0))

    @property
    def offscreen(self) -> bool:
        return bool(self._get("CurrentIsOffscreen", 1))

    @property
    def rect(self) -> tuple[int, int, int, int]:
        r = self._get("CurrentBoundingRectangle", None)
        return (0, 0, 0, 0) if r is None else (r.left, r.top, r.right, r.bottom)

    @property
    def visible(self) -> bool:
        left, top, right, bottom = self.rect
        return right > left and bottom > top and not self.offscreen

    @property
    def centre(self) -> tuple[int, int]:
        left, top, right, bottom = self.rect
        return (left + right) // 2, (top + bottom) // 2

    def _pattern(self, pattern_id: int, interface):
        try:
            raw = self.raw.GetCurrentPattern(pattern_id)
            return raw.QueryInterface(interface) if raw else None
        except (comtypes.COMError, OSError, ValueError):
            return None

    @property
    def value(self) -> str:
        """The text in an edit box or combo box."""
        pattern = self._pattern(_uia.UIA_ValuePatternId, _uia.IUIAutomationValuePattern)
        try:
            return (pattern.CurrentValue or "") if pattern else ""
        except (comtypes.COMError, OSError):
            return ""

    @property
    def checked(self) -> bool | None:
        """For tick boxes, radio buttons and toggle buttons; None if neither."""
        pattern = self._pattern(_uia.UIA_TogglePatternId, _uia.IUIAutomationTogglePattern)
        if pattern:
            return pattern.CurrentToggleState == 1
        pattern = self._pattern(
            _uia.UIA_SelectionItemPatternId, _uia.IUIAutomationSelectionItemPattern
        )
        return bool(pattern.CurrentIsSelected) if pattern else None

    def children(self) -> list[Element]:
        return _collect(self.raw, _uia.TreeScope_Children, _client.CreateTrueCondition())

    def find_all(self, type: str | None = None) -> list[Element]:
        condition = (
            _client.CreatePropertyCondition(_uia.UIA_ControlTypePropertyId, _TYPES[type])
            if type
            else _client.CreateTrueCondition()
        )
        return _collect(self.raw, _uia.TreeScope_Descendants, condition)

    def walk(self, depth: int = 0) -> Iterator[tuple[int, Element]]:
        yield depth, self
        for child in self.children():
            yield from child.walk(depth + 1)

    def __repr__(self) -> str:
        return f"<{self.type} {self.name!r} cls={self.cls} id={self.id} {self.rect}>"


def _collect(raw, scope: int, condition) -> list[Element]:
    try:
        found = raw.FindAll(scope, condition)
        return [Element(found.GetElement(i)) for i in range(found.Length)] if found else []
    except (comtypes.COMError, OSError):
        return []


def window(hwnd: int) -> Element:
    return Element(_client.ElementFromHandle(hwnd))


def focused() -> Element:
    return Element(_client.GetFocusedElement())


def matches(
    element: Element,
    name: str | None,
    help: str | None,
    cls: str | None,
    id: str | None,
    exact: bool,
) -> bool:
    def same(want: str | None, have: str) -> bool:
        if want is None:
            return True
        return want == have if exact else want.lower() in have.lower()

    return (
        same(name, element.name)
        and same(help, element.help)
        and (cls is None or element.cls == cls)
        and (id is None or id in element.id)
    )


def find(
    hwnds: int | list[int],
    name: str | None = None,
    *,
    type: str | None = None,
    help: str | None = None,
    cls: str | None = None,
    id: str | None = None,
    exact: bool = False,
    visible: bool = True,
    timeout: float = 5.0,
) -> Element | None:
    """The first matching control in a window (or several), or None in time."""
    roots = [hwnds] if isinstance(hwnds, int) else list(hwnds)
    end = time.monotonic() + timeout
    while True:
        for hwnd in roots:
            try:
                root = window(hwnd)
            except (comtypes.COMError, OSError):
                continue
            for element in [root, *root.find_all(type)]:
                if type is not None and element.type != type:
                    continue
                if matches(element, name, help, cls, id, exact) and (
                    not visible or element.visible
                ):
                    return element
        if time.monotonic() > end:
            return None
        time.sleep(0.15)


def dump(hwnd: int, limit: int = 400) -> str:
    """The control tree as text, for working out what to look for."""
    lines = []
    for depth, element in window(hwnd).walk():
        lines.append("  " * depth + repr(element) + (f" help={element.help!r}"))
        if len(lines) >= limit:
            break
    return "\n".join(lines)
