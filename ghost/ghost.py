#!/usr/bin/env python3
"""Imploa better-ball ghost - realtime ingestion, proximity bands, no lockstep.

Round 1 ran on live data and the agreed bin produced nothing: three people given
an open question said three different things, zero overlap. So the quorum is
gone. An idea is ingested the moment it is typed and placed at once against
everything already on the board.

  A band  = ideas close enough to be the same idea. It names who is in it.
  A band of one = a seedling, and it is PROTECTED. Round 1 proved almost
                  everything starts alone, so this matters more, not less.
  The board is a MAP, not a chat room: bands by score, highest first. Nobody
  reads a transcript; they watch the shape of the idea space change.

Similarity is lexical: TF-IDF cosine over the ideas on the board. No model call,
no new dependency, no embeddings. Cheapest thing that works.

Score, from 12-redesign/SPEC.md, adapted from rounds to ticks because there are
no rounds any more:  score = (k+1)/(n+2) + sqrt(2*ln(R)/n)
  k = ideas backing the band      n = ticks the band has been visible
  R = ideas on the board          one tick = one idea ingested

Zero dependencies. Binds to 127.0.0.1 only. Caddy terminates TLS, does the
basic_auth and reverse proxies here. Ideas are replayed from disk. Canon,
lessons, leases, and reputation live in commons.db beside the board. Player
keys, the event log, and the token stay in memory and die with the process.

  /health                GET, open.
  /mcp                   POST, bearer token OR basic_auth login. MCP over HTTP.
  /key                   POST, needs the bearer token. A player's API key, body only.
  /play                  GET, basic_auth. The box, the button and the live map.
  /play/state.json       GET, basic_auth. The board plus "you".
  /play/shot             POST, basic_auth. Plain text in, the landing out.
  /artefacts/            GET, basic_auth. The monitor, the map and the event log.
  /artefacts/state.json  GET, basic_auth. The same, as JSON.
  /artefacts/brief.md    GET, basic_auth. The board as a brief, for pasting.
  /token                 GET, loopback only and never routed by Caddy.

The browser NEVER holds the bearer token.

A restart replays the ideas and keeps accepted work, rejected paths, and
leases. It does not keep API keys. On 18 Dec a restart threw accepted work
away; that record now lives in commons.db.
"""

import json
import math
import os
import tempfile
import re
import secrets
import sys
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import boardmem

PORT = int(os.environ.get("GHOST_PORT", "8787"))
HOST = os.environ.get("GHOST_HOST", "127.0.0.1")
PROTOCOL = "2025-06-18"
PLAYERS = [p for p in os.environ.get("GHOST_PLAYERS", "p1,p2,p3").split(",") if p]
# how close two ideas must be to be the same idea. Raise it and everything is a
# seedling; lower it and everything merges into one blob.
THRESHOLD = float(os.environ.get("GHOST_BAND_THRESHOLD", "0.34"))

TOKEN = secrets.token_urlsafe(24)

USER_PLAYER = {
    "geoff": "p1", "alex": "p2", "paul": "p3",
    "collab1": "p1", "collab2": "p2", "collab3": "p3",
}
NAME = {"p1": "Geoff", "p2": "Alex", "p3": "Paul"}
VIEWERS = {"judge"}

LOCK = threading.RLock()

STOP = set("""the a an and or but if then than that this these those of to in on at by for
with from as is are was were be been being it its it's do does did not no nor so such own
we us our you your they them their he she his her i me my can could should would will shall
may might must have has had about into over under more most less least very just also only
what which who whom whose when where why how all any both each few other some there here""".split())


def who(p):
    return "%s (%s)" % (NAME.get(p, p), p) if p in NAME else str(p)


def log(line):
    """One line to stderr. Never a key, never the token."""
    sys.stderr.write(line.rstrip() + "\n")
    sys.stderr.flush()


# ---- the board ------------------------------------------------------------
DEFAULT_QUESTION = os.environ.get(
    "GHOST_QUESTION", "What do we build in the next 30 minutes?")
# Ideas survive anything. Keys never touch it: they stay in memory only.
STATE_DIR = os.environ.get("STATE_DIRECTORY", "").split(":")[0] or "/var/lib/imploa-ghost"
STATE_FILE = os.path.join(STATE_DIR, "board.json")
MEMORY = None
LEASE_SECONDS = boardmem.LEASE_SECONDS


def ensure_memory():
    """Open commons.db once. None means this process cannot write the directory."""
    global MEMORY
    if MEMORY is not None:
        return MEMORY
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        MEMORY = boardmem.Memory(os.path.join(STATE_DIR, "commons.db"))
        return MEMORY
    except OSError as e:
        log("commons db unavailable: %s" % e)
        return None


def use_state(directory):
    """Point the board at a directory and forget the in-memory map. Tests use this."""
    global STATE_DIR, STATE_FILE, MEMORY
    STATE_DIR = directory
    STATE_FILE = os.path.join(directory, "board.json")
    if MEMORY is not None:
        try:
            MEMORY.close()
        except Exception:                           # noqa: BLE001
            pass
    MEMORY = None
    IDEAS.clear()
    BANDS.clear()
    DF.clear()
    TICK["n"] = 0
    EVENTS.clear()
    board["question"] = DEFAULT_QUESTION

board = {
    "hole": os.environ.get("GHOST_HOLE", "hole-1"),
    "question": DEFAULT_QUESTION,
    "round": 1,          # kept for the log only. Nothing waits on it.
    "players": list(PLAYERS),
}
REPLAYING = {"on": False}
IDEAS = []      # {id, seat, name, text, at, tokens, band}
BANDS = []      # {id, members:[idea id], created_tick}
DF = {}         # token -> how many ideas contain it
TICK = {"n": 0}

KEYS = {}
SPEND = {p: {"rounds_paid": 0, "calls": 0, "tokens": 0} for p in PLAYERS}
ROTATION = {"i": 0}
EVENTS = deque(maxlen=50)


def event(kind, text):
    # a replay from disk is not news: it must not look like someone just typed
    if REPLAYING["on"]:
        return
    with LOCK:
        EVENTS.appendleft({"at": time.time(), "kind": kind, "text": text,
                           "round": board["round"]})
    log("%s | %s" % (kind, text))


def save():
    """Every write goes to disk at once, atomically. Never a key, ever."""
    if REPLAYING["on"]:
        return
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        data = {"hole": board["hole"], "question": board["question"],
                "round": board["round"],
                "ideas": [{"seat": i["seat"], "text": i["text"], "at": i["at"]}
                          for i in IDEAS]}
        fd, tmp = tempfile.mkstemp(dir=STATE_DIR, prefix=".board-", suffix=".tmp")
        with os.fdopen(fd, "w") as f:
            json.dump(data, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, STATE_FILE)
        mem = ensure_memory()
        if mem:
            mem.replace_ideas([{"seat": i["seat"], "text": i["text"], "at": i["at"]}
                               for i in IDEAS])
            mem.meta_set("hole", board["hole"])
            mem.meta_set("question", board["question"])
            mem.meta_set("round", str(board["round"]))
    except Exception as e:                          # noqa: BLE001
        log("SAVE FAILED, the board is only in memory now: %s" % e)


def _replay(rows):
    """Bands are derived, so they are recomputed in the order ideas were typed."""
    REPLAYING["on"] = True
    try:
        for idea in rows:
            ingest(idea["seat"], idea["text"], at=idea.get("at"))
    finally:
        REPLAYING["on"] = False


