import sublime
import sublime_plugin

import concurrent.futures
import hashlib
import json
import os
import re
import threading

from .ProseAnalysis import (
    DEFAULT_ENDPOINT,
    HEADING_RE,
    LAST_RAW,
    LENGTH_MODE,
    PACKAGE_NAME,
    SENTENCE_MODES,
    SHAPES_MODE,
    colour_mode,
    colour_word,
    find_paragraph_region,
    get_api_key,
    get_model,
    get_settings,
    paragraphs_in,
    plugin_enabled,
    post_decisions,
    sidecar_location,
    view_is_applicable
)


# ------------------------------------------------------------------------------
# SENTENCE LENGTH AND SENTENCE SHAPES
# ------------------------------------------------------------------------------
#
# Two colour modes (see "Author Tools: Colour Marks By…") that colour the
# sentences themselves instead of marking paragraphs in the margin:
#
#   Sentence length   short, medium, long and very long, by word count.
#                     Counted here: instant and free, whole manuscript.
#
#   Sentence shapes   delay, reversal, contrast, repetition, list, building
#                     and pile-on, after John Fox's "9 sentence shapes".
#                     Jev is asked about one sentence at a time, because
#                     the Decisions API answers for the text it is given
#                     and doesn't say where in it a pattern is.
#
# Both are drawn like the highlight markers: one region set per colour,
# in a colour every colour scheme defines.
#
# Shapes are only asked while the shapes mode is showing, so the other modes
# cost nothing extra:
#
#     Moving to a paragraph   its sentences are sent, a few at a time, once
#                             you rest there ("delay_ms"); sentences that
#                             were rated before are not sent again
#     "Scan Paragraph"        in this mode: every sentence of the paragraph
#                             (or of each selected paragraph) is sent
#                             again, ignoring earlier ratings
#
# Ratings are cached by the text of the sentence and the question, and
# saved beside the manuscript like the paragraph scores, in a file of their
# own (see "save_scores").
# ------------------------------------------------------------------------------

REGION_KEY_PREFIX = "author_tools_sentences_"

STATUS_KEY = "zx_author_tools_shapes"

# Typing redraws after this pause, and at most this often.
REDRAW_DELAY_MS = 300

# Requests in flight at once for one paragraph.
CONCURRENCY = 4


# ------------------------------------------------------------------------------
# SPLITTING TEXT INTO SENTENCES
# ------------------------------------------------------------------------------

WORD_RE = re.compile(r"[^\W_]+(?:['’-][^\W_]+)*")

# A line with nothing but a rule: "---", "***", "* * *".
RULE_RE = re.compile(r"^\s*([-*_])(?:\s*\1){2,}\s*$")

# ". ", "?!" and "..." with the quote marks, brackets and Markdown emphasis
# that may close the sentence: "Stop!" and (Done.) and *Never.*
TERMINAL_RE = re.compile(r"[.!?…]+[\"'”’»)\]*_]*")

# What may open the next sentence before its first letter.
OPENERS = "\"'“‘«([*_—–-"

# Title and initials before a full stop that does not end a sentence.
ABBREVIATIONS = {
    "mr", "mrs", "ms", "dr", "prof", "sr", "jr", "st", "mt", "vs", "gen",
    "col", "capt", "lt", "sgt", "rev", "hon"
}

# After a spoken "Stop!" the next words are a tag, not a new sentence:
#     "Stop!" Mara shouted.
SPEECH_VERBS = set("""
said says asked asks replied replies answered answers shouted shouts cried
cries called calls whispered whispers muttered mutters murmured murmurs
snapped snaps yelled yells exclaimed exclaims demanded demands barked barks
hissed hisses sighed sighs laughed laughs added adds continued continues
insisted insists told tells begged begs warned warns suggested suggests
growled growls
""".split())

CLOSING_QUOTES = "\"”’»"


def paragraph_spans(text):
    """
    [(begin, end), ...] for every run of prose lines. Blank lines, headings
    and rules end a run, so they are never part of a sentence.
    """
    spans = []
    run_begin = None
    run_end = None
    offset = 0

    for line in text.split("\n"):
        line_end = offset + len(line)

        if line.strip() and not HEADING_RE.match(line) and not RULE_RE.match(line):
            if run_begin is None:
                run_begin = offset

            run_end = line_end

        elif run_begin is not None:
            spans.append((run_begin, run_end))
            run_begin = None

        offset = line_end + 1

    if run_begin is not None:
        spans.append((run_begin, run_end))

    return spans


