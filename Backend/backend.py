"""
Cambio Card Game backend.

This module owns the FastAPI application, REST endpoints, WebSocket message
handler, in-memory room manager, card/deck helpers, cleanup timers, and the
single-player practice bot for Cambio.

Author: Kai Holland
AI assistance and co-authoring:
    - OpenAI ChatGPT/Codex: code generation, optimization, documentation, and
      implementation assistance.
    - Anthropic Claude: debugging assistance.
    - Google Jules: substantial authorship of Frontend/bridge.js.
Last updated: 2026-06-30
"""

from fastapi import FastAPI, WebSocket, WebSocketDisconnect, HTTPException, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict
from typing import List, Dict, Optional, Tuple
from datetime import datetime, timedelta, timezone
import uuid
import secrets
import string
import json
import os
import asyncio
from enum import Enum
from contextlib import asynccontextmanager

# Secure random number generator for game logic
secure_random = secrets.SystemRandom()

def utc_now() -> datetime:
    """Return a timezone-aware UTC timestamp for game timers."""
    return datetime.now(timezone.utc)

def as_utc(value: datetime) -> datetime:
    """Treat naive timestamps as UTC and convert aware timestamps to UTC."""
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)

# ============================================================================
# Background cleanup task (defined after room_manager is instantiated below)
# ============================================================================

@asynccontextmanager
async def lifespan(app):
    """
    Run application-level background tasks for the FastAPI process.

    The backend stores rooms in memory, so periodic cleanup is important for
    keeping RAM usage bounded on small hosting instances. A second loop handles
    short-lived game timers such as grace-period scoring and optional turn
    timeouts.
    """
    async def _cleanup_loop():
        while True:
            await asyncio.sleep(60)  # Run every minute
            try:
                await room_manager.cleanup_stale_rooms()
            except Exception as e:
                print(f"[Cleanup] Error during cleanup: {e}")

    async def _grace_period_loop():
        """
        Auto-tally scores when the 10-second grace period expires and enforce optional turn timers.
        """
        while True:
            await asyncio.sleep(1)
            try:
                now = utc_now()
                for room_id, room in list(room_manager.rooms.items()):
                    if (room.status == GameStatus.GRACE_PERIOD
                            and room.grace_period_end
                            and now >= room.grace_period_end):
                        await room_manager.complete_scoring(room_id)
                    if room_manager.should_auto_advance_turn(room, now):
                        await room_manager.auto_advance_timed_out_turn(room_id)
            except Exception as e:
                print(f"[RoomTimers] Error: {e}")

    cleanup_task = asyncio.create_task(_cleanup_loop())
    grace_task = asyncio.create_task(_grace_period_loop())
    yield
    cleanup_task.cancel()
    grace_task.cancel()
    for t in (cleanup_task, grace_task):
        try:
            await t
        except asyncio.CancelledError:
            pass

# Initialize FastAPI app
app = FastAPI(title="Cambio Card Game API", lifespan=lifespan)
"""
The main FastAPI application instance for the Cambio Card Game backend.
"""

# Define allowed origins
default_origins = [
    "https://cambiogame.com",
    "https://www.cambiogame.com",
    "https://cambio-webs.onrender.com",
]

# Include local origins only if DEBUG is enabled
if os.environ.get("DEBUG", "").lower() == "true":
    default_origins.extend([
        "http://localhost:8000",
        "http://127.0.0.1:8000",
    ])

# Allow additional origins via environment variable
env_origins = os.environ.get("ALLOWED_ORIGINS", "")
if env_origins:
    default_origins.extend([origin.strip() for origin in env_origins.split(",") if origin.strip()])

# Security Fix: Starlette/FastAPI raises RuntimeError if "*" is in origins when allow_credentials is True.
allow_credentials = True
default_origins = [o for o in default_origins if o != "*"]

if not default_origins:
    default_origins = ["https://cambio-webs.onrender.com"]

# CORS middleware for frontend connection
app.add_middleware(
    CORSMiddleware,
    allow_origins=default_origins,  # In production, specify your frontend domain
    allow_credentials=allow_credentials,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Serve static files (bridge.js, etc.)
base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
frontend_dir = os.path.join(base_dir, "Frontend")
if not os.path.exists(frontend_dir):
    # Fallback if running from a different context
    frontend_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "../Frontend")

# Global cache for static files to improve performance and avoid blocking I/O
_static_cache: Dict[tuple[str, str], Response] = {}

async def _get_cached_response(filepath: str, media_type: str) -> Optional[Response]:
    """Retrieve file content from cache or read it non-blockingly."""
    cache_key = (filepath, media_type)
    if cache_key not in _static_cache:
        # Use asyncio.to_thread to avoid blocking the event loop with disk I/O
        exists = await asyncio.to_thread(os.path.exists, filepath)
        if not exists:
            return None

        def _read_file():
            with open(filepath, "rb") as f:
                return f.read()

        content = await asyncio.to_thread(_read_file)
        _static_cache[cache_key] = Response(content=content, media_type=media_type)

    return _static_cache[cache_key]

# Explicit route for rules.pdf to ensure it's served correctly
@app.get("/static/rules.pdf")
async def get_rules_pdf():
    pdf_path = os.path.join(frontend_dir, "rules.pdf")
    response = await _get_cached_response(pdf_path, "application/pdf")
    if response:
        return response
    return {"error": "File not found", "path": pdf_path}

@app.get("/bridge.js")
async def get_bridge_js():
    js_path = os.path.join(frontend_dir, "bridge.js")
    response = await _get_cached_response(js_path, "application/javascript")
    if response:
        return response
    return {"error": "File not found"}

app.mount("/static", StaticFiles(directory=frontend_dir), name="static")

# ============================================================================
# Data Models (Pydantic)
# ============================================================================
class GameStatus(str, Enum):
    """
    Lifecycle states for a room.

    WAITING rooms are lobbies, PLAYING rooms have an active round, GRACE_PERIOD
    rooms are resolving final eliminations before scoring, TIEBREAK rooms are
    waiting on revealed final draws, and FINISHED rooms have a winner but may
    still be reused for another round.
    """
    WAITING = "waiting"
    PLAYING = "playing"
    GRACE_PERIOD = "grace_period"
    TIEBREAK = "tiebreak"
    FINISHED = "finished"

class Card(BaseModel):
    """
    A single playing card.

    Suits use human-readable names such as ``"Hearts"``. Jokers are represented
    with both ``suit`` and ``rank`` set to ``"Joker"``.
    """
    suit: str
    rank: str
    
    def __str__(self):
        return f"{self.rank} of {self.suit}"

class Player(BaseModel):
    """
    A human or bot participant in a room.

    ``hand`` keeps card slots as either ``Card`` or ``None``. A ``None`` slot is
    an eliminated card position, which preserves board layout while still
    counting as gone for win-condition checks.
    """
    player_id: str
    username: str
    hand: List[Optional[Card]] = []
    score: int = 0
    is_connected: bool = False
    last_draw_source: Optional[str] = None  # deck or discard
    last_drawn_card: Optional[Card] = None
    pending_drawn_card: Optional[Card] = None  # card drawn, awaiting swap or discard choice
    pending_ability: Optional[str] = None  # Ability waiting to be used or skipped
    pending_swap_targets: Optional[Dict] = None # Stores targets for look_and_swap decision phase
    pending_replacement_target: Optional[Dict] = None  # Opponent slot eliminated; replacement still owed
    is_bot: bool = False

class GameState(BaseModel):
    """
    Round-specific state for a room.

    This object is reset between rounds. It tracks the active deck, discard
    pile, current turn, viewing phase, final-round Cambio state, and optional
    turn-timer start time.
    """
    current_turn: Optional[str] = None  # player_id
    deck: List[Card] = []
    discard_pile: List[Card] = []
    game_phase: str = "waiting"  # waiting, dealing, playing, finished
    turn_number: int = 0
    viewing_phase: bool = False
    cambio_called: bool = False
    cambio_caller: Optional[str] = None
    final_round_turns: Optional[int] = None
    turn_started_at: Optional[datetime] = None
    turn_ready_at: Optional[datetime] = None  # short transition lock before the next player may act
    tiebreak_player_ids: List[str] = []
    tiebreak_draws: Dict[str, Card] = {}
    tiebreak_round: int = 0

class Room(BaseModel):
    """
    A complete game room, including players, settings, and round state.

    Rooms are stored in memory by ``GameRoomManager``. ``last_activity`` drives
    stale-room cleanup, while ``turn_timer_*`` controls the optional 60-second
    AFK turn protection.
    """
    model_config = ConfigDict(arbitrary_types_allowed=True)
    
    room_id: str
    players: List[Player] = []
    game_state: GameState
    status: GameStatus = GameStatus.WAITING
    created_at: datetime
    last_activity: datetime = None  # Updated on any player action
    max_players: int = 4
    min_players: int = 2
    num_decks: int = 1  # Number of decks to use (auto-calculated if >5 players)
    initial_hand_size: int = 4  # Number of cards to deal per player
    last_winner_id: Optional[str] = None
    grace_period_end: Optional[datetime] = None
    turn_timer_enabled: bool = False
    turn_timer_seconds: int = 60

class CreateRoomRequest(BaseModel):
    """
    Payload for creating a new room.

    The creator is added as the first player. ``play_with_bot`` creates a
    practice lobby immediately, and ``turn_timer_enabled`` enables the optional
    60-second timeout for the room.
    """
    username: str
    max_players: int = 4
    num_decks: Optional[int] = None  # If None, auto-calculate based on player count (>5 = 2 decks)
    initial_hand_size: int = 4  # 4, 6, or 8
    play_with_bot: bool = False
    turn_timer_enabled: bool = False

class JoinRoomRequest(BaseModel):
    """
    Payload for joining an existing room.
    """
    username: str

class AddBotRequest(BaseModel):
    """
    Payload for adding one practice bot to a waiting room.
    """
    bot_name: str = "Cambio Bot"

class UpdateRoomSettingsRequest(BaseModel):
    """
    Payload for changing room settings while a room is waiting or finished.

    Mid-round settings changes are rejected so that all clients share one stable
    ruleset for the active round.
    """
    initial_hand_size: Optional[int] = None
    num_decks: Optional[int] = None
    turn_timer_enabled: Optional[bool] = None

# Constants for card deck creation
SUITS = ("Hearts", "Diamonds", "Clubs", "Spades")
RANKS = ("Ace", "2", "3", "4", "5", "6", "7", "8", "9", "10", "Jack", "Queen", "King")

# Pre-computed sets for faster value calculation
NUMERIC_RANKS = {str(n) for n in range(2, 11)}
FACE_RANKS = {"Jack", "Queen", "King"}
BOT_TURN_START_DELAY_RANGE = (2.0, 3.2)
BOT_ACTION_DELAY_RANGE = (1.4, 2.4)
BOT_END_TURN_DELAY_RANGE = (1.2, 2.0)
# A blind/look-and-swap only trades away the bot's own worst card when it's
# at least this bad - otherwise giving up a decent card for an unknown one
# is a bad trade in expectation.
BOT_SWAP_AWAY_VALUE_THRESHOLD = 7
# Cambio is called for certain below the low threshold, and as a coin flip
# in the soft range below it - mirrors a cautious-but-not-perfect player.
BOT_CAMBIO_CALL_SCORE_THRESHOLD = 5
BOT_CAMBIO_CALL_SCORE_SOFT_THRESHOLD = 9
BOT_CAMBIO_CALL_SOFT_CHANCE = 0.35
TIEBREAK_REVEAL_DELAY_SECONDS = 2.0
BOT_ONLY_ROOM_TIMEOUT_SECONDS = 5 * 60
WAITING_EMPTY_ROOM_TIMEOUT_SECONDS = 15 * 60
WAITING_ACTIVE_ROOM_TIMEOUT_SECONDS = 45 * 60
PLAYING_ABANDONED_ROOM_TIMEOUT_SECONDS = 10 * 60
PLAYING_ACTIVE_ROOM_TIMEOUT_SECONDS = 20 * 60
FINISHED_ROOM_TIMEOUT_SECONDS = 10 * 60
WEBSOCKET_HEARTBEAT_INTERVAL_SECONDS = 10
WEBSOCKET_HEARTBEAT_TIMEOUT_SECONDS = 25
# How long a dropped connection's seat is held open for reconnection before
# the player is permanently removed from the room.
DISCONNECT_GRACE_PERIOD_SECONDS = 90

def get_card_value(card: Card, num_decks: int = 1) -> int:
    """
    Return the scoring value for a card according to Cambio rules.
    """
    if card.rank == "Ace":
        return 1
    if card.rank in NUMERIC_RANKS:
        return int(card.rank)
    if card.rank in FACE_RANKS:
        # Red kings count lower with one deck; slightly higher with two decks.
        if card.rank == "King" and card.suit in {"Hearts", "Diamonds"}:
            return -2 if num_decks == 1 else -1
        return 10
    if card.rank == "Joker":
        return 0
    return 10

def get_card_ability(card: Card) -> Optional[str]:
    """
    Map a card rank to its special ability.
    """
    if card.rank in {"7", "8"}:
        return "peek_self"
    if card.rank in {"9", "10"}:
        return "peek_other"
    if card.rank in {"Jack", "Queen"}:
        return "blind_swap"
    if card.rank == "King" and card.suit in {"Clubs", "Spades"}:
        return "look_and_swap"
    return None


def describe_draw_swap(
    username: str,
    hand_index: int,
    drawn_card: Card,
    discarded_card: Card,
    draw_source: str,
) -> str:
    """Describe a draw swap without revealing a private deck draw."""
    if draw_source == "discard":
        incoming = f"{drawn_card} from the discard pile"
    else:
        incoming = "a hidden card drawn from the deck"

    return (
        f"{username} swapped {incoming} with card #{hand_index + 1} "
        f"in their hand ({discarded_card})."
    )

# ============================================================================
# Game Room Manager
# ============================================================================

