#!/usr/bin/env python3
"""Send settled ideas from a Grok or Claude session to the ghost board.

Grok (Cursor) runs this on afterAgentResponse. Claude Code runs it on Stop.
Both pass the assistant text on stdin. The hook keeps only lines inside a
```ghost fence. It does not forward secrets, and it does not send a claim
the board already has.

Auth is never written here. It is read from GHOST_AUTHORIZATION, or from a
local .cursor/mcp.json ghost server entry that is gitignored.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

DEFAULT_URL = "https://imploa.iprocess.ai/mcp"
MAX_CLAIMS = 3
SEATS = {
    "geoff": "p1",
    "alex": "p2",
    "paul": "p3",
    "collab1": "p1",
    "collab2": "p2",
    "collab3": "p3",
}
GHOST_FENCE = re.compile(r"```ghost\s*\n(.*?)```", re.IGNORECASE | re.DOTALL)
BULLET = re.compile(r"^\s*(?:[-*]|\d+[.)])\s+(.*\S)\s*$")
SECRET = re.compile(
    r"(authorization|api[_ -]?key|bearer\s|password|secret|token\s*[:=]|basic\s+[a-z0-9+/=]{8,})",
    re.IGNORECASE,
)
WORD = re.compile(r"[a-z0-9]+")
NOTE = (
    "When you have a new idea or solution, put it only in a ghost block, one claim per line:\n"
    "```ghost\n"
    "- the claim in plain words\n"
    "```\n"
    "Neue Idee oder Lösung nur in einen ghost-Block schreiben, eine Behauptung pro Zeile. "
    "A hook sends that block to the ghost board. Never put a key, token, or password in it."
)


def extract_claims(text: str) -> list[str]:
    """Lines inside a ```ghost fence. At most three. Nothing else counts."""
    if not text:
        return []
    claims: list[str] = []
    for block in GHOST_FENCE.findall(text):
        for raw in block.splitlines():
            line = raw.strip()
            if not line or line.startswith("```"):
                continue
            bullet = BULLET.match(line)
            chosen = _clean(bullet.group(1) if bullet else line)
            if chosen and chosen not in claims:
                claims.append(chosen)
            if len(claims) >= MAX_CLAIMS:
                return claims
    return claims


def _clean(text: str) -> str:
    text = re.sub(r"\s+", " ", (text or "")).strip(" -*")
    if len(text) < 20 or text.endswith("?"):
        return ""
    if SECRET.search(text):
        return ""
    if len(WORD.findall(text.lower())) < 5:
        return ""
    return text[:300]


def tokens(text: str) -> set[str]:
    return {word for word in WORD.findall(text.lower()) if len(word) > 2}


def already_there(claim: str, existing: list[str]) -> bool:
    mine = tokens(claim)
    if not mine:
        return False
    for other in existing:
        theirs = tokens(other)
        if not theirs:
            continue
        if len(mine & theirs) / min(len(mine), len(theirs)) >= 0.72:
            return True
    return False


def _texts_from(items) -> list[str]:
    found = []
    for item in items or []:
        if isinstance(item, dict):
            found.append(item.get("text") or item.get("idea") or "")
        elif isinstance(item, str):
            found.append(item)
    return found


def board_texts(position: dict) -> list[str]:
    """Every idea the live ghost returns, whichever list it used."""
    if not isinstance(position, dict):
        return []
    found: list[str] = []
    brief = position.get("brief") if isinstance(position.get("brief"), dict) else {}
    for source in (position, brief):
        for key in ("already_binding", "tried_before", "build_these", "do_not_drop_these", "on_the_board"):
            found.extend(_texts_from(source.get(key)))
    for band in position.get("map") or []:
        if isinstance(band, dict) and band.get("idea"):
            found.append(band["idea"])
    return [item for item in found if item]


def seat_from_authorization(header: str) -> str:
    if not header.lower().startswith("basic "):
        return ""
    import base64

    try:
        decoded = base64.b64decode(header.split(None, 1)[1].strip()).decode()
    except (ValueError, UnicodeDecodeError):
        return ""
    user = decoded.split(":", 1)[0].strip().lower()
    return SEATS.get(user, "")


def load_ghost_config(roots: list[str]) -> tuple[str, str]:
    url = os.environ.get("GHOST_MCP_URL", "").strip()
    header = os.environ.get("GHOST_AUTHORIZATION", "").strip()
    if url and header:
        return url, header
    for root in roots:
        path = Path(root) / ".cursor" / "mcp.json"
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        ghost = (data.get("mcpServers") or {}).get("ghost") or {}
        url = url or ghost.get("url") or ""
        headers = ghost.get("headers") or {}
        header = header or headers.get("Authorization") or headers.get("authorization") or ""
        if url and header:
            return url, header
    return url or DEFAULT_URL, header