def is_abbreviation(text, match):
    """
    "Mr." and "J." before a capital are not the end of a sentence.
    """
    if text[match.start():match.end()].rstrip("\"'”’»)]*_") != ".":
        return False

    before = re.search(r"([^\W\d_]+)$", text[max(0, match.start() - 12):match.start()])

    if not before:
        return False

    word = before.group(1)

    return word.lower() in ABBREVIATIONS or (len(word) == 1 and word.isupper())


def is_speech_tag(text, point):
    """
    True when the words from `point` read as a dialogue tag: "Mara shouted."
    """
    words = []

    for match in WORD_RE.finditer(text, point):
        words.append(match.group(0).lower())

        if len(words) == 3:
            break

    return any(word in SPEECH_VERBS for word in words)


def split_sentences(text):
    """
    [(begin, end), ...]: where each sentence of `text` starts and ends. A
    sentence ends at ". ", "! " or "? " (with closing quotes) followed by a
    capital letter, a digit or an opening quote - so "she said." after a
    spoken line stays with it, and so do "Mr. Smith" and "3.14".
    """
    spans = []
    start = 0
    length = len(text)

    for match in TERMINAL_RE.finditer(text):
        end = match.end()

        if end < length:
            if not text[end].isspace():
                continue

            point = end

            while point < length and text[point].isspace():
                point += 1

            lookahead = point

            while lookahead < length and text[lookahead] in OPENERS:
                lookahead += 1

            if lookahead < length:
                first = text[lookahead]

                if not (first.isupper() or first.isdigit()):
                    continue

                closing = match.group(0)
                spoken = (
                    closing[0] in "!?"
                    and any(quote in closing for quote in CLOSING_QUOTES)
                )

                if spoken and is_speech_tag(text, lookahead):
                    continue

        if is_abbreviation(text, match):
            continue

        add_span(spans, text, start, end)
        start = end

    add_span(spans, text, start, length)

    return spans


def add_span(spans, text, begin, end):
    """
    Add (begin, end) without the whitespace around it, if anything is left.
    """
    while begin < end and text[begin].isspace():
        begin += 1

    while end > begin and text[end - 1].isspace():
        end -= 1

    if end > begin:
        spans.append((begin, end))


def sentences_in(text, offset=0):
    """
    [(begin, end), ...] for every sentence of every paragraph of `text`, as
    positions in the view when `text` starts at `offset`.
    """
    found = []

    for run_begin, run_end in paragraph_spans(text):
        run = text[run_begin:run_end]

        for begin, end in split_sentences(run):
            found.append((offset + run_begin + begin, offset + run_begin + end))

    return found


def count_words(sentence):
    return len(WORD_RE.findall(sentence))


def plain_sentence(sentence):
    """
    What is sent to Jev and hashed: the sentence on one line.
    """
    return " ".join(sentence.split())


# ------------------------------------------------------------------------------
# SENTENCE LENGTH
# ------------------------------------------------------------------------------

LENGTH_ORDER = ("short", "medium", "long", "very_long")

LENGTH_LABELS = {
    "short": "short",
    "medium": "medium",
    "long": "long",
    "very_long": "very long"
}

# Four colours spread evenly round the colour wheel, so that very long ends
# up opposite short.
DEFAULT_LENGTH_SCOPES = {
    "short": "region.redish",
    "medium": "region.yellowish",
    "long": "region.greenish",
    "very_long": "region.cyanish"
}

DEFAULT_LENGTH_LIMITS = (6, 18, 39)


def length_limits(settings):
    """
    (short_max, medium_max, long_max): the most words each class has. Never
    out of order, whatever the settings say.
    """
    limits = []

    for name, default in zip(
        ("length_short_max", "length_medium_max", "length_long_max"),
        DEFAULT_LENGTH_LIMITS
    ):
        try:
            value = int(settings.get(name, default))
        except (TypeError, ValueError):
            value = default

        limits.append(max(value, limits[-1] if limits else 1))

    return tuple(limits)


