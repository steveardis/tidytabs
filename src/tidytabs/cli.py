"""Interactive command line: review tabs to close, organize tabs into windows, show what was learned."""

import argparse
import os
import sys
import time
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Protocol

from rich.console import Console
from rich.table import Table

from tidytabs.browser import Browser, BrowserError
from tidytabs.features import category
from tidytabs.extension import (
    BROWSER_DIRS,
    EXTENSION_DIR,
    ExtensionClient,
    ExtensionError,
    WindowGroups,
    bundled_extension_id,
    bundled_extension_version,
    color_for,
    install_native_host,
)
from tidytabs.history import History
from tidytabs.llm import (
    DEFAULT_DECISION_MODEL,
    DEFAULT_MODEL,
    MAX_EXAMPLES,
    Advisor,
    JevDecider,
    JevResult,
    local_window_names,
    redact_url,
    windows_in_order,
)
from tidytabs.models import Tab
from tidytabs.native_host import default_socket_dir
from tidytabs.schedule import schedule_off, schedule_on
from tidytabs.planner import (
    CLOSE_THRESHOLD,
    Suggestion,
    find_duplicates,
    group_by_category,
    plan_existing,
    plan_tidy,
    plan_windows,
    suggest,
)
from tidytabs.scorer import CloseScorer
from tidytabs.secrets import resolve_api_key

CLOSE_SUGGESTED = "Close the suggested tabs"
PICK = "Pick tabs one by one"
CLOSE_ALL = "Close all tabs in this group"
KEEP_ALL = "Keep all tabs in this group"
SKIP = "Skip this group (learn nothing)"
READ_LATER = "Save to read later and close"
READ_LATER_FOLDER = "tidytabs read later"
FINISH = "Stop the review here"

MIN_WINDOW_TABS = 5  # a smaller topic goes to the Other window
MAX_WINDOWS = 16
MIN_PLACE_CONFIDENCE = 0.6
OTHER = "Other"
IDLE_HOURS = 4
CANCEL = "Cancel"
MATCH_THRESHOLD = 0.5
MAX_RESULTS = 10


class Prompter(Protocol):
    def choose(self, message: str, options: list[str]) -> str: ...
    def pick(self, message: str, items: list[tuple[str, str, bool]]) -> list[str]: ...
    def confirm(self, message: str) -> bool: ...


class QuestionaryPrompter:
    def choose(self, message, options):
        import questionary
        return _require(questionary.select(message, choices=options).ask())

    def pick(self, message, items):
        import questionary
        choices = [questionary.Choice(label, value=value, checked=checked) for label, value, checked in items]
        return _require(questionary.checkbox(message, choices=choices).ask())

    def confirm(self, message):
        import questionary
        return bool(questionary.confirm(message, default=False).ask())


def _require(answer):
    if answer is None:  # Ctrl-C in questionary
        raise KeyboardInterrupt
    return answer


def _close_stats(history: History) -> str:
    return "\n".join(f"{s.category}: closed {s.closed}, kept {s.kept}" for s in history.category_stats())


def _optional_ai(console: Console, message: str, call):
    """Run an AI call. The AI is optional, so a failure prints a warning and returns None."""
    try:
        with console.status(message):
            return call()
    except Exception as e:
        console.print(f"[yellow]The AI call failed, so the learned scores decide: {e}[/]")
        return None