class GameRoomManager:
    """
    In-memory coordinator for rooms, players, sockets, timers, and bots.

    The app does not use a database; active rooms live in this manager until a
    cleanup policy removes them. Public methods either mutate room state
    directly or broadcast changes to connected clients.
    """
    def __init__(self):
        """Initialize empty room, socket, and bot-task registries."""
        self.rooms: Dict[str, Room] = {}
        self.room_connections: Dict[str, Dict[str, WebSocket]] = {}  # room_id -> {player_id -> websocket}
        self.bot_turn_tasks: Dict[str, asyncio.Task] = {}
        # (room_id, player_id) -> pending removal task, cancelled on reconnect
        self.disconnect_grace_tasks: Dict[tuple[str, str], asyncio.Task] = {}
        # (room_id, bot_id) -> {(target_player_id, card_index): last-seen Card}
        # A bot's best-effort memory of cards it has peeked at or looked at via
        # abilities. Entries are only ever consulted alongside a fresh check
        # that the slot is still occupied, so a stale entry for a card that
        # was since swapped by someone else just makes the bot's guess wrong
        # for that slot rather than causing an invalid move - the same kind
        # of imperfect recall a human player has.
        self.bot_opponent_memory: Dict[Tuple[str, str], Dict[Tuple[str, int], Card]] = {}

    def _normalize_room_id(self, room_id: str) -> str:
        """Return a canonical uppercase room code, or an empty string."""
        if not room_id:
            return ""
        return str(room_id).strip().upper()

    def _resolve_room_id(self, room_id: str) -> Optional[str]:
        """Resolve user-entered room codes against active room IDs."""
        normalized = self._normalize_room_id(room_id)
        if not normalized:
            return None
        if normalized in self.rooms:
            return normalized
        for existing_id in self.rooms:
            if self._normalize_room_id(existing_id) == normalized:
                return existing_id
        return normalized

    def _generate_room_code(self) -> str:
        """Generate a unique six-character room code."""
        alphabet = string.ascii_uppercase + string.digits
        while True:
            room_id = ''.join(secure_random.choice(alphabet) for _ in range(6))
            if room_id not in self.rooms:
                return room_id
    
    def create_room(
        self,
        username: str,
        max_players: int = 8,
        num_decks: Optional[int] = None,
        initial_hand_size: int = 4,
        play_with_bot: bool = False,
        turn_timer_enabled: bool = False
    ) -> Room:
        """
        Create a waiting room and add the creator as the first player.

        If ``play_with_bot`` is true, a practice bot is also added immediately.
        Deck count defaults to two decks for larger maximum player counts.
        """
        room_id = self._generate_room_code()
        player_id = str(uuid.uuid4())[:8]
        
        # Auto-calculate number of decks if not specified: 2 decks if max_players > 5
        if num_decks is None:
            num_decks = 2 if max_players > 5 else 1
        
        player = Player(
            player_id=player_id,
            username=username,
            is_connected=True
        )
        
        room = Room(
            room_id=room_id,
            players=[player],
            game_state=GameState(),
            status=GameStatus.WAITING,
            created_at=datetime.now(),
            last_activity=datetime.now(),
            max_players=max_players,
            num_decks=num_decks,
            initial_hand_size=initial_hand_size,
            turn_timer_enabled=turn_timer_enabled
        )
        
        self.rooms[room_id] = room
        self.room_connections[room_id] = {}

        if play_with_bot:
            self.add_bot_to_room(room_id)
        
        return room

    def add_bot_to_room(self, room_id: str, bot_name: str = "Cambio Bot") -> tuple[Room, str]:
        """
        Add one practice bot to a waiting room.

        A room may only have one bot. Bots are modeled as players so the normal
        dealing, turn, scoring, and cleanup logic can treat them like any other
        participant where possible.
        """
        resolved_room_id = self._resolve_room_id(room_id)
        if not resolved_room_id or resolved_room_id not in self.rooms:
            raise HTTPException(status_code=404, detail="Room not found")

        room = self.rooms[resolved_room_id]
        if room.status != GameStatus.WAITING:
            raise HTTPException(status_code=400, detail="Bots can only join before the game starts")

        if len(room.players) >= room.max_players:
            raise HTTPException(status_code=400, detail="Room is full")

        if any(p.is_bot for p in room.players):
            raise HTTPException(status_code=400, detail="This room already has a bot")

        player_id = f"bot-{str(uuid.uuid4())[:8]}"
        base_name = (bot_name or "Cambio Bot").strip()[:24] or "Cambio Bot"
        name = base_name
        suffix = 2
        existing_names = {p.username for p in room.players}
        while name in existing_names:
            name = f"{base_name} {suffix}"
            suffix += 1

        bot = Player(
            player_id=player_id,
            username=name,
            is_connected=True,
            is_bot=True
        )
        room.players.append(bot)
        room.last_activity = datetime.now()
        return room, player_id
    
    def join_room(self, room_id: str, username: str) -> tuple[Room, str]:
        """
        Add a human player to an existing waiting or finished room.

        Returns the updated room plus the new player ID needed for the WebSocket
        join handshake.
        """
        resolved_room_id = self._resolve_room_id(room_id)
        if not resolved_room_id or resolved_room_id not in self.rooms:
            raise HTTPException(status_code=404, detail="Room not found")
        
        room = self.rooms[resolved_room_id]
        room.room_id = self._normalize_room_id(resolved_room_id)
        
        if room.status not in (GameStatus.WAITING, GameStatus.FINISHED):
            raise HTTPException(status_code=400, detail="Game already started")
        
        if len(room.players) >= room.max_players:
            raise HTTPException(status_code=400, detail="Room is full")
        
        player_id = str(uuid.uuid4())[:8]
        player = Player(
            player_id=player_id,
            username=username,
            is_connected=True
        )
        
        room.players.append(player)
        
        # Removed auto-start - game must be manually started
        return room, player_id

    def update_room_settings(
        self,
        room_id: str,
        initial_hand_size: Optional[int] = None,
        num_decks: Optional[int] = None,
        turn_timer_enabled: Optional[bool] = None
    ) -> Room:
        """
        Update room settings while the room is between active rounds.

        Only waiting and finished rooms can be changed. Active rounds reject
        settings changes to avoid clients disagreeing about rules mid-game.
        """
        resolved_room_id = self._resolve_room_id(room_id)
        if not resolved_room_id or resolved_room_id not in self.rooms:
            raise HTTPException(status_code=404, detail="Room not found")

        room = self.rooms[resolved_room_id]
        if room.status not in (GameStatus.WAITING, GameStatus.FINISHED):
            raise HTTPException(status_code=400, detail="Settings can only be changed between rounds")

        if initial_hand_size is not None:
            if initial_hand_size not in (4, 6, 8):
                raise HTTPException(status_code=400, detail="Hand size must be 4, 6, or 8")
            room.initial_hand_size = initial_hand_size

        if num_decks is not None:
            if num_decks not in (1, 2):
                raise HTTPException(status_code=400, detail="Number of decks must be 1 or 2")
            room.num_decks = num_decks

        if turn_timer_enabled is not None:
            room.turn_timer_enabled = bool(turn_timer_enabled)

        room.last_activity = datetime.now()
        return room

    async def remove_player_from_game(self, room_id: str, player_id: str) -> tuple[Optional[Room], Optional[Player], bool]:
        """
        Permanently remove a player from a room, whether it's still a lobby or
        mid-round (a deliberate "Leave Room" during an active game, or a
        disconnect whose reconnect grace period expired).

        Returns ``(room, player, deleted_room)``. If the last player leaves, the
        room and socket registry are deleted immediately.
        """
        resolved_room_id = self._resolve_room_id(room_id)
        if not resolved_room_id or resolved_room_id not in self.rooms:
            return None, None, False

        room = self.rooms[resolved_room_id]
        player = next((p for p in room.players if p.player_id == player_id), None)
        if not player:
            return room, None, False

        # Work out who should inherit the turn (if it was this player's turn)
        # from the OLD, pre-removal ordering, mirroring next_turn()'s wraparound
        # logic instead of clamping - clamping skips a player whenever the
        # departing player was last in turn order.
        next_current_id = None
        if room.game_state.current_turn == player_id and len(room.players) > 1:
            old_index = room.players.index(player)
            next_index = (old_index + 1) % len(room.players)
            next_current_id = room.players[next_index].player_id

        room.players = [p for p in room.players if p.player_id != player_id]
        self.remove_connection(resolved_room_id, player_id)
        self.cancel_disconnect_grace(resolved_room_id, player_id)
        self._forget_bot_memory_of_player(resolved_room_id, player_id)

        # Anyone who owed *this* player an elimination replacement can never
        # fulfill that obligation now that they've left.
        await self.release_replacement_debts_to(
            resolved_room_id, player_id,
            f"{player.username} left before you could give them a replacement card. That obligation was cancelled."
        )

        if not room.players:
            self.rooms.pop(resolved_room_id, None)
            self.room_connections.pop(resolved_room_id, None)
            self._clear_bot_memory_for_room(resolved_room_id)
            return None, player, True

        if room.last_winner_id == player_id:
            room.last_winner_id = None
        if room.game_state.cambio_caller == player_id:
            room.game_state.cambio_caller = None
            room.game_state.cambio_called = False
            room.game_state.final_round_turns = None

        if next_current_id:
            room.game_state.current_turn = next_current_id
            room.game_state.turn_started_at = utc_now()

        if room.status == GameStatus.TIEBREAK:
            remaining_ids = {p.player_id for p in room.players}
            room.game_state.tiebreak_player_ids = [
                pid for pid in room.game_state.tiebreak_player_ids if pid in remaining_ids
            ]
            room.game_state.tiebreak_draws.pop(player_id, None)

        if room.status in (GameStatus.PLAYING, GameStatus.GRACE_PERIOD, GameStatus.TIEBREAK) and len(room.players) == 1:
            winner_id = room.players[0].player_id
            self.end_game(resolved_room_id, winner_id)
            await self.broadcast_game_ended(resolved_room_id, winner_id)

        room.last_activity = datetime.now()
        return room, player, False

    def cancel_disconnect_grace(self, room_id: str, player_id: str):
        """Cancel a pending disconnect-removal task, e.g. after a reconnect."""
        resolved_room_id = self._resolve_room_id(room_id)
        task = self.disconnect_grace_tasks.pop((resolved_room_id, player_id), None)
        if task and not task.done():
            task.cancel()

    async def release_replacement_debts_to(self, room_id: str, target_player_id: str, reason_message: str):
        """
        Clear any pending_replacement_target that names ``target_player_id``,
        for players who can no longer fulfill it (the target left, or became
        Cambio-immune). Notifies each affected giver so their client can drop
        any stuck "choose a replacement" UI.
        """
        resolved_room_id = self._resolve_room_id(room_id)
        room = self.rooms.get(resolved_room_id)
        if not room:
            return
        for other in room.players:
            pending = other.pending_replacement_target
            if pending and pending.get("target_player_id") == target_player_id:
                other.pending_replacement_target = None
                other_socket = self.room_connections.get(resolved_room_id, {}).get(other.player_id)
                if other_socket:
                    try:
                        await other_socket.send_json({"type": "error", "message": reason_message})
                    except Exception:
                        pass

    def mark_player_disconnected(self, room_id: str, player_id: str) -> Optional[Room]:
        """
        Record a dropped connection without removing the player's seat.

        The player keeps their hand/turn/position for
        ``DISCONNECT_GRACE_PERIOD_SECONDS`` so they can reconnect with the same
        ``player_id`` (the WebSocket join handshake already re-attaches to an
        existing player row). Call ``schedule_disconnect_grace`` alongside this
        to actually remove them if they never come back.
        """
        resolved_room_id = self._resolve_room_id(room_id)
        room = self.rooms.get(resolved_room_id)
        if not room:
            return None
        player = next((p for p in room.players if p.player_id == player_id), None)
        if not player:
            return None
        player.is_connected = False
        self.remove_connection(resolved_room_id, player_id)
        room.last_activity = datetime.now()
        return room

    def schedule_disconnect_grace(self, room_id: str, player_id: str):
        """Remove a disconnected player for good if they don't reconnect in time."""
        resolved_room_id = self._resolve_room_id(room_id)
        self.cancel_disconnect_grace(resolved_room_id, player_id)
        task = asyncio.create_task(self._expire_disconnect_grace(resolved_room_id, player_id))
        self.disconnect_grace_tasks[(resolved_room_id, player_id)] = task

    async def _expire_disconnect_grace(self, room_id: str, player_id: str):
        try:
            await asyncio.sleep(DISCONNECT_GRACE_PERIOD_SECONDS)
        except asyncio.CancelledError:
            return

        self.disconnect_grace_tasks.pop((room_id, player_id), None)
        room = self.rooms.get(room_id)
        if not room:
            return
        player = next((p for p in room.players if p.player_id == player_id), None)
        if not player or player.is_connected:
            return  # already reconnected or already gone

        removed_name = player.username
        updated_room, removed_player, deleted_room = await self.remove_player_from_game(room_id, player_id)
        if not deleted_room and updated_room:
            if updated_room.status == GameStatus.PLAYING:
                self.schedule_bot_turn(room_id)
            await self.broadcast_to_room(room_id, {
                "type": "player_left",
                "data": {
                    "player_id": player_id,
                    "username": removed_name,
                    "message": f"{removed_name}'s connection timed out and they were removed from the room.",
                    "room": updated_room.model_dump(mode='json')
                }
            })

    def start_game(self, room_id: str):
        """
        Deal cards and move a waiting room into its viewing phase.

        The method also auto-upgrades to two decks if the configured deal would
        consume too much of one 54-card deck.
        """
        resolved_room_id = self._resolve_room_id(room_id)
        if not resolved_room_id or resolved_room_id not in self.rooms:
            return
        
        room = self.rooms[resolved_room_id]
        if room.status != GameStatus.WAITING:
            return
        
        room.status = GameStatus.PLAYING
        room.game_state.game_phase = "dealing"
        self._clear_bot_memory_for_room(resolved_room_id)

        # Auto-adjust number of decks based on actual player count if needed.
        # If the deal uses more than two-thirds of one 54-card deck, use two decks.
        total_drawn = len(room.players) * room.initial_hand_size
        if total_drawn > 36 and room.num_decks == 1:
            room.num_decks = 2
        
        # Safety Check: If user forced 1 deck but we physically need more (e.g. 50 cards needed), force 2.
        # Standard deck = 54 cards. 
        if total_drawn > 48 and room.num_decks == 1:
             room.num_decks = 2
        
        # Create and shuffle deck(s)
        deck = self.create_deck(room.num_decks)
        secure_random.shuffle(deck)
        room.game_state.deck = deck
        
        # Deal cards to players (4 cards for Cambio base rules)
        cards_per_player = room.initial_hand_size
        for player in room.players:
            player.hand = [room.game_state.deck.pop() for _ in range(cards_per_player)]
            player.last_draw_source = None
            player.last_drawn_card = None
            player.pending_drawn_card = None
            player.pending_ability = None

        # Flip the first discard to allow immediate eliminations
        if room.game_state.deck:
            starter_card = room.game_state.deck.pop()
            room.game_state.discard_pile.append(starter_card)
        
        # Start in viewing phase - Players look at 2 cards
        room.game_state.game_phase = "viewing"
        room.game_state.viewing_phase = True
        
        # Set starting player for the round
        starter_id = None
        if room.last_winner_id:
            # Check if winner is still in the room
            if any(p.player_id == room.last_winner_id for p in room.players):
                starter_id = room.last_winner_id
        
        if not starter_id:
            # First round or winner left -> Random player
            if room.players:
                starter_id = secure_random.choice(room.players).player_id
        
        room.game_state.current_turn = starter_id
        room.game_state.turn_number = 1
        room.game_state.turn_started_at = utc_now()
    
    def create_deck(self, num_decks: int = 1) -> List[Card]:
        """
        Create one or more standard 54-card decks.

        Each deck contains 52 suited cards plus two Jokers.
        """
        deck = []
        # Create the specified number of decks
        for _ in range(num_decks):
            # Add standard 52 cards
            for suit in SUITS:
                for rank in RANKS:
                    deck.append(Card(suit=suit, rank=rank))
            # Add 2 Jokers per deck
            deck.append(Card(suit="Joker", rank="Joker"))
            deck.append(Card(suit="Joker", rank="Joker"))
        
        return deck
    
    def reshuffle_deck(self, room_id: str):
        """
        Recycle the discard pile into the deck while preserving the top discard.
        """
        resolved_room_id = self._resolve_room_id(room_id)
        if not resolved_room_id or resolved_room_id not in self.rooms:
            return
        
        room = self.rooms[resolved_room_id]
        
        if len(room.game_state.discard_pile) <= 1:
            # Not enough cards to reshuffle
            return
        
        # Keep the last card in discard pile
        last_card = room.game_state.discard_pile[-1]
        
        # Take all cards except the last one
        cards_to_reshuffle = room.game_state.discard_pile[:-1]
        
        # Clear discard pile and add back only the last card
        room.game_state.discard_pile = [last_card]
        
        # Shuffle the cards and make them the new deck
        secure_random.shuffle(cards_to_reshuffle)
        room.game_state.deck = cards_to_reshuffle
    
    def get_room(self, room_id: str) -> Optional[Room]:
        """
        Return a room by code after applying normal room-code normalization.
        """
        resolved_room_id = self._resolve_room_id(room_id)
        if not resolved_room_id:
            return None
        room = self.rooms.get(resolved_room_id)
        if room:
            room.room_id = self._normalize_room_id(resolved_room_id)
        return room
    
    def add_connection(self, room_id: str, player_id: str, websocket: WebSocket):
        """
        Register a player's active WebSocket connection.
        """
        resolved_room_id = self._resolve_room_id(room_id)
        if not resolved_room_id:
            return
        if resolved_room_id not in self.room_connections:
            self.room_connections[resolved_room_id] = {}
        self.room_connections[resolved_room_id][player_id] = websocket
    
    def remove_connection(self, room_id: str, player_id: str):
        """
        Remove a player's active WebSocket connection, if present.
        """
        resolved_room_id = self._resolve_room_id(room_id)
        if not resolved_room_id:
            return
        if resolved_room_id in self.room_connections:
            self.room_connections[resolved_room_id].pop(player_id, None)

    def touch_room(self, room_id: str):
        """
        Mark a room as recently active for cleanup-timeout purposes.
        """
        resolved_room_id = self._resolve_room_id(room_id)
        if not resolved_room_id:
            return
        room = self.rooms.get(resolved_room_id)
        if room:
            room.last_activity = datetime.now()

    async def cleanup_stale_rooms(self):
        """
        Delete rooms that have been inactive too long.
        Broadcasts a warning to connected players before closing.
        Thresholds:
          - Bot-only rooms:                          5 minutes inactivity
          - PLAYING/TIEBREAK with no connected humans: 10 minutes inactivity
          - PLAYING/TIEBREAK with connected humans:    20 minutes inactivity (any move resets timer)
          - WAITING rooms with no connected humans:  15 minutes
          - WAITING rooms with connected humans:     45 minutes
          - FINISHED rooms:                          10 minutes
        """
        now = datetime.now()
        to_delete = []

        for room_id, room in self.rooms.items():
            age = (now - (room.last_activity or room.created_at)).total_seconds()
            connected_humans = sum(1 for p in room.players if p.is_connected and not p.is_bot)
            has_bot = any(p.is_bot for p in room.players)
            has_human = any(not p.is_bot for p in room.players)
            bot_only_or_abandoned_bot_room = has_bot and (not has_human or connected_humans == 0)

            if bot_only_or_abandoned_bot_room and age > BOT_ONLY_ROOM_TIMEOUT_SECONDS:
                to_delete.append((room_id, "bot_only"))
            elif room.status == GameStatus.FINISHED and age > FINISHED_ROOM_TIMEOUT_SECONDS:
                to_delete.append((room_id, "game_finished"))
            elif room.status in (GameStatus.PLAYING, GameStatus.TIEBREAK) and connected_humans == 0 and age > PLAYING_ABANDONED_ROOM_TIMEOUT_SECONDS:
                to_delete.append((room_id, "abandoned_game"))
            elif room.status in (GameStatus.PLAYING, GameStatus.TIEBREAK) and age > PLAYING_ACTIVE_ROOM_TIMEOUT_SECONDS:
                to_delete.append((room_id, "inactivity"))
            elif room.status == GameStatus.WAITING and connected_humans == 0 and age > WAITING_EMPTY_ROOM_TIMEOUT_SECONDS:
                to_delete.append((room_id, "empty_lobby"))
            elif room.status == GameStatus.WAITING and age > WAITING_ACTIVE_ROOM_TIMEOUT_SECONDS:
                to_delete.append((room_id, "inactivity"))

        for room_id, reason in to_delete:
            # Notify connected players before closing
            reason_messages = {
                "inactivity": "Room closed due to inactivity. The game state has been cleared.",
                "empty_lobby": "Lobby closed — no players were connected for 15 minutes.",
                "game_finished": "Room closed after game ended.",
                "bot_only": "Practice room closed after 5 minutes without a connected human player.",
                "abandoned_game": "Game closed after 10 minutes without connected players.",
            }
            await self.broadcast_to_room(room_id, {
                "type": "server_closing",
                "data": {
                    "reason": reason,
                    "message": reason_messages.get(reason, "Room closed.")
                }
            })
            self.rooms.pop(room_id, None)
            self.room_connections.pop(room_id, None)
            print(f"[Cleanup] Deleted room {room_id} (reason: {reason})")

        if to_delete:
            print(f"[Cleanup] Removed {len(to_delete)} room(s). Active rooms: {len(self.rooms)}")
    
    async def broadcast_to_room(self, room_id: str, message: dict, exclude_player: Optional[str] = None):
        """
        Send a WebSocket message to every connected player in a room.

        Broken sockets are removed after send failures. ``exclude_player`` is
        used for private action results where the acting player already received
        a more detailed response.
        """
        resolved_room_id = self._resolve_room_id(room_id)
        if not resolved_room_id or resolved_room_id not in self.room_connections:
            return
        
        connections = self.room_connections[resolved_room_id]
        
        async def send_to_player(player_id, websocket):
            try:
                await websocket.send_json(message)
                return None
            except Exception as e:
                print(f"Error sending message to player {player_id}: {e}")
                return player_id

        # Create tasks for all players in the room, excluding the specified player if any
        tasks = [send_to_player(pid, ws) for pid, ws in connections.items() if pid != exclude_player]
        
        if not tasks:
            return

        # Run all sends concurrently
        results = await asyncio.gather(*tasks)
        
        # Clean up disconnected players
        for player_id in results:
            if player_id is not None:
                self.remove_connection(room_id, player_id)

    async def send_to_player(self, room_id: str, player_id: str, message: dict):
        """
        Send a private WebSocket message to one player.
        """
        resolved_room_id = self._resolve_room_id(room_id)
        websocket = self.room_connections.get(resolved_room_id, {}).get(player_id)
        if websocket:
            try:
                await websocket.send_json(message)
            except Exception:
                self.remove_connection(resolved_room_id, player_id)
    
    def end_game(self, room_id: str, winner_id: str):
        """
        Mark a room as finished and remember the winner for the next round.
        """
        resolved_room_id = self._resolve_room_id(room_id)
        if not resolved_room_id or resolved_room_id not in self.rooms:
            return
        
        room = self.rooms[resolved_room_id]
        room.status = GameStatus.FINISHED
        room.game_state.game_phase = "finished"
        
        # Store winner ID for next round
        room.last_winner_id = winner_id
    
    def start_grace_period(self, room_id: str):
        """
        Move a room into the short post-final-round elimination window.
        """
        resolved_room_id = self._resolve_room_id(room_id)
        if not resolved_room_id or resolved_room_id not in self.rooms:
            return

        room = self.rooms[resolved_room_id]
        room.status = GameStatus.GRACE_PERIOD
        room.game_state.game_phase = "grace_period"
        room.grace_period_end = utc_now() + timedelta(seconds=10)

    def tally_scores(self, room_id: str) -> Optional[str]:
        """
        Score all remaining cards and apply the non-random tie-breakers.

        Ties are resolved by lower score, then fewer remaining cards, then
        whether the player called Cambio. If multiple players are still tied,
        the room enters the interactive draw-off instead of using list order.
        """
        resolved_room_id = self._resolve_room_id(room_id)
        room = self.rooms.get(resolved_room_id)
        if not room:
            return None

        # Calculate scores and card counts in a single pass
        player_stats = []
        for player in room.players:
            score = 0
            count = 0
            for card in player.hand:
                if card:
                    score += get_card_value(card, room.num_decks)
                    count += 1
            player.score = score
            player_stats.append((player, score, count))

        if not player_stats:
            return None

        lowest_score = min(stat[1] for stat in player_stats)
        finalists = [stat for stat in player_stats if stat[1] == lowest_score]

        fewest_cards = min(stat[2] for stat in finalists)
        finalists = [stat for stat in finalists if stat[2] == fewest_cards]

        caller_id = room.game_state.cambio_caller
        caller = next((stat[0] for stat in finalists if stat[0].player_id == caller_id), None)
        if caller:
            self.end_game(resolved_room_id, caller.player_id)
            return caller.player_id

        if len(finalists) == 1:
            winner_id = finalists[0][0].player_id
            self.end_game(resolved_room_id, winner_id)
            return winner_id

        room.status = GameStatus.TIEBREAK
        room.game_state.game_phase = "tiebreak"
        room.grace_period_end = None
        room.game_state.tiebreak_player_ids = [stat[0].player_id for stat in finalists]
        room.game_state.tiebreak_draws = {}
        room.game_state.tiebreak_round = 1
        return None

    async def complete_scoring(self, room_id: str) -> Optional[str]:
        """Finish normal scoring or announce an unresolved final draw-off."""
        winner_id = self.tally_scores(room_id)
        room = self.get_room(room_id)
        if not room:
            return None

        if winner_id:
            await self.broadcast_game_ended(room_id, winner_id)
            return winner_id

        if room.status == GameStatus.TIEBREAK:
            names = [
                player.username
                for player in room.players
                if player.player_id in room.game_state.tiebreak_player_ids
            ]
            await self.broadcast_to_room(room_id, {
                "type": "tiebreak_started",
                "data": {
                    "message": f"Final tie-break draw: {', '.join(names)} must each draw a revealed card.",
                    "room": room.model_dump(mode="json"),
                }
            })
            self.schedule_bot_tiebreak_draws(room_id)

        return None

    def _replenish_tiebreak_deck(self, room: Room) -> bool:
        """Recycle discards or make a fresh draw-off deck when cards run out."""
        if room.game_state.deck:
            return True

        if room.game_state.discard_pile:
            room.game_state.deck = list(room.game_state.discard_pile)
            room.game_state.discard_pile = []
        else:
            # A very long round can consume every drawable card. The draw-off
            # must still be able to repeat until it produces one winner.
            room.game_state.deck = self.create_deck(room.num_decks)
        secure_random.shuffle(room.game_state.deck)
        return bool(room.game_state.deck)

    async def draw_tiebreak_card(self, room_id: str, player_id: str) -> Optional[str]:
        """Reveal one player's draw-off card and resolve or advance the round."""
        resolved_room_id = self._resolve_room_id(room_id)
        room = self.rooms.get(resolved_room_id)
        if not room or room.status != GameStatus.TIEBREAK:
            raise ValueError("No tie-break draw is active")

        eligible_ids = room.game_state.tiebreak_player_ids
        if player_id not in eligible_ids:
            raise ValueError("You are not part of this tie-break draw")
        if player_id in room.game_state.tiebreak_draws:
            raise ValueError("You already drew for this tie-break round")
        if not self._replenish_tiebreak_deck(room):
            raise ValueError("No cards remain for the tie-break draw")

        player = next((p for p in room.players if p.player_id == player_id), None)
        if not player:
            raise ValueError("Player not found")

        card = room.game_state.deck.pop()
        value = get_card_value(card, room.num_decks)
        room.game_state.tiebreak_draws[player_id] = card
        room.last_activity = datetime.now()

        # Preserve this reveal as it appeared before a completed tied round is
        # cleared for the next draw. There is intentionally no await before the
        # round state is resolved, preventing simultaneous clicks from resolving
        # the same round twice.
        reveal_room = room.model_dump(mode="json")
        reveal_message = f"{player.username} drew {card} (value {value}) for the tie-break."
        outcome = "waiting"
        winner_id = None
        tied_names = []

        if all(pid in room.game_state.tiebreak_draws for pid in eligible_ids):
            values = {
                pid: get_card_value(room.game_state.tiebreak_draws[pid], room.num_decks)
                for pid in eligible_ids
            }
            lowest_value = min(values.values())
            lowest_ids = [pid for pid in eligible_ids if values[pid] == lowest_value]

            if len(lowest_ids) == 1:
                winner_id = lowest_ids[0]
                self.end_game(resolved_room_id, winner_id)
                outcome = "winner"
            else:
                room.game_state.discard_pile.extend(room.game_state.tiebreak_draws.values())
                room.game_state.tiebreak_player_ids = lowest_ids
                room.game_state.tiebreak_draws = {}
                room.game_state.tiebreak_round += 1
                tied_names = [
                    p.username for p in room.players if p.player_id in lowest_ids
                ]
                outcome = "repeat"

        await self.broadcast_to_room(resolved_room_id, {
            "type": "tiebreak_card_drawn",
            "data": {
                "player_id": player_id,
                "card": card.model_dump(mode="json"),
                "value": value,
                "message": reveal_message,
                "room": reveal_room,
            }
        })

        if outcome in {"winner", "repeat"}:
            await asyncio.sleep(TIEBREAK_REVEAL_DELAY_SECONDS)

        if outcome == "winner":
            await self.broadcast_game_ended(resolved_room_id, winner_id)
        elif outcome == "repeat":
            await self.broadcast_to_room(resolved_room_id, {
                "type": "tiebreak_round_tied",
                "data": {
                    "message": f"{', '.join(tied_names)} tied for the lowest draw. Draw again!",
                    "room": room.model_dump(mode="json"),
                }
            })
            self.schedule_bot_tiebreak_draws(resolved_room_id)

        return winner_id

    def schedule_bot_tiebreak_draws(self, room_id: str):
        """Let any bot still in a draw-off reveal its own card after a pause."""
        room = self.get_room(room_id)
        if not room or room.status != GameStatus.TIEBREAK:
            return

        pending_bot_ids = [
            player.player_id
            for player in room.players
            if player.is_bot
            and player.player_id in room.game_state.tiebreak_player_ids
            and player.player_id not in room.game_state.tiebreak_draws
        ]
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        for bot_id in pending_bot_ids:
            loop.create_task(self._bot_tiebreak_draw(room_id, bot_id))

    async def _bot_tiebreak_draw(self, room_id: str, bot_id: str):
        await self._bot_sleep(BOT_ACTION_DELAY_RANGE)
        room = self.get_room(room_id)
        if (not room or room.status != GameStatus.TIEBREAK
                or bot_id not in room.game_state.tiebreak_player_ids
                or bot_id in room.game_state.tiebreak_draws):
            return
        await self.draw_tiebreak_card(room_id, bot_id)

    def next_turn(self, room_id: str) -> Optional[str]:
        """
        Advance ``current_turn`` and update final-round countdown state.

        Returns ``"GRACE_PERIOD"`` when the final round has completed and the
        room should enter scoring grace period.
        """
        if room_id not in self.rooms:
            return None
        
        room = self.rooms[room_id]
        if not room.players:
            return None
        
        current_index = None
        for i, player in enumerate(room.players):
            if player.player_id == room.game_state.current_turn:
                current_index = i
                break
        
        if current_index is not None:
            next_index = (current_index + 1) % len(room.players)
            room.game_state.current_turn = room.players[next_index].player_id
            room.game_state.turn_number += 1
            room.game_state.turn_started_at = utc_now()
            
            if room.game_state.cambio_called:
                if room.game_state.final_round_turns is None:
                    room.game_state.final_round_turns = len(room.players) - 1
                else:
                    room.game_state.final_round_turns -= 1
                    if room.game_state.final_round_turns <= 0:
                        return self.finish_round(room_id)
        return None

    def finish_round(self, room_id: str) -> Optional[str]:
        """
        Enter grace period after the final round ends.
        """
        self.start_grace_period(room_id)
        return "GRACE_PERIOD"  # Return special value to indicate transition

    async def resolve_card_ability(self, room: Room, acting_player: Player, ability: str, payload: Dict) -> bool:
        """
        Validate and execute a discarded-card ability.

        Ability effects use private reveal messages where needed so only the
        acting player sees peek results. Swap abilities broadcast the final
        state to every connected client.
        """
        room_id = room.room_id

        def validate_index(hand: List[Optional[Card]], idx: int) -> bool:
            return 0 <= idx < len(hand) and hand[idx] is not None

        if ability == "peek_self":
            index = payload.get("card_index")
            if index is None or not validate_index(acting_player.hand, index):
                return False
            card = acting_player.hand[index]

            # Send private reveal
            await self.send_to_player(room_id, acting_player.player_id, {
                "type": "ability_resolution",
                "data": {
                    "ability": ability,
                    "card": card.model_dump(mode='json'),
                    "target_player_id": acting_player.player_id,
                    "card_index": index,
                    "duration": 3000
                }
            })

            # Broadcast indicator
            await self.broadcast_to_room(room_id, {
                "type": "card_being_looked_at",
                "data": {
                    "player_id": acting_player.player_id,
                    "target_player_id": acting_player.player_id,
                    "card_index": index,
                    "duration": 3000
                }
            })
            return True

        if ability == "peek_other":
            target_id = payload.get("target_player_id")
            index = payload.get("card_index")
            if not target_id or index is None:
                return False
            target = next((p for p in room.players if p.player_id == target_id), None)
            if not target or not validate_index(target.hand, index):
                return False
            card = target.hand[index]

            # Send private reveal
            await self.send_to_player(room_id, acting_player.player_id, {
                "type": "ability_resolution",
                "data": {
                    "ability": ability,
                    "card": card.model_dump(mode='json'),
                    "target_player_id": target_id,
                    "card_index": index,
                    "duration": 3000
                }
            })

            # Broadcast indicator
            await self.broadcast_to_room(room_id, {
                "type": "card_being_looked_at",
                "data": {
                    "player_id": acting_player.player_id,
                    "target_player_id": target_id,
                    "card_index": index,
                    "duration": 3000
                }
            })
            return True

        if ability == "blind_swap":
            # Generalized format: source and target player/card indices.
            # Falls back to own_card_index for backward compatibility.
            source_pid = payload.get("source_player_id")
            source_idx = payload.get("source_card_index")
            target_pid = payload.get("target_player_id")
            target_idx = payload.get("target_card_index")
            
            # Fallback for old frontend format
            if source_pid is None:
                source_pid = acting_player.player_id
                source_idx = payload.get("own_card_index")
            
            if source_pid is None or source_idx is None or target_pid is None or target_idx is None:
                return False

            if source_pid == target_pid:
                await self.send_to_player(room_id, acting_player.player_id, {
                    "type": "error",
                    "message": "Choose cards belonging to two different players. You cannot swap two cards in the same hand."
                })
                return False

            # Immunity Check: Cannot swap with a player who called Cambio
            if room.game_state.cambio_caller:
                if room.game_state.cambio_caller == source_pid or room.game_state.cambio_caller == target_pid:
                    # Notify only the acting player? Or return false?
                    # Ideally notify.
                    await self.send_to_player(room_id, acting_player.player_id, {
                        "type": "error",
                        "message": "Cannot swap with a player who called Cambio!"
                    })
                    return False

            source_p = next((p for p in room.players if p.player_id == source_pid), None)
            target_p = next((p for p in room.players if p.player_id == target_pid), None)
            
            if not source_p or not target_p:
                return False
            
            if not validate_index(source_p.hand, source_idx) or not validate_index(target_p.hand, target_idx):
                return False
                
            # Execute Swap
            source_p.hand[source_idx], target_p.hand[target_idx] = target_p.hand[target_idx], source_p.hand[source_idx]
            
            await self.broadcast_to_room(room_id, {
                "type": "cards_swapped",
                "data": {
                    "message": f"{acting_player.username} blind swapped {source_p.username}'s card #{source_idx + 1} with {target_p.username}'s card #{target_idx + 1}.",
                    "player1_id": source_p.player_id,
                    "card1_index": source_idx,
                    "player2_id": target_p.player_id,
                    "card2_index": target_idx,
                    "room": room.model_dump(mode='json')
                }
            })
            return True

        if ability == "look_and_swap":
            # Phase 1: Request to Look
            first = payload.get("first_target")
            second = payload.get("second_target")
            
            def resolve_target(target_payload):
                pid = target_payload.get("player_id")
                idx = target_payload.get("card_index")
                player_obj = next((p for p in room.players if p.player_id == pid), None)
                if player_obj is None or idx is None or not validate_index(player_obj.hand, idx):
                    return None, None
                return player_obj, idx

            first_player, first_idx = resolve_target(first)
            second_player, second_idx = resolve_target(second)
            if not first_player or not second_player:
                return False

            if first_player.player_id == second_player.player_id:
                await self.send_to_player(room_id, acting_player.player_id, {
                    "type": "error",
                    "message": "Choose cards belonging to two different players. You cannot swap two cards in the same hand."
                })
                return False

            # Immunity Check
            if room.game_state.cambio_caller:
                if room.game_state.cambio_caller == first_player.player_id or room.game_state.cambio_caller == second_player.player_id:
                    await self.send_to_player(room_id, acting_player.player_id, {
                        "type": "error",
                        "message": "Cannot swap with a player who called Cambio!"
                    })
                    return False

            first_card = first_player.hand[first_idx]
            second_card = second_player.hand[second_idx]

            # Store targets for the decision phase
            acting_player.pending_swap_targets = {
                "first_player_id": first_player.player_id,
                "first_card_index": first_idx,
                "second_player_id": second_player.player_id,
                "second_card_index": second_idx
            }
            acting_player.pending_ability = "swap_decision" # New state

            # Reveal the cards to the acting player
            await self.send_to_player(room_id, acting_player.player_id, {
                "type": "ability_resolution",
                "data": {
                    "ability": "look_and_swap",
                    "first": {"player_id": first_player.player_id, "card_index": first_idx, "card": first_card.model_dump(mode='json')},
                    "second": {"player_id": second_player.player_id, "card_index": second_idx, "card": second_card.model_dump(mode='json')},
                    "message": "Review the cards. Do you want to swap them?"
                }
            })

            # Broadcast indicator for FIRST card
            await self.broadcast_to_room(room_id, {
                "type": "card_being_looked_at",
                "data": {
                    "player_id": acting_player.player_id,
                    "target_player_id": first_player.player_id,
                    "card_index": first_idx,
                    "duration": 5000
                }
            })

            # Broadcast indicator for SECOND card
            await self.broadcast_to_room(room_id, {
                "type": "card_being_looked_at",
                "data": {
                    "player_id": acting_player.player_id,
                    "target_player_id": second_player.player_id,
                    "card_index": second_idx,
                    "duration": 5000
                }
            })
            
            # Return True to indicate the *Look* action was successful, but we don't end turn yet
            # because pending_ability is now set to 'swap_decision'
            return True

        return False

    async def resolve_pending_swap_decision(self, room_id: str, player: Player, do_swap: bool) -> None:
        """
        Execute (or skip) the swap queued by a ``look_and_swap`` ability.

        Shared by the human ``resolve_swap_decision`` message handler and the
        bot's own decision after using the same ability, so both paths stay
        in sync. Always clears the pending swap-decision state on return.
        """
        room = self.get_room(room_id)
        targets = player.pending_swap_targets
        if room and targets and do_swap:
            p1 = next((p for p in room.players if p.player_id == targets["first_player_id"]), None)
            p2 = next((p for p in room.players if p.player_id == targets["second_player_id"]), None)

            if p1 and p2:
                idx1 = targets["first_card_index"]
                idx2 = targets["second_card_index"]
                if (0 <= idx1 < len(p1.hand) and p1.hand[idx1] is not None and
                        0 <= idx2 < len(p2.hand) and p2.hand[idx2] is not None):

                    p1.hand[idx1], p2.hand[idx2] = p2.hand[idx2], p1.hand[idx1]
                    room = self.get_room(room_id)
                    await self.broadcast_to_room(room_id, {
                        "type": "cards_swapped",
                        "data": {
                            "message": f"{player.username} swapped {p1.username}'s card #{idx1 + 1} with {p2.username}'s card #{idx2 + 1}.",
                            "player1_id": p1.player_id,
                            "card1_index": idx1,
                            "player2_id": p2.player_id,
                            "card2_index": idx2,
                            "room": room.model_dump(mode='json')
                        }
                    })
        elif room and targets:
            room = self.get_room(room_id)
            await self.broadcast_to_room(room_id, {
                "type": "decision_notification",
                "data": {
                    "message": f"{player.username} chose not to swap.",
                    "room": room.model_dump(mode="json")
                }
            })

        player.pending_ability = None
        player.pending_swap_targets = None

    async def perform_cambio_call(self, room_id: str, player_id: str) -> bool:
        """
        Call Cambio on a player's behalf: freeze their hand, announce it, and
        end their turn. Shared by the human ``call_cambio`` message handler
        and the bot's own turn logic so both paths stay in sync.
        """
        room = self.get_room(room_id)
        if not room:
            return False
        player = next((p for p in room.players if p.player_id == player_id), None)
        if not player or room.game_state.current_turn != player_id:
            return False
        if player.pending_drawn_card or player.pending_ability:
            return False
        if room.game_state.cambio_called:
            return False

        room.game_state.cambio_called = True
        room.game_state.cambio_caller = player_id

        # The caller's hand is now frozen - anyone who still owed them
        # an elimination replacement can no longer deliver it.
        await self.release_replacement_debts_to(
            room_id, player_id,
            f"{player.username} called Cambio and is now immune. That replacement obligation was cancelled."
        )

        room = self.get_room(room_id)
        await self.broadcast_to_room(room_id, {
            "type": "cambio_called",
            "data": {
                "player_id": player_id,
                "message": f"{player.username} called Cambio!",
                "room": room.model_dump(mode='json')
            }
        })

        await self.end_turn(room_id)
        return True

    async def apply_penalty_draw(self, room_id: str, player: "Player", websocket) -> bool:
        """
        Draw a penalty card for a wrong sacrifice/elimination guess.

        Reshuffles the discard pile into the deck if needed.
        Returns True if a card was successfully drawn, False if deck is unrecoverable.
        """
        room = self.rooms.get(room_id)
        if not room:
            return False

        if not room.game_state.deck:
            if len(room.game_state.discard_pile) <= 1:
                await websocket.send_json({
                    "type": "error",
                    "message": "Deck is empty and cannot be reshuffled"
                })
                return False
            self.reshuffle_deck(room_id)
            room = self.rooms[room_id]

        if not room.game_state.deck:
            return False

        drawn_card = room.game_state.deck.pop()
        player.hand.append(drawn_card)
        return True

    async def discard_pending_drawn_card(self, room_id: str, player: "Player", websocket) -> bool:
        """
        Discard a player's still-undecided drawn card and offer its ability,
        exactly like a deliberate ``resolve_draw`` discard would.

        Used both by that normal path and by anything else that ends a
        player's turn while a draw is still unresolved (e.g. a wrong-guess
        elimination penalty) - the card, and its ability, must never be
        silently dropped just because the turn is ending some other way.

        Returns True if this opened an ability opportunity (the caller must
        NOT end the turn yet); False if there was nothing pending or the
        discarded card has no ability (the caller may end the turn normally).
        """
        room = self.rooms.get(room_id)
        if not room or not player.pending_drawn_card:
            return False

        card = player.pending_drawn_card
        room.game_state.discard_pile.append(card)
        player.pending_drawn_card = None

        ability_name = get_card_ability(card)
        if not ability_name:
            return False

        player.pending_ability = ability_name
        await websocket.send_json({
            "type": "ability_opportunity",
            "data": {
                "ability": ability_name,
                "message": f"Your unresolved drawn card ({card.rank}) was discarded. You may use its ability: {ability_name}",
                "room": room.model_dump(mode='json')
            }
        })
        return True

    async def broadcast_grace_period_started(self, room_id: str, message: str = "Grace Period started!"):
        """
        Broadcast that a room has entered grace period.
        """
        room = self.rooms.get(room_id)
        if room:
            await self.broadcast_to_room(room_id, {
                "type": "grace_period_started",
                "data": {"message": message, "room": room.model_dump(mode="json")}
            })


    async def broadcast_game_ended(self, room_id: str, winner_id: str):
        """
        Broadcast final scoring results and winner information.
        """
        room = self.rooms.get(room_id)
        if not room:
            return
        winner_username = next(
            (p.username for p in room.players if p.player_id == winner_id), "Unknown"
        )
        await self.broadcast_to_room(room_id, {
            "type": "game_ended",
            "data": {
                "winner_id": winner_id,
                "winner_username": winner_username,
                "tiebreak_round": room.game_state.tiebreak_round,
                "room": room.model_dump(mode="json")
            }
        })

    def should_auto_advance_turn(self, room: Room, now: datetime) -> bool:
        """
        Return whether the optional turn timer has expired for a room.
        """
        if not room.turn_timer_enabled:
            return False
        if room.status != GameStatus.PLAYING:
            return False
        if room.game_state.viewing_phase or room.game_state.game_phase != "playing":
            return False
        if not room.game_state.current_turn or not room.game_state.turn_started_at:
            return False
        current_player = next(
            (p for p in room.players if p.player_id == room.game_state.current_turn), None
        )
        if current_player and current_player.pending_replacement_target:
            # The active player owes an elimination replacement. Let their
            # turn pause for as long as it takes to choose which card to
            # give instead of timing out and silently voiding the debt.
            return False
        elapsed = (as_utc(now) - as_utc(room.game_state.turn_started_at)).total_seconds()
        return elapsed >= room.turn_timer_seconds

    def _non_empty_card_indices(self, player: Player) -> List[int]:
        """Return indices for cards that have not been eliminated."""
        return [i for i, card in enumerate(player.hand) if card is not None]

    def _bot_memory(self, room_id: str, bot_id: str) -> Dict[Tuple[str, int], Card]:
        """Return (creating if needed) a bot's card-knowledge map for a room."""
        return self.bot_opponent_memory.setdefault((room_id, bot_id), {})

    def _bot_remember_card(self, room_id: str, bot_id: str, target_player_id: str, card_index: int, card: Card) -> None:
        self._bot_memory(room_id, bot_id)[(target_player_id, card_index)] = card

    def _bot_forget_card(self, room_id: str, bot_id: str, target_player_id: str, card_index: int) -> None:
        self._bot_memory(room_id, bot_id).pop((target_player_id, card_index), None)

    def _clear_bot_memory_for_room(self, room_id: str) -> None:
        """Wipe every bot's card knowledge for a room (a fresh deal invalidates it all)."""
        for key in [k for k in self.bot_opponent_memory if k[0] == room_id]:
            self.bot_opponent_memory.pop(key, None)

    def _forget_bot_memory_of_player(self, room_id: str, departed_player_id: str) -> None:
        """Drop any bot's memorized knowledge of a player who just left the room."""
        self.bot_opponent_memory.pop((room_id, departed_player_id), None)
        for (rid, _bot_id), memory in self.bot_opponent_memory.items():
            if rid != room_id:
                continue
            for key in [k for k in memory if k[0] == departed_player_id]:
                memory.pop(key, None)

    async def _bot_sleep(self, delay_range: tuple[float, float]):
        """
        Add human-paced pauses between bot actions so players can react.
        """
        await asyncio.sleep(secure_random.uniform(*delay_range))

    def _bot_worst_card_index(self, room: Room, bot: Player) -> Optional[int]:
        """
        Pick the highest-value card in the bot's hand as the best swap target.
        """
        indices = self._non_empty_card_indices(bot)
        if not indices:
            return None
        return max(indices, key=lambda idx: get_card_value(bot.hand[idx], room.num_decks))

    def _bot_should_take_discard(self, room: Room, bot: Player) -> bool:
        """
        Draw from discard when the visible card improves the bot's hand.
        """
        if not room.game_state.discard_pile:
            return False

        worst_index = self._bot_worst_card_index(room, bot)
        if worst_index is None:
            return False

        discard_card = room.game_state.discard_pile[-1]
        worst_card = bot.hand[worst_index]
        discard_value = get_card_value(discard_card, room.num_decks)
        worst_value = get_card_value(worst_card, room.num_decks)

        if discard_value <= 3:
            return True
        if discard_value < worst_value:
            return True
        # A little imperfection keeps the practice opponent from feeling robotic.
        return discard_value == worst_value and secure_random.random() < 0.2

    def _bot_should_swap_drawn_card(self, room: Room, bot: Player, drawn_card: Card) -> bool:
        """
        Keep drawn cards that are likely to lower the bot's score.
        """
        worst_index = self._bot_worst_card_index(room, bot)
        if worst_index is None:
            return False

        drawn_value = get_card_value(drawn_card, room.num_decks)
        worst_value = get_card_value(bot.hand[worst_index], room.num_decks)

        if drawn_value <= 3:
            return True
        if drawn_value < worst_value:
            return True
        if drawn_value == worst_value:
            return secure_random.random() < 0.15
        return False

    def _bot_should_call_cambio(self, room: Room, bot: Player) -> bool:
        """
        Decide whether the bot should call Cambio at the start of its turn.

        Uses the bot's real hand total (the bot already "cheats" by reading
        its own hand directly, same as the rest of the bot heuristics) - a
        near-certain call below a low threshold, a coin flip in a soft range
        above it, mirroring a cautious-but-imperfect player.
        """
        if room.game_state.cambio_called:
            return False
        indices = self._non_empty_card_indices(bot)
        if not indices:
            return False
        hand_value = sum(get_card_value(bot.hand[i], room.num_decks) for i in indices)
        if hand_value <= BOT_CAMBIO_CALL_SCORE_THRESHOLD:
            return True
        if hand_value <= BOT_CAMBIO_CALL_SCORE_SOFT_THRESHOLD:
            return secure_random.random() < BOT_CAMBIO_CALL_SOFT_CHANCE
        return False

    def _bot_pick_peek_target(self, room: Room, bot: Player) -> Optional[Tuple[Player, int]]:
        """
        Choose a card to look at with peek_other, favoring slots the bot
        hasn't already memorized so the ability yields new information.
        """
        memory = self._bot_memory(room.room_id, bot.player_id)
        unknown: List[Tuple[Player, int]] = []
        known: List[Tuple[Player, int]] = []
        for p in room.players:
            if p.player_id == bot.player_id:
                continue
            for idx in self._non_empty_card_indices(p):
                target = (p, idx)
                if (p.player_id, idx) in memory:
                    known.append(target)
                else:
                    unknown.append(target)
        pool = unknown or known
        if not pool:
            return None
        return secure_random.choice(pool)

    def _bot_plan_swap(self, room: Room, bot: Player) -> Optional[Tuple[Tuple[str, int], Tuple[str, int]]]:
        """
        Plan a blind_swap/look_and_swap trade: always offer the bot's own
        worst card, and prefer a target slot the bot already knows is worse
        than that card. With no such lead, only trade blindly when the
        bot's worst card is bad enough that a random opponent card is
        likely an upgrade in expectation.

        Returns ((source_player_id, source_index), (target_player_id, target_index)).
        """
        own_idx = self._bot_worst_card_index(room, bot)
        if own_idx is None:
            return None
        own_value = get_card_value(bot.hand[own_idx], room.num_decks)

        candidates: List[Tuple[str, int]] = []
        for p in room.players:
            if p.player_id == bot.player_id or p.player_id == room.game_state.cambio_caller:
                continue
            for idx in self._non_empty_card_indices(p):
                candidates.append((p.player_id, idx))
        if not candidates:
            return None

        memory = self._bot_memory(room.room_id, bot.player_id)
        known = [c for c in candidates if c in memory]
        if known:
            best_known = min(known, key=lambda c: get_card_value(memory[c], room.num_decks))
            if get_card_value(memory[best_known], room.num_decks) < own_value:
                return (bot.player_id, own_idx), best_known

        if own_value >= BOT_SWAP_AWAY_VALUE_THRESHOLD:
            return (bot.player_id, own_idx), secure_random.choice(candidates)

        return None

    def _bot_wants_swap(self, room: Room, own_card: Optional[Card], other_card: Optional[Card]) -> bool:
        """Only take a look_and_swap trade the bot has actually confirmed is an upgrade."""
        if own_card is None or other_card is None:
            return False
        return get_card_value(other_card, room.num_decks) < get_card_value(own_card, room.num_decks)

    async def _bot_use_pending_ability(self, room_id: str, bot: Player) -> None:
        """
        Use a bot's pending discard ability instead of letting it go to
        waste, mirroring how a human player would react to the same
        ``ability_opportunity``. Always clears ``pending_ability`` before
        returning (directly, or via ``resolve_pending_swap_decision`` for
        the look_and_swap decision phase).
        """
        ability = bot.pending_ability
        if not ability:
            return

        await self._bot_sleep(BOT_ACTION_DELAY_RANGE)
        room = self.get_room(room_id)
        if not room or bot.pending_ability != ability:
            return

        if ability == "peek_self":
            indices = self._non_empty_card_indices(bot)
            if indices:
                await self.resolve_card_ability(room, bot, ability, {"card_index": secure_random.choice(indices)})
            bot.pending_ability = None
            return

        if ability == "peek_other":
            target = self._bot_pick_peek_target(room, bot)
            if target:
                target_player, index = target
                peeked_card = target_player.hand[index]
                await self.resolve_card_ability(room, bot, ability, {
                    "target_player_id": target_player.player_id,
                    "card_index": index
                })
                if peeked_card:
                    self._bot_remember_card(room_id, bot.player_id, target_player.player_id, index, peeked_card)
            bot.pending_ability = None
            return

        if ability == "blind_swap":
            plan = self._bot_plan_swap(room, bot)
            if plan:
                (src_pid, src_idx), (tgt_pid, tgt_idx) = plan
                await self.resolve_card_ability(room, bot, ability, {
                    "source_player_id": src_pid,
                    "source_card_index": src_idx,
                    "target_player_id": tgt_pid,
                    "target_card_index": tgt_idx
                })
                self._bot_forget_card(room_id, bot.player_id, tgt_pid, tgt_idx)
            bot.pending_ability = None
            return

        if ability == "look_and_swap":
            plan = self._bot_plan_swap(room, bot)
            if not plan:
                bot.pending_ability = None
                return
            (first_pid, first_idx), (second_pid, second_idx) = plan
            first_player = next((p for p in room.players if p.player_id == first_pid), None)
            second_player = next((p for p in room.players if p.player_id == second_pid), None)
            if not first_player or not second_player:
                bot.pending_ability = None
                return
            first_card = first_player.hand[first_idx]
            second_card = second_player.hand[second_idx]

            resolved = await self.resolve_card_ability(room, bot, ability, {
                "first_target": {"player_id": first_pid, "card_index": first_idx},
                "second_target": {"player_id": second_pid, "card_index": second_idx}
            })
            if not resolved:
                bot.pending_ability = None
                return

            if first_card:
                self._bot_remember_card(room_id, bot.player_id, first_pid, first_idx, first_card)
            if second_card:
                self._bot_remember_card(room_id, bot.player_id, second_pid, second_idx, second_card)

            await self._bot_sleep(BOT_ACTION_DELAY_RANGE)
            do_swap = self._bot_wants_swap(room, first_card, second_card)
            await self.resolve_pending_swap_decision(room_id, bot, do_swap)
            if do_swap:
                self._bot_forget_card(room_id, bot.player_id, second_pid, second_idx)
            return

        bot.pending_ability = None

    async def _bot_eliminate_own_matching_card(self, room_id: str, bot: Player) -> bool:
        """
        Let the bot sacrifice one of its own cards when it matches the discard rank.
        Returns True if a card was eliminated.
        """
        await self._bot_sleep(BOT_ACTION_DELAY_RANGE)
        room = self.get_room(room_id)
        if not room or not room.game_state.discard_pile:
            return False
        if room.status != GameStatus.PLAYING or room.game_state.current_turn != bot.player_id:
            return False

        top_card = room.game_state.discard_pile[-1]
        matches = [
            idx for idx, card in enumerate(bot.hand)
            if card is not None and card.rank == top_card.rank
        ]
        if not matches:
            return False

        card_index = max(matches, key=lambda idx: get_card_value(bot.hand[idx], room.num_decks))
        played_card = bot.hand[card_index]
        bot.hand[card_index] = None
        room.game_state.discard_pile.append(played_card)

        room = self.get_room(room_id)
        await self.broadcast_to_room(room_id, {
            "type": "card_played",
            "data": {
                "player_id": bot.player_id,
                "card_index": card_index,
                "card": played_card.model_dump(mode="json"),
                "room": room.model_dump(mode="json")
            }
        })
        return True

    async def auto_advance_timed_out_turn(self, room_id: str):
        """
        Resolve a timed-out turn enough to keep the room moving.

        Pending deck draws are discarded; pending discard-pile draws are swapped
        into a random non-empty slot because discard draws cannot be discarded
        back onto the pile.
        """
        room = self.get_room(room_id)
        if not room or room.status != GameStatus.PLAYING:
            return

        player = next((p for p in room.players if p.player_id == room.game_state.current_turn), None)
        if not player:
            return

        if player.pending_drawn_card:
            if player.last_draw_source == "discard":
                indices = self._non_empty_card_indices(player)
                if indices:
                    swap_index = secure_random.choice(indices)
                    discarded_card = player.hand[swap_index]
                    player.hand[swap_index] = player.pending_drawn_card
                    room.game_state.discard_pile.append(discarded_card)
            else:
                room.game_state.discard_pile.append(player.pending_drawn_card)
            player.pending_drawn_card = None

        player.pending_ability = None
        player.pending_swap_targets = None

        await self.broadcast_to_room(room_id, {
            "type": "turn_timeout",
            "data": {
                "player_id": player.player_id,
                "message": f"{player.username}'s turn timed out.",
                "room": room.model_dump(mode="json")
            }
        })
        await self.end_turn(room_id)

    def schedule_bot_turn(self, room_id: str):
        """
        Queue a bot turn if the current player is a bot and no task is running.
        """
        room = self.get_room(room_id)
        if not room or room.status != GameStatus.PLAYING:
            return
        if room.game_state.viewing_phase or room.game_state.game_phase != "playing":
            return

        current = next((p for p in room.players if p.player_id == room.game_state.current_turn), None)
        if not current or not current.is_bot:
            return

        existing = self.bot_turn_tasks.get(room.room_id)
        if existing and not existing.done():
            return

        self.bot_turn_tasks[room.room_id] = asyncio.create_task(self.run_bot_turn(room.room_id, current.player_id))

    async def run_bot_turn(self, room_id: str, bot_player_id: str):
        """
        A practice bot: call Cambio when its hand is good enough, take useful
        visible cards, keep lower-value draws, use the abilities it earns
        instead of wasting them, sacrifice matching cards, and pause between
        actions so humans can react.
        """
        await self._bot_sleep(BOT_TURN_START_DELAY_RANGE)
        room = self.get_room(room_id)
        if not room or room.status != GameStatus.PLAYING:
            return
        if room.game_state.current_turn != bot_player_id or room.game_state.viewing_phase:
            return
        if room.game_state.turn_ready_at:
            wait_seconds = (as_utc(room.game_state.turn_ready_at) - utc_now()).total_seconds()
            if wait_seconds > 0:
                await asyncio.sleep(wait_seconds)
                room = self.get_room(room_id)
                if not room or room.game_state.current_turn != bot_player_id:
                    return

        bot = next((p for p in room.players if p.player_id == bot_player_id and p.is_bot), None)
        if not bot:
            return

        if self._bot_should_call_cambio(room, bot):
            await self.perform_cambio_call(room_id, bot_player_id)
            return

        await self._bot_eliminate_own_matching_card(room_id, bot)
        room = self.get_room(room_id)
        if not room or room.status != GameStatus.PLAYING or room.game_state.current_turn != bot_player_id:
            return

        if not room.game_state.deck and len(room.game_state.discard_pile) > 1:
            self.reshuffle_deck(room_id)
            room = self.get_room(room_id)
            await self.broadcast_to_room(room_id, {
                "type": "deck_reshuffled",
                "data": {
                    "message": "Deck has been reshuffled",
                    "room": room.model_dump(mode="json")
                }
            })

        indices = self._non_empty_card_indices(bot)
        if not indices:
            await self.end_turn(room_id)
            return

        draw_from_discard = self._bot_should_take_discard(room, bot)

        if draw_from_discard:
            drawn_card = room.game_state.discard_pile.pop()
            swap_index = self._bot_worst_card_index(room, bot)
            if swap_index is None:
                room.game_state.discard_pile.append(drawn_card)
                await self.end_turn(room_id)
                return
            discarded_card = bot.hand[swap_index]
            bot.hand[swap_index] = drawn_card
            room.game_state.discard_pile.append(discarded_card)

            await self.broadcast_to_room(room_id, {
                "type": "player_drew_card",
                "data": {
                    "player_id": bot.player_id,
                    "source": "discard",
                    "room": room.model_dump(mode="json")
                }
            })
            await self._bot_sleep(BOT_ACTION_DELAY_RANGE)
            await self.broadcast_to_room(room_id, {
                "type": "cards_swapped",
                "data": {
                    "message": describe_draw_swap(
                        bot.username,
                        swap_index,
                        drawn_card,
                        discarded_card,
                        "discard",
                    ),
                    "player1_id": bot.player_id,
                    "card1_index": swap_index,
                    "draw_source": "discard",
                    "room": room.model_dump(mode="json")
                }
            })
            await self._bot_eliminate_own_matching_card(room_id, bot)
            await self._bot_sleep(BOT_END_TURN_DELAY_RANGE)
            await self.end_turn(room_id)
            return

        if not room.game_state.deck:
            await self.broadcast_to_room(room_id, {
                "type": "bot_action",
                "data": {
                    "message": f"{bot.username} could not draw because the deck is empty.",
                    "room": room.model_dump(mode="json")
                }
            })
            await self._bot_sleep(BOT_END_TURN_DELAY_RANGE)
            await self.end_turn(room_id)
            return

        drawn_card = room.game_state.deck.pop()
        await self.broadcast_to_room(room_id, {
            "type": "player_drew_card",
            "data": {
                "player_id": bot.player_id,
                "source": "deck",
                "room": room.model_dump(mode="json")
            }
        })
        await self._bot_sleep(BOT_ACTION_DELAY_RANGE)

        if self._bot_should_swap_drawn_card(room, bot, drawn_card):
            swap_index = self._bot_worst_card_index(room, bot)
            if swap_index is None:
                room.game_state.discard_pile.append(drawn_card)
                bot.pending_ability = None
                bot.pending_swap_targets = None
                await self._bot_sleep(BOT_END_TURN_DELAY_RANGE)
                await self.end_turn(room_id)
                return
            discarded_card = bot.hand[swap_index]
            bot.hand[swap_index] = drawn_card
            room.game_state.discard_pile.append(discarded_card)
            await self.broadcast_to_room(room_id, {
                "type": "cards_swapped",
                "data": {
                    "message": describe_draw_swap(
                        bot.username,
                        swap_index,
                        drawn_card,
                        discarded_card,
                        "deck",
                    ),
                    "player1_id": bot.player_id,
                    "card1_index": swap_index,
                    "draw_source": "deck",
                    "room": room.model_dump(mode="json")
                }
            })
        else:
            room.game_state.discard_pile.append(drawn_card)
            await self.broadcast_to_room(room_id, {
                "type": "draw_discarded",
                "data": {
                    "player_id": bot.player_id,
                    "card": drawn_card.model_dump(mode="json"),
                    "room": room.model_dump(mode="json")
                }
            })

            ability_name = get_card_ability(drawn_card)
            if ability_name:
                bot.pending_ability = ability_name
                await self._bot_use_pending_ability(room_id, bot)

        bot.pending_ability = None
        bot.pending_swap_targets = None
        await self._bot_eliminate_own_matching_card(room_id, bot)
        await self._bot_sleep(BOT_END_TURN_DELAY_RANGE)
        await self.end_turn(room_id)


    async def end_turn(self, room_id: str) -> Optional[str]:
        """
        Advance to the next player, broadcast state, and schedule bots.

        An empty hand does not end a Cambio round - scoring only begins after
        Cambio is called and every other player finishes one turn.
        """
        room = self.rooms.get(room_id)
        outgoing = None
        if room:
            outgoing = next((p for p in room.players if p.player_id == room.game_state.current_turn), None)
            # A turn must never leak client action state into that player's next turn.
            if outgoing:
                if outgoing.pending_drawn_card:
                    room.game_state.discard_pile.append(outgoing.pending_drawn_card)
                outgoing.pending_drawn_card = None
                outgoing.pending_ability = None
                outgoing.pending_swap_targets = None
                outgoing.pending_replacement_target = None
                outgoing.last_draw_source = None
                outgoing.last_drawn_card = None

        cambio_result = self.next_turn(room_id)
        room = self.rooms.get(room_id)
        if room:
            room.game_state.turn_ready_at = utc_now() + timedelta(seconds=2.5)
            await self.broadcast_to_room(room_id, {
                "type": "turn_ended",
                "data": {"room": room.model_dump(mode="json")}
            })
        if cambio_result == "GRACE_PERIOD":
            await self.broadcast_grace_period_started(room_id, "Final round ended! Grace Period started.")
            return None
        self.schedule_bot_turn(room_id)
        return None