def length_class(words, limits):
    short_max, medium_max, long_max = limits

    if words <= short_max:
        return "short"

    if words <= medium_max:
        return "medium"

    if words <= long_max:
        return "long"

    return "very_long"


def length_scopes(settings):
    return merged_scopes(DEFAULT_LENGTH_SCOPES, settings.get("length_scopes"))


# ------------------------------------------------------------------------------
# SENTENCE SHAPES: THE QUESTION FOR JEV
# ------------------------------------------------------------------------------

SHAPE_QUESTION = "shape"

NO_SHAPE = "none"

# Also the order of the legend.
SHAPE_ORDER = (
    "delay", "reversal", "contrast", "repetition", "list", "building", "pile_on"
)

SHAPE_LABELS = {
    "delay": "delay",
    "reversal": "reversal",
    "contrast": "contrast",
    "repetition": "repetition",
    "list": "list",
    "building": "building",
    "pile_on": "pile-on"
}

# Colours that stay apart on screen, one hue each. Red is left for you.
DEFAULT_SHAPE_SCOPES = {
    "delay": "region.orangish",
    "reversal": "region.bluish",
    "contrast": "region.yellowish",
    "repetition": "region.purplish",
    "list": "region.greenish",
    "building": "region.pinkish",
    "pile_on": "region.cyanish"
}

# The options Jev chooses from. The descriptions carry the examples, because
# Jev only sees the sentence and these.
SHAPE_CRITERIA = {
    "delay": (
        "Builds anticipation: several opening phrases or clauses (often "
        "prepositional) postpone the subject, and the payoff arrives at the "
        "end. \"Far out in the uncharted backwaters of the unfashionable end "
        "of the western spiral arm of the Galaxy lies a small unregarded "
        "yellow sun.\""
    ),
    "reversal": (
        "A micro-story: the first part sets up a premise and the ending "
        "inverts or twists it, often by reusing a word with a changed "
        "meaning. \"It turned out that con men are the easiest people to "
        "con.\" \"All animals are equal, but some animals are more equal "
        "than others.\" \"The only thing we have to fear is fear itself.\""
    ),
    "contrast": (
        "Two halves that set opposites against each other: the first calls "
        "the harder thing easy, the second calls the easier thing "
        "unbearable (or the other way round). \"If she had hurt me, I could "
        "have forgiven her without even having to think about it, but I "
        "couldn't forgive her for being hurt.\""
    ),
    "repetition": (
        "One meaningful word, not an everyday one, deliberately repeated "
        "three times so the repetition is clever rather than accidental, "
        "often around a colon, dash or pivot. \"I am disappointed, too, in "
        "a way: disappointed that I have disappointed him.\" Repeated "
        "pronouns and small words (I, me, the, and, of) do NOT count."
    ),
    "list": (
        "A general statement followed by three specific details that back "
        "it up. \"The Russians were a mongrel people, spawned by hordes of "
        "Vikings and Huns, done dirty by generations of invaders, and "
        "infested by half a dozen other tribes.\""
    ),
    "building": (
        "A chain of clauses that start with the same word (anaphora), where "
        "the last word of each clause is repeated at the start of the next. "
        "\"Every letter creates a word, every word forms a phrase, every "
        "phrase becomes a sentence.\""
    ),
    "pile_on": (
        "A series of items each introduced by the same small word that "
        "grammar does not need, kept for the rhythm. \"He was sick of "
        "craving, of wanting, of hoping, of losing.\" The repeated word is "
        "a small connecting word (of, to, with, and), not a content word."
    ),
    NO_SHAPE: (
        "An ordinary sentence that does not clearly use any of these shapes."
    )
}

SHAPE_INSTRUCTIONS = (
    "Which sentence shape does the fiction sentence in `sentence` use? "
    "Choose the single best match. Most sentences are ordinary, so choose "
    "a shape only when the pattern is clear and deliberate, and otherwise "
    "choose none. A sentence that merely contains a list, a repeated "
    "pronoun or a long opening is not enough."
)


def build_shapes_payload(sentence, model):
    return {
        "model": model,

        "state": {
            "sentence": sentence
        },

        "questions": {
            SHAPE_QUESTION: {
                "type": "choice",
                "instructions": SHAPE_INSTRUCTIONS,
                "criteria": SHAPE_CRITERIA
            }
        }
    }


