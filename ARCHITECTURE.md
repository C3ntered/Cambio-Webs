# Cambio Architecture

How cambiogame.com is built: what runs where, how a game moves between the
browser and the server, and the trade-offs behind it. For gameplay rules and a
rule-to-code map, see `GAME_MECHANICS_REFERENCE.md`.

Author: Kai Holland · Last updated: 2026-10-05

## 1. Context and goals

Cambio is a real-time multiplayer card game for 2+ players (default max 4)
plus a single-player practice mode against a bot. The design goals that shape
everything below:

- **Free to host.** It runs on one small free-tier VM, so memory use has to
  stay bounded and there is no paid database.
- **The server owns the game.** Clients send *intents* ("draw a card"), and the
  server validates each one and broadcasts the result. The browser never
  decides game state.
- **Survive flaky connections.** Phones lose signal and people refresh. A
  dropped player should get their seat back, not lose the game.
- **No accounts.** You join with a username and a six-character room code or a
  `/join/ABC123` link.

## 2. System overview

```mermaid
flowchart LR
    subgraph Browser
        HTML[index.html<br/>markup + CSS]
        Bridge[bridge.js<br/>API calls, socket, rendering,<br/>reconnect]
        SS[(sessionStorage<br/>room + player_id)]
        HTML --- Bridge
        Bridge --- SS
    end

    subgraph VM["Oracle Cloud ARM VM (Kaisserver)"]
        Nginx[Nginx<br/>TLS via Certbot<br/>WebSocket upgrade]
        subgraph Uvicorn["Uvicorn - single process"]
            REST[REST endpoints<br/>/api/rooms/...]
            WS[WebSocket handler<br/>/ws/room_id]
            Static[Static files<br/>/, /join/id, /bridge.js]
            RM[GameRoomManager<br/>in-memory rooms, sockets,<br/>bot tasks, timers]
            BG[Background loops<br/>cleanup every 60s<br/>timers every 1s]
            REST --> RM
            WS --> RM
            BG --> RM
        end
        Nginx --> Static
        Nginx --> REST
        Nginx --> WS
    end

    Bridge -- HTTPS --> Nginx
    Bridge -- WSS --> Nginx
```

| Layer | Tech | Where |
| --- | --- | --- |
| Client | HTML, CSS, vanilla JS | `Frontend/index.html`, `Frontend/bridge.js` |
| Edge | Nginx reverse proxy, Let's Encrypt (Certbot) | VM config, not in repo |
| App server | FastAPI + Uvicorn, Python 3.11, Pydantic v2 | `Backend/backend.py` |
| State | Python dicts in `GameRoomManager` | process memory |
| Tests | pytest | `Backend/test_*.py` |

The same FastAPI process serves the frontend files and the API, so in
production everything lives on one origin (`https://cambiogame.com`). Because
of that, CORS mostly matters for local development and the old Render URL.

## 3. Backend components

All backend code is in `Backend/backend.py`.

### Data model (Pydantic)

```mermaid
classDiagram
    Room "1" *-- "1" GameState
    Room "1" *-- "2..n" Player
    Player "1" o-- "0..n" Card : hand slots (None = eliminated)
    GameState o-- Card : deck, discard_pile

    class Room {
        room_id : 6-char code
        status : GameStatus
        players
        num_decks, initial_hand_size
        turn_timer_enabled
        last_activity, grace_period_end
    }
    class GameState {
        current_turn
        deck, discard_pile
        cambio_called, cambio_caller
        final_round_turns
        tiebreak_*
    }
    class Player {
        player_id : 8-char uuid prefix
        username, is_bot, is_connected
        hand : List~Card | None~
        pending_drawn_card
        pending_ability
        pending_swap_targets
        pending_replacement_target
    }
```

- `Room` holds settings and lifecycle. `GameState` holds per-round state and
  is reset between rounds.
- An eliminated card leaves a `None` in its hand slot instead of shrinking the
  list, so table positions stay stable for rendering and for "swap slot 2"
  style actions.
- The `pending_*` fields on `Player` work as a small per-player state machine
  for multi-step actions: draw, then swap or discard; use or skip an ability;
  confirm a look-and-swap; owe a replacement card.

### Room lifecycle

```mermaid
stateDiagram-v2
    [*] --> WAITING : POST /api/rooms
    WAITING --> PLAYING : start_game
    PLAYING --> GRACE_PERIOD : final round done after Cambio
    GRACE_PERIOD --> FINISHED : 10s expires, scores tallied
    GRACE_PERIOD --> TIEBREAK : lowest score tied
    TIEBREAK --> TIEBREAK : tiebreak draws tie again
    TIEBREAK --> FINISHED : tiebreak decided
    FINISHED --> PLAYING : play_again
    WAITING --> [*] : stale cleanup
    FINISHED --> [*] : stale cleanup
    PLAYING --> [*] : abandoned cleanup
```