def load():
    """Replay ideas from commons.db, or from board.json the first time."""
    mem = ensure_memory()
    if mem and mem.ideas():
        hole = mem.meta_get("hole")
        if hole:
            board["hole"] = hole
        question = mem.meta_get("question")
        if question:
            board["question"] = question
        round_s = mem.meta_get("round")
        if round_s.isdigit():
            board["round"] = int(round_s)
        _replay(mem.ideas())
        return len(IDEAS)
    try:
        with open(STATE_FILE) as f:
            data = json.load(f)
    except FileNotFoundError:
        return 0
    except Exception as e:                          # noqa: BLE001
        log("could not read the saved board: %s" % e)
        return 0
    board["hole"] = data.get("hole", board["hole"])
    board["question"] = data.get("question") or DEFAULT_QUESTION
    board["round"] = data.get("round", 1)
    _replay(data.get("ideas", []))
    if IDEAS:
        save()
    return len(IDEAS)


# ---- lexical similarity, no dependency ------------------------------------
def tokens_of(text):
    raw = re.findall(r"[a-z0-9]+", (text or "").lower())
    return [w for w in raw if len(w) >= 3 and w not in STOP]


def vector(toks):
    """TF-IDF, L2 normalised, using the document frequencies on the board now."""
    n = max(1, len(IDEAS))
    tf = {}
    for w in toks:
        tf[w] = tf.get(w, 0) + 1
    v = {}
    for w, c in tf.items():
        idf = math.log((1.0 + n) / (1.0 + DF.get(w, 0))) + 1.0
        v[w] = (1.0 + math.log(c)) * idf
    norm = math.sqrt(sum(x * x for x in v.values())) or 1.0
    return {w: x / norm for w, x in v.items()}


def cosine(a, b):
    if len(a) > len(b):
        a, b = b, a
    return sum(x * b.get(w, 0.0) for w, x in a.items())


def band_of(bid):
    for b in BANDS:
        if b["id"] == bid:
            return b
    return None


def band_score(b):
    """(k+1)/(n+2) + sqrt(2 ln R / n), ticks in place of rounds."""
    R = max(2, TICK["n"])
    k = len({IDEAS[i]["name"] for i in b["members"]})
    n = max(1, TICK["n"] - b["created_tick"] + 1)
    return round((k + 1.0) / (n + 2.0) + math.sqrt(2.0 * math.log(R) / n), 4)


def band_view(b):
    members = [IDEAS[i] for i in b["members"]]
    names = []
    per = {}
    for m in members:
        if m["name"] not in names:
            names.append(m["name"])
        per[m["name"]] = per.get(m["name"], 0) + 1
    # One person saying the same thing three times is still one person.
    # Repetition is not consensus, so a band of one contributor is a seedling
    # however tall it is. It is still held and still protected.
    people = len(names)
    seats = []
    for m in members:
        if m["seat"] not in seats:
            seats.append(m["seat"])
    rep = max(members, key=lambda m: len(m["text"]))
    return {
        "id": b["id"],
        "idea": rep["text"],
        "contributors": names,
        "people": people,
        "ideas": len(members),
        "per_person": per,
        "by": ", ".join("%s %d" % (n, per[n]) for n in names),
        "seats": seats,
        "rep_seat": rep["seat"],
        "size": people,          # anything asking "how big" means how many people
        "score": band_score(b),
        "seedling": people == 1,
        "protected": people == 1,
        "members": [{"text": m["text"], "name": m["name"], "at": m["at"]}
                    for m in members],
    }


def contributor_reputation(view):
    """Beta mean of the people on this band. 0.5 when nobody has a record yet."""
    mem = ensure_memory()
    seats = view.get("seats") or []
    if not mem or not seats:
        return 0.5
    return sum(mem.mean(seat) for seat in seats) / len(seats)


def rank_key(view):
    """More people first, then the band score, then who has been accepted before."""
    return (-view["people"], -view["score"], -contributor_reputation(view), -view["ideas"])


def the_map():
    return sorted((band_view(b) for b in BANDS), key=rank_key)


def _lesson_block(text, reason):
    """Same words as a rejected band stay off the board unless the reason is new."""
    if REPLAYING["on"]:
        return None
    mem = ensure_memory()
    if not mem:
        return None
    toks = tokens_of(text)
    if not toks:
        return None
    vec = vector(toks)
    reason_vec = vector(tokens_of(reason or "")) if (reason or "").strip() else None
    for lesson in mem.lessons():
        lesson_toks = tokens_of(lesson["text"])
        if not lesson_toks or cosine(vec, vector(lesson_toks)) < THRESHOLD:
            continue
        old = tokens_of(lesson["reason"])
        if reason_vec and old and cosine(reason_vec, vector(old)) < THRESHOLD:
            continue
        when = time.strftime("%Y-%m-%d", time.gmtime(lesson["at"]))
        return {
            "ok": False,
            "landed": "tried_before",
            "band": None,
            "closeness": None,
            "board_size": len(IDEAS),
            "message": "Tried before by %s on %s, rejected because %s" % (
                NAME.get(lesson["seat"], lesson["seat"]), when, lesson["reason"]),
        }
    return None


def ingest(seat, text, at=None, reason=None):
    """One typed idea, placed at once. Nothing waits for anybody."""
    with LOCK:
        blocked = _lesson_block(text, reason)
        if blocked:
            event("tried_before", blocked["message"])
            return blocked
        toks = tokens_of(text)
        if not toks:
            toks = re.findall(r"[a-z0-9]+", (text or "").lower())
        vec = vector(toks)
        best, best_sim = None, 0.0
        for b in BANDS:
            for i in b["members"]:
                s = cosine(vec, IDEAS[i]["vec"])
                if s > best_sim:
                    best, best_sim = b, s
        idea = {"id": len(IDEAS), "seat": seat, "name": NAME.get(seat, seat),
                "text": text.strip(), "at": at or time.time(), "vec": vec,
                "tokens": toks}
        IDEAS.append(idea)
        for w in set(toks):
            DF[w] = DF.get(w, 0) + 1
        TICK["n"] += 1

        if best is not None and best_sim >= THRESHOLD:
            best["members"].append(idea["id"])
            idea["band"] = best["id"]
            v = band_view(best)
            others = [n for n in v["contributors"] if n != idea["name"]]
            event("merged", "%s's idea joined band %s: %s. Now %d idea(s) from %d "
                            "person/people, closeness %.2f."
                  % (idea["name"], v["id"],
                     ("with " + " and ".join(others)) if others
                     else "their own earlier message, so still one person",
                     v["ideas"], v["people"], best_sim))
            save()
            return {"ok": True, "landed": "merged", "band": v,
                    "closeness": round(best_sim, 3), "board_size": len(IDEAS)}

        b = {"id": "b%d" % (len(BANDS) + 1), "members": [idea["id"]],
             "created_tick": TICK["n"]}
        BANDS.append(b)
        idea["band"] = b["id"]
        v = band_view(b)
        event("seedling", "%s started a new band, alone so far. Protected: being "
                          "outnumbered cannot drop it." % idea["name"])
        save()
        return {"ok": True, "landed": "seedling", "band": v,
                "closeness": round(best_sim, 3), "board_size": len(IDEAS)}


REPO = os.environ.get("GHOST_REPO", "https://github.com/hackvienna/alpage")