def shapes_namespace():
    """
    The full question without a sentence. Part of every hash, so changing
    the question or the model never serves ratings made by an older one.
    """
    return json.dumps(
        build_shapes_payload("", get_model()), sort_keys=True
    )


def sentence_hash(namespace, sentence):
    return hashlib.sha1(
        (namespace + "\n" + sentence).encode("utf-8")
    ).hexdigest()


def read_config():
    """
    Everything the request threads need from settings.
    """
    settings = get_settings()

    return {
        "api_key": get_api_key(),
        "endpoint": settings.get("endpoint", DEFAULT_ENDPOINT),
        "model": get_model(),
        "timeout_seconds": float(settings.get("timeout_seconds", 15))
    }


def fetch_shape(sentence, config):
    """
    Ask Jev (or another Decisions model) for one sentence's shape. Returns
    {"shape": "delay", "p": 0.87}, where p is how sure the model was, or
    None when it didn't say.

    The answer to a choice question looks like {"type": "choice", "choice":
    "delay", "probabilities": {"delay": 0.87, ...}, "confidence": 0.9}.
    """
    data, raw_response = post_decisions(
        build_shapes_payload(sentence, config["model"]), config
    )

    LAST_RAW["text"] = raw_response

    answers = data.get("answers") if isinstance(data, dict) else None
    answer = answers.get(SHAPE_QUESTION) if isinstance(answers, dict) else None
    choice = answer.get("choice") if isinstance(answer, dict) else None

    if choice not in SHAPE_CRITERIA:
        raise RuntimeError(
            "Unexpected answer from {}: no sentence shape.".format(
                config["model"]
            )
        )

    probability = None
    probabilities = answer.get("probabilities")

    if isinstance(probabilities, dict):
        try:
            probability = float(probabilities.get(choice))
        except (TypeError, ValueError):
            probability = None

    return {"shape": choice, "p": probability}


def shape_scopes(settings):
    return merged_scopes(DEFAULT_SHAPE_SCOPES, settings.get("shapes_scopes"))


def merged_scopes(defaults, custom):
    scopes = dict(defaults)

    if isinstance(custom, dict):
        scopes.update({
            name: scope for name, scope in custom.items()
            if isinstance(scope, str) and scope.strip()
        })

    return scopes


def sentence_legend(mode):
    """
    e.g. "red short (1–6 words), yellow medium (7–18), …"
    """
    settings = get_settings()

    if mode == LENGTH_MODE:
        scopes = length_scopes(settings)
        short_max, medium_max, long_max = length_limits(settings)
        ranges = {
            "short": "1–{} words".format(short_max),
            "medium": "{}–{}".format(short_max + 1, medium_max),
            "long": "{}–{}".format(medium_max + 1, long_max),
            "very_long": "{}+".format(long_max + 1)
        }

        return ", ".join(
            "{} {} ({})".format(
                colour_word(scopes[name]), LENGTH_LABELS[name], ranges[name]
            )
            for name in LENGTH_ORDER
        )

    scopes = shape_scopes(settings)

    return ", ".join(
        "{} {}".format(colour_word(scopes[name]), SHAPE_LABELS[name])
        for name in SHAPE_ORDER if name in scopes
    )


# ------------------------------------------------------------------------------
# RATINGS: CACHE AND SAVED FILE
# ------------------------------------------------------------------------------
#
# SHAPE_CACHE maps a sentence hash to {"shape", "p"}. Each manuscript's
# ratings are also saved in a file of their own, next to the paragraph scores:
#
#     chapter-12.md
#     chapter-12.md.author-tools.json         paragraph scores
#     chapter-12.md.author-tools-shapes.json  sentence shapes
#
# The file is read the first time the manuscript is shown, written a moment
# after a new rating, and pruned when the manuscript is saved: ratings of
# sentences that are no longer in it are dropped.
# ------------------------------------------------------------------------------

STORE_SUFFIX = ".author-tools-shapes.json"
STORE_VERSION = 1
STORE_WRITE_DELAY_MS = 2000
PREVIEW_CHARACTERS = 80

SHAPE_CACHE = {}

# Hashes being asked about right now, to never ask twice.
IN_FLIGHT = set()