def get_room_dict_for_broadcast(room: Room, hide_pending_for_player: Optional[str] = None) -> dict:
    """
    Serialize a room for broadcast, optionally hiding one player's pending draw.

    Opponents should know that a player drew a card, but not the identity of a
    still-pending deck draw.
    """
    d = room.model_dump(mode='json')
    if hide_pending_for_player:
        for p in d.get('players', []):
            if p.get('player_id') == hide_pending_for_player:
                p['pending_drawn_card'] = None
                break
    return d

# Global room manager instance
room_manager = GameRoomManager()

# ============================================================================
# REST API Endpoints
# ============================================================================

@app.get("/")
async def root():
    """
    Serve the main browser client.
    """
    html_path = os.path.join(frontend_dir, "index.html")
    response = await _get_cached_response(html_path, "text/html")
    if response:
        return response
    return {"message": "Cambio Card Game API", "status": "running", "note": f"index.html not found in {frontend_dir}"}

@app.get("/join/{room_id}")
async def join_page(room_id: str):
    """
    Serve the app shell for shareable join links.

    The frontend reads the room code from the path and pre-fills the join form.
    """
    return await root()

@app.get("/instructions")
async def instructions():
    """
    Serve the standalone instructions page.
    """
    html_path = os.path.join(frontend_dir, "instructions.html")
    response = await _get_cached_response(html_path, "text/html")
    if response:
        return response
    return {"message": "Instructions not found", "status": "running"}

