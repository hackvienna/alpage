# alpage

Repo from Team Alex Paul Geoff. Grok Build Hackathon Vienna, 18 Dec 2026.

## What it is

A shared workspace for three people and their AI coding agents, with a coordinator
in the middle that cuts noise instead of adding it.

Three laptops, one human each. Each laptop runs three agents in process. A human
only ever talks to one of them. Each laptop sends **one shot a round** to a
central agent we call the ghost, over MCP. The ghost holds the shared state, owns
the clock, fuses the three shots into one position and sends it back to everyone.
Then the next round starts from that position.

Like better ball golf, except the ball also moves forward between rounds, and
nobody's shot is thrown away just for being alone.

## The one idea that makes it not a vote

Three answers blended together give you something blander than any of the three.
So the ghost does not blend. It keeps what two or more people agree on, keeps
disagreements with the question that would settle them, and **protects a claim
that only one person made**.

That last part is the point. The lone idea is the one a majority vote deletes, and
it is often the one worth having. A claim backed by one player and contradicted by
others cannot be discarded by contradiction alone: it is held, named, and given
two rounds to prove itself. It rises if someone else backs it, if the evidence
supports it, or if the fuser has to cite it to explain a disagreement.

Ideas are ranked by `(k+1)/(n+2) + sqrt(2*ln(R)/n)` where `k` is how many rounds
someone backed the claim, `n` how many rounds it has been visible, and `R` the
rounds played. A Beta posterior mean plus a UCB bonus, so an idea that has not had
its chance yet still gets looked at.

## The agents on each laptop

| Agent | Job |
| --- | --- |
| AST | The input. The only thing a human talks to. |
| SCOUT | Outside facts. One call, three sourced facts. Skipped when nothing needs a source. |
| SHOT | Writes the claims and submits the shot. Skipped when AST's draft is already short enough. |

Nine agent calls a round across the room, not twenty four. Every agent is capped
at one call a round and 300 words out.

## The interface

Mazed is the fourth seat at the table and the user interface. It shows the
position, speaks the ghost's lines and takes the human's answer. No terminal.

## Rules the ghost follows

- It never asks a question. Every prompt has a default and a timer.
- A human's first screen is at most 120 words, 7 items, 3 key presses.
- It keeps everyone on what is achievable in the next 15 to 60 minutes.
- When it is stuck it closes on the deadline with the default and logs one line.

## Status

Built on the day. `SPEC.md` is the build spec, cut down at 14:30 from a
four-player design to three.

Running it needs a ghost host and one API key per player. The host and the keys
are not in this repo and never will be. Keys are held in memory by the ghost,
never written to disk, never logged, never put in a URL.

Ideas, accepted work, rejected paths, and area leases are written under the
ghost's state directory (`commons.db` next to `board.json`). A coding agent
still calls `get_position`. The brief now leads with what is already binding,
which areas are busy, and which paths were rejected and why, then the bands to
build and the seedlings not to drop. `decide` accepts or rejects only a band
two different people share. `claim_area` gives one area to one player for 30
minutes. `boardmem.py` has to sit in the same directory as `ghost.py`.

## Session hooks

Grok and Claude send marked ideas to the board on their own.

- Grok, in Cursor: `.cursor/hooks.json` runs `ghost/session_hook.py` at session start and after each reply.
- Claude Code: `.claude/settings.json` runs the same script at session start and when a turn stops.

The script reads only a `ghost` block. One claim per line, at most three. Questions, secrets, and lines outside the block stay in the chat. A claim already sent, or already on the board, is not sent again. The board is asked only when the local list does not already know the line.

Put the ghost login in `.cursor/mcp.json` (gitignored) or in `GHOST_AUTHORIZATION`. The hook reads that header and picks the player from the login name. Nothing in this repo contains a password.