# STORES[manuscript path] = {sentence hash: entry}, for every manuscript read
# this session. STORE_WRITES counts scheduled and finished writes, so only the
# latest runs. All guarded by LOCK.
STORES = {}
STORE_WRITES = {}

LOCK = threading.Lock()


def store_path(file_name):
    """
    Where the manuscript's ratings are saved, or None when switched off.
    """
    location = sidecar_location()

    if location == "beside_manuscript":
        return file_name + STORE_SUFFIX

    if location == "sublime_cache":
        digest = hashlib.sha1(
            os.path.abspath(file_name).encode("utf-8")
        ).hexdigest()

        return os.path.join(
            sublime.cache_path(), PACKAGE_NAME, "scores", digest + ".shapes.json"
        )

    return None


def store_entry(text, result):
    preview = plain_sentence(text)

    if len(preview) > PREVIEW_CHARACTERS:
        preview = preview[:PREVIEW_CHARACTERS - 1] + "…"

    return {"preview": preview, "shape": result["shape"], "p": result["p"]}


def valid_entry(entry):
    return (
        isinstance(entry, dict)
        and entry.get("shape") in SHAPE_CRITERIA
        and (entry.get("p") is None or isinstance(entry.get("p"), (int, float)))
    )


def load_store(file_name):
    """
    Read the manuscript's saved ratings into the cache, once per session.
    """
    with LOCK:
        if file_name in STORES:
            return

    path = store_path(file_name)
    entries = {}

    if path and os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as saved:
                data = json.load(saved)

            if data.get("version") == STORE_VERSION:
                entries = {
                    sentence: entry
                    for sentence, entry in data["entries"].items()
                    if valid_entry(entry)
                }

        except (OSError, ValueError, AttributeError, KeyError) as exc:
            print("[Author Tools] could not read {}: {}".format(path, exc))

    with LOCK:
        if file_name in STORES:
            return

        STORES[file_name] = entries

        for sentence, entry in entries.items():
            SHAPE_CACHE.setdefault(
                sentence, {"shape": entry["shape"], "p": entry.get("p")}
            )


def save_result(view, text, digest, result):
    """
    Add a new rating to the manuscript's file, and write it shortly.
    """
    file_name = view.file_name() if view.is_valid() else None

    if not file_name or sidecar_location() == "off":
        return

    load_store(file_name)

    with LOCK:
        STORES[file_name][digest] = store_entry(text, result)
        generation = STORE_WRITES.get(file_name, 0) + 1
        STORE_WRITES[file_name] = generation

    sublime.set_timeout_async(
        lambda: write_store(file_name, generation), STORE_WRITE_DELAY_MS
    )


def write_store(file_name, generation=None):
    """
    Write the manuscript's ratings. With `generation`, only if no later write
    has been scheduled or done since.
    """
    path = store_path(file_name)

    with LOCK:
        if generation is not None and STORE_WRITES.get(file_name) != generation:
            return

        STORE_WRITES[file_name] = STORE_WRITES.get(file_name, 0) + 1
        entries = dict(STORES.get(file_name) or {})

    if path is None:
        return

    try:
        # Nothing left: remove the file rather than keep an empty one.
        if not entries:
            if os.path.exists(path):
                os.remove(path)
            return

        data = {
            "about": (
                "Sentence shapes rated by Author Tools for {}. Safe to "
                "delete: the sentences are then rated again when needed."
            ).format(os.path.basename(file_name)),
            "version": STORE_VERSION,
            "entries": entries
        }

        os.makedirs(os.path.dirname(path), exist_ok=True)

        # Written beside the real file and then swapped in, so a crash
        # halfway never leaves a broken file.
        temporary = path + ".tmp"

        with open(temporary, "w", encoding="utf-8") as saved:
            json.dump(data, saved, ensure_ascii=False, indent=1)

        os.replace(temporary, path)

    except OSError as exc:
        print("[Author Tools] could not save shapes to {}: {}".format(path, exc))