def closest_cross_person():
    """The honest version of a null result: how far apart the people actually are.

    Max cosine over every pair of ideas by two DIFFERENT people, with the pair
    behind it, so a judge can read what the two closest ideas really were.
    """
    with LOCK:
        if len(IDEAS) > 400:            # keep it cheap, this runs every 2 seconds
            return None
        best = None
        for a in range(len(IDEAS)):
            for b in range(a + 1, len(IDEAS)):
                if IDEAS[a]["seat"] == IDEAS[b]["seat"]:
                    continue
                s = cosine(IDEAS[a]["vec"], IDEAS[b]["vec"])
                if best is None or s > best[0]:
                    best = (s, a, b)
        if best is None:
            return {"closest": None, "needs": THRESHOLD, "pair": None,
                    "pairs_compared": 0}
        s, a, b = best
        return {
            "closest": round(s, 3),
            "needs": THRESHOLD,
            "pairs_compared": sum(1 for x in range(len(IDEAS))
                                  for y in range(x + 1, len(IDEAS))
                                  if IDEAS[x]["seat"] != IDEAS[y]["seat"]),
            "pair": [{"name": IDEAS[a]["name"], "text": IDEAS[a]["text"]},
                     {"name": IDEAS[b]["name"], "text": IDEAS[b]["text"]}],
        }


def counts_by_person():
    out = {}
    for p in board["players"]:
        out[NAME.get(p, p)] = sum(1 for i in IDEAS if i["seat"] == p)
    return out


def guidance(user=""):
    """What to do next, from the board as it stands right now. Ten seconds to read."""
    with LOCK:
        m = the_map()
        ready = [b for b in m if b["people"] >= 2]
        tall = [b for b in m if b["people"] == 1 and b["ideas"] >= 2]
        tally = ", ".join("%s %d" % (k, v) for k, v in
                          sorted(counts_by_person().items(),
                                 key=lambda kv: -kv[1]))
        u = user or "your-login"
        g = {"connect": None, "commit": None,
             "brief_url": "/artefacts/brief.md", "repo": REPO}
        if not IDEAS:
            g["headline"] = "The board is empty. Answer the question above."
            g["steps"] = [
                "Type one line that answers the question, then send it.",
                "One thought per line. It lands the moment you send it: "
                "nothing waits for the other two.",
                "Answer the question as written. Three people answering three "
                "different questions is what stopped anything clustering.",
            ]
            return g
        if not ready:
            g["headline"] = ("%d ideas, %d bands, and not one of them has two "
                             "different people in it." % (len(IDEAS), len(BANDS)))
            g["tally"] = tally
            g["steps"] = [
                "Nobody has converged yet. Every band is one person, so there is "
                "nothing agreed to build.",
                ("%d band(s) are one person repeating themselves. Repetition is "
                 "not consensus: those are still seedlings." % len(tall))
                if tall else
                "Every idea is still a seedling: no two are close enough to be "
                "the same idea. They are protected, so nothing is lost.",
                "Who has typed what: %s. If that is lopsided, the quiet two are "
                "the ones who can break the deadlock." % tally,
                "Next move, pick one: answer the question in the words the others "
                "are using, so an overlap can be seen at all.",
                "Or change the question above to the one you are all actually "
                "answering. That is usually the real fix.",
            ]
            return g
        b = ready[0]
        g["headline"] = ("Band %s is ready to build: %d different people agree "
                         "(%d ideas)." % (b["id"], b["people"], b["ideas"]))
        g["tally"] = tally
        g["steps"] = [
            "%s: %s" % (b["by"], b["idea"]),
            "Point your own coding agent at the ghost and let it pull the brief. "
            "You copy and paste no ideas at all.",
            "Ask it: \"Call get_position. Honour already_binding, busy, and "
            "tried_before. Then build build_these, and do not drop "
            "do_not_drop_these.\"",
            "Commit so git log shows three people's thinking turning into code.",
        ]
        g["connect"] = json.dumps({"mcpServers": {"ghost": {
            "type": "http", "url": "https://<GHOST_HOST>/mcp",
            "headers": {"Authorization":
                        "Basic <base64 of %s:YOUR-PASSWORD>" % u}}}}, indent=2)
        g["commit"] = "round %d: band %s - %s" % (
            board["round"], b["id"], b["idea"][:60])
        return g


# ---- the brief a coding agent pulls ---------------------------------------
def _when(at):
    return time.strftime("%Y-%m-%d", time.gmtime(at))


def build_brief(top=5, now=None):
    with LOCK:
        now = time.time() if now is None else now
        m = the_map()
        tasks = [b for b in m if not b["seedling"]][:top]
        seeds = [b for b in m if b["seedling"]]
        mem = ensure_memory()
        binding, busy, tried = [], [], []
        if mem:
            binding = [{"text": row["text"],
                        "decided_by": NAME.get(row["decided_by"], row["decided_by"]),
                        "at": _when(row["at"])} for row in mem.canon()]
            busy = [{"area": row["area"], "seat": row["seat"],
                     "held_by": NAME.get(row["seat"], row["seat"]),
                     "until": row["expires_at"]} for row in mem.live_leases(now)]
            tried = [{"text": row["text"],
                      "by": NAME.get(row["seat"], row["seat"]),
                      "at": _when(row["at"]), "reason": row["reason"]}
                     for row in mem.lessons()]
        return {
            "already_binding": binding,
            "busy": busy,
            "tried_before": tried,
            "hole": board["hole"],
            "question": board["question"],
            "ideas_on_the_board": len(IDEAS),
            "bands": len(BANDS),
            "build_these": [{"idea": b["idea"], "backed_by": b["contributors"],
                             "people": b["people"], "ideas": b["ideas"],
                             "score": b["score"]}
                            for b in tasks],
            "do_not_drop_these": [{"idea": b["idea"], "author": b["contributors"][0],
                                   "ideas": b["ideas"], "score": b["score"]}
                                  for b in seeds],
            "who_typed_what": counts_by_person(),
            "rules": [
                "Read already_binding, busy, and tried_before before building. "
                "They are the settled picture.",
                "already_binding was accepted from a band of two or more people. "
                "It still holds after the question changes.",
                "busy is one writer per area for 30 minutes. Take a free area.",
                "tried_before was rejected with a reason. Do not file those words "
                "again unless you have a new reason.",
                "build_these are bands TWO OR MORE DIFFERENT PEOPLE reached "
                "independently, highest score first. One person repeating "
                "themselves is never in here: repetition is not consensus.",
                "do_not_drop_these are seedlings: one person, held verbatim and "
                "protected. Being outnumbered never drops one. A seedling is not "
                "accepted or rejected.",
                "score = (k+1)/(n+2) + sqrt(2*ln(R)/n). When two bands tie, the "
                "one whose people have more accepted work ranks first.",
                "Closeness is lexical TF-IDF cosine, not meaning. Two ideas that "
                "agree in different words will sit in different bands.",
            ],
        }


def brief_markdown():
    b = build_brief()
    out = ["# The board, as a brief", "",
           "Hole %s. %d ideas in %d bands." % (b["hole"], b["ideas_on_the_board"],
                                               b["bands"])]
    if b["question"]:
        out += ["", "**The question:** %s" % b["question"]]
    out += ["", "## Already binding"]
    out += ["- **%s**  _(accepted by %s on %s)_" % (x["text"], x["decided_by"], x["at"])
            for x in b["already_binding"]] or ["- nothing accepted yet"]
    out += ["", "## Busy areas"]
    out += ["- **%s** held by %s" % (x["area"], x["held_by"])
            for x in b["busy"]] or ["- none"]
    out += ["", "## Tried before"]
    out += ["- **%s**  _(%s on %s, rejected because %s)_"
            % (x["text"], x["by"], x["at"], x["reason"])
            for x in b["tried_before"]] or ["- none"]
    out += ["", "## Build these"]
    out += ["- **%s**  _(%d people: %s, %d ideas, score %.2f)_"
            % (x["idea"], x["people"], ", ".join(x["backed_by"]), x["ideas"],
               x["score"])
            for x in b["build_these"]]         or ["- nothing yet: no band has two different people in it"]
    out += ["", "## Do not drop these (protected seedlings)"]
    out += ["- **%s**  _(%s alone%s, score %.2f)_"
            % (s["idea"], s["author"],
               ", said %d times" % s["ideas"] if s["ideas"] > 1 else "",
               s["score"])
            for s in b["do_not_drop_these"]] or ["- none"]
    out += ["", "## Who typed what",
            ", ".join("%s %d" % (k, v) for k, v in b["who_typed_what"].items())]
    out += ["", "## The rules that matter"] + ["- %s" % r for r in b["rules"]] + [""]
    return "\n".join(out)