### `GameRoomManager`

One global instance (`room_manager`) is the only source of truth. It holds:

| Registry | Shape | Purpose |
| --- | --- | --- |
| `rooms` | `room_id -> Room` | All game state |
| `room_connections` | `room_id -> {player_id -> WebSocket}` | Who to broadcast to |
| `bot_turn_tasks` | `room_id -> asyncio.Task` | The bot turn currently scheduled |
| `disconnect_grace_tasks` | `(room_id, player_id) -> Task` | Pending seat removals, cancelled on reconnect |
| `bot_opponent_memory` | `(room_id, bot_id) -> {(player, slot) -> Card}` | Cards the bot has seen |

Its methods fall into five groups: room CRUD (create, join, settings, add
bot), turn flow (`start_game`, `next_turn`, `end_turn`, `perform_cambio_call`),
abilities (`resolve_card_ability`, `resolve_pending_swap_decision`), scoring
(`tally_scores`, `complete_scoring`, tiebreaks), and messaging
(`broadcast_to_room`, `send_to_player`).

### Concurrency model

Everything runs on **one asyncio event loop in one process**. There are no
locks because nothing runs in parallel. A handler mutates state between
`await` points, and the next coroutine sees the result. Two things depend on
this:

1. **Only one worker.** Running `uvicorn --workers 2` (or two VMs) would give
   each process its own `rooms` dict. Players in the same room could end up on
   different processes and never see each other.
2. **Mutate, then await.** A handler that `await`s in the middle of a
   multi-step change (for example, broadcasting before it finishes updating
   state) lets other coroutines see half-applied state. `turn_ready_at` is a
   short transition lock that stops the next player from acting before the
   turn-change broadcasts have gone out.

### Background loops

Started in FastAPI's `lifespan`:

- **Cleanup loop (every 60 s):** `cleanup_stale_rooms()` removes rooms
  according to the policy in §6.
- **Timer loop (every 1 s):** finishes scoring when a room's grace period ends,
  and auto-advances turns that have gone past the optional 60-second turn timer.

Bot turns don't use a loop. `schedule_bot_turn()` starts one `asyncio.Task`
per bot turn, with random delays (`BOT_*_DELAY_RANGE`) so the bot plays at a
human pace.

## 4. Client (`bridge.js`)

- **API base:** `getApiBase()` uses the page's own origin in production,
  `localhost:8000` when the page is opened from a `file://` URL, and
  `localhost:8000` when the page is served on port 8080.
- **Session:** `{room_id, player_id}` is kept in **sessionStorage**, not
  localStorage. It survives a refresh in the same tab, but a second tab
  doesn't take over the seat.
- **Socket:** connects with `wss://<host>/ws/<room_id>`, sends `join` first,
  replies to server `heartbeat` messages, and dispatches about 35 server event
  types to render functions.
- **Reconnect:** any close the user didn't trigger retries with backoff
  `1s, 2s, 4s, 8s, 15s (repeats)` and re-sends the same `join`. Leaving on
  purpose sets `intentionalDisconnect` so the client doesn't retry.

## 5. Protocol

### REST (lobby setup)

| Method | Path | Does |
| --- | --- | --- |
| POST | `/api/rooms` | Create room, creator becomes first player, returns `player_id` |
| GET | `/api/rooms/{id}` | Room state (see §8) |
| POST | `/api/rooms/{id}/join` | Join with username, returns `player_id` and `websocket_url` |
| POST | `/api/rooms/{id}/bot` | Add a practice bot |
| PATCH | `/api/rooms/{id}/settings` | Hand size, deck count, turn timer (only while waiting or finished) |
| POST | `/api/rooms/{id}/start` | Start the round |

### WebSocket (gameplay)

All messages are JSON `{"type": ..., "data": {...}}`.

**Client → server:** `join` (must be first), `heartbeat_ack`,
`draw_card`, `draw_from_discard`, `resolve_draw` (`swap` / `discard`),
`play_card`, `eliminate_card`, `give_replacement`, `use_ability`,
`skip_ability`, `resolve_swap_decision`, `end_viewing`, `call_cambio`,
`tiebreak_draw`, `tally_scores`, `start_game`, `play_again`, `add_bot`,
`update_settings`, `game_state_request`, `leave_room`.

**Server → client:** a full `game_state` snapshot on join, then events
such as `card_drawn`, `card_played`, `cards_swapped`, `card_eliminated`,
`ability_opportunity`, `ability_resolution`, `turn_ended`, `turn_timeout`,
`cambio_called`, `grace_period_started`, `tiebreak_*`, `game_ended`,
`player_joined/left/disconnected/reconnected`, `heartbeat`, `error`.
Most events include the updated `room` so clients can re-render from server
state rather than patching their local copy.

### A turn, end to end