def prune_store(view):
    """
    After saving: keep exactly the ratings of the sentences in the saved
    text.
    """
    file_name = view.file_name()

    if not file_name or sidecar_location() == "off":
        return

    load_store(file_name)

    text = view.substr(sublime.Region(0, view.size()))
    namespace = shapes_namespace()
    sentences = {}

    for begin, end in sentences_in(text):
        sentence = plain_sentence(text[begin:end])
        sentences[sentence_hash(namespace, sentence)] = sentence

    with LOCK:
        STORES[file_name] = {
            digest: store_entry(sentence, SHAPE_CACHE[digest])
            for digest, sentence in sentences.items()
            if digest in SHAPE_CACHE
        }

    write_store(file_name)


def forget_sentence_shapes():
    """
    Empty the cache and delete the files read this session. Returns the
    number of files deleted.
    """
    with LOCK:
        SHAPE_CACHE.clear()
        file_names = list(STORES)

        for file_name in file_names:
            STORES[file_name] = {}

    deleted = 0

    for file_name in file_names:
        path = store_path(file_name)

        if path and os.path.exists(path):
            write_store(file_name)
            deleted += 1

    for window in sublime.windows():
        for view in window.views():
            schedule_redraw(view)

    return deleted


# ------------------------------------------------------------------------------
# DRAWING
# ------------------------------------------------------------------------------

ALL_NAMES = LENGTH_ORDER + SHAPE_ORDER

# Views with a redraw already waiting.
REDRAW_PENDING = set()


def sentence_mode_showing(view):
    """
    True when this view should be showing coloured sentences right now.
    """
    return (
        plugin_enabled()
        and colour_mode() in SENTENCE_MODES
        and get_settings().get("show_gutter_marks", True)
        and view_is_applicable(view)
    )


def erase_sentences(view, keep=()):
    for name in ALL_NAMES:
        key = REGION_KEY_PREFIX + name

        if key not in keep:
            view.erase_regions(key)


def schedule_redraw(view, delay=REDRAW_DELAY_MS):
    """
    Redraw soon, at most once for a burst of edits or results.
    """
    if view is None or not view.is_valid() or view.id() in REDRAW_PENDING:
        return

    REDRAW_PENDING.add(view.id())

    def redraw():
        REDRAW_PENDING.discard(view.id())
        redraw_sentences(view)

    sublime.set_timeout_async(redraw, delay)


def redraw_sentences(view):
    if not view.is_valid():
        return

    if not sentence_mode_showing(view):
        erase_sentences(view)
        return

    settings = get_settings()
    text = view.substr(sublime.Region(0, view.size()))
    mode = colour_mode()
    groups = {}

    if mode == LENGTH_MODE:
        scopes = length_scopes(settings)
        limits = length_limits(settings)

        for begin, end in sentences_in(text):
            words = count_words(text[begin:end])

            if words:
                name = length_class(words, limits)
                groups.setdefault(name, []).append(sublime.Region(begin, end))

    else:
        scopes = shape_scopes(settings)
        namespace = shapes_namespace()

        try:
            minimum = float(settings.get("shapes_min_probability", 0.5))
        except (TypeError, ValueError):
            minimum = 0.5

        for begin, end in sentences_in(text):
            result = SHAPE_CACHE.get(
                sentence_hash(namespace, plain_sentence(text[begin:end]))
            )

            if result is None or result["shape"] == NO_SHAPE:
                continue

            # A rating that doesn't say how sure it is counts as sure.
            if result["p"] is not None and result["p"] < minimum:
                continue

            groups.setdefault(result["shape"], []).append(
                sublime.Region(begin, end)
            )

    drawn = []

    for name, regions in groups.items():
        if name in scopes:
            key = REGION_KEY_PREFIX + name
            view.add_regions(key, regions, scopes[name], "", sublime.DRAW_NO_OUTLINE)
            drawn.append(key)

    # Erased after drawing the new ones, so switching doesn't flicker.
    erase_sentences(view, keep=drawn)


def redraw_all(analyse=False):
    for window in sublime.windows():
        for view in window.views():
            if view_is_applicable(view):
                schedule_redraw(view)

        if analyse:
            view = window.active_view()

            if view is not None and shapes_analysis_wanted(view):
                get_state(view)["paragraph"] = None
                sublime.set_timeout_async(lambda view=view: handle_navigation(view), 0)


# ------------------------------------------------------------------------------
# ASKING JEV
# ------------------------------------------------------------------------------