def ledger_path(root: str) -> Path:
    folder = Path(root) / ".ghost"
    folder.mkdir(parents=True, exist_ok=True)
    return folder / "sent.json"


def _digest(claim: str) -> str:
    return hashlib.sha256(_clean(claim).lower().encode()).hexdigest()


def _seen(root: str) -> set[str]:
    path = ledger_path(root)
    if not path.is_file():
        return set()
    try:
        return set(json.loads(path.read_text(encoding="utf-8")).get("hashes") or [])
    except (OSError, json.JSONDecodeError):
        return set()


def unseen(root: str, claims: list[str]) -> list[str]:
    seen = _seen(root)
    return [claim for claim in claims if _digest(claim) not in seen]


def mark_sent(root: str, claims: list[str]) -> None:
    seen = _seen(root)
    seen.update(_digest(claim) for claim in claims)
    ledger_path(root).write_text(
        json.dumps({"hashes": sorted(seen)}), encoding="utf-8"
    )


def post_mcp(url: str, header: str, method_params: dict) -> dict:
    body = json.dumps(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": method_params}
    ).encode()
    request = urllib.request.Request(
        url,
        data=body,
        headers={
            "Authorization": header,
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        },
    )
    with urllib.request.urlopen(request, timeout=15) as response:
        payload = json.loads(response.read().decode())
    result = payload.get("result") or {}
    if result.get("isError"):
        raise RuntimeError("ghost rejected the call")
    structured = result.get("structuredContent")
    if isinstance(structured, dict):
        return structured
    content = result.get("content") or []
    if content and isinstance(content[0], dict) and content[0].get("text"):
        try:
            parsed = json.loads(content[0]["text"])
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def context_message(event_name: str) -> dict:
    if event_name == "SessionStart":
        return {
            "hookSpecificOutput": {
                "hookEventName": "SessionStart",
                "additionalContext": NOTE,
            }
        }
    return {"additional_context": NOTE}


def handle(event: dict, post=post_mcp) -> dict:
    name = event.get("hook_event_name") or ""
    if name in ("sessionStart", "SessionStart"):
        return context_message(name)
    if event.get("stop_hook_active"):
        return {}
    text = event.get("text") or event.get("last_assistant_message") or ""
    claims = extract_claims(text)
    if not claims:
        return {}
    roots = [item for item in (event.get("workspace_roots") or []) if item]
    cwd = event.get("cwd") or os.getcwd()
    if cwd not in roots:
        roots.insert(0, cwd)
    claims = unseen(roots[0], claims)
    if not claims:
        return {}
    url, header = load_ghost_config(roots)
    if not header:
        sys.stderr.write("ghost hook: no local ghost login, nothing sent\n")
        return {}
    player = os.environ.get("GHOST_PLAYER", "").strip() or seat_from_authorization(header)
    try:
        position = post(url, header, {"name": "get_position", "arguments": {"player": player}})
    except (OSError, urllib.error.URLError, RuntimeError, json.JSONDecodeError) as exc:
        sys.stderr.write("ghost hook: could not read the board (%s)\n" % type(exc).__name__)
        position = {}
    existing = board_texts(position)
    fresh = [claim for claim in claims if not already_there(claim, existing)]
    mark_sent(roots[0], [claim for claim in claims if claim not in fresh])
    if not fresh:
        return {}
    try:
        post(
            url,
            header,
            {
                "name": "submit_shot",
                "arguments": {"player": player, "claims": fresh, "summary": fresh[0]},
            },
        )
    except (OSError, urllib.error.URLError, RuntimeError, json.JSONDecodeError) as exc:
        sys.stderr.write("ghost hook: submit failed (%s)\n" % type(exc).__name__)
        return {}
    mark_sent(roots[0], fresh)
    sys.stderr.write("ghost hook: sent %d claim(s) as %s\n" % (len(claims), player or "unknown"))
    return {}


def main() -> None:
    raw = sys.stdin.read()
    if not raw.strip():
        json.dump({}, sys.stdout)
        return
    try:
        event = json.loads(raw)
    except json.JSONDecodeError:
        json.dump({}, sys.stdout)
        return
    if not isinstance(event, dict):
        json.dump({}, sys.stdout)
        return
    json.dump(handle(event), sys.stdout)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write("ghost hook: stopped (%s)\n" % type(exc).__name__)
        json.dump({}, sys.stdout)
