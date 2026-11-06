import sublime
import sublime_plugin

import os
import re


# ------------------------------------------------------------------------------
# HIGHLIGHT MARKERS
# ------------------------------------------------------------------------------
#
# Colour parts of the manuscript by typing markers with a colour, locally
# (no Jev, no network):
#
#     > > > red From here to the end of the paragraph is red.
#
#     Only > > > blue this part < < < is blue.
#
# An opening marker followed by a closing marker colours everything in
# between, even across paragraphs. An opening marker without one colours up
# to the next blank line. Markers without a known colour, and closing markers
# on their own, do nothing.
# ------------------------------------------------------------------------------

SETTINGS_FILE = "AuthorTools.sublime-settings"

REGION_KEY = "author_tools_highlights"

DEFAULT_COLOURS = {
    "red": "region.redish",
    "orange": "region.orangish",
    "yellow": "region.yellowish",
    "green": "region.greenish",
    "cyan": "region.cyanish",
    "blue": "region.bluish",
    "purple": "region.purplish",
    "pink": "region.pinkish",

    "edit": "region.redish",
    "note": "region.yellowish",
    "reuse": "region.bluish",
    "keep": "region.greenish"
}

# The region keys drawn in each view, so colours removed from the text (or
# the settings) are erased too.
drawn_keys = {}

# Where the paragraph ends: a line break followed by a blank line.
PARAGRAPH_END_RE = re.compile(r"\n[ \t]*(?:\n|$)")

# Typing redraws after this pause, not on every key.
REDRAW_DELAY_MS = 150


def get_settings():
    return sublime.load_settings(SETTINGS_FILE)


def view_is_applicable(view):
    if view is None or not view.is_valid():
        return False

    if view.settings().get("is_widget"):
        return False

    extensions = get_settings().get("file_extensions", [".md"])
    extensions = [ext.lower() for ext in extensions]

    file_name = view.file_name()

    if file_name:
        return os.path.splitext(file_name)[1].lower() in extensions

    syntax = view.syntax()

    return syntax is not None and "markdown" in syntax.name.lower()


def marker_pattern(marker):
    """
    "> > >" also matches ">>>" and ">  > >": spaces in the marker are
    optional.
    """
    parts = [re.escape(part) for part in marker.split()]

    return r"[ \t]*".join(part for part in parts if part)


def find_highlights(text, open_marker, close_marker, colours):
    """
    Return {colour: [(begin, end), ...]} for every coloured opening marker.
    """
    open_pattern = marker_pattern(open_marker)
    close_pattern = marker_pattern(close_marker)

    if not open_pattern or not close_pattern or not colours:
        return {}

    # Longest first, so "pinkish" isn't matched as "pink".
    names = sorted(colours, key=len, reverse=True)
    marker_re = re.compile(
        r"(?P<open>{}[ \t]*(?P<colour>{})\b)|(?P<close>{})".format(
            open_pattern,
            "|".join(re.escape(name) for name in names),
            close_pattern
        ),
        re.IGNORECASE
    )
    markers = list(marker_re.finditer(text))
    found = {}
    index = 0

    while index < len(markers):
        marker = markers[index]
        index += 1

        if marker.group("open") is None:
            continue

        colour = marker.group("colour").lower()
        following = markers[index] if index < len(markers) else None

        if following is not None and following.group("close") is not None:
            end = following.end()
            index += 1
        else:
            paragraph_end = PARAGRAPH_END_RE.search(text, marker.end())
            end = paragraph_end.start() if paragraph_end else len(text)

        found.setdefault(colour, []).append((marker.start(), end))

    return found


def colour_scopes(settings):
    colours = settings.get("highlight_colours", DEFAULT_COLOURS)

    if not isinstance(colours, dict):
        colours = DEFAULT_COLOURS

    return {
        name.lower(): scope for name, scope in colours.items()
        if isinstance(name, str) and name.strip() and isinstance(scope, str)
    }


def erase_highlights(view):
    for key in drawn_keys.pop(view.id(), ()):
        view.erase_regions(key)


def redraw_highlights(view):
    if not view.is_valid():
        return

    settings = get_settings()

    if not settings.get("highlight_markers", True) or not view_is_applicable(view):
        erase_highlights(view)
        return

    colours = colour_scopes(settings)
    text = view.substr(sublime.Region(0, view.size()))
    found = find_highlights(
        text,
        settings.get("highlight_open", "> > >"),
        settings.get("highlight_close", "< < <"),
        colours
    )

    erase_highlights(view)
    keys = []

    # One key per colour: a key draws all its regions in one scope.
    for colour, spans in found.items():
        key = REGION_KEY + "_" + colour
        view.add_regions(
            key,
            [sublime.Region(begin, end) for begin, end in spans],
            colours[colour],
            "",
            sublime.DRAW_NO_OUTLINE
        )
        keys.append(key)

    drawn_keys[view.id()] = keys


class AuthorToolsHighlightListener(sublime_plugin.EventListener):

    def __init__(self):
        # The change count each pending redraw was scheduled for, per view.
        self.pending = {}

    def on_load_async(self, view):
        redraw_highlights(view)

    def on_activated_async(self, view):
        redraw_highlights(view)

    def on_modified_async(self, view):
        if not view_is_applicable(view):
            return

        change_count = view.change_count()
        self.pending[view.id()] = change_count

        def redraw():
            # Only the last edit in a burst of typing redraws.
            if self.pending.get(view.id()) == change_count:
                del self.pending[view.id()]
                redraw_highlights(view)

        sublime.set_timeout_async(redraw, REDRAW_DELAY_MS)

    def on_close(self, view):
        self.pending.pop(view.id(), None)
        drawn_keys.pop(view.id(), None)


def plugin_loaded():
    get_settings().add_on_change(REGION_KEY, redraw_all)
    redraw_all()


def plugin_unloaded():
    get_settings().clear_on_change(REGION_KEY)


def redraw_all():
    for window in sublime.windows():
        for view in window.views():
            redraw_highlights(view)