# ---- tools ----------------------------------------------------------------
TOOLS = [
    {
        "name": "submit_shot",
        "description": ("Put one idea on the board. It is placed immediately "
                        "against every idea already there: it joins a band of "
                        "near neighbours, or starts a protected seedling of its "
                        "own. Nothing waits for the other players."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "player": {"type": "string", "description": "Player id, e.g. p1. "
                                                            "Ignored when you sign "
                                                            "in with your own login."},
                "summary": {"type": "string", "description": "The idea, in prose"},
                "claims": {"type": "array", "items": {"type": "string"},
                           "description": "Separable ideas, one per line"},
                "confidence": {"type": "number", "description": "0 to 1"},
                "reason": {"type": "string",
                           "description": "Required only to retry words that were "
                                          "rejected before. Must be a new reason."},
            },
            "required": ["summary"],
        },
    },
    {
        "name": "get_position",
        "description": ("The board as a brief a coding agent can act on: the top "
                        "bands as the task list, and the protected seedlings as "
                        "the things not to drop."),
        "inputSchema": {
            "type": "object",
            "properties": {"player": {"type": "string"}},
            "required": [],
        },
    },
    {
        "name": "decide",
        "description": ("Accept or reject a band that already has two different "
                        "people. Accepted work stays binding after the question "
                        "changes. Rejecting needs a reason and becomes a lesson. "
                        "A seedling cannot be decided."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "player": {"type": "string"},
                "band": {"type": "string", "description": "Band id from the map, e.g. b1"},
                "status": {"type": "string", "enum": ["accepted", "rejected"]},
                "reason": {"type": "string"},
            },
            "required": ["band", "status"],
        },
    },
    {
        "name": "claim_area",
        "description": ("Take the one live lease on an area, such as a directory, "
                        "for 30 minutes. Fails if another player holds it."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "player": {"type": "string"},
                "area": {"type": "string"},
            },
            "required": ["area"],
        },
    },
    {
        "name": "renew_area",
        "description": "Heartbeat. Extends your lease on an area by 30 minutes.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "player": {"type": "string"},
                "area": {"type": "string"},
            },
            "required": ["area"],
        },
    },
    {
        "name": "release_area",
        "description": "Give an area back early.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "player": {"type": "string"},
                "area": {"type": "string"},
            },
            "required": ["area"],
        },
    },
]


def decide_band(seat, band_id, status, reason=""):
    """Canon only for a band two different people already share."""
    with LOCK:
        if seat not in board["players"]:
            return {"ok": False, "reason": "unknown player %s" % seat}
        band = band_of(band_id)
        if not band:
            return {"ok": False, "reason": "unknown band"}
        view = band_view(band)
        if view["people"] < 2:
            return {
                "ok": False,
                "reason": "seedling_protected",
                "message": "A lone idea stays protected. It is not accepted or rejected.",
            }
        if status not in ("accepted", "rejected"):
            return {"ok": False, "reason": "status must be accepted or rejected"}
        if status == "rejected" and not (reason or "").strip():
            return {"ok": False, "reason": "reason_required",
                    "message": "Rejecting needs a reason."}
        mem = ensure_memory()
        if not mem:
            return {"ok": False, "reason": "store_unavailable"}
        now = time.time()
        if status == "accepted":
            mem.add_canon(view["idea"], seat, now)
            # The lesson names the person who offered the idea.
            event("accepted", "%s accepted band %s." % (who(seat), view["id"]))
        else:
            mem.add_lesson(view["idea"], reason.strip(), view["rep_seat"], now)
            event("rejected", "%s rejected band %s because %s" % (
                who(seat), view["id"], reason.strip()))
        for member in view["seats"]:
            mem.bump(member, status == "accepted")
        return {"ok": True, "status": status, "band": view["id"], "text": view["idea"]}


def claim_area(seat, area, now=None):
    if seat not in board["players"]:
        return {"ok": False, "reason": "unknown player %s" % seat}
    mem = ensure_memory()
    if not mem:
        return {"ok": False, "reason": "store_unavailable"}
    result = mem.claim(seat, area, time.time() if now is None else now, LEASE_SECONDS)
    if not result["ok"] and result.get("held_by"):
        result["message"] = "Area %s is held by %s." % (
            result["area"], NAME.get(result["held_by"], result["held_by"]))
    return result


def release_area(seat, area, now=None):
    if seat not in board["players"]:
        return {"ok": False, "reason": "unknown player %s" % seat}
    mem = ensure_memory()
    if not mem:
        return {"ok": False, "reason": "store_unavailable"}
    return mem.release(seat, area, time.time() if now is None else now)


def call_tool(name, args, seat=None, viewer=False):
    if name == "submit_shot":
        if viewer:
            return {"ok": False,
                    "reason": "This login reads the board but does not play."}
        player = seat or args.get("player")
        if player not in board["players"]:
            return {"ok": False, "reason": "unknown player %s" % player}
        texts = args.get("claims") or []
        if not texts:
            texts = to_lines(args.get("summary"))
        if not texts:
            return {"ok": False, "reason": "nothing to put on the board"}
        reason = args.get("reason") or ""
        landings = [ingest(player, t, reason=reason) for t in texts]
        return {"ok": True, "placed": sum(1 for l in landings if l.get("ok")),
                "landings": [{"landed": l["landed"],
                              "band": None if not l.get("band") else l["band"]["id"],
                              "with": [] if not l.get("band") else l["band"]["contributors"],
                              "closeness": l.get("closeness"),
                              "message": l.get("message")} for l in landings],
                "board_size": len(IDEAS), "brief": build_brief()}
    if name == "get_position":
        with LOCK:
            brief = build_brief()
            return {"hole": board["hole"], "question": board["question"],
                    "ideas_on_the_board": len(IDEAS), "bands": len(BANDS),
                    "already_binding": brief["already_binding"],
                    "busy": brief["busy"],
                    "tried_before": brief["tried_before"],
                    "brief": brief, "map": the_map()}
    if name == "decide":
        if viewer:
            return {"ok": False, "reason": "This login reads the board but does not play."}
        player = seat or args.get("player")
        return decide_band(player, args.get("band") or "", args.get("status") or "",
                           args.get("reason") or "")
    if name in ("claim_area", "renew_area"):
        if viewer:
            return {"ok": False, "reason": "This login reads the board but does not play."}
        player = seat or args.get("player")
        return claim_area(player, args.get("area") or "")
    if name == "release_area":
        if viewer:
            return {"ok": False, "reason": "This login reads the board but does not play."}
        player = seat or args.get("player")
        return release_area(player, args.get("area") or "")
    raise ValueError("unknown tool %s" % name)