@app.post("/api/rooms", response_model=Room)
async def create_room(request: CreateRoomRequest):
    """
    Create a new room and return its initial public state.
    """
    room = room_manager.create_room(
        request.username, 
        request.max_players, 
        request.num_decks,
        request.initial_hand_size,
        request.play_with_bot,
        request.turn_timer_enabled
    )
    return room

@app.get("/api/rooms/{room_id}", response_model=Room)
async def get_room(room_id: str):
    """
    Return the latest state for a room code.
    """
    room = room_manager.get_room(room_id)
    if not room:
        raise HTTPException(status_code=404, detail="Room not found")
    return room

@app.post("/api/rooms/{room_id}/join")
async def join_room(room_id: str, request: JoinRoomRequest):
    """
    Add a player to a room and return the player's WebSocket identity.
    """
    room_id = room_manager._normalize_room_id(room_id)
    try:
        room, player_id = room_manager.join_room(room_id, request.username)
        room_manager.touch_room(room_id)
        return {
            "room": room,
            "player_id": player_id,
            "websocket_url": f"/ws/{room_id}"
        }
    except HTTPException as e:
        raise e

@app.post("/api/rooms/{room_id}/bot")
async def add_bot(room_id: str, request: AddBotRequest):
    """
    Add a basic AI opponent to a waiting room and broadcast the new player.
    """
    room, bot_id = room_manager.add_bot_to_room(room_id, request.bot_name)
    await room_manager.broadcast_to_room(room_id, {
        "type": "player_joined",
        "data": {
            "player_id": bot_id,
            "username": next((p.username for p in room.players if p.player_id == bot_id), request.bot_name),
            "room": room.model_dump(mode='json')
        }
    })
    return {"room": room, "player_id": bot_id}

