from dataclasses import dataclass


@dataclass(frozen=True)
class Tab:
    """One open browser tab. `index` is the position inside its window.

    The state fields come only from the browser extension. AppleScript leaves the defaults."""

    window_id: str
    tab_id: str
    index: int
    title: str
    url: str
    last_accessed: float | None = None  # milliseconds since the epoch
    active: bool = False
    pinned: bool = False
    audible: bool = False
    discarded: bool = False  # asleep: the page is unloaded until the tab is clicked