def to_lines(text):
    text = (text or "").strip()
    if not text:
        return []
    parts = [p.strip(" -*\t") for p in text.splitlines() if p.strip(" -*\t")]
    if len(parts) == 1:
        parts = [p.strip() for p in re.split(r'(?<=[.!?])\s+', parts[0]) if p.strip()]
    out = []
    for p in parts:
        p = p.rstrip('.').strip()
        if p and p not in out:
            out.append(p[:300])
        if len(out) >= 10:
            break
    return out


# ---- JSON-RPC / MCP -------------------------------------------------------
def handle_rpc(msg, seat=None, viewer=False):
    mid = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") or {}
    if method == "initialize":
        return {"jsonrpc": "2.0", "id": mid, "result": {
            "protocolVersion": PROTOCOL,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "ghost", "version": "0.5.0"}}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": mid, "result": {"tools": TOOLS}}
    if method == "tools/call":
        try:
            out = call_tool(params.get("name"), params.get("arguments") or {},
                            seat=seat, viewer=viewer)
            return {"jsonrpc": "2.0", "id": mid, "result": {
                "content": [{"type": "text", "text": json.dumps(out, indent=2)}],
                "structuredContent": out, "isError": False}}
        except Exception as e:                      # noqa: BLE001
            return {"jsonrpc": "2.0", "id": mid, "result": {
                "content": [{"type": "text", "text": str(e)}], "isError": True}}
    if method and method.startswith("notifications/"):
        return None
    return {"jsonrpc": "2.0", "id": mid,
            "error": {"code": -32601, "message": "method not found: %s" % method}}


# ---- state views ----------------------------------------------------------
def base_state(user=""):
    with LOCK:
        m = the_map()
        return {
            "user": user,
            "hole": board["hole"],
            "question": board["question"],
            "ideas_on_the_board": len(IDEAS),
            "bands": len(BANDS),
            "seedlings": sum(1 for b in m if b["seedling"]),
            "map": m,
            "per_player": {NAME.get(p, p): sum(1 for i in IDEAS if i["seat"] == p)
                           for p in board["players"]},
            "paying_this_round": paying_now(),
            "paying_name": NAME.get(paying_now(), paying_now()),
            "guidance": guidance(user),
            "distance": closest_cross_person(),
            "keys": {"set": len(KEYS), "of": len(board["players"])},
            "receipts": {p: dict(SPEND[p]) for p in board["players"]},
            "events": list(EVENTS),
        }


def paying_now():
    return PLAYERS[ROTATION["i"] % len(PLAYERS)] if PLAYERS else None


def play_state(user):
    s = base_state(user)
    seat = USER_PLAYER.get(user)
    with LOCK:
        mine = [i for i in IDEAS if i["seat"] == seat] if seat else []
        s["you"] = {
            "user": user, "player": seat, "name": NAME.get(seat, seat),
            "can_shoot": bool(seat), "viewer": user in VIEWERS,
            "my_count": len(mine),
            "mine": [{"text": i["text"], "band": i["band"], "at": i["at"],
                      "alone": len(band_of(i["band"])["members"]) == 1}
                     for i in mine][::-1],
            "my_bands": [{"text": i["text"], "band": i["band"],
                          "alone": len(band_of(i["band"])["members"]) == 1}
                         for i in mine[-8:]][::-1],
        }
    return s


# ---- pages ----------------------------------------------------------------
CSS = """
:root{color-scheme:light dark;--bg:#fbfaf8;--fg:#1b1a18;--mut:#6b6762;--line:#e4e0da;
 --card:#fff;--acc:#e08a1e;--ok:#2f7d4f;--okbg:rgba(47,125,79,.14);
 --bad:#b3261e;--badbg:rgba(179,38,30,.12);--seed:#7a4fb5;--seedbg:rgba(122,79,181,.14)}
@media (prefers-color-scheme:dark){:root{--bg:#141312;--fg:#eceae6;--mut:#9a948c;
 --line:#2b2927;--card:#1c1b19;--ok:#6cc08c;--bad:#f08a80;--seed:#b89ae0}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);
 font:16px/1.5 ui-sans-serif,system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:50rem;margin:0 auto;padding:1.2rem 16px 4rem}
h1{font-size:1.3rem;margin:0 0 .2rem;letter-spacing:-.01em}
h2{font-size:1rem;margin:0 0 .5rem}
.mut{color:var(--mut)} .sm{font-size:.86rem}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;
 padding:.9rem 1rem;margin:.9rem 0}
.bar{display:flex;flex-wrap:wrap;gap:.3rem .9rem;font-size:.85rem;color:var(--mut)}
.bar b{color:var(--fg)}
textarea{width:100%;min-height:5.5rem;padding:.7rem .8rem;border:1px solid var(--line);
 border-radius:10px;background:var(--bg);color:var(--fg);font:inherit;resize:vertical}
textarea:focus{outline:2px solid var(--acc);outline-offset:1px}
button{appearance:none;border:0;border-radius:10px;background:var(--acc);color:#1b1a18;
 font:inherit;font-weight:650;padding:.7rem 1.3rem;cursor:pointer;min-height:44px}
button[disabled]{opacity:.5;cursor:default}
.row{display:flex;gap:.8rem;align-items:center;flex-wrap:wrap;margin-top:.6rem}
.res{margin-top:.7rem;padding:.6rem .8rem;border-radius:9px;font-weight:600;display:none}
.res.good{display:block;background:var(--okbg);color:var(--ok)}
.res.seed{display:block;background:var(--seedbg);color:var(--seed)}
.res.bad{display:block;background:var(--badbg);color:var(--bad)}
.res .why{display:block;font-weight:400;font-size:.88rem;margin-top:.2rem}
/* the map: blocks, biggest first. Not a message list. */
.map{display:grid;grid-template-columns:repeat(auto-fill,minmax(15rem,1fr));gap:.7rem}
.band{border:1px solid var(--line);border-radius:11px;padding:.7rem .8rem;
 background:var(--card);border-left:4px solid var(--ok)}
.band.seed{border-left-color:var(--seed)}
.band .idea{font-weight:600;line-height:1.35}
.band .foot{margin-top:.45rem;font-size:.8rem;color:var(--mut);
 display:flex;justify-content:space-between;gap:.5rem}
.band .tagx{font-size:.68rem;letter-spacing:.04em;text-transform:uppercase;
 font-weight:700;color:var(--seed);margin-bottom:.2rem}
.band .tagx.agreed{color:var(--ok)}
.band .also{margin-top:.35rem;font-size:.8rem;color:var(--mut)}
.band.new{animation:pop .9s ease}
@keyframes pop{from{box-shadow:0 0 0 3px var(--acc)}to{box-shadow:none}}
.ev{display:flex;gap:.6rem;padding:.35rem 0;border-bottom:1px solid var(--line);
 font-size:.88rem;align-items:baseline}
.ev:last-child{border-bottom:0}
.ev time{color:var(--mut);font-variant-numeric:tabular-nums;font-size:.8rem;flex:0 0 auto}
.k{font-size:.68rem;letter-spacing:.04em;text-transform:uppercase;font-weight:700;
 flex:0 0 5rem;color:var(--mut)}
.k-merged{color:var(--ok)} .k-seedling{color:var(--seed)}
.k-restart,.k-rejected{color:var(--bad)}
table{border-collapse:collapse;width:100%;font-size:.9rem}
th,td{text-align:left;padding:.3rem .5rem;border-bottom:1px solid var(--line)}
th{color:var(--mut);font-weight:600;font-size:.8rem}
pre{background:var(--bg);border:1px solid var(--line);border-radius:9px;
 padding:.7rem .8rem;overflow-x:auto;font-size:.78rem;line-height:1.45;margin:.5rem 0}
.note{border-left:3px solid var(--acc);padding:.1rem 0 .1rem .7rem;margin:.5rem 0}
.qcard{border-left:4px solid var(--acc)}
.dist{margin:.5rem 0 .1rem;font-size:.95rem;font-weight:600}
.dist.far{color:var(--bad)} .dist.near{color:var(--ok)}
.lang{margin:.35rem 0 0;border-left:3px solid var(--seed);padding-left:.6rem}
.q{font-size:1.18rem;font-weight:650;line-height:1.3;margin:0}
input{flex:1 1 14rem;padding:.6rem .7rem;border:1px solid var(--line);border-radius:9px;
 background:var(--bg);color:var(--fg);font:inherit;min-height:44px}
.split{display:grid;grid-template-columns:1fr 18rem;gap:.8rem;align-items:start}
.guide{border:1px solid var(--line);border-radius:11px;padding:.75rem .85rem;
 background:var(--bg);border-top:4px solid var(--acc);position:sticky;top:.5rem}
.guide h3{margin:0 0 .4rem;font-size:.95rem;line-height:1.3}
.guide ol{margin:0;padding-left:1.1rem;font-size:.85rem}
.guide li{margin:.25rem 0}
.guide pre{font-size:.72rem}
.mymine{border-bottom:1px solid var(--line);padding:.4rem 0}
.mymine:last-child{border-bottom:0}
@media (max-width:46rem){.split{grid-template-columns:1fr}.guide{position:static}}
a{color:inherit;text-decoration-color:var(--acc)}
@media (max-width:30rem){.map{grid-template-columns:1fr}.k{flex-basis:4.2rem}}
"""