@app.patch("/api/rooms/{room_id}/settings", response_model=Room)
async def update_room_settings(room_id: str, request: UpdateRoomSettingsRequest):
    """
    Update lobby settings while waiting or between rounds.
    """
    room = room_manager.update_room_settings(
        room_id,
        initial_hand_size=request.initial_hand_size,
        num_decks=request.num_decks,
        turn_timer_enabled=request.turn_timer_enabled
    )
    await room_manager.broadcast_to_room(room_id, {
        "type": "room_settings_updated",
        "data": {
            "room": room.model_dump(mode='json'),
            "message": "Room settings updated."
        }
    })
    return room

@app.post("/api/rooms/{room_id}/start")
async def start_room_game(room_id: str):
    """
    Start a waiting room through the REST API.

    The browser client normally uses WebSocket ``start_game`` messages; this
    route remains useful for tests and simple API clients.
    """
    room = room_manager.get_room(room_id)
    if not room:
        raise HTTPException(status_code=404, detail="Room not found")
    
    if room.status != GameStatus.WAITING:
        raise HTTPException(status_code=400, detail="Game already started or finished")
    
    if len(room.players) < room.min_players:
        raise HTTPException(status_code=400, detail=f"Need at least {room.min_players} players to start. Currently {len(room.players)} player(s).")
    
    room_manager.start_game(room_id)
    room = room_manager.get_room(room_id)
    
    # Broadcast game started event
    await room_manager.broadcast_to_room(room_id, {
        "type": "game_started",
        "data": {
            "room": room.model_dump(mode='json')
        }
    })
    
    return {"room": room, "message": "Game started successfully"}