```mermaid
sequenceDiagram
    participant A as Player A (bridge.js)
    participant S as FastAPI /ws
    participant M as GameRoomManager
    participant B as Player B

    A->>S: {"type":"draw_card"}
    S->>M: validate turn + no pending action
    M-->>S: card, updated room
    S-->>A: card_drawn (card visible)
    S-->>B: player_drew_card (pending card hidden)
    A->>S: {"type":"resolve_draw","data":{"action":"swap","index":2}}
    S->>M: swap into slot 2, old card to discard
    S-->>A: card_played + room
    S-->>B: card_played + room
    alt discarded card has an ability (7-8 peek, 9-10 spy, J/Q swap, K look and swap)
        S-->>A: ability_opportunity
        A->>S: use_ability / skip_ability
    end
    S->>M: end_turn, then next_turn
    S-->>A: turn_ended
    S-->>B: turn_ended (B's turn)
```

## 6. Reliability

**Heartbeat.** The server sends `heartbeat` every 10 s and closes the socket
if the client has been silent for 25 s. Mobile browsers sometimes keep dead
sockets open, and this clears them out.

**Disconnect grace (90 s).** When a socket drops, the player is marked
`is_connected = False` and a removal task is scheduled. If the same
`player_id` sends `join` again within 90 s, the task is cancelled and the
player gets their seat and hand back (`player_reconnected`). Otherwise
`remove_player_from_game()` runs and fixes up turn order.

**Stale-room cleanup (memory bound):**

| Room state | Removed after |
| --- | --- |
| Bot-only / abandoned bot room | 5 min |
| Playing, no humans connected | 10 min |
| Playing, humans connected, idle | 20 min |
| Waiting, no humans connected | 15 min |
| Waiting, humans connected | 45 min |
| Finished | 10 min |

**Restarts lose everything.** State lives only in memory, so a deploy or a VM
reboot ends every active game. That's acceptable for a casual game; the
`server_closing` event lets clients show a message instead of failing
silently.

## 7. Key decisions and trade-offs

| Decision | Why | Cost |
| --- | --- | --- |
| In-memory state, no DB | Free hosting, simple, fast | Single process only; restarts end games; can't scale out |
| Server-authoritative | Prevents illegal moves; one ruleset | Every action takes a network round trip |
| One `backend.py` (~3.4k lines) | Easy to deploy and search | Hard to navigate; bot, rules and transport are mixed together |
| Full-room snapshots in events | Clients re-render from truth, fewer desync bugs | Bigger messages, and it exposes hidden info (see §8) |
| sessionStorage for session | Refresh-safe without a second tab taking over the seat | Closing the tab loses the seat |
| Oracle free-tier ARM VM + Nginx (moved from Render/Railway) | No cost, no cold starts, control over WebSocket proxying | Kai runs the OS, TLS renewals and process supervision |
| Bot runs inside the game server | Practice mode with no extra infrastructure | Bot logic shares the event loop with real players |

## 8. Known risks and follow-ups

These come from reading the code for this doc. They're listed so they can be
fixed or deliberately accepted.

1. **Hidden cards are sent to every client.** `game_state` and most broadcasts
   send `room.model_dump()`, which includes every player's `hand` and the full
   `deck` order. `get_room_dict_for_broadcast()` only hides a pending draw. And
   `GET /api/rooms/{id}` returns the whole `Room` to anyone who has the code.
   Anyone who opens DevTools can see every card. **Fix:** build a per-player
   view that replaces opponents' cards and the deck with `{hidden: true}`
   placeholders and counts, and send each socket its own view.
2. **`player_id` is the only credential.** It's an 8-character UUID prefix,
   and it's included in room broadcasts. A player in the room could open a
   socket with someone else's `player_id` during that player's 90-second grace
   window (or while they're connected) and act as them. **Fix:** give each
   player a separate random secret (`secrets.token_urlsafe`) at create/join,
   keep it out of broadcasts, and require it in `join`.
3. **Single worker is an unwritten rule.** Note it in the deploy config (for
   example, a systemd unit running `uvicorn` with no `--workers` flag) so a
   future "performance" change doesn't break rooms.
4. **Stale comment.** `getApiBase()` still says "use Render backend". Production
   is now same-origin on the Oracle VM.
5. **Nginx/systemd config isn't in the repo.** Adding a `deploy/` folder
   (Nginx site file, systemd unit, renewal notes) would make rebuilding the VM
   repeatable.

## 9. Local development

```bash
python3 -m pip install -r Backend/requirements.txt
DEBUG=true python3 -m uvicorn Backend.backend:app --host 127.0.0.1 --port 8000
# open http://127.0.0.1:8000
python3 -m pytest Backend
```

`DEBUG=true` adds localhost to the CORS allowlist. `ALLOWED_ORIGINS` (comma
separated) adds more origins.