MAPJS = """
const $=i=>document.getElementById(i);
const pad=n=>String(n).padStart(2,'0');
let seen={};
function drawDistance(d){
 const e=$('dist'), pr=$('distpair');
 if(!e) return;
 if(!d||d.closest===null||d.pairs_compared===0){
  e.className='dist';e.textContent='No two people have both typed yet, so there is nothing to measure.';
  pr.textContent='';pr.title='';return;}
 const near=d.closest>=d.needs;
 e.className='dist '+(near?'near':'far');
 e.textContent='Closest any two people have come: '+d.closest.toFixed(2)+
   ', needs '+d.needs.toFixed(2)+(near?' - that is a merge.':' - no merge yet.');
 if(d.pair){
  const a=d.pair[0], b=d.pair[1];
  pr.textContent='The two closest ideas, across '+d.pairs_compared+' cross-person pairs: '+
    a.name+' "'+a.text.slice(0,70)+'" and '+b.name+' "'+b.text.slice(0,70)+'"';
  pr.title=a.name+': '+a.text+'

'+b.name+': '+b.text;
 }
}
function drawGuide(el,g){
 if(!g){el.innerHTML='';return;}
 let h='<h3>'+g.headline+'</h3>'+
  (g.tally?'<p class="mut sm" style="margin:0 0 .4rem">Typed so far: <b>'+g.tally+'</b></p>':'')+
  '<ol>'+g.steps.map(s=>'<li>'+s+'</li>').join('')+'</ol>';
 if(g.connect){h+='<pre>'+g.connect.replace(/</g,'&lt;')+'</pre>';}
 if(g.commit){h+='<p class="mut sm" style="margin:.3rem 0 0">Commit as:<br><code>'+
   g.commit.replace(/</g,'&lt;')+'</code><br>'+g.repo+'</p>';}
 h+='<p class="mut sm" style="margin:.5rem 0 0">Fallback that always works: '+
   '<a href="'+g.brief_url+'">the board as a brief</a>, paste it by hand.</p>';
 el.innerHTML=h;
}
function drawMap(el,m){
 if(!m.length){el.innerHTML='<p class="mut sm">Nothing on the board yet. Type the first idea.</p>';return;}
 el.innerHTML=m.map(b=>{
  const isNew=!(b.id in seen)||seen[b.id]!==b.ideas; seen[b.id]=b.ideas;
  const tag=b.seedling
   ?(b.ideas>1?'seedling, protected &middot; one person, said '+b.ideas+' times'
             :'seedling, protected &middot; one person')
   :(b.people+' different people agree');
  const also=b.ideas>1?('<div class="also">'+b.ideas+' ideas from '+b.people+
   (b.people===1?' person':' people')+'</div>'):'';
  return '<div class="band'+(b.seedling?' seed':'')+(isNew?' new':'')+'">'+
   '<div class="tagx'+(b.seedling?'':' agreed')+'">'+tag+'</div>'+
   '<div class="idea">'+b.idea+'</div>'+also+
   '<div class="foot"><span>'+b.by+'</span><span>score '+b.score.toFixed(2)+
   '</span></div></div>';
 }).join('');
}
"""

PLAY_HTML = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>The board</title><style>%s</style></head><body><main>
<h1>The board</h1>
<p class="mut sm">You are <b id="who">-</b>. Type as often as you like.
<a href="/artefacts/">the monitor</a></p>

<div class="card qcard">
  <p class="mut sm" style="margin:0 0 .2rem">This hole is about</p>
  <p class="q" id="q">loading</p>
  <div class="row" id="qedit" hidden>
    <input id="qi" maxlength="200" placeholder="What is this hole about?">
    <button id="qgo">Set it</button>
  </div>
  <p class="mut sm" style="margin:.3rem 0 0"><a href="#" id="qtoggle">change the question</a>
  &middot; answer this and nothing else, or nothing can cluster</p>
</div>

<div class="card">
  <h2>Your idea</h2>
  <p class="mut sm">One thought per line. It lands on the board the moment you
  send it: nothing waits for anybody.</p>
  <textarea id="t" placeholder="What is the answer, or the next move?"></textarea>
  <div class="row"><button id="go">Put it on the board</button></div>
  <div class="res" id="res"></div>
</div>

<div class="card">
  <div class="bar">
    <span><b id="n">0</b> ideas</span><span><b id="nb">0</b> bands</span>
    <span><b id="ns">0</b> seedlings</span><span>paying now <b id="pay">-</b></span>
    <span>keys <b id="keys">-</b></span>
  </div>
  <p class="mut sm" style="margin:.35rem 0 0">Typed so far: <b id="tally">-</b></p>
  <p class="dist" id="dist">-</p>
  <p class="mut sm" id="distpair" title=""></p>
  <p class="mut sm lang">The matcher compares <b>words, not meaning</b>. Two people
  who agree in different languages will read as far apart, so if you want the board
  to see your agreement, type in the same language as the others.</p>
  <p class="mut sm note">Everyone's ideas are visible the moment they land. The
  hiding rule is gone on purpose: speed was worth more than anti-anchoring, so
  read the map, do not read it as a conversation.</p>
  <div class="split">
    <div class="map" id="map"></div>
    <aside class="guide" id="guide"></aside>
  </div>
</div>

<div class="card"><h2>What you have put on the board</h2>
<div id="mine" class="mut sm">nothing yet</div></div>
<p class="mut sm">Refreshes every 2 seconds. Nothing is stored on disk, so a
restart of the ghost empties the board.</p>
<script>%s
function show(kind,msg,why){const r=$('res');r.className='res '+kind;
 r.innerHTML=msg+(why?'<span class="why">'+why+'</span>':'');}