# VIEW_STATE[view.id()] = {
#     "change_count": 42,   # to tell edits from navigation
#     "paragraph": 500,     # where the paragraph the caret is in begins
#     "nav_token": 3,       # bumped when the caret moves to another paragraph
#     "scan_token": 1       # bumped by every scan
# }
VIEW_STATE = {}


def get_state(view):
    state = VIEW_STATE.get(view.id())

    if state is None:
        state = {
            "change_count": view.change_count(),
            "paragraph": None,
            "nav_token": 0,
            "scan_token": 0
        }
        VIEW_STATE[view.id()] = state

    return state


def shapes_analysis_wanted(view):
    return (
        sentence_mode_showing(view)
        and colour_mode() == SHAPES_MODE
        and bool(get_settings().get("shapes_auto_analyse", True))
    )


def min_words():
    try:
        return max(1, int(get_settings().get("shapes_min_words", 5)))
    except (TypeError, ValueError):
        return 5


def sentences_to_rate(view, regions):
    """
    [(text, hash), ...] for the sentences of these regions that are long
    enough to be rated, in order, each text once.
    """
    namespace = shapes_namespace()
    minimum = min_words()
    items = []
    seen = set()

    for region in regions:
        text = view.substr(region)

        for begin, end in sentences_in(text):
            sentence = plain_sentence(text[begin:end])

            if count_words(sentence) < minimum:
                continue

            digest = sentence_hash(namespace, sentence)

            if digest not in seen:
                seen.add(digest)
                items.append((sentence, digest))

    return items


def job_is_current(view, kind, token):
    return (
        view.is_valid()
        and sentence_mode_showing(view)
        and colour_mode() == SHAPES_MODE
        and get_state(view)[kind] == token
    )


def set_shapes_status(view, text):
    if not view.is_valid():
        return

    if text:
        view.set_status(STATUS_KEY, text)
    else:
        view.erase_status(STATUS_KEY)


def short_error(message):
    message = message.replace("\n", " ")

    return message if len(message) <= 100 else message[:97] + "…"


def start_job(view, kind, regions, force):
    """
    Rate the sentences of `regions` that have no rating yet (all of them
    with `force`). `kind` is "nav_token" or "scan_token": a newer job of the
    same kind stops this one, so moving on abandons the paragraph you left.
    """
    token = get_state(view)[kind]
    items = sentences_to_rate(view, regions)

    with LOCK:
        pending = [
            (text, digest) for text, digest in items
            if (force or digest not in SHAPE_CACHE) and digest not in IN_FLIGHT
        ]

        for _, digest in pending:
            IN_FLIGHT.add(digest)

    if not pending:
        if kind == "scan_token":
            set_shapes_status(view, "")
            sublime.status_message("Author Tools: no sentences to rate")

        return

    threading.Thread(
        target=job_worker,
        args=(view, kind, token, pending, read_config()),
        daemon=True
    ).start()


def job_worker(view, kind, token, pending, config):
    total = len(pending)
    progress = {"done": 0, "error": None}
    progress_lock = threading.Lock()

    def rate(item):
        text, digest = item

        try:
            with progress_lock:
                if progress["error"] or not job_is_current(view, kind, token):
                    return

            try:
                result = fetch_shape(text, config)
            except Exception as exc:
                with progress_lock:
                    progress["error"] = progress["error"] or str(exc)
                return

            with LOCK:
                SHAPE_CACHE[digest] = result

            save_result(view, text, digest, result)

            with progress_lock:
                progress["done"] += 1
                done = progress["done"]

            set_shapes_status(
                view, "Shapes: rated {} of {}…".format(done, total)
            )
            schedule_redraw(view, 150)

        finally:
            with LOCK:
                IN_FLIGHT.discard(digest)

    with concurrent.futures.ThreadPoolExecutor(max_workers=CONCURRENCY) as pool:
        list(pool.map(rate, pending))

    def finish():
        if progress["error"]:
            print("[Author Tools] {}".format(progress["error"]))
            set_shapes_status(
                view, "Shapes: ERROR: " + short_error(progress["error"])
            )
        else:
            set_shapes_status(view, "")

            if kind == "scan_token" and job_is_current(view, kind, token):
                sublime.status_message(
                    "Author Tools: rated {} sentence{}".format(
                        progress["done"], "" if progress["done"] == 1 else "s"
                    )
                )

        schedule_redraw(view, 0)

    sublime.set_timeout_async(finish, 0)