def _suggestions(tabs, history, scorer, ages, decider, console) -> dict[str, Suggestion]:
    """Jev decides each tab when it answers. Otherwise the learned scores decide."""
    result: JevResult | None = None
    if decider is not None:
        started = time.monotonic()
        result = _optional_ai(
            console,
            f"Asking {decider.model} about {len(tabs)} tabs...",
            lambda: decider.decide(tabs, history.recent_decisions(per_action=MAX_EXAMPLES // 2), _close_stats(history), ages),
        )
        if result is not None:
            console.print(
                f"[bold]{result.model}[/] rated {len(result.probabilities)} of {len(tabs)} tabs"
                f" in {time.monotonic() - started:.1f} s (cost ${result.cost:.4f})."
                " Unrated tabs stay open."
            )
    ai_close = None
    if result is not None:
        ai_close = {tid: f"Jev {p:.0%}" for tid, p in result.probabilities.items() if p >= CLOSE_THRESHOLD}
    return {s.tab.tab_id: s for s in suggest(tabs, scorer, ai_close, ages)}


def _table(title: str, columns: list[str]) -> Table:
    """A table whose first column is left-aligned and whose other columns are numbers."""
    table = Table(title=title)
    for i, col in enumerate(columns):
        table.add_column(col, justify="left" if i == 0 else "right")
    return table


def _label(tab: Tab, reason: str = "") -> str:
    title = (tab.title or tab.url)[:90]
    return f"{title}  [{reason}]" if reason else title


def run_review(browser, history: History, prompter: Prompter, advisor, console: Console, saver=None) -> None:
    """`saver` is the extension client, or None. With it, a group can be saved as bookmarks and closed."""
    now = datetime.now(timezone.utc)
    tabs = browser.list_tabs()
    history.mark_seen(tabs, now)
    ages = history.ages(tabs, now)
    scorer = CloseScorer(*history.feature_counts())
    suggestions = _suggestions(tabs, history, scorer, ages, advisor, console)
    dupes = find_duplicates(tabs)

    groups = group_by_category(tabs)
    groups.sort(key=lambda g: -sum(suggestions[t.tab_id].close for t in g.tabs))

    table = _table(f"{len(tabs)} tabs in {browser.name}, {len(dupes)} duplicates",
                   ["Group", "Tabs", "Suggested close", "Learned close %"])
    for g in groups[:25]:
        n_close = sum(suggestions[t.tab_id].close for t in g.tabs)
        mean_p = sum(suggestions[t.tab_id].probability for t in g.tabs) / len(g.tabs)
        table.add_row(g.name, str(len(g.tabs)), str(n_close), f"{mean_p:.0%}")
    console.print(table)

    to_close: list[Tab] = []
    to_keep: list[Tab] = []
    to_save: list[Tab] = []
    options = [CLOSE_SUGGESTED, PICK, CLOSE_ALL] + ([READ_LATER] if saver else []) + [KEEP_ALL, SKIP, FINISH]
    for g in groups:
        suggested = [t for t in g.tabs if suggestions[t.tab_id].close]
        console.print(f"\n[bold]{g.name}[/]: {len(g.tabs)} tabs, {len(suggested)} suggested for close")
        answer = prompter.choose(f"{g.name}: what do you want to do?", options)
        if answer == FINISH:
            break
        if answer == SKIP:
            continue
        if answer == READ_LATER:
            to_save += g.tabs
            continue
        if answer == CLOSE_SUGGESTED:
            chosen = {t.tab_id for t in suggested}
        elif answer == CLOSE_ALL:
            chosen = {t.tab_id for t in g.tabs}
        elif answer == KEEP_ALL:
            chosen = set()
        else:
            items = [(_label(t, suggestions[t.tab_id].reason), t.tab_id, suggestions[t.tab_id].close) for t in g.tabs]
            chosen = set(prompter.pick(f"{g.name}: select the tabs to close", items))
        to_close += [t for t in g.tabs if t.tab_id in chosen]
        to_keep += [t for t in g.tabs if t.tab_id not in chosen]

    if not to_close and not to_keep and not to_save:
        console.print("Nothing reviewed.")
        return
    question = f"Close {len(to_close) + len(to_save)} tabs now?"
    if to_save:
        question += f" ({len(to_save)} are saved to \"{READ_LATER_FOLDER}\" first.)"
    if (to_close or to_save) and not prompter.confirm(question):
        console.print("No tabs closed. Nothing recorded.")
        return

    saved = _save_for_later(saver, to_save, console)
    to_close = to_close + saved
    result = browser.close_tabs(to_close)
    missing = set(result.missing)
    # Duplicates and empty pages say nothing about the user's taste, so they are not learned from.
    learn_close = [t for t in to_close if t.tab_id not in missing and t.tab_id not in dupes]
    learn_keep = [t for t in to_keep if t.tab_id not in dupes]
    history.record(learn_close, "close", browser=browser.name, ages=ages)
    history.record(learn_keep, "keep", browser=browser.name, ages=ages)
    console.print(
        f"Closed {result.closed} tabs"
        + (f" ({len(missing)} were already gone)" if missing else "")
        + f". Learned from {len(learn_close)} closes and {len(learn_keep)} keeps."
    )


def _save_for_later(saver, tabs: list[Tab], console: Console) -> list[Tab]:
    """Save tabs as bookmarks in one folder for each day. Return the tabs that were saved.
    A tab that could not be saved stays open."""
    if not tabs:
        return []
    subfolder = date.today().isoformat()
    try:
        failed = saver.bookmark(tabs, READ_LATER_FOLDER, subfolder)
    except ExtensionError as e:
        console.print(f"[red]Could not save to read later, so those tabs stay open:[/] {e}")
        return []
    saved = [t for t in tabs if t.url not in failed]
    console.print(f"Saved {len(saved)} tabs to bookmarks: {READ_LATER_FOLDER} / {subfolder}.")
    if len(saved) < len(tabs):
        console.print(f"[yellow]{len(tabs) - len(saved)} tabs could not be saved, so they stay open.[/]")
    return saved


def _ai_groups(tabs: list[Tab], namer, placer, console: Console) -> dict[str, list[str]] | None:
    """A chat model names the windows, then Jev places each tab. Unsure tabs, tabs that fit no window,
    and topics with fewer than MIN_WINDOW_TABS tabs go to the Other window."""
    if namer is None or placer is None:
        return None
    started = time.monotonic()
    windows = _optional_ai(console, f"Asking {namer.model} to name windows...", lambda: namer.name_windows(tabs))
    if not windows:
        return None
    console.print(f"[bold]{namer.model}[/] named {len(windows)} windows in {time.monotonic() - started:.1f} s.")
    started = time.monotonic()
    placement = _optional_ai(console, f"Asking {placer.model} to place {len(tabs)} tabs...", lambda: placer.place(tabs, windows))
    if placement is None:
        return None
    sure = {tid: name for tid, (name, confidence) in placement.placements.items() if confidence >= MIN_PLACE_CONFIDENCE}
    console.print(
        f"[bold]{placement.model}[/] placed {len(placement.placements)} of {len(tabs)} tabs"
        f" in {time.monotonic() - started:.1f} s (cost ${placement.cost:.4f})."
        f" {len(tabs) - len(sure)} tabs that fit no window, or below {MIN_PLACE_CONFIDENCE:.0%} confidence,"
        f" go to the {OTHER} window."
    )
    groups: dict[str, list[str]] = {w.name: [] for w in windows[:MAX_WINDOWS] if w.name != OTHER}
    for tab in tabs:
        if sure.get(tab.tab_id) in groups:
            groups[sure[tab.tab_id]].append(tab.tab_id)
    return _with_other(tabs, {name: ids for name, ids in groups.items() if len(ids) >= MIN_WINDOW_TABS})


def _with_other(tabs: list[Tab], groups: dict[str, list[str]]) -> dict[str, list[str]]:
    """Put every tab that is in no group into one Other group, so no small windows remain."""
    grouped = {tid for ids in groups.values() for tid in ids}
    return {**groups, OTHER: [t.tab_id for t in tabs if t.tab_id not in grouped]}


def _existing_plans(tabs: list[Tab], namer, placer, console: Console, current: dict[str, str]):
    """Keep the current windows: describe each one, then move only tabs that clearly belong elsewhere.
    Return the move plans and the window descriptions, or None if the AI did not answer."""
    described = _optional_ai(
        console, f"Asking {namer.model} to describe your windows...", lambda: namer.describe_windows(tabs, current)
    )
    if not described:
        return None
    kept = [w for key, w in described.items() if not key.startswith("new:")]
    new = [w for key, w in described.items() if key.startswith("new:")]
    console.print(f"Keeping your {len(kept)} windows. Use --fresh to plan new windows from scratch.")
    if new:
        console.print(f"Proposed new windows, split from mixed windows: {', '.join(w.name for w in new)}.")
    window_of = {w.name: window_id for window_id, w in described.items()}
    started = time.monotonic()
    placement = _optional_ai(
        console, f"Asking {placer.model} to place {len(tabs)} tabs...", lambda: placer.place(tabs, list(described.values()))
    )
    if placement is None:
        return None
    console.print(
        f"[bold]{placement.model}[/] placed {len(placement.placements)} of {len(tabs)} tabs"
        f" in {time.monotonic() - started:.1f} s (cost ${placement.cost:.4f})."
        f" Tabs below {MIN_PLACE_CONFIDENCE:.0%} confidence stay where they are."
        f" Tabs that fit no window go to the {OTHER} window."
    )
    # Tabs that fit no window go to the Other window. If no window has that name, a new one is made.
    other_key = next((wid for wid, w in described.items() if w.name == OTHER), "new:other")
    names = {wid: w.name for wid, w in described.items()}
    names.setdefault(other_key, OTHER)
    placements = {}
    for tid, (name, conf) in placement.placements.items():
        if name is None:
            placements[tid] = (other_key, conf)
        elif name in window_of:
            placements[tid] = (window_of[name], conf)
    plans = plan_existing(tabs, placements, names, MIN_PLACE_CONFIDENCE)
    # A new window for only a few tabs is not worth it, so those tabs stay. Other is the exception.
    plans = [p for p in plans if p.target_window_id is not None or p.name == OTHER or len(p.tabs) >= MIN_WINDOW_TABS]
    return plans, {wid: w for wid, w in described.items() if not wid.startswith("new:")}


def _current_names(state: dict[str, WindowGroups]) -> dict[str, str]:
    return {window_id: g.title for window_id, g in state.items() if g.title}


def _apply_labels(browser, names: dict[str, str], state: dict[str, WindowGroups], console: Console) -> None:
    """Name each window with one tab group. Windows that hold several groups are the user's, so skip them."""
    labeled, skipped = 0, []
    for window_id, name in names.items():
        groups = state.get(window_id, WindowGroups(None, 0))
        if groups.count > 1:
            skipped.append(name)
            continue
        browser.label(window_id, name, color_for(name))
        labeled += 1
        if groups.title and groups.title != name:
            console.print(f"Renamed: {groups.title} -> {name}")
    message = f"Labeled {labeled} windows with a tab group."
    if skipped:
        message += f" Skipped {len(skipped)} windows that already hold several groups: {', '.join(skipped)}."
    console.print(message)


def run_organize(browser, history: History, prompter: Prompter, namer, placer, console: Console, fresh: bool = False) -> None:
    """`browser` is the extension client: it moves tabs without a reload.

    With 13 windows or fewer, the current windows are the groups, so a second run moves only
    misplaced tabs. With more windows, or with `fresh`, the AI plans new windows.
    At the end, each named window gets one tab group with its name."""
    tabs = [t for t in browser.list_tabs() if category(t) != "New Tab"]
    state = browser.window_groups()
    existing = None
    if not fresh and namer is not None and placer is not None and 2 <= len(windows_in_order(tabs)) <= MAX_WINDOWS + 1:
        existing = _existing_plans(tabs, namer, placer, console, _current_names(state))
    labels: dict[str, str] = {}
    if existing is not None:
        plans, described = existing
        labels = {window_id: w.name for window_id, w in described.items()}
    else:
        groups = _ai_groups(tabs, namer, placer, console)
        if not groups:
            big = [g for g in group_by_category(tabs) if len(g.tabs) >= MIN_WINDOW_TABS][:MAX_WINDOWS]
            groups = _with_other(tabs, {g.name: [t.tab_id for t in g.tabs] for g in big})
        plans = plan_windows(tabs, groups)

    for plan, result in _move_selected(browser, plans, prompter, console):
        # Fresh plans name every target window. Kept windows are already named, so only new ones are added.
        if result.window_id and (existing is None or plan.target_window_id is None):
            labels[result.window_id] = plan.name
    # Label after the moves: a tab that moves into a window does not join its group by itself.
    if labels:
        _apply_labels(browser, labels, state, console)


def _move_selected(browser, plans, prompter: Prompter, console: Console) -> list:
    """Show the plans, ask which to carry out, and move the tabs. Return (plan, result) pairs."""
    if not plans:
        console.print("Each tab is already in its window. Nothing to move.")
        return []
    table = _table("Proposed moves", ["Window", "Tabs to move", "Already there", "Target"])
    for p in plans:
        target = "existing window" if p.target_window_id else "new window"
        table.add_row(p.name, str(len(p.tabs)), str(p.staying), target)
    console.print(table)
    console.print("Moved tabs keep their pages. Nothing reloads.")

    items = [(f"{p.name} (move {len(p.tabs)} tabs)", p.name, True) for p in plans]
    chosen = set(prompter.pick("Select the windows to fill", items))
    selected = [p for p in plans if p.name in chosen]
    if not selected or not prompter.confirm(f"Move {sum(len(p.tabs) for p in selected)} tabs?"):
        console.print("Nothing moved.")
        return []
    done = []
    for p in selected:
        result = browser.move_tabs(p.tabs, p.target_window_id)
        where = "its existing window" if p.target_window_id else "a new window"
        gone = f" {len(result.missing)} tabs were already closed." if result.missing else ""
        console.print(f"{p.name}: moved {result.moved} tabs into {where}.{gone}")
        done.append((p, result))
    return done


def run_windows(browser, prompter: Prompter, namer, console: Console) -> None:
    """Name each window (with the AI also as a tab group), and bring the chosen window to the front."""
    tabs = browser.list_tabs()
    state = browser.window_groups()
    described = None
    if namer is not None:
        described = _optional_ai(
            console, f"Asking {namer.model} to describe your windows...",
            lambda: namer.describe_windows(tabs, _current_names(state)),
        )
    if described:  # this command does not move tabs, so proposed new windows are left out
        described = {wid: w for wid, w in described.items() if not wid.startswith("new:")}
        _apply_labels(browser, {window_id: w.name for window_id, w in described.items()}, state, console)
    described = described or local_window_names(tabs)
    by_window = windows_in_order(tabs)

    table = _table("Your windows", ["Window", "Tabs", "What is in it"])
    options = []
    for n, (window_id, w) in enumerate(described.items(), start=1):
        table.add_row(f"{n}. {w.name}", str(len(by_window[window_id])), w.description)
        options.append((f"{n}. {w.name} ({len(by_window[window_id])} tabs)", window_id))
    console.print(table)
    answer = prompter.choose("Bring which window to the front?", [label for label, _ in options] + [CANCEL])
    for label, window_id in options:
        if label == answer:
            browser.focus(window_id)


def _keyword_scores(tabs: list[Tab], query: str) -> dict[str, float]:
    words = [w for w in query.lower().split() if len(w) >= 3] or query.lower().split()
    scores = {}
    for t in tabs:
        text = f"{t.title} {t.url}".lower()
        hits = sum(w in text for w in words)
        if hits:
            scores[t.tab_id] = hits / len(words)
    return scores


def run_find(browser, prompter: Prompter, placer, query: str, console: Console) -> None:
    """Find open tabs that match the query, and bring the chosen tab to the front."""
    tabs = browser.list_tabs()
    scores = None
    if placer is not None:
        result = _optional_ai(console, f"Asking {placer.model} about {len(tabs)} tabs...", lambda: placer.match(tabs, query))
        if result is not None:
            scores = {tid: p for tid, p in result.probabilities.items() if p >= MATCH_THRESHOLD}
    if scores is None:
        scores = _keyword_scores(tabs, query)
    by_id = {t.tab_id: t for t in tabs}
    ranked = sorted(scores, key=lambda tid: -scores[tid])[:MAX_RESULTS]
    if not ranked:
        console.print(f"No open tab matches {query!r}.")
        return
    options = [
        (f"{n}. {by_id[tid].title[:70] or by_id[tid].url[:70]}  ({redact_url(by_id[tid].url)[:40]}, {scores[tid]:.0%})", tid)
        for n, tid in enumerate(ranked, start=1)
    ]
    answer = prompter.choose(f"Tabs that match {query!r}. Go to which one?", [label for label, _ in options] + [CANCEL])
    for label, tid in options:
        if label == answer:
            browser.focus(by_id[tid].window_id, tid)


COMMANDS = [
    ("review", "Show your tabs by group, suggest closes (Jev or your history), and close what you pick."),
    ("organize", "Sort tabs into windows by topic. Moves only misplaced tabs. Add --fresh to start over."),
    ("windows", "Show a title for each window, and bring the one you pick to the front."),
    ('find "crab meat recipe"', "Find an open tab by meaning, and bring it to the front."),
    ("tidy", "Close duplicate tabs and put tabs you have not used for 4 hours to sleep. No questions."),
    ("schedule on|off", "Run tidy every hour in the background, or stop it."),
    ("stats", "Show what you usually close and keep."),
    ("install-extension", "Register the browser extension helper. Needed by organize, windows, find, and tidy."),
]


def run_overview(console: Console, browser: str, history: History) -> None:
    console.print("[bold]tidytabs[/]: review, close, organize, and find your browser tabs.\n")
    table = Table(show_header=False, box=None, padding=(0, 2))
    for command, text in COMMANDS:
        table.add_row(f"tidytabs {command}", text)
    console.print(table)

    client = ExtensionClient(browser)
    if not client.available():
        extension = "not running (run tidytabs install-extension)"
    elif client.running_version() != bundled_extension_version():
        extension = f"outdated, reload it in {browser}://extensions"
    else:
        extension = "ready"
    key = "found" if resolve_api_key(os.environ) else "not found (AI is off, local rules only)"
    _, closed, kept = history.feature_counts()
    console.print(
        f"\nBrowser: {browser} (change with --browser chrome)"
        f"\nExtension: {extension}"
        f"\nOpenRouter key: {key}"
        f"\nLearned from: {closed} closes and {kept} keeps"
        "\n\nAdd --help for all options."
    )


def run_tidy(browser, console: Console, now_ms: float | None = None, dry_run: bool = False) -> None:
    """Close duplicates and empty new tab pages, and put idle tabs to sleep. No questions:
    one copy of each page always stays open, and sleeping tabs stay in place."""
    tabs = browser.list_tabs()
    plan = plan_tidy(tabs, now_ms if now_ms is not None else time.time() * 1000, IDLE_HOURS)
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
    if dry_run:
        console.print(f"{stamp} Would close {len(plan.close)} duplicate tabs and empty pages:")
        for t in plan.close[:20]:
            console.print(f"  {(t.title or t.url)[:90]}")
        console.print(f"Would put {len(plan.sleep)} tabs to sleep that were not used for {IDLE_HOURS} hours.")
        return
    closed = browser.close_tabs(plan.close)
    slept = browser.sleep_tabs(plan.sleep)
    console.print(
        f"{stamp} Closed {closed.closed} duplicate tabs and empty pages."
        f" Put {slept} tabs to sleep that were not used for {IDLE_HOURS} hours."
    )


def run_schedule(console: Console, words: list[str], browser: str) -> int:
    choice = words[0] if words else ""
    if choice == "on":
        path = schedule_on(browser=browser)
        console.print(f"tidy now runs every hour for {browser}. Log: {default_socket_dir() / 'tidy.log'}")
        console.print(f"[dim]Launch agent: {path}. Stop it with: tidytabs schedule off[/]")
        return 0
    if choice == "off":
        console.print("Stopped the hourly tidy." if schedule_off() else "No hourly tidy was scheduled.")
        return 0
    console.print("Use: tidytabs schedule on, or tidytabs schedule off")
    return 2


def run_stats(history: History, console: Console) -> None:
    stats = history.category_stats()
    if not stats:
        console.print("No decisions recorded yet. Run `tidytabs review` first.")
        return
    table = _table("What you close", ["Group", "Closed", "Kept", "Close rate"])
    for s in stats:
        table.add_row(s.category, str(s.closed), str(s.kept), f"{s.close_rate:.0%}")
    console.print(table)


def run_install(console: Console) -> int:
    written = install_native_host(default_socket_dir(), BROWSER_DIRS, bundled_extension_id())
    if not written:
        console.print("[red]Neither Brave nor Chrome is installed.[/]")
        return 1
    for path in written:
        console.print(f"Registered the native host: {path}")
    console.print(
        "Next, load the extension in each browser:\n"
        "  1. Open brave://extensions (or chrome://extensions) and turn on Developer mode.\n"
        f"  2. Click \"Load unpacked\" and select: {EXTENSION_DIR}\n"
        "  3. If the extension was loaded before, click its reload button."
    )
    return 0


def default_db() -> Path:
    base = os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share"
    return Path(base) / "tidytabs" / "history.db"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tidytabs", description="Review, close, and organize browser tabs.")
    parser.add_argument(
        "command", nargs="?", default=None,
        choices=["review", "organize", "windows", "find", "tidy", "schedule", "stats", "install-extension"],
    )
    parser.add_argument("query", nargs="*", help='find: what you look for, for example "crab meat recipe". schedule: on or off')
    parser.add_argument("--dry-run", action="store_true", help="tidy: show what would change, and change nothing")
    parser.add_argument("--fresh", action="store_true", help="organize: plan new windows from scratch")
    parser.add_argument("--browser", "-b", default=os.environ.get("TIDYTABS_BROWSER", "brave"), choices=["brave", "chrome"])
    parser.add_argument("--no-ai", action="store_true", help="do not send tabs to the AI")
    parser.add_argument("--model", default=os.environ.get("TIDYTABS_MODEL", DEFAULT_DECISION_MODEL),
                        help="OpenRouter decisions model that rates each tab (review) and places each tab (organize)")
    parser.add_argument("--group-model", default=os.environ.get("TIDYTABS_GROUP_MODEL", DEFAULT_MODEL),
                        help="OpenRouter chat model that names the windows (organize)")
    parser.add_argument("--db", type=Path, default=Path(os.environ.get("TIDYTABS_DB", default_db())))
    args = parser.parse_args(argv)

    console = Console()
    history = History(args.db)
    if args.command is None:
        run_overview(console, args.browser, history)
        return 0
    if args.command == "stats":
        run_stats(history, console)
        return 0
    if args.command == "install-extension":
        return run_install(console)
    if args.command == "schedule":
        return run_schedule(console, args.query, args.browser)
    if args.command == "find" and not args.query:
        console.print('Tell find what to look for, for example: tidytabs find "crab meat recipe"')
        return 2
    if args.command in {"organize", "windows", "find", "tidy"}:
        mover = ExtensionClient(args.browser)
        if not mover.available():
            console.print(mover.help_text())
            return 1
        running, bundled = mover.running_version(), bundled_extension_version()
        if running != bundled:
            console.print(mover.outdated_help(running, bundled))
            return 1

    if args.command == "tidy":
        try:
            run_tidy(mover, console, dry_run=args.dry_run)
        except ExtensionError as e:
            console.print(f"[red]Browser error:[/] {e}")
            return 1
        return 0

    key = None if args.no_ai else resolve_api_key(os.environ)
    if key is None and not args.no_ai:
        console.print("[dim]No OpenRouter key in OPENROUTER_API_KEY or the Keychain. Using local rules only.[/]")
    try:
        browser = Browser(args.browser)
        if args.command == "review":
            decider = JevDecider(key, args.model) if key else None
            client = ExtensionClient(args.browser)
            saver = client if client.available() and client.running_version() == bundled_extension_version() else None
            if saver is None:
                console.print("[dim]The extension is not ready, so \"read later\" is off for this review.[/]")
            run_review(browser, history, QuestionaryPrompter(), decider, console, saver=saver)
        elif args.command == "organize":
            namer = Advisor(key, args.group_model) if key else None
            placer = JevDecider(key, args.model) if key else None
            run_organize(mover, history, QuestionaryPrompter(), namer, placer, console, fresh=args.fresh)
        elif args.command == "windows":
            run_windows(mover, QuestionaryPrompter(), Advisor(key, args.group_model) if key else None, console)
        elif args.command == "find":
            run_find(mover, QuestionaryPrompter(), JevDecider(key, args.model) if key else None, " ".join(args.query), console)
    except (BrowserError, ExtensionError) as e:
        console.print(f"[red]Browser error:[/] {e}")
        return 1
    except KeyboardInterrupt:
        console.print("\nStopped. No more changes made.")
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
