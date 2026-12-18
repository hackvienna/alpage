# The build, as cut down at 14:30

Replaces the four-player, six-agent shape. Transport, tools and keys unchanged.

## 1. The shape

Three laptops, one human each (p1, p2, p3). Each runs three agents in process and
sends one shot a round to the ghost over MCP (`submit_shot`, `get_position`) at
`<GHOST_HOST>`. The ghost holds the ball, owns the clock and cuts noise.
Mazed is the fourth participant and the user interface: it shows the ball, speaks
the ghost's lines and takes the human's answer. No terminal.

```
  p1            p2            p3
  AST           AST           AST     humans speak only to AST
   |             |             |
 SCOUT SHOT    SCOUT SHOT    SCOUT SHOT
   \             |             /
    ---- submit_shot / get_position ----
                 |
            GHOST   ball, clock, fuser
                 |
            MAZED   4th seat, see and talk
```

## 2. The three agents per laptop

- **AST** - input. The only thing the human speaks to. Turns their words into a
  round brief, and calls the other two only if needed.
- **SCOUT** - subbed out to for outside facts. One call, 3 facts, each sourced.
- **SHOT** - writes the claims (`text`, `confidence`, `source`), marks
  `dissents_from[]`, calls `submit_shot`.

**Protect tokens.** One call per agent per round, 300 words out, hard.
SCOUT is **not called at all** when no claim in AST's draft needs a source. SHOT
is **not called at all** when the draft is already 3 or fewer claims with sources
- AST submits them itself. Floor 3 calls a round across the room, ceiling 9. No
agent waits on a human: the ghost's prompts all have defaults, section 4.

## 3. Paul's layers

A **layer** is a number on a claim group, not on a player.

- **L0 scratch pad** - produced but not submitted. Stays on the laptop, never
  reaches the ghost, deleted at round close.
- **L1 in play** - submitted groups, in `agreed[]`, `open[]` or `contested[]`.
- **L2 carried** - promoted, goes into the next round's prompt.
- **L3** - in the final answer.

**What moves a claim up.** Each round close, score every group:

```
score = (k + 1) / (n + 2)  +  sqrt( 2 * ln(R) / n )
k = rounds in which at least one player backed it
n = rounds it has been visible
R = rounds played so far
```

First term is a real Beta(1,1) posterior mean. Second is the UCB bonus, which
keeps a young, rarely-seen claim surfacing. Top three by score go to L2 - the
ranking step already in `ARCHITECTURE.md` section 3 step 3, now with arithmetic.
Expensive version: per-player reliability weights, and Thompson sampling to pick
`next_question`. Not today.

**Discard, ex-post.** At round close a group goes to `ruled_out[]` only if it is
below the score line **and** contradicted by two or more players **and** not a
protected seedling. Reason never blank; `ruled_out[]` stays on the board.

**The seedling rule.** A claim backed by exactly one player and contradicted by
one or more others is a **seedling**.

1. Contradiction count can never discard it. Two others outvoting it does
   nothing. That is the whole difference from majority vote.
2. Held verbatim in `open[]` with its author's name and
   `protected_until_round = R + 2`. Two rounds minimum.
3. Only its author retracting it, or the named evidence coming back against it,
   removes it.
4. Promoted to L2 on any one of: a second player backs it; the named evidence
   supports it; the fuser cites it to explain a contested item.
5. Cap, so it is not free: two protected seedlings per player per hole. A third
   replaces that player's oldest, which then follows the ordinary rule.

**The three bins stay.** Bins are within a round, layers across rounds. Agreed
becomes L2, Unique stays verbatim and is seedling-eligible, Contested stays open.
Nothing is replaced.

## 4. The ghost as noise-cutter

Its job is the next 15 to 60 minutes, nothing further.

- **Dropped silently:** duplicates of an agreed claim, claims with no source when
  the round asked for one, anything over the cap, anything not actionable within
  the hour.
- **Surfaced:** one contested item, one next question, one seedling.
- **Hard maximum on a human's first screen: 120 words, 3 key presses, 7 things.**
  Never a fourth key press, whatever it found.
- **It never asks a question.** Every prompt has a default and a timer.
- **Stuck:** close on the deadline with the default, write one line to `stuck[]`
  on the board, play on. Nobody is interrupted.

## 5. What this makes simpler

- 9 agent calls a round instead of 24: about a third of the cost and tokens.
- Round time is the slowest of three agents, not six, so the 90-second round is
  real.
- On round-robin keys, 9 calls queue twice under the 4 to 6 in-flight cap, not six
  times. The 429 risk, the worst symptom we had, is mostly gone.

## 6. Cut list - do not build these

- The fourth laptop and p4. Quorum is 2 of 3.
- Agents a4, a5, a6 and the six-agent fan-out prompt.
- The terminal ballot; it lives in Mazed.
- The LiveKit / Percept-1 voice read-out. Mazed is the see-and-talk layer.
- The four-column scoreboard. Three columns plus the fused centre.
- The P1 to P8 polish list. We build this tool using this tool.
- Any further golf breakdown. Keep the diagram, drop the analogy.