function draw(s){
 const y=s.you;
 $('who').textContent=(y.name||y.user)+(y.player?' - '+y.user:' - viewer');
 $('n').textContent=s.ideas_on_the_board;$('nb').textContent=s.bands;
 $('ns').textContent=s.seedlings;$('pay').textContent=s.paying_name||'-';
 $('keys').textContent=s.keys.set+' of '+s.keys.of;
 drawMap($('map'),s.map);
 drawGuide($('guide'),s.guidance);
 $('tally').textContent=Object.entries(s.per_player).map(([k,v])=>k+' '+v).join(', ');
 drawDistance(s.distance);
 $('q').textContent=s.question||'(not set)';
 $('mine').innerHTML=(y.mine&&y.mine.length)?y.mine.map(i=>
   '<div class="mymine">'+i.text+'<br><span class="mut">band '+i.band+
   (i.alone?' - still alone, protected':' - merged with others')+'</span></div>').join('')
   :'nothing yet';
 if(!y.can_shoot){$('t').disabled=true;$('go').disabled=true;
  $('go').textContent='Viewers do not play';}
}
$('qtoggle').onclick=e=>{e.preventDefault();
 const b=$('qedit');b.hidden=!b.hidden;if(!b.hidden){$('qi').value=$('q').textContent;$('qi').focus();}};
$('qgo').onclick=async()=>{
 const q=$('qi').value.trim();
 if(q.length<5){show('bad','Give the question a few words.','');return;}
 $('qgo').disabled=true;
 try{const r=await fetch('/play/question',{method:'POST',cache:'no-store',
   headers:{'content-type':'application/json'},body:JSON.stringify({question:q})});
  const d=await r.json();
  if(d.ok){$('qedit').hidden=true;show('good','Question set. Everyone sees it now.','');}
  else{show('bad','Question NOT changed.',d.reason||'');}
 }catch(e){show('bad','Question NOT changed.','Could not reach the ghost.');}
 $('qgo').disabled=false;await tick();
};
async function tick(){
 try{const r=await fetch('/play/state.json',{cache:'no-store'});
  if(!r.ok)throw new Error(r.status);draw(await r.json());}
 catch(e){show('bad','Cannot reach the ghost.','Your text is safe in the box.');}
}
$('go').onclick=async()=>{
 const text=$('t').value.trim();
 if(!text){show('bad','Type something first.','The box is empty, nothing was sent.');return;}
 $('go').disabled=true;$('go').textContent='Sending...';
 try{
  const r=await fetch('/play/shot',{method:'POST',cache:'no-store',
   headers:{'content-type':'application/json'},body:JSON.stringify({text})});
  let d={};try{d=await r.json();}catch(e){}
  if(d.ok){
   const L=d.landings||[];
   const merged=L.filter(x=>x.landed==='merged'), seeds=L.filter(x=>x.landed==='seedling');
   let msg=[],why=[];
   if(merged.length){msg.push(merged.length+' joined a band');
    why.push('with '+[...new Set(merged.flatMap(x=>x.with))].join(', '));}
   if(seeds.length){msg.push(seeds.length+' started a protected seedling');
    why.push('nobody else is near it yet, and being outnumbered cannot drop it');}
   show(seeds.length&&!merged.length?'seed':'good','On the board: '+msg.join(', ')+'.',why.join('. '));
   $('t').value='';
  }else{show('bad','NOT sent. Your words are still in the box.',
   d.reason||('The ghost answered '+r.status+'. Press the button again.'));}
 }catch(e){show('bad','NOT sent. Your words are still in the box.',
  'The ghost could not be reached. Press the button again: sending twice is safe.');}
 $('go').disabled=false;$('go').textContent='Put it on the board';
 await tick();
};
tick();setInterval(tick,2000);
</script></main></body></html>
""" % (CSS, MAPJS)

ARTEFACTS_HTML = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Ghost monitor</title><style>%s</style></head><body><main>
<h1>The ghost monitor</h1>
<p class="mut sm">Read-only, refreshes every 2 seconds. <span id="when"></span>
&middot; <a href="/play">where you type</a></p>
<div class="card">
  <div class="bar">
    <span>hole <b id="hole">-</b></span><span><b id="n">0</b> ideas</span>
    <span><b id="nb">0</b> bands</span><span><b id="ns">0</b> seedlings</span>
    <span>paying now <b id="pay">-</b></span><span>keys <b id="keys">-</b></span>
  </div>
  <p class="mut sm" style="margin:.35rem 0 0">Typed so far: <b id="tally">-</b></p>
  <p class="dist" id="dist">-</p>
  <p class="mut sm" id="distpair" title=""></p>
  <p class="mut sm lang">The matcher compares <b>words, not meaning</b>. Two people
  who agree in different languages will read as far apart, so if you want the board
  to see your agreement, type in the same language as the others.</p>
  <p class="q" id="q" style="margin:.5rem 0 0">-</p>
  <div class="split" style="margin-top:.7rem">
    <div class="map" id="map"></div>
    <aside class="guide" id="guide"></aside>
  </div>
</div>
<div class="card"><h2>What the ghost is doing</h2>
<div id="ev" class="mut sm">nothing yet</div></div>
<div class="card"><h2>Connect your coding agent</h2>
<p class="mut sm">This closes the loop with no copy and paste: the board becomes
your agent's brief. Paste this into your own Claude Code or Cursor MCP config,
as <b id="me">you</b>, with the password you used to open this page.</p>
<pre id="cfg"></pre>
<p class="mut sm">Ask it first: <b>"Call get_position, build everything under
already_binding, busy, and tried_before, then build build_these, and do not drop do_not_drop_these."</b></p>
<p class="mut sm">If an agent will not connect, the hand path always works:
<a href="/artefacts/brief.md">the board as a brief</a>.</p></div>
<div class="card"><h2>Who typed what, and who pays</h2>
<table id="pp"><tr><th>player</th><th>ideas on the board</th></tr></table>
<table id="rcpt" style="margin-top:.6rem"><tr><th>player</th><th>rounds paid</th><th>calls</th><th>tokens</th></tr></table></div>
<script>%s
async function tick(){
 try{const r=await fetch('/artefacts/state.json',{cache:'no-store'});
  if(!r.ok)throw new Error(r.status);
  const s=await r.json();
  $('hole').textContent=s.hole;$('n').textContent=s.ideas_on_the_board;
  $('nb').textContent=s.bands;$('ns').textContent=s.seedlings;
  $('pay').textContent=s.paying_name||'-';$('keys').textContent=s.keys.set+' of '+s.keys.of;
  drawMap($('map'),s.map);
  drawGuide($('guide'),s.guidance);
  $('tally').textContent=Object.entries(s.per_player).map(([k,v])=>k+' '+v).join(', ');
  drawDistance(s.distance);
 drawDistance(s.distance);
  $('q').textContent=s.question||'(not set)';
  $('ev').innerHTML=s.events.length?s.events.map(e=>{const d=new Date(e.at*1000);
   return '<div class="ev"><time>'+pad(d.getHours())+':'+pad(d.getMinutes())+':'+pad(d.getSeconds())+
    '</time><span class="k k-'+e.kind+'">'+e.kind+'</span><span>'+e.text+'</span></div>';}).join(''):'nothing yet';
  const pp=$('pp');pp.innerHTML='<tr><th>player</th><th>ideas on the board</th></tr>';
  for(const k of Object.keys(s.per_player)){
   pp.insertAdjacentHTML('beforeend','<tr><td>'+k+'</td><td>'+s.per_player[k]+'</td></tr>');}
  const t=$('rcpt');t.innerHTML='<tr><th>player</th><th>rounds paid</th><th>calls</th><th>tokens</th></tr>';
  for(const p of Object.keys(s.receipts)){const v=s.receipts[p];
   t.insertAdjacentHTML('beforeend','<tr><td>'+p+'</td><td>'+v.rounds_paid+'</td><td>'+v.calls+'</td><td>'+v.tokens+'</td></tr>');}
  const u=s.user||'your-login';$('me').textContent=u;
  $('cfg').textContent=JSON.stringify({mcpServers:{ghost:{type:'http',
   url:'https://<GHOST_HOST>/mcp',
   headers:{Authorization:'Basic <base64 of '+u+':YOUR-PASSWORD>'}}}},null,2);
  $('when').textContent='updated '+new Date().toLocaleTimeString();
 }catch(e){$('when').textContent='could not reach the ghost';}
}
tick();setInterval(tick,2000);
</script></main></body></html>
""" % (CSS, MAPJS)


