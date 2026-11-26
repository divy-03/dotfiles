#!/usr/bin/env python3
"""Waybar modules: one clickable status dot per Herdr agent.

Waybar can't tell which part of a label was clicked, so every dot is its own
module ("slot"). Run without arguments, this polls Herdr, writes one JSON file
per slot and signals Waybar to re-read them. Unused slots get empty text, which
hides them; so do all slots when the Herdr server isn't running.

With "focus N" (a click on slot N), jumps to that slot's agent.
"""
import html
import json
import os
import re
import shutil
import subprocess
import sys
import time

COLORS_CSS = os.path.expanduser("~/.config/waybar/colors.css")
INTERVAL = 1
# Waybar inherits Hyprland's PATH, which lacks ~/.local/bin, so a bare "herdr"
# is only found when waybar was started from a shell.
HERDR = shutil.which("herdr") or os.path.expanduser("~/.local/bin/herdr")
# These three must match the custom/herdr#N modules in the waybar config.
SLOTS = 10
SIGNAL = 8
STATE_DIR = os.path.join(os.environ.get("XDG_RUNTIME_DIR", "/tmp"), "herdr-waybar")

# status -> (glyph, theme color name), matching Herdr's sidebar dots
STYLES = {
    "working": ("●", "yellow"),
    "blocked": ("●", "red"),
    "done": ("●", "teal"),
    "idle": ("○", "green"),
    "unknown": ("○", "overlay1"),
}


def theme():
    # Re-read by each new waybar instance; the theme hook restarts waybar.
    try:
        with open(COLORS_CSS) as f:
            return dict(re.findall(r"@define-color\s+(\w+)\s+(#\w+);", f.read()))
    except OSError:
        return {}


def snapshot():
    try:
        out = subprocess.run([HERDR, "api", "snapshot"], capture_output=True,
                             text=True, timeout=3, check=True).stdout
        result = json.loads(out)["result"]
        return result.get("snapshot", result)
    except (OSError, subprocess.SubprocessError, ValueError, KeyError):
        return None


def span(text, color, extra=""):
    attr = f' foreground="{color}"' if color else ""
    return f"<span{attr}{extra}>{text}</span>"


def render(snap, colors):
    """One (module output, pane to focus) pair for every slot."""
    empty = ({"text": ""}, None)
    if not snap or not snap.get("agents"):
        return [empty] * SLOTS
    tabs = {t["tab_id"]: t for t in snap.get("tabs", [])}
    spaces = {w["workspace_id"]: w for w in snap.get("workspaces", [])}

    def order(agent):
        return (spaces.get(agent["workspace_id"], {}).get("number", 0),
                tabs.get(agent["tab_id"], {}).get("number", 0),
                agent["pane_id"])

    agents = sorted(snap["agents"], key=order)
    # With too many agents, the last slot counts the ones left over.
    shown = agents if len(agents) <= SLOTS else agents[:SLOTS - 1]

    slots, previous = [], None
    for agent in shown:
        space = agent["workspace_id"]
        status = agent.get("agent_status", "unknown")
        glyph, name = STYLES.get(status, STYLES["unknown"])
        label = html.escape(str(tabs.get(agent["tab_id"], {}).get("label", "?")))
        dot = span(glyph, colors.get(name), ' size="120%"')
        text = f"{label}\u2009{dot}"
        if previous is not None and space != previous:
            text = span("│ ", colors.get("surface2")) + text
        previous = space

        where = spaces.get(space, {}).get("label", space)
        title = agent.get("terminal_title_stripped", "")
        tooltip = (
            span(glyph, colors.get(name))
            + f" <b>{html.escape(where)}</b> · {label}  "
            + f"{html.escape(agent.get('agent', 'agent'))} · {status}"
            + (f"\n    {html.escape(title)}" if title else ""))

        classes = [status]
        # Highlight the focused pane, as Herdr highlights its sidebar row.
        if agent["pane_id"] == snap.get("focused_pane_id"):
            classes.append("focused")
        slots.append(({"text": text, "tooltip": tooltip, "class": classes},
                      agent["pane_id"]))

    hidden = len(agents) - len(shown)
    if hidden:
        slots.append(({"text": f"+{hidden}",
                       "tooltip": f"{hidden} more agents in Herdr"}, None))
    return slots + [empty] * (SLOTS - len(slots))


def slot_path(number, kind):
    return os.path.join(STATE_DIR, f"{number}.{kind}")


def write(path, content):
    # Replace atomically so waybar and clicks never read a half-written file.
    with open(path + ".tmp", "w") as f:
        f.write(content)
    os.replace(path + ".tmp", path)


def refresh_waybar():
    subprocess.run(["pkill", f"-RTMIN+{SIGNAL}", "-x", "waybar"])


def hyprctl(*args):
    return subprocess.run(["hyprctl", *args], capture_output=True, text=True,
                          timeout=3, check=True).stdout


def ancestors(pid):
    while pid > 1:
        yield pid
        try:
            with open(f"/proc/{pid}/stat") as f:
                # The command name may contain spaces, so split after it.
                pid = int(f.read().rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            return


def herdr_window():
    """The window whose process tree holds a Herdr client, if any."""
    windows = {w["pid"]: w for w in json.loads(hyprctl("clients", "-j"))}
    pids = subprocess.run(["pgrep", "-x", "herdr"], capture_output=True,
                          text=True).stdout.split()
    for pid in map(int, pids):
        # The server outlives the window it was started from, and clients
        # connected over SSH have no window here: neither leads to one.
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                if b"server" in f.read().split(b"\0"):
                    continue
        except OSError:
            continue
        for ancestor in ancestors(pid):
            if ancestor in windows:
                return windows[ancestor]
    return None


def focus(number):
    try:
        with open(slot_path(number, "pane")) as f:
            pane = f.read()
    except OSError:
        pane = ""
    window = herdr_window()
    if window is None:
        subprocess.run(["notify-send", "Herdr", "No Herdr window is open"])
        return
    active = json.loads(hyprctl("activewindow", "-j"))
    in_front = active.get("address") == window["address"]
    workspace = window["workspace"]["name"]
    # Like the special-workspace icons, clicking what is already in front puts
    # it away again. Any other dot switches Herdr to that agent.
    already_there = in_front and (
        not pane or (snapshot() or {}).get("focused_pane_id") == pane)
    if already_there:
        if workspace.startswith("special:"):
            hyprctl("dispatch", "togglespecialworkspace", workspace.split(":", 1)[1])
        return
    if pane:
        subprocess.run([HERDR, "agent", "focus", pane],
                       capture_output=True, timeout=3)
    if not in_front:
        hyprctl("dispatch", "focuswindow", f"address:{window['address']}")


def main():
    os.makedirs(STATE_DIR, exist_ok=True)
    parent, colors, last, tick = os.getppid(), theme(), None, 0
    # Stop once the waybar that started this is gone.
    while os.getppid() == parent:
        slots = render(snapshot(), colors)
        changed = slots != last
        if changed:
            for number, (output, pane) in enumerate(slots, 1):
                write(slot_path(number, "pane"), pane or "")
                write(slot_path(number, "json"), json.dumps(output) + "\n")
            last = slots
        # Signal once more shortly after starting, in case waybar was still
        # creating the slot modules the first time.
        if changed or tick == 2:
            refresh_waybar()
        tick += 1
        time.sleep(INTERVAL)


if __name__ == "__main__":
    try:
        if sys.argv[1:2] == ["focus"] and len(sys.argv) == 3:
            focus(int(sys.argv[2]))
        else:
            main()
    except KeyboardInterrupt:
        pass