def handle_navigation(view):
    """
    The caret moved to another paragraph, without an edit: once it rests
    there, rate that paragraph's sentences.
    """
    if not shapes_analysis_wanted(view) or len(view.sel()) == 0:
        return

    state = get_state(view)
    region = find_paragraph_region(view, view.sel()[0].begin())
    start = region.begin() if region is not None else None

    if start == state["paragraph"]:
        return

    state["paragraph"] = start
    state["nav_token"] += 1

    if region is None:
        return

    token = state["nav_token"]
    delay_ms = int(get_settings().get("delay_ms", 400))

    def start_after_delay():
        # Still in the same paragraph?
        if not view.is_valid() or get_state(view)["nav_token"] != token:
            return

        if not shapes_analysis_wanted(view) or len(view.sel()) == 0:
            return

        current = find_paragraph_region(view, view.sel()[0].begin())

        if current is not None:
            start_job(view, "nav_token", [current], force=False)

    sublime.set_timeout_async(start_after_delay, delay_ms)


def scan_sentence_shapes(view):
    """
    "Scan Paragraph" in the shapes mode: rate every sentence of the caret's
    paragraph, or of each selected paragraph, again.
    """
    sublime.set_timeout_async(lambda: scan_worker_start(view), 0)


def scan_worker_start(view):
    if not shapes_analysis_wanted_for_scan(view) or len(view.sel()) == 0:
        return

    selections = [selection for selection in view.sel() if not selection.empty()]

    if selections:
        regions = paragraphs_in(view, selections)
    else:
        region = find_paragraph_region(view, view.sel()[0].begin())
        regions = [region] if region is not None else []

    limit = int(get_settings().get("max_scan_paragraphs", 30))

    if len(regions) > limit:
        sublime.status_message(
            "Author Tools: {} paragraphs selected, the limit is {} "
            "(max_scan_paragraphs)".format(len(regions), limit)
        )
        return

    if not regions:
        sublime.status_message("Author Tools: no paragraphs to scan")
        return

    get_state(view)["scan_token"] += 1
    start_job(view, "scan_token", regions, force=True)


def shapes_analysis_wanted_for_scan(view):
    """
    A scan is asked for, so it doesn't depend on "shapes_auto_analyse".
    """
    return sentence_mode_showing(view) and colour_mode() == SHAPES_MODE


# ------------------------------------------------------------------------------
# SUBLIME EVENTS
# ------------------------------------------------------------------------------

SETTINGS_WATCH_KEY = "author_tools_sentences"


def plugin_loaded():
    # Colour mode, thresholds or colours may have changed.
    get_settings().add_on_change(SETTINGS_WATCH_KEY, lambda: redraw_all(True))
    redraw_all(True)


def plugin_unloaded():
    get_settings().clear_on_change(SETTINGS_WATCH_KEY)


class AuthorToolsSentenceListener(sublime_plugin.EventListener):

    def on_load_async(self, view):
        self.on_activated_async(view)

    def on_activated_async(self, view):
        if not view_is_applicable(view):
            return

        if view.file_name() and sidecar_location() != "off":
            load_store(view.file_name())

        get_state(view)["change_count"] = view.change_count()
        schedule_redraw(view, 0)
        handle_navigation(view)

    def on_modified_async(self, view):
        if colour_mode() in SENTENCE_MODES and view_is_applicable(view):
            schedule_redraw(view)

    def on_selection_modified_async(self, view):
        if not shapes_analysis_wanted(view):
            return

        state = get_state(view)
        change_count = view.change_count()

        # Typing moves the caret too. That isn't navigation: stay with the
        # paragraph being written in.
        if change_count != state["change_count"]:
            state["change_count"] = change_count

            if len(view.sel()) > 0:
                region = find_paragraph_region(view, view.sel()[0].begin())
                state["paragraph"] = region.begin() if region is not None else None

            return

        handle_navigation(view)

    def on_post_save_async(self, view):
        if view_is_applicable(view):
            prune_store(view)

    def on_close(self, view):
        VIEW_STATE.pop(view.id(), None)
        REDRAW_PENDING.discard(view.id())