class Handler(BaseHTTPRequestHandler):
    server_version = "ghost"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        return

    def _send(self, code, body=b"", ctype="application/json"):
        self.send_response(code)
        self.send_header("content-type", ctype)
        self.send_header("content-length", str(len(body)))
        self.send_header("cache-control", "no-store")
        self.send_header("x-robots-tag", "noindex, nofollow")
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _json(self, code, obj, extra=None):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.send_header("cache-control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _authed(self):
        got = self.headers.get("authorization", "")
        if not got.startswith("Bearer "):
            return False
        return secrets.compare_digest(got[7:].strip(), TOKEN)

    def _need_token(self):
        self._json(401, {"error": "a bearer token or your own login is required"},
                   {"www-authenticate": 'Bearer realm="ghost"'})

    def _user(self):
        u = (self.headers.get("x-player-user") or "").strip().lower()
        return u if re.fullmatch(r"[a-z0-9]{1,32}", u or "") else ""

    def _is_local_only(self):
        if self.headers.get("x-forwarded-for") or self.headers.get("x-forwarded-proto"):
            return False
        return self.client_address[0] in ("127.0.0.1", "::1")

    def do_GET(self):
        path = self.path.split("?", 1)[0].rstrip("/") or "/"
        if path.startswith("/health"):
            return self._send(200, b"ok\n", "text/plain")
        if path == "/token":
            if not self._is_local_only():
                return self._send(404, b"", "text/plain")
            return self._send(200, (TOKEN + "\n").encode(), "text/plain")
        if path == "/play/state.json":
            return self._json(200, play_state(self._user()))
        if path in ("/play", "/play/index.html"):
            return self._send(200, PLAY_HTML.encode(), "text/html; charset=utf-8")
        if path == "/artefacts/state.json":
            return self._json(200, base_state(self._user()))
        if path == "/artefacts/brief.md":
            return self._send(200, brief_markdown().encode(),
                              "text/markdown; charset=utf-8")
        if path in ("/artefacts", "/artefacts/index.html"):
            return self._send(200, ARTEFACTS_HTML.encode(), "text/html; charset=utf-8")
        return self._send(404, b"", "text/plain")

    def do_HEAD(self):
        """A browser, a link preview or a crawler may send HEAD. Answer it
        instead of 501, which is what a judge's tab would otherwise see."""
        path = self.path.split("?", 1)[0].rstrip("/") or "/"
        known = ("/health", "/play", "/play/state.json", "/artefacts",
                 "/artefacts/state.json", "/artefacts/brief.md",
                 "/play/index.html", "/artefacts/index.html")
        code = 200 if path in known or path.startswith("/health") else 404
        self.send_response(code)
        self.send_header("content-type", "text/html; charset=utf-8")
        self.send_header("content-length", "0")
        self.send_header("cache-control", "no-store")
        self.end_headers()

    def do_POST(self):
        path = self.path.split("?", 1)[0].rstrip("/") or "/"
        try:
            n = int(self.headers.get("content-length") or 0)
        except ValueError:
            n = 0
        if n > 1_000_000:
            return self._json(413, {"error": "body too large"})
        raw = self.rfile.read(n) if n else b""

        if path == "/play/shot":
            user = self._user()
            seat = USER_PLAYER.get(user)
            if not seat:
                return self._json(403, {"ok": False,
                                        "reason": "This login reads the board but "
                                                  "does not play."})
            try:
                body = json.loads(raw or b"{}")
            except ValueError:
                return self._json(400, {"ok": False,
                                        "reason": "The ghost could not read that. "
                                                  "Press the button again."})
            texts = to_lines(body.get("text"))
            if not texts:
                return self._json(400, {"ok": False, "reason": "Type something first."})
            landings = [ingest(seat, t) for t in texts]
            return self._json(200, {
                "ok": True, "placed": len(landings),
                "landings": [{"landed": l["landed"], "band": l["band"]["id"],
                              "with": [c for c in l["band"]["contributors"]
                                       if c != NAME.get(seat, seat)],
                              "closeness": l["closeness"]} for l in landings],
                "board_size": len(IDEAS)})

        if path == "/play/question":
            user = self._user()
            seat = USER_PLAYER.get(user)
            if not seat:
                return self._json(403, {"ok": False,
                                        "reason": "Viewers do not set the question."})
            try:
                body = json.loads(raw or b"{}")
            except ValueError:
                return self._json(400, {"ok": False, "reason": "bad json"})
            q = (body.get("question") or "").strip()[:200]
            if len(q) < 5:
                return self._json(400, {"ok": False,
                                        "reason": "Give the question at least a few words."})
            with LOCK:
                was = board["question"]
                board["question"] = q
                save()
            event("question", "%s changed the question to: %s (was: %s)"
                  % (NAME.get(seat, seat), q, was or "nothing"))
            return self._json(200, {"ok": True, "question": q})

        if path == "/key":
            if not self._authed():
                return self._need_token()
            try:
                body = json.loads(raw or b"{}")
            except ValueError:
                return self._json(400, {"error": "bad json"})
            player = body.get("player")
            key = body.get("key") or ""
            if player not in board["players"]:
                return self._json(400, {"error": "unknown player"})
            if len(key) < 8:
                return self._json(400, {"error": "key looks empty"})
            with LOCK:
                KEYS[player] = key
            event("key", "%s set their API key, %d characters. %d of %d keys in."
                  % (who(player), len(key), len(KEYS), len(board["players"])))
            return self._json(200, {"ok": True, "keys_set": len(KEYS),
                                    "of": len(board["players"])})

        if not path.startswith("/mcp"):
            return self._send(404, b"", "text/plain")
        user = self._user()
        seat = USER_PLAYER.get(user)
        viewer = user in VIEWERS
        if not self._authed() and not (seat or viewer):
            return self._need_token()
        try:
            msg = json.loads(raw or b"{}")
        except ValueError:
            return self._send(400, b"bad json", "text/plain")
        out = handle_rpc(msg, seat=seat, viewer=viewer)
        extra = {}
        if msg.get("method") == "initialize":
            extra["mcp-session-id"] = secrets.token_hex(16)
        if out is None:
            return self._json(202, {}, extra)
        return self._json(200, out, extra)


def main():
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    srv.daemon_threads = True
    sys.stdout.write("bearer token: %s\n" % TOKEN)
    sys.stdout.flush()
    n = load()
    if n:
        event("restored", "Ghost started and restored %d idea(s) in %d band(s) from "
                          "disk. Nothing typed was lost. API keys are NOT saved, so "
                          "all three must be pasted again." % (n, len(BANDS)))
    else:
        event("restart", "Ghost started with an empty board. Ideas are saved to disk "
                         "from now on and survive a restart. API keys never are.")
    event("opened", "Board open. Ideas land the moment they are typed: nothing "
                    "waits for a quorum. The question is: %s" % board["question"])
    srv.serve_forever()


if __name__ == "__main__":
    main()