# ============================================================================
# WebSocket Handler
# ============================================================================

@app.websocket("/ws/{room_id}")
async def websocket_endpoint(websocket: WebSocket, room_id: str):
    """
    Handle real-time game messages for one connected player.

    The first message must be ``{"type": "join", "data": {"player_id": ...}}``.
    After that, all gameplay actions are validated server-side before the room
    state is broadcast.
    """
    room_id = room_manager._normalize_room_id(room_id)
    await websocket.accept()
    
    player_id = None
    room = None
    heartbeat_task = None
    last_client_seen = utc_now()
    
    try:
        # Wait for initial join message
        data = await websocket.receive_text()
        message = json.loads(data)
        
        if message.get("type") != "join":
            await websocket.send_json({
                "type": "error",
                "message": "First message must be 'join' with player_id"
            })
            await websocket.close()
            return
        
        player_id = message.get("data", {}).get("player_id")
        if not player_id:
            await websocket.send_json({
                "type": "error",
                "message": "player_id required in join message"
            })
            await websocket.close()
            return
        
        room = room_manager.get_room(room_id)
        if not room:
            await websocket.send_json({
                "type": "error",
                "message": "Room not found"
            })
            await websocket.close()
            return
        
        # Verify player is in room
        player = next((p for p in room.players if p.player_id == player_id), None)
        if not player:
            await websocket.send_json({
                "type": "error",
                "message": "Player not in room"
            })
            await websocket.close()
            return
        
        # A player row with is_connected already False (or a still-pending
        # grace-removal task) means this socket is a reconnect, not a first
        # join - cancel the pending removal so the seat is kept.
        is_reconnect = not player.is_connected
        room_manager.cancel_disconnect_grace(room_id, player_id)

        # Add connection
        room_manager.add_connection(room_id, player_id, websocket)
        player.is_connected = True

        # Send current game state
        await websocket.send_json({
            "type": "game_state",
            "data": {
                "room": room.model_dump(mode='json'),
                "your_player_id": player_id
            }
        })

        # Notify other players with updated room state
        room = room_manager.get_room(room_id)
        await room_manager.broadcast_to_room(room_id, {
            "type": "player_reconnected" if is_reconnect else "player_joined",
            "data": {
                "player_id": player_id,
                "username": player.username,
                "message": f"{player.username} reconnected." if is_reconnect else f"{player.username} joined the room.",
                "room": room.model_dump(mode='json')
            }
        }, exclude_player=player_id)

        async def _heartbeat_loop():
            nonlocal last_client_seen
            while True:
                await asyncio.sleep(WEBSOCKET_HEARTBEAT_INTERVAL_SECONDS)
                if (utc_now() - last_client_seen).total_seconds() > WEBSOCKET_HEARTBEAT_TIMEOUT_SECONDS:
                    await websocket.close(code=1001, reason="Heartbeat timeout")
                    return
                await websocket.send_json({
                    "type": "heartbeat",
                    "data": {
                        "server_time": utc_now().isoformat()
                    }
                })

        heartbeat_task = asyncio.create_task(_heartbeat_loop())
        
        # Main message loop
        while True:
            data = await websocket.receive_text()
            message = json.loads(data)
            msg_type = message.get("type")
            last_client_seen = utc_now()
            
            room = room_manager.get_room(room_id)
            if not room:
                break
            
            player = next((p for p in room.players if p.player_id == player_id), None)
            if not player:
                break

            if msg_type == "heartbeat_ack":
                continue

            if player.pending_replacement_target and msg_type not in {"give_replacement", "heartbeat_ack", "leave_room"}:
                await websocket.send_json({
                    "type": "error",
                    "message": "Give the eliminated player a replacement card before taking another action"
                })
                continue

            # The next player is visible immediately, but drawing/calling is held
            # briefly so everyone can follow the completed action.
            if msg_type in {"draw_card", "draw_from_discard", "call_cambio"}:
                ready_at = room.game_state.turn_ready_at
                if ready_at and utc_now() < as_utc(ready_at):
                    remaining = max(0.1, (as_utc(ready_at) - utc_now()).total_seconds())
                    await websocket.send_json({
                        "type": "error",
                        "message": f"Next turn begins in {remaining:.1f}s"
                    })
                    continue

            # Update last_activity on every player action
            room_manager.touch_room(room_id)
            
            if msg_type == "play_card":
                # Play a card from hand (Elimination/Sacrifice)
                # This corresponds to "matching one of your cards with the one on the top of the discard pile"
                card_data = message.get("data", {}).get("card")
                card_index = message.get("data", {}).get("card_index")

                if not card_data:
                    await websocket.send_json({
                        "type": "error",
                        "message": "Card data required"
                    })
                    continue
                
                card = Card(**card_data)
                
                # Check if game is still active
                if room.status != GameStatus.PLAYING and room.status != GameStatus.GRACE_PERIOD:
                    await websocket.send_json({
                        "type": "error",
                        "message": "Game is not active"
                    })
                    continue
                
                # Elimination can be done by anyone at any time (except during viewing phase probably)
                if room.game_state.game_phase == "viewing":
                     await websocket.send_json({
                        "type": "error",
                        "message": "Cannot play cards during viewing phase"
                    })
                     continue

                # Check if player has the card (and it's not None)
                card_found = False
                played_card = None
                hand_index = None

                if card_index is not None:
                    # Use specific index provided by client (fixes duplicate card issues)
                    if 0 <= card_index < len(player.hand) and player.hand[card_index]:
                        hand_card = player.hand[card_index]
                        # Verify it matches the card data sent (optional but good for consistency)
                        if hand_card.suit == card.suit and hand_card.rank == card.rank:
                            played_card = hand_card
                            hand_index = card_index
                            card_found = True
                
                if not card_found:
                    # Fallback to search by value (if index not provided or mismatch)
                    for i, hand_card in enumerate(player.hand):
                        if hand_card and hand_card.suit == card.suit and hand_card.rank == card.rank:
                            played_card = hand_card
                            hand_index = i
                            card_found = True
                            break
                
                if not card_found:
                    await websocket.send_json({
                        "type": "error",
                        "message": "Card not in hand or already eliminated"
                    })
                    continue

                # Sacrifice rule: card must match the top of the discard pile
                top_discard = room.game_state.discard_pile[-1] if room.game_state.discard_pile else None
                if top_discard and played_card.rank != top_discard.rank:
                    # Wrong guess - penalty: draw a penalty card
                    ok = await room_manager.apply_penalty_draw(room_id, player, websocket)
                    if ok:
                        room = room_manager.get_room(room_id)
                        await websocket.send_json({
                            "type": "wrong_sacrifice_penalty",
                            "data": {
                                "message": "Wrong card! That doesn't match the discard. You drew a penalty card.",
                                "revealed_card": played_card.model_dump(mode='json'),
                                "target_player_id": player_id,
                                "card_index": hand_index,
                                "duration": 3000,
                                "room": room.model_dump(mode='json')
                            }
                        })
                        await room_manager.broadcast_to_room(room_id, {
                            "type": "player_penalty_draw",
                            "data": {
                                "player_id": player_id,
                                "message": f"{player.username} played the wrong card and drew a penalty!",
                                "room": room.model_dump(mode='json')
                            }
                        }, exclude_player=player_id)
                    continue

                # Card matches - remove from hand (set to None) and add to discard
                player.hand[hand_index] = None
                room.game_state.discard_pile.append(played_card)

                # Elimination does NOT trigger abilities and does NOT end the game on its own.
                # Grace period only starts when Cambio is called and the final round concludes.

                room = room_manager.get_room(room_id)
                await room_manager.broadcast_to_room(room_id, {
                    "type": "card_played",
                    "data": {
                        "player_id": player_id,
                        "card_index": hand_index,
                        "card": played_card.model_dump(mode='json'),
                        "room": room.model_dump(mode='json')
                    }
                })
            
            elif msg_type == "draw_card":
                # Draw a card from deck
                # Check if game is still active
                if room.status != GameStatus.PLAYING:
                    await websocket.send_json({
                        "type": "error",
                        "message": "Game is not active"
                    })
                    continue
                
                if room.game_state.current_turn != player_id:
                    await websocket.send_json({
                        "type": "error",
                        "message": "Not your turn"
                    })
                    continue

                if player.pending_drawn_card:
                    await websocket.send_json({
                        "type": "error",
                        "message": "Resolve your drawn card first (swap or discard)"
                    })
                    continue
                
                if player.pending_ability:
                    await websocket.send_json({
                        "type": "error",
                        "message": "You must use or skip your pending ability first"
                    })
                    continue
                
                # If deck is empty, reshuffle discard pile (keeping last card)
                if not room.game_state.deck:
                    if len(room.game_state.discard_pile) <= 1:
                        await websocket.send_json({
                            "type": "error",
                            "message": "Deck is empty and cannot be reshuffled"
                        })
                        continue
                    
                    # Reshuffle the deck
                    room_manager.reshuffle_deck(room_id)
                    room = room_manager.get_room(room_id)
                    
                    # Safety check: ensure deck has cards after reshuffling
                    if not room.game_state.deck:
                        await websocket.send_json({
                            "type": "error",
                            "message": "Failed to reshuffle deck"
                        })
                        continue
                    
                    # Notify all players that deck was reshuffled
                    await room_manager.broadcast_to_room(room_id, {
                        "type": "deck_reshuffled",
                        "data": {
                            "message": "Deck has been reshuffled",
                            "room": room.model_dump(mode='json')
                        }
                    })
                
                drawn_card = room.game_state.deck.pop()
                player.pending_drawn_card = drawn_card
                player.last_draw_source = "deck"
                player.last_drawn_card = drawn_card
                
                # Card is held as pending until player resolves it (swap or discard)
                
                # Send card to player so they can decide
                await websocket.send_json({
                    "type": "card_drawn",
                    "data": {
                        "card": drawn_card.model_dump(mode='json'),
                        "room": room.model_dump(mode='json')
                    }
                })
                
                # Notify others that a card was drawn (but not what it is - hide pending_drawn_card)
                await room_manager.broadcast_to_room(room_id, {
                    "type": "player_drew_card",
                    "data": {
                        "player_id": player_id,
                        "room": get_room_dict_for_broadcast(room, hide_pending_for_player=player_id)
                    }
                }, exclude_player=player_id)

            elif msg_type == "draw_from_discard":
                # Draw a card from discard pile (must swap)
                # Check if game is still active
                if room.status != GameStatus.PLAYING:
                    await websocket.send_json({"type": "error", "message": "Game is not active"})
                    continue
                
                if room.game_state.current_turn != player_id:
                    await websocket.send_json({"type": "error", "message": "Not your turn"})
                    continue

                if player.pending_drawn_card:
                    await websocket.send_json({"type": "error", "message": "Resolve your drawn card first"})
                    continue

                if player.pending_ability:
                    await websocket.send_json({
                        "type": "error",
                        "message": "You must use or skip your pending ability first"
                    })
                    continue
                
                if not room.game_state.discard_pile:
                    await websocket.send_json({"type": "error", "message": "Discard pile is empty"})
                    continue

                drawn_card = room.game_state.discard_pile.pop()
                player.pending_drawn_card = drawn_card
                player.last_draw_source = "discard"
                player.last_drawn_card = drawn_card
                
                await websocket.send_json({
                    "type": "card_drawn",
                    "data": {
                        "card": drawn_card.model_dump(mode='json'),
                        "room": room.model_dump(mode='json'),
                        "source": "discard"
                    }
                })
                
                await room_manager.broadcast_to_room(room_id, {
                    "type": "player_drew_card",
                    "data": {
                        "player_id": player_id,
                        "room": get_room_dict_for_broadcast(room, hide_pending_for_player=player_id),
                        "source": "discard"
                    }
                }, exclude_player=player_id)

            elif msg_type == "resolve_draw":
                # Handle the player's choice after drawing: 'swap' or 'discard'
                action = message.get("data", {}).get("action")
                
                if not player.pending_drawn_card:
                    await websocket.send_json({"type": "error", "message": "No pending drawn card"})
                    continue

                if action == "swap":
                    # Swap: exchange drawn card with a card in hand. The hand card goes to discard.
                    # A swap is NOT a discard - no match required. You can swap any card.
                    hand_index = message.get("data", {}).get("card_index")
                    if hand_index is None or hand_index < 0 or hand_index >= len(player.hand):
                        await websocket.send_json({"type": "error", "message": "Invalid hand index"})
                        continue
                    
                    if player.hand[hand_index] is None:
                        await websocket.send_json({"type": "error", "message": "Cannot swap with an empty slot"})
                        continue

                    discarded_card = player.hand[hand_index]
                    drawn_card = player.pending_drawn_card
                    # Execute swap - no match required for swap
                    player.hand[hand_index] = drawn_card
                    room.game_state.discard_pile.append(discarded_card)
                    player.pending_drawn_card = None
                    
                    room = room_manager.get_room(room_id)
                    await room_manager.broadcast_to_room(room_id, {
                        "type": "cards_swapped",
                        "data": {
                            "message": describe_draw_swap(
                                player.username,
                                hand_index,
                                drawn_card,
                                discarded_card,
                                player.last_draw_source,
                            ),
                            "player1_id": player.player_id,
                            "card1_index": hand_index,
                            "draw_source": player.last_draw_source,
                            "room": room.model_dump(mode='json')
                        }
                    })
                    await room_manager.end_turn(room_id)

                elif action == "discard":
                    # You can only discard if you drew from the deck
                    if player.last_draw_source == "discard":
                        await websocket.send_json({"type": "error", "message": "You must swap when drawing from discard pile"})
                        continue

                    # Discard the drawn card. No matching required as we are just discarding the card we drew.
                    # "You can then choose to discard the card you drew"
                    card = player.pending_drawn_card
                    
                    room.game_state.discard_pile.append(card)
                    player.pending_drawn_card = None
                    
                    await room_manager.broadcast_to_room(room_id, {
                        "type": "draw_discarded",
                        "data": {
                            "player_id": player_id,
                            "card": card.model_dump(mode="json"),
                            "room": room.model_dump(mode="json")
                        }
                    })

                    # Check for ability
                    ability_name = get_card_ability(card)
                    if ability_name:
                         player.pending_ability = ability_name
                         # Send ability opportunity
                         await websocket.send_json({
                            "type": "ability_opportunity",
                            "data": {
                                "ability": ability_name,
                                "message": f"You discarded a {card.rank}. You may use its ability: {ability_name}",
                                "room": room.model_dump(mode='json')
                            }
                         })
                         # Turn does not end yet
                    else:
                        await room_manager.end_turn(room_id)

            elif msg_type == "use_ability":
                if not player.pending_ability:
                    await websocket.send_json({"type": "error", "message": "No pending ability"})
                    continue
                
                payload = message.get("data", {})
                ability_name = player.pending_ability
                
                resolved = await room_manager.resolve_card_ability(room, player, ability_name, payload)
                if resolved:
                    # If the ability moved us to a decision state (like 'swap_decision'), do NOT end turn yet
                    if player.pending_ability != "swap_decision":
                        player.pending_ability = None
                        await room_manager.end_turn(room_id)
                    # If it IS 'swap_decision', wait for next message 'resolve_swap_decision'
                else:
                    await websocket.send_json({"type": "error", "message": "Invalid ability usage"})

            elif msg_type == "resolve_swap_decision":
                if player.pending_ability != "swap_decision" or not player.pending_swap_targets:
                    await websocket.send_json({"type": "error", "message": "No pending swap decision"})
                    continue

                do_swap = message.get("data", {}).get("swap", False)
                await room_manager.resolve_pending_swap_decision(room_id, player, do_swap)
                await room_manager.end_turn(room_id)
            
            elif msg_type == "skip_ability":
                if not player.pending_ability:
                    await websocket.send_json({"type": "error", "message": "No pending ability"})
                    continue
                
                player.pending_ability = None
                await room_manager.end_turn(room_id)

            elif msg_type == "update_settings":
                settings_data = message.get("data", {})
                try:
                    room = room_manager.update_room_settings(
                        room_id,
                        initial_hand_size=settings_data.get("initial_hand_size"),
                        num_decks=settings_data.get("num_decks"),
                        turn_timer_enabled=settings_data.get("turn_timer_enabled")
                    )
                except HTTPException as e:
                    await websocket.send_json({"type": "error", "message": e.detail})
                    continue

                await room_manager.broadcast_to_room(room_id, {
                    "type": "room_settings_updated",
                    "data": {
                        "room": room.model_dump(mode='json'),
                        "message": f"{player.username} updated room settings."
                    }
                })

            elif msg_type == "add_bot":
                try:
                    room, bot_id = room_manager.add_bot_to_room(room_id, message.get("data", {}).get("bot_name", "Cambio Bot"))
                except HTTPException as e:
                    await websocket.send_json({"type": "error", "message": e.detail})
                    continue

                bot = next((p for p in room.players if p.player_id == bot_id), None)
                await room_manager.broadcast_to_room(room_id, {
                    "type": "player_joined",
                    "data": {
                        "player_id": bot_id,
                        "username": bot.username if bot else "Cambio Bot",
                        "room": room.model_dump(mode='json')
                    }
                })

            elif msg_type == "leave_room":
                # Deliberately leaving is always allowed, active round or not -
                # a dropped connection gets a reconnect grace period instead
                # (see mark_player_disconnected), but a player who explicitly
                # asks to leave shouldn't be blocked or made to wait for one.
                removed_name = player.username
                updated_room, _, deleted_room = await room_manager.remove_player_from_game(room_id, player_id)
                if updated_room and not deleted_room and updated_room.status == GameStatus.PLAYING:
                    room_manager.schedule_bot_turn(room_id)

                await websocket.send_json({
                    "type": "left_room",
                    "data": {
                        "message": "You left the room."
                    }
                })

                if not deleted_room and updated_room:
                    await room_manager.broadcast_to_room(room_id, {
                        "type": "player_left",
                        "data": {
                            "player_id": player_id,
                            "username": removed_name,
                            "message": f"{removed_name} left the room.",
                            "room": updated_room.model_dump(mode='json')
                        }
                    }, exclude_player=player_id)

                player_id = None
                await websocket.close()
                return

            elif msg_type == "end_viewing":
                # Transition from Viewing Phase to Playing Phase
                if room.game_state.game_phase == "viewing":
                    room.game_state.game_phase = "playing"
                    room.game_state.viewing_phase = False
                    
                    # Start the game loop
                    if room.players:
                        # Ensure turn is set (should be set by start_game)
                        if not room.game_state.current_turn:
                            room.game_state.current_turn = room.players[0].player_id
                        room.game_state.turn_number = 1
                        room.game_state.turn_started_at = utc_now()
                    
                    await room_manager.broadcast_to_room(room_id, {
                        "type": "round_started",
                        "data": {"room": room.model_dump(mode='json')}
                    })
                    room_manager.schedule_bot_turn(room_id)

            elif msg_type == "start_game":
                # Only allow starting if game is waiting and enough players
                if room.status != GameStatus.WAITING:
                    await websocket.send_json({
                        "type": "error",
                        "message": "Game already started or finished"
                    })
                    continue
                
                if len(room.players) < room.min_players:
                    await websocket.send_json({
                        "type": "error",
                        "message": f"Need at least {room.min_players} players to start. Currently {len(room.players)} player(s)."
                    })
                    continue
                
                # Start the game
                room_manager.start_game(room_id)
                room = room_manager.get_room(room_id)
                
                # Broadcast to all players that game started
                await room_manager.broadcast_to_room(room_id, {
                    "type": "game_started",
                    "data": {
                        "room": room.model_dump(mode='json')
                    }
                })
            
            elif msg_type == "call_cambio":
                # Check if it's the player's turn
                if room.game_state.current_turn != player_id:
                    await websocket.send_json({
                        "type": "error",
                        "message": "You can only call Cambio on your turn"
                    })
                    continue

                # Check if they have already drawn a card or have a pending ability (must be start of turn)
                if player.pending_drawn_card or player.pending_ability:
                    await websocket.send_json({
                        "type": "error",
                        "message": "You can only call Cambio at the start of your turn (before drawing)"
                    })
                    continue

                if room.game_state.cambio_called:
                    await websocket.send_json({
                        "type": "error",
                        "message": "Cambio has already been called"
                    })
                    continue

                await room_manager.perform_cambio_call(room_id, player_id)

            elif msg_type == "eliminate_card":
                if room.status != GameStatus.PLAYING and room.status != GameStatus.GRACE_PERIOD:
                    await websocket.send_json({"type": "error", "message": "Game not active"})
                    continue

                elimination_data = message.get("data", {})
                target_id = elimination_data.get("target_player_id")
                target_index = elimination_data.get("card_index")

                if target_id is None or target_index is None:
                    await websocket.send_json({
                        "type": "error",
                        "message": "target_player_id and card_index are required"
                    })
                    continue

                # Eliminations can happen on any turn - not just yours

                if not room.game_state.discard_pile:
                    await websocket.send_json({
                        "type": "error",
                        "message": "Discard pile is empty"
                    })
                    continue

                target_player = next((p for p in room.players if p.player_id == target_id), None)
                if not target_player:
                    await websocket.send_json({
                        "type": "error",
                        "message": "Target player not found"
                    })
                    continue

                # Once Cambio is called, the caller's hand is frozen for the
                # rest of the final round. Other players may still take their
                # turns, but cannot eliminate or replace one of the caller's cards.
                if room.game_state.cambio_caller == target_id:
                    await websocket.send_json({
                        "type": "error",
                        "message": "Cannot change the hand of the player who called Cambio"
                    })
                    continue
                
                # Can eliminate anyone's card including your own (e.g. when it's not your turn)

                if target_index < 0 or target_index >= len(target_player.hand) or target_player.hand[target_index] is None:
                    await websocket.send_json({
                        "type": "error",
                        "message": "Invalid card index or empty slot"
                    })
                    continue

                top_card = room.game_state.discard_pile[-1]
                target_card = target_player.hand[target_index]

                if target_card.rank != top_card.rank:
                    # Wrong guess - penalty: draw a card and end turn
                    ok = await room_manager.apply_penalty_draw(room_id, player, websocket)
                    if ok:
                        player.last_draw_source = None
                        player.last_drawn_card = None
                        room = room_manager.get_room(room_id)
                        await websocket.send_json({
                            "type": "wrong_sacrifice_penalty",
                            "data": {
                                "message": "Wrong guess! That card doesn't match the discard. You drew a penalty card.",
                                "revealed_card": target_card.model_dump(mode='json'),
                                "target_player_id": target_id,
                                "card_index": target_index,
                                "duration": 3000,
                                "room": room.model_dump(mode='json')
                            }
                        })
                        await room_manager.broadcast_to_room(room_id, {
                            "type": "player_penalty_draw",
                            "data": {
                                "player_id": player_id,
                                "message": f"{player.username} guessed wrong and drew a penalty!",
                                "room": room.model_dump(mode='json')
                            }
                        }, exclude_player=player_id)
                        # Eliminations may be attempted outside the guesser's
                        # turn; a bad off-turn guess must not advance somebody
                        # else's active turn.
                        if room.game_state.current_turn == player_id:
                            # A still-undecided deck draw from earlier this
                            # turn must not lose its ability just because the
                            # turn is ending via this penalty instead of a
                            # deliberate resolve_draw discard.
                            opened_ability = await room_manager.discard_pending_drawn_card(room_id, player, websocket)
                            if not opened_ability:
                                await room_manager.end_turn(room_id)
                    continue

                removed_card = target_player.hand[target_index]
                target_player.hand[target_index] = None
                room.game_state.discard_pile.append(removed_card)
                
                msg_extra = ""
                if target_id != player_id:
                    player.pending_replacement_target = {
                        "target_player_id": target_id,
                        "card_index": target_index
                    }
                    msg_extra = "; choose one of their cards as the replacement"
                
                room = room_manager.get_room(room_id)
                await room_manager.broadcast_to_room(room_id, {
                    "type": "card_eliminated",
                    "data": {
                        "initiator": player_id,
                        "target_player_id": target_id,
                        "card_index": target_index,
                        "replacement_required": target_id != player_id,
                        "removed_card": removed_card.model_dump(mode='json'),
                        "message": f"{player.username} eliminated {target_player.username}'s card{msg_extra}.",
                        "room": room.model_dump(mode='json')
                    }
                })

            elif msg_type == "give_replacement":
                pending = player.pending_replacement_target
                replacement_index = message.get("data", {}).get("replacement_card_index")
                if not pending:
                    await websocket.send_json({"type": "error", "message": "No replacement card is currently owed"})
                    continue
                target_player = next((p for p in room.players if p.player_id == pending["target_player_id"]), None)
                target_index = pending["card_index"]
                if (not target_player or replacement_index is None or replacement_index < 0
                        or replacement_index >= len(player.hand) or player.hand[replacement_index] is None):
                    await websocket.send_json({"type": "error", "message": "Choose one of your remaining cards as the replacement"})
                    continue
                # The caller's hand is frozen for the rest of the final round -
                # this mirrors the same check every other swap/ability path
                # already makes before touching an immune player's hand.
                if room.game_state.cambio_caller == target_player.player_id:
                    player.pending_replacement_target = None
                    await websocket.send_json({
                        "type": "error",
                        "message": f"{target_player.username} called Cambio and is now immune. That replacement obligation was cancelled."
                    })
                    continue
                replacement_card = player.hand[replacement_index]
                player.hand[replacement_index] = None
                target_player.hand[target_index] = replacement_card
                player.pending_replacement_target = None
                if room.game_state.current_turn == player.player_id:
                    # Resume this player's turn timer with a fresh window now
                    # that their paused "choose a replacement" decision is over.
                    room.game_state.turn_started_at = utc_now()
                await room_manager.broadcast_to_room(room_id, {
                    "type": "replacement_given",
                    "data": {
                        "message": f"{player.username} gave card #{replacement_index + 1} to {target_player.username}'s slot #{target_index + 1}.",
                        "player1_id": player.player_id,
                        "card1_index": replacement_index,
                        "player2_id": target_player.player_id,
                        "card2_index": target_index,
                        "room": room.model_dump(mode='json')
                    }
                })

            elif msg_type == "game_state_request":
                # Send current game state
                await websocket.send_json({
                    "type": "game_state",
                    "data": {
                        "room": room.model_dump(mode='json'),
                        "your_player_id": player_id
                    }
                })

            elif msg_type == "tally_scores":
                if room.status != GameStatus.GRACE_PERIOD:
                    await websocket.send_json({"type": "error", "message": "Not in grace period"})
                    continue

                await room_manager.complete_scoring(room_id)

            elif msg_type == "tiebreak_draw":
                try:
                    await room_manager.draw_tiebreak_card(room_id, player_id)
                except ValueError as exc:
                    await websocket.send_json({"type": "error", "message": str(exc)})

            elif msg_type == "play_again":
                # Reset game state to waiting
                if room.status != GameStatus.FINISHED:
                    await websocket.send_json({
                        "type": "error",
                        "message": "Game is not finished yet"
                    })
                    continue

                # Reset game state
                room.status = GameStatus.WAITING
                room.game_state = GameState()
                
                # Reset player hands and states (but keep scores? User said "Play Again" usually implies fresh start or round. 
                # Let's keep scores if they want to track rounds, but clear hands.)
                # "it bring us back to the start lobby and shows the players" -> usually implies full reset or new round.
                # Let's reset everything for a fresh game as per "bring us back to the start lobby".
                for p in room.players:
                    p.hand = []
                    p.last_draw_source = None
                    p.last_drawn_card = None
                    p.pending_drawn_card = None
                    p.pending_ability = None
                    p.pending_swap_targets = None
                
                # Broadcast reset
                await room_manager.broadcast_to_room(room_id, {
                    "type": "game_reset",
                    "data": {
                        "room": room.model_dump(mode='json'),
                        "message": f"{player.username} requested to play again."
                    }
                })
            
            else:
                await websocket.send_json({
                    "type": "error",
                    "message": f"Unknown message type: {msg_type}"
                })
    
    except WebSocketDisconnect:
        pass
    except Exception as e:
        print(f"WebSocket error: {e}")
    finally:
        if heartbeat_task:
            heartbeat_task.cancel()
            try:
                await heartbeat_task
            except (asyncio.CancelledError, Exception):
                pass

        # Clean up the socket, but keep the player's seat open for a grace
        # period so a network blip or refresh can reconnect instead of
        # permanently ejecting them mid-game - see mark_player_disconnected.
        if player_id and room_id:
            resolved_room_id = room_manager._resolve_room_id(room_id)
            active_socket = room_manager.room_connections.get(resolved_room_id, {}).get(player_id)
            if active_socket is websocket:
                updated_room = room_manager.mark_player_disconnected(room_id, player_id)
                if updated_room:
                    room_manager.schedule_disconnect_grace(room_id, player_id)
                    disconnected_player = next(
                        (p for p in updated_room.players if p.player_id == player_id), None
                    )
                    await room_manager.broadcast_to_room(room_id, {
                        "type": "player_disconnected",
                        "data": {
                            "player_id": player_id,
                            "username": disconnected_player.username if disconnected_player else None,
                            "message": f"{disconnected_player.username} disconnected. They have {DISCONNECT_GRACE_PERIOD_SECONDS} seconds to reconnect before their seat is given up." if disconnected_player else "A player disconnected.",
                            "grace_period_seconds": DISCONNECT_GRACE_PERIOD_SECONDS,
                            "room": updated_room.model_dump(mode='json')
                        }
                    }, exclude_player=player_id)

if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("PORT", 8000))
    uvicorn.run(app, host="0.0.0.0", port=port)
