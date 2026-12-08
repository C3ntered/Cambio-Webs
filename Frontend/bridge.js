/**
 * Cambio browser client bridge.
 *
 * This file connects the static HTML interface to the FastAPI backend through
 * REST calls and WebSocket messages. It owns lobby actions, room links, live
 * board rendering, card selection flows, client-side animations, notifications,
 * and small UI timers.
 *
 * Author: Kai Holland
 * AI assistance and co-authoring:
 * - Google Jules: wrote most of this bridge file and assisted with game logic.
 * - OpenAI ChatGPT/Codex: code generation, optimization, documentation, and
 *   implementation assistance.
 * - Anthropic Claude: debugging assistance.
 *
 * Last updated: 2026-06-30
 */
const GAME_STATUS = {
    WAITING: 'waiting',
    PLAYING: 'playing',
    GRACE_PERIOD: 'grace_period',
    TIEBREAK: 'tiebreak',
    FINISHED: 'finished'
};

function escapeHTML(str) {
    if (typeof str !== 'string') return str;
    return str.replace(/[&<>"']/g, function (m) {
        return {
            '&': '&amp;',
            '<': '&lt;',
            '>': '&gt;',
            '"': '&quot;',
            "'": '&#39;'
        }[m];
    });
}

/**
 * Auto-detect the backend origin for local development and production.
 *
 * The deployed app serves the frontend and backend from the same origin. Local
 * static-file development may serve HTML from port 8080 or file://, so those
 * cases are mapped back to the local FastAPI server.
 */
const getApiBase = () => {
    // If accessed via file:// protocol, default to localhost
    if (window.location.protocol === 'file:') {
        return 'http://localhost:8000';
    }

    // PRODUCTION: If on cambiogame.com, use Render backend
    if (window.location.hostname === 'cambiogame.com' ||
        window.location.hostname === 'www.cambiogame.com') {
        return 'https://cambiogame.com';
    }

    // LOCAL DEVELOPMENT: If running on port 8080, point to backend on 8000
    if (window.location.port === '8080') {
        return 'http://localhost:8000';
    }

    // Otherwise use the current origin (protocol + hostname + port)
    // This works for both local development (http://localhost:8000)
    // and production (https://cambiogame.com)
    return window.location.origin;
};

const API_BASE = getApiBase();

let socket = null;
let playerContext = {
    username: null,
    roomId: null,
    playerId: null,
};
// Set right before a deliberate socket.close() (leaving, or the server
// telling us the room is gone) so the close handler knows not to try to
// reconnect. Any other close - network drop, refresh, heartbeat timeout -
// is treated as accidental and worth retrying.
let intentionalDisconnect = false;
let reconnectAttempts = 0;
let reconnectTimer = null;
const RECONNECT_DELAYS_MS = [1000, 2000, 4000, 8000, 15000];
const SESSION_STORAGE_KEY = 'cambio_session';

/**
 * Remember enough to reconnect to this room after a refresh or dropped
 * connection. sessionStorage (not localStorage) is deliberate: it survives
 * a reload of this tab but not a fresh tab/browser restart, so a long-gone
 * session never tries to silently rejoin a stale room later.
 */
function saveSession() {
    try {
        sessionStorage.setItem(SESSION_STORAGE_KEY, JSON.stringify({
            username: playerContext.username,
            roomId: playerContext.roomId,
            playerId: playerContext.playerId,
        }));
    } catch (e) {
        // Storage unavailable (private browsing, etc.) - reconnect-on-refresh
        // just won't be available; live reconnect after a network blip still works.
    }
}

function clearSession() {
    try {
        sessionStorage.removeItem(SESSION_STORAGE_KEY);
    } catch (e) { /* ignore */ }
}

function loadSession() {
    try {
        const raw = sessionStorage.getItem(SESSION_STORAGE_KEY);
        return raw ? JSON.parse(raw) : null;
    } catch (e) {
        return null;
    }
}
let latestRoomState = null;
let pendingDrawnCard = null;  // Card drawn, awaiting swap or discard
let pendingAbility = null;    // Ability available to use
let selectingTargets = false; // Mode for selecting targets
let selectedTargets = [];     // Targets selected so far
let pendingSwapDecision = false; // Mode for deciding whether to swap
let eliminationTarget = null; // Target for elimination (waiting for replacement card selection)
let holdingPlayerId = null;
let privateReveal = null;
let tableNoticeTimer = null;
let activeLookIndicators = {}; // State of cards being looked at
const actionHistory = [];
let turnTimerInterval = null;
let turnGraceInterval = null;

/**
 * Build a shareable direct-join URL for a room code.
 */
function getJoinUrl(roomId) {
    const normalizedRoomId = String(roomId || '').trim().toUpperCase();
    return `${window.location.origin}/join/${normalizedRoomId}`;
}

/**
 * Extract a room code from routes like /join/ABC123.
 */
function getRoomIdFromPath() {
    const match = window.location.pathname.match(/^\/join\/([A-Za-z0-9]{6})\/?$/);
    return match ? match[1].toUpperCase() : '';
}

/**
 * Parse backend timestamps safely across browser and server timezones.
 *
 * Older room snapshots may contain naive ISO timestamps. The backend now sends
 * UTC-aware timer timestamps, and naive values are treated as UTC for backward
 * compatibility with rooms created before this fix.
 */
function parseServerTimestamp(value) {
    if (!value) return NaN;
    const text = String(value);
    const hasTimezone = /(?:Z|[+-]\d{2}:?\d{2})$/.test(text);
    return new Date(hasTimezone ? text : `${text}Z`).getTime();
}

/**
 * Create a room or join an existing one, then open the WebSocket connection.
 *
 * When roomId is omitted, this creates a new room using the lobby controls.
 * Passing { playWithBot: true } creates a practice room with one bot opponent.
 */
async function joinGame(username, roomId = null, options = {}) {
    if (!username) {
        throw new Error('Username is required');
    }

    const normalizedRoomId = roomId ? roomId.trim().toUpperCase() : '';
    const endpoint = normalizedRoomId ? `/api/rooms/${normalizedRoomId}/join` : '/api/rooms';
    let payload;

    if (normalizedRoomId) {
        payload = { username };
    } else {
        const handSize = document.getElementById('hand-size-select')?.value || 4;
        const numDecks = document.getElementById('num-decks-select')?.value || 1;
        const turnTimerEnabled = document.getElementById('turn-timer-enabled')?.checked || false;

        payload = {
            username,
            max_players: 8, // Increased max players default
            initial_hand_size: parseInt(handSize),
            num_decks: parseInt(numDecks),
            play_with_bot: !!options.playWithBot,
            turn_timer_enabled: turnTimerEnabled
        };
    }

    const response = await fetch(`${API_BASE}${endpoint}`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload)
    });

    if (!response.ok) {
        const error = await response.json().catch(() => ({}));
        throw new Error(error.detail || 'Unable to join room');
    }

    const data = await response.json();

    // Handle different response formats: create room returns Room directly, join returns {room, player_id}
    let room, playerId, joinedRoomId;

    if (normalizedRoomId) {
        // Joining an existing room
        room = data.room;
        playerId = data.player_id;
        joinedRoomId = normalizedRoomId;
    } else {
        // Creating a new room - Room object is returned directly
        room = data;
        joinedRoomId = room.room_id;
        // Find the player by username to get their player_id
        const player = room.players.find(p => p.username === username);
        if (!player) {
            throw new Error('Could not find player in created room');
        }
        playerId = player.player_id;
    }

    playerContext = {
        username,
        roomId: joinedRoomId,
        playerId: playerId
    };
    saveSession();

    setupWebSocket(joinedRoomId, playerId);
    renderBoard(room, playerId);
}

/**
 * Connect to the room WebSocket and identify the current player.
 */
function setupWebSocket(roomId, playerId) {
    if (reconnectTimer) {
        clearTimeout(reconnectTimer);
        reconnectTimer = null;
    }
    if (socket) {
        intentionalDisconnect = true; // replacing the socket, not losing it
        socket.close();
    }
    intentionalDisconnect = false;

    // Use WebSocket protocol matching the API_BASE protocol
    const wsProtocol = API_BASE.startsWith('https') ? 'wss:' : 'ws:';
    const wsHost = API_BASE.replace(/^https?:\/\//, '').replace(/^wss?:\/\//, '');
    socket = new WebSocket(`${wsProtocol}//${wsHost}/ws/${roomId}`);

    socket.addEventListener('open', () => {
        reconnectAttempts = 0;
        const joinMsg = {
            type: 'join',
            data: { player_id: playerId }
        };
        socket.send(JSON.stringify(joinMsg));
    });

    socket.addEventListener('message', handleSocketMessage);
    socket.addEventListener('close', () => {
        if (intentionalDisconnect) {
            // A deliberate leave/replace already set its own status message
            // (e.g. resetToLobby's "Left room") - don't stomp on it.
            return;
        }
        scheduleReconnect(roomId, playerId);
    });
    socket.addEventListener('error', () => updateStatus('Connection error'));
}

/**
 * Retry a dropped connection with backoff. The server holds the player's
 * seat open for a grace period (see DISCONNECT_GRACE_PERIOD_SECONDS
 * backend-side), so reconnecting just re-sends the same join message - the
 * backend re-attaches it to the existing player row.
 */
function scheduleReconnect(roomId, playerId) {
    if (reconnectTimer) return;
    const delay = RECONNECT_DELAYS_MS[Math.min(reconnectAttempts, RECONNECT_DELAYS_MS.length - 1)];
    reconnectAttempts += 1;
    updateStatus(`Connection lost. Reconnecting in ${Math.round(delay / 1000)}s...`);
    reconnectTimer = setTimeout(() => {
        reconnectTimer = null;
        updateStatus('Reconnecting...');
        setupWebSocket(roomId, playerId);
    }, delay);
}

/**
 * Apply server-sent game events to local UI state.
 */
function handleSocketMessage(event) {
    const message = JSON.parse(event.data);
    console.log('New Update:', message);

    // Capture departures before the server update rebuilds the hands. Arrivals
    // use the new layout, including a draw panel that just opened or closed.
    const moves = captureTableMoves(message);
    switch (message.type) {
        case 'heartbeat':
            sendMessage('heartbeat_ack', { received_at: new Date().toISOString() });
            break;

        case 'game_state':
            latestRoomState = message.data.room;
            pendingDrawnCard = getCurrentPlayerState()?.pending_drawn_card || null;
            holdingPlayerId = latestRoomState.players.find(p => p.pending_drawn_card)?.player_id || null;
            renderBoard(message.data.room, message.data.your_player_id || playerContext.playerId);
            break;

        case 'card_played':
        case 'draw_discarded': {
            const { player_id, card, card_index, room } = message.data;
            const ownAction = player_id === playerContext.playerId;
            const actor = ownAction ? 'You' : room.players.find(p => p.player_id === player_id)?.username || 'Someone';
            const fromSlot = Number.isInteger(card_index) ? ` from slot #${card_index + 1}` : '';
            const caption = message.type === 'draw_discarded'
                ? `${actor} discarded ${formatCard(card)}.`
                : `${actor} matched ${formatCard(card)}${fromSlot}.`;
            if (message.type === 'draw_discarded') {
                holdingPlayerId = null;
                if (ownAction) pendingDrawnCard = null;
            }
            notify(caption);
            recordAction(caption, 'alert');
            renderBoard(room, playerContext.playerId);
            break;
        }

        case 'card_eliminated':
        case 'player_penalty_draw':
            if (message.data.player_id !== playerContext.playerId) {
                notify(message.data.message || 'Action occurred');
            }
            recordAction(message.data.message || 'A card action occurred', message.type === 'player_penalty_draw' ? 'alert' : 'swap');
            latestRoomState = message.data.room;
            if (message.type === 'card_eliminated' && message.data.initiator === playerContext.playerId && message.data.replacement_required) {
                eliminationTarget = { pid: message.data.target_player_id, idx: message.data.card_index, replacement: true };
                notify('Card eliminated. Now tap one of your cards to give as the replacement.');
            }
            renderBoard(message.data.room, message.data.your_player_id || playerContext.playerId);
            break;

        case 'player_drew_card':
            holdingPlayerId = message.data.player_id;
            if (message.data.player_id !== playerContext.playerId) {
                const p = message.data.room.players.find(p => p.player_id === message.data.player_id);
                const name = p ? p.username : 'Unknown';
                const source = message.data.source === 'discard' ? 'discard pile' : 'deck';
                notify(`${name} drew from ${source}`);
                recordAction(`${name} drew from the ${source}`, 'draw');
            }
            latestRoomState = message.data.room;
            renderBoard(message.data.room, message.data.your_player_id || playerContext.playerId);
            break;

        case 'deck_reshuffled':
        case 'cambio_called':
            notify(message.data.message);
            if (message.type === 'cambio_called') showCambioAnnouncement(message.data.message);
            recordAction(message.data.message, message.type === 'cambio_called' ? 'alert' : 'draw');
            latestRoomState = message.data.room;
            renderBoard(message.data.room, message.data.your_player_id || playerContext.playerId);
            break;
        case 'bot_action':
        case 'turn_timeout':
            notify(message.data.message);
            recordAction(message.data.message, message.type === 'turn_timeout' ? 'alert' : 'info');
            latestRoomState = message.data.room;
            renderBoard(message.data.room, message.data.your_player_id || playerContext.playerId);
            break;
        case 'grace_period_started':
            notify(message.data.message);
            recordAction(message.data.message, 'alert');
            latestRoomState = message.data.room;
            renderBoard(message.data.room, message.data.your_player_id || playerContext.playerId);
            startGracePeriodCountdown(10);
            break;
        case 'tiebreak_started':
        case 'tiebreak_round_tied':
            notify(message.data.message, 5000);
            recordAction(message.data.message, 'alert');
            latestRoomState = message.data.room;
            renderBoard(message.data.room, playerContext.playerId);
            break;
        case 'tiebreak_card_drawn':
            notify(message.data.message, 5000);
            recordAction(message.data.message, 'draw');
            latestRoomState = message.data.room;
            renderBoard(message.data.room, playerContext.playerId);
            break;
        case 'game_ended':
            // Clear grace period countdown if still running
            if (gracePeriodTimer !== null) {
                clearInterval(gracePeriodTimer);
                gracePeriodTimer = null;
            }
            // Show Game Over Modal
            if (message.data.room) {
                latestRoomState = message.data.room;
                const room = message.data.room;
                const winnerId = message.data.winner_id;
                const winnerName = message.data.winner_username;

                const modal = document.getElementById('game-over-modal');
                const resultsDiv = document.getElementById('game-over-results');
                if (modal && resultsDiv) {
                    modal.style.display = 'flex';
                    resultsDiv.innerHTML = ''; // Clear existing

                    const winnerPara = document.createElement('p');
                    winnerPara.style.fontSize = '18px';
                    winnerPara.appendChild(document.createTextNode('Winner: '));
                    const winnerStrong = document.createElement('strong');
                    winnerStrong.textContent = winnerName;
                    winnerPara.appendChild(winnerStrong);
                    resultsDiv.appendChild(winnerPara);

                    if (message.data.tiebreak_round) {
                        const tieBreakPara = document.createElement('p');
                        tieBreakPara.className = 'tiebreak-winner-note';
                        tieBreakPara.textContent = `Winner decided by revealed tie-break draw (round ${message.data.tiebreak_round}).`;
                        resultsDiv.appendChild(tieBreakPara);
                    }

                    const table = document.createElement('table');
                    table.className = 'score-table';

                    const thead = document.createElement('thead');
                    const headerRow = document.createElement('tr');
                    ['Place', 'Player', 'Score', 'Cards'].forEach(text => {
                        const th = document.createElement('th');
                        th.textContent = text;
                        headerRow.appendChild(th);
                    });
                    thead.appendChild(headerRow);
                    table.appendChild(thead);

                    const tbody = document.createElement('tbody');
                    const sortedPlayers = [...room.players].sort(comparePlayersForStandings(room));

                    sortedPlayers.forEach((p, index) => {
                        const isWinner = p.player_id === winnerId;
                        const tr = document.createElement('tr');
                        if (isWinner) tr.className = 'winner-row';

                        // Place cell
                        const placeTd = document.createElement('td');
                        placeTd.textContent = getOrdinal(index + 1);
                        tr.appendChild(placeTd);

                        // Username cell
                        const nameTd = document.createElement('td');
                        nameTd.textContent = p.username + (p.player_id === playerContext.playerId ? ' (You)' : '');
                        tr.appendChild(nameTd);

                        // Score cell
                        const scoreTd = document.createElement('td');
                        scoreTd.textContent = p.score;
                        tr.appendChild(scoreTd);

                        // Cards cell
                        const cardsTd = document.createElement('td');
                        const cardsDiv = document.createElement('div');
                        cardsDiv.style.display = 'flex';
                        cardsDiv.style.gap = '5px';
                        cardsDiv.style.flexWrap = 'wrap';

                        p.hand.forEach(c => {
                            const cardSpan = document.createElement('span');
                            cardSpan.style.border = '1px solid #ccc';
                            cardSpan.style.padding = '2px 4px';
                            cardSpan.style.borderRadius = '4px';
                            if (c) {
                                cardSpan.style.color = getCardColor(c);
                                cardSpan.style.background = 'white';
                                cardSpan.textContent = c.rank + getSuitSymbol(c.suit);
                            } else {
                                cardSpan.style.borderStyle = 'dashed';
                                cardSpan.textContent = '❌';
                            }
                            cardsDiv.appendChild(cardSpan);
                        });
                        cardsTd.appendChild(cardsDiv);
                        tr.appendChild(cardsTd);

                        tbody.appendChild(tr);
                    });

                    table.appendChild(tbody);
                    resultsDiv.appendChild(table);
                }
            }

            pendingDrawnCard = null;
            pendingAbility = null;
            selectingTargets = false;
            selectedTargets = [];
            pendingSwapDecision = false;
            eliminationTarget = null;
            clearPersistentLookIndicators();
            renderBoard(message.data.room, message.data.your_player_id || playerContext.playerId);
            break;
        case 'game_reset': {
            clearTableActivity();
            notify(message.data.message);
            latestRoomState = message.data.room;

            // Hide modal
            const modal = document.getElementById('game-over-modal');
            if (modal) modal.style.display = 'none';

            renderBoard(message.data.room, playerContext.playerId);

            // Highlight swapped cards (if applicable)
            const { player1_id, card1_index, player2_id, card2_index } = message.data;
            if (player1_id !== undefined && card1_index !== undefined &&
                player2_id !== undefined && card2_index !== undefined) {
                highlightCard(player1_id, card1_index);
                highlightCard(player2_id, card2_index);
            }
            break;
        }
        case 'decision_notification':
            notify(message.data.message);
            recordAction(message.data.message, 'swap');
        // Fall through
        case 'game_started':
        case 'round_started':
        case 'turn_ended':
            if (message.type === 'game_started' || message.type === 'round_started') {
                clearTableActivity();
            }
            holdingPlayerId = null;
            pendingDrawnCard = null;
            pendingAbility = null;
            selectingTargets = false;
            selectedTargets = [];
            pendingSwapDecision = false;
            eliminationTarget = null;
            clearPersistentLookIndicators();
            latestRoomState = message.data.room;
            renderBoard(latestRoomState, playerContext.playerId);
            break;
        case 'wrong_sacrifice_penalty':
            pendingDrawnCard = null;
            latestRoomState = message.data.room;
            renderBoard(message.data.room, playerContext.playerId);
            if (message.data.revealed_card && message.data.target_player_id !== undefined) {
                revealCardTemporarily(message.data.target_player_id, message.data.card_index, message.data.revealed_card, message.data.duration || 3000);
            }
            notify(`Penalty: You drew a face-down penalty card.`);
            recordAction(message.data.message || 'Penalty: drew a face-down penalty card', 'alert');
            break;
        case 'replacement_given': {
            eliminationTarget = null;
            notify(message.data.message);
            recordAction(message.data.message, 'swap');

            renderBoard(message.data.room, playerContext.playerId);
            break;
        }
        case 'cards_swapped':
            pendingDrawnCard = null;
            holdingPlayerId = null;
            notify(message.data.message || 'Cards were swapped');
            recordAction(message.data.message || 'Cards were swapped', 'swap');
            renderBoard(message.data.room, playerContext.playerId);
            break;
        case 'card_drawn':
            pendingDrawnCard = message.data.card;
            latestRoomState = message.data.room;
            const drawSource = message.data.source === 'discard' ? 'discard pile' : 'deck';
            notify(`You drew ${formatCard(message.data.card)} from the ${drawSource}.`);
            recordAction(`You drew from the ${drawSource}.`, 'draw');
            renderBoard(message.data.room, playerContext.playerId);
            break;
        case 'ability_opportunity':
            pendingDrawnCard = null; // Clear drawn card state to hide draw panel
            pendingAbility = message.data.ability;
            notify(message.data.message);
            recordAction(message.data.message, 'alert');
            latestRoomState = message.data.room;
            startAbilitySelection(pendingAbility);
            renderBoard(message.data.room, playerContext.playerId);
            break;
        case 'card_being_looked_at':
            console.log('card_being_looked_at message received', message.data);
            const { player_id: looking_pid, target_player_id: t_pid, card_index: c_idx, duration: look_dur } = message.data;
            if (looking_pid === playerContext.playerId) break;

            // Store in state
            if (!activeLookIndicators[t_pid]) activeLookIndicators[t_pid] = {};
            activeLookIndicators[t_pid][c_idx] = true;

            // Apply immediately
            const lookedBtn = findCardElement(t_pid, c_idx);
            if (lookedBtn) {
                lookedBtn.classList.add('being-looked-at');
            } else {
                console.warn('card_being_looked_at: Button not found', t_pid, c_idx);
            }

            const pName = latestRoomState.players.find(p => p.player_id === looking_pid)?.username || 'Someone';
            const owner = t_pid === playerContext.playerId ? 'your' : `${getPlayerName(t_pid)}’s`;
            const peekCaption = `${pName} peeked at ${owner} card #${c_idx + 1}.`;
            notify(peekCaption, look_dur || 3000);
            recordAction(peekCaption);

            // Remove after duration
            setTimeout(() => {
                if (activeLookIndicators[t_pid]) {
                    delete activeLookIndicators[t_pid][c_idx];
                }
                const btn = findCardElement(t_pid, c_idx);
                if (btn) btn.classList.remove('being-looked-at');
            }, look_dur || 3000);
            break;
        case 'ability_resolution':
            console.log('ability_resolution received:', message.data);
            const { ability, card, card_index, target_player_id, duration, first, second } = message.data;
            const dur = duration || 3000;

            if (ability === 'peek_self' || ability === 'peek_other') {
                revealCardTemporarily(target_player_id, card_index, card, dur, 'private-peek');
                const targetName = latestRoomState?.players.find(p => p.player_id === target_player_id)?.username || 'Unknown';
                notify(`You peeked at ${targetName}'s card #${card_index + 1}: ${formatCard(card)}`, dur);
            } else if (ability === 'look_and_swap' && first && second) {
                pendingSwapDecision = true;
                // Add cards to activeLookIndicators with 'PERSIST' duration
                if (!activeLookIndicators[first.player_id]) activeLookIndicators[first.player_id] = {};
                activeLookIndicators[first.player_id][first.card_index] = 'PERSIST';

                if (!activeLookIndicators[second.player_id]) activeLookIndicators[second.player_id] = {};
                activeLookIndicators[second.player_id][second.card_index] = 'PERSIST';

                renderBoard(latestRoomState, playerContext.playerId);

                const p1 = latestRoomState.players.find(p => p.player_id === first.player_id);
                const p2 = latestRoomState.players.find(p => p.player_id === second.player_id);
                notify(`Review cards: ${formatCard(first.card)} (${p1.username}) and ${formatCard(second.card)} (${p2.username})`, dur);
            } else {
                notify(`Ability result: ${JSON.stringify(message.data)}`);
            }
            break;
        case 'player_joined':
            notify(`${message.data.username} joined the room`);
            if (message.data.room) {
                latestRoomState = message.data.room;
                renderBoard(message.data.room, playerContext.playerId);
            } else if (latestRoomState) {
                renderBoard(latestRoomState, playerContext.playerId);
            }
            break;
        case 'player_left':
            notify(message.data.username ? `${message.data.username} left the room` : `Player ${message.data.player_id} left the room`);
            if (message.data.room) {
                latestRoomState = message.data.room;
                renderBoard(message.data.room, playerContext.playerId);
            } else if (latestRoomState) {
                renderBoard(latestRoomState, playerContext.playerId);
            }
            break;
        case 'player_disconnected':
            // The player keeps their seat for a grace period server-side -
            // this is not the same as player_left, just a status change.
            notify(message.data.message || (message.data.username ? `${message.data.username} disconnected` : 'A player disconnected'));
            if (message.data.room) {
                latestRoomState = message.data.room;
                renderBoard(message.data.room, playerContext.playerId);
            }
            break;
        case 'player_reconnected':
            notify(message.data.message || (message.data.username ? `${message.data.username} reconnected` : 'A player reconnected'));
            if (message.data.room) {
                latestRoomState = message.data.room;
                renderBoard(message.data.room, playerContext.playerId);
            }
            break;
        case 'room_settings_updated':
            notify(message.data.message || 'Room settings updated');
            latestRoomState = message.data.room;
            renderBoard(message.data.room, playerContext.playerId);
            break;
        case 'left_room':
            notify(message.data.message || 'You left the room');
            resetToLobby();
            break;
        case 'server_closing':
            notify(message.data.message || 'This room was closed by the server.', 6000);
            resetToLobby();
            break;
        case 'error':
            if (message.message === 'Room not found' || message.message === 'Player not in room') {
                // The room is gone, or our reconnect grace period already
                // expired server-side - this session can't recover, so stop
                // here instead of looping reconnect attempts against a dead
                // room forever.
                notify(
                    message.message === 'Room not found'
                        ? 'That room no longer exists.'
                        : 'Your seat in that room is gone - it may have timed out while you were away.',
                    6000
                );
                resetToLobby();
                break;
            }
            // Any rejected action can leave the player mid-way through a
            // multi-step interaction (selecting ability targets, choosing a
            // replacement card, resolving a drawn card) with no way back
            // except a page reload - previously only one exact message
            // string ("No pending drawn card") recovered from this. Instead,
            // two-way sync every client-side "what am I doing right now"
            // flag against the last known server state on every error: some
            // actions optimistically clear client state before the server
            // confirms it, so a rejection must be able to restore an ability
            // panel that's still genuinely active server-side, not just tear
            // down UI that's already gone.
            if (latestRoomState) {
                const me = getCurrentPlayerState(latestRoomState);
                pendingDrawnCard = me?.pending_drawn_card || null;

                if (me?.pending_ability) {
                    pendingAbility = me.pending_ability;
                    pendingSwapDecision = me.pending_ability === 'swap_decision';
                    if (!pendingSwapDecision) {
                        selectingTargets = true;
                        selectedTargets = [];
                    }
                } else {
                    pendingAbility = null;
                    selectingTargets = false;
                    selectedTargets = [];
                    pendingSwapDecision = false;
                }

                eliminationTarget = me?.pending_replacement_target
                    ? { pid: me.pending_replacement_target.target_player_id, idx: me.pending_replacement_target.card_index, replacement: true }
                    : null;

                renderBoard(latestRoomState, playerContext.playerId);
            }
            notify(message.message || 'That move is not allowed.', 3500);
            break;
        default:
            console.warn('Unhandled message', message);
    }
    playTableMoves(moves);
}

/**
 * Send a typed gameplay message over the active WebSocket.
 */
function sendMessage(type, data = {}) {
    if (!socket || socket.readyState !== WebSocket.OPEN) {
        throw new Error('WebSocket is not connected');
    }
    socket.send(JSON.stringify({ type, data }));
}

function getCurrentPlayerState(room = latestRoomState) {
    if (!room || !playerContext.playerId) return null;
    return room.players.find(p => p.player_id === playerContext.playerId) || null;
}

function isMyTurn(room = latestRoomState) {
    return !!room &&
        room.status?.toLowerCase() === GAME_STATUS.PLAYING &&
        room.game_state?.current_turn === playerContext.playerId;
}

function hasPendingDraw(room = latestRoomState) {
    const me = getCurrentPlayerState(room);
    return !!pendingDrawnCard || !!me?.pending_drawn_card;
}

function hasBlockedTurnInteraction(room = latestRoomState) {
    const me = getCurrentPlayerState(room);
    return !!pendingAbility ||
        !!me?.pending_ability ||
        selectingTargets ||
        pendingSwapDecision ||
        !!eliminationTarget ||
        !!me?.pending_replacement_target;
}

function isTurnReady(room = latestRoomState) {
    const readyAt = parseServerTimestamp(room?.game_state?.turn_ready_at);
    return !Number.isFinite(readyAt) || readyAt <= Date.now();
}

function canDrawFromDeck(room = latestRoomState) {
    return isMyTurn(room) && isTurnReady(room) && !hasPendingDraw(room) && !hasBlockedTurnInteraction(room);
}

function canUseDiscardPile(room = latestRoomState) {
    if (!isMyTurn(room) || !isTurnReady(room) || hasBlockedTurnInteraction(room)) {
        return false;
    }

    const me = getCurrentPlayerState(room);
    if (hasPendingDraw(room)) {
        return me?.last_draw_source === 'deck';
    }

    return !!room?.game_state?.discard_pile?.length;
}

function drawCard() {
    sendMessage('draw_card');
}

function drawFromDiscard() {
    sendMessage('draw_from_discard');
}

/**
 * Resolve the currently pending draw by either swapping it into the hand or
 * discarding it back to the pile.
 */
function resolveDraw(action, cardIndex) {
    const payload = { action };
    if (action === 'swap' && cardIndex !== undefined) {
        payload.card_index = cardIndex;
    }
    sendMessage('resolve_draw', payload);
}

/**
 * Attempt to eliminate/sacrifice one of the current player's cards.
 */
function playCard(card, cardIndex) {
    const payload = { card };
    if (cardIndex !== undefined && cardIndex !== null) {
        payload.card_index = cardIndex;
    }
    sendMessage('play_card', payload);
}

/**
 * Start the two-click opponent elimination flow.
 *
 * First click selects the opponent's target card. The next click selects one of
 * the current player's cards to give as a replacement if the guess is correct.
 */
function startElimination(targetPlayerId, cardIndex) {
    if (eliminationTarget) return;
    sendMessage('eliminate_card', { target_player_id: targetPlayerId, card_index: cardIndex });
    notify(`Checking ${getPlayerName(targetPlayerId)}'s card #${cardIndex + 1}…`);
}

function completeElimination(replacementCardIndex) {
    if (!eliminationTarget) return;
    sendMessage('give_replacement', {
        replacement_card_index: replacementCardIndex
    });
}

function getPlayerName(playerId) {
    return latestRoomState?.players?.find(p => p.player_id === playerId)?.username || 'player';
}

function revealCardTemporarily(playerId, cardIndex, card, duration = 3000, cue = 'wrong-guess-reveal') {
    const reveal = { playerId, cardIndex, card, cue, expires: Date.now() + duration };
    privateReveal = reveal;
    renderBoard(latestRoomState, playerContext.playerId);
    setTimeout(() => {
        if (privateReveal !== reveal) return;
        privateReveal = null;
        renderBoard(latestRoomState, playerContext.playerId);
    }, duration);
}

function applyPrivateReveal(room) {
    if (!privateReveal) return;
    const { playerId, cardIndex, card, cue, expires } = privateReveal;
    const current = room.players.find(p => p.player_id === playerId)?.hand[cardIndex];
    if (!current || current.rank !== card.rank || current.suit !== card.suit || Date.now() >= expires) {
        privateReveal = null;
        return;
    }
    const button = findCardElement(playerId, cardIndex);
    if (button) {
        button.classList.remove('card-back');
        button.classList.add(cue);
        renderCardContent(button, card);
    }
}

function showCambioAnnouncement(message) {
    let banner = document.getElementById('cambio-announcement');
    if (!banner) {
        banner = document.createElement('div');
        banner.id = 'cambio-announcement';
        document.body.appendChild(banner);
    }
    banner.textContent = `CAMBIO! ${message || ''}`;
    banner.classList.remove('show');
    void banner.offsetWidth;
    banner.classList.add('show');
    setTimeout(() => banner.classList.remove('show'), 2200);
}

/**
 * Confirm and send a Cambio call for the current player.
 */
function callCambio() {
    if (confirm('Are you sure you want to Call Cambio? This will end your turn and trigger the final round.')) {
        sendMessage('call_cambio');
    }
}

function startGame() {
    sendMessage('start_game');
}

function playAgain() {
    sendMessage('play_again');
}

function resolveSwapDecision(doSwap) {
    sendMessage('resolve_swap_decision', { swap: doSwap });
    pendingSwapDecision = false;
    clearPersistentLookIndicators();
    renderBoard(latestRoomState, playerContext.playerId); // Re-render to hide cards
    const panel = document.getElementById('ability-panel');
    if (panel) panel.style.display = 'none';
}

function skipAbility() {
    if (pendingSwapDecision) {
        resolveSwapDecision(false);
        return;
    }

    sendMessage('skip_ability');
    pendingAbility = null;
    selectingTargets = false;
    selectedTargets = [];
    clearPersistentLookIndicators();
    const panel = document.getElementById('ability-panel');
    if (panel) panel.style.display = 'none';
}

function clearPersistentLookIndicators() {
    for (const pid in activeLookIndicators) {
        for (const idx in activeLookIndicators[pid]) {
            if (activeLookIndicators[pid][idx] === 'PERSIST') {
                delete activeLookIndicators[pid][idx];
            }
        }
        if (Object.keys(activeLookIndicators[pid]).length === 0) {
            delete activeLookIndicators[pid];
        }
    }
}

/**
 * Put the UI into target-selection mode for a discarded-card ability.
 */
function startAbilitySelection(ability) {
    selectingTargets = true;
    selectedTargets = [];
    const panel = document.getElementById('ability-panel');
    const nameDisplay = document.getElementById('ability-name-display');
    const desc = document.getElementById('ability-desc');
    const controls = document.getElementById('ability-controls');

    if (panel && nameDisplay && desc) {
        panel.style.display = 'block';
        const abilityNames = {
            peek_self: 'Peek at your card',
            peek_other: "Peek at an opponent's card",
            blind_swap: 'Blind swap between players',
            look_and_swap: 'Look, then optionally swap'
        };
        nameDisplay.innerText = abilityNames[ability] || ability;
        if (controls) controls.innerHTML = '';

        let instructions = "";
        if (ability === 'peek_self') instructions = "You discarded this ability card. Tap one of YOUR cards to peek at it.";
        else if (ability === 'peek_other') instructions = "You discarded this ability card. Tap one OPPONENT card to peek at it.";
        else if (ability === 'blind_swap') instructions = "You discarded this ability card. Choose one card from each of TWO DIFFERENT players to swap.";
        else if (ability === 'look_and_swap') instructions = "You discarded this ability card. Choose one card from each of TWO DIFFERENT players, look at both, then decide whether to swap.";

        desc.innerText = instructions;
    }
}

// Show which slots can be tapped at this step of a peek or two-player swap.
function markAbilityTarget(button, playerId, index) {
    const own = playerId === playerContext.playerId;
    const first = selectedTargets[0];
    const swap = pendingAbility === 'blind_swap' || pendingAbility === 'look_and_swap';
    const eligible = swap
        ? playerId !== latestRoomState.game_state.cambio_caller && first?.player_id !== playerId
        : (pendingAbility === 'peek_self' ? own : !own);
    button.disabled = !eligible;
    button.classList.toggle('selectable-slot', eligible);
    button.classList.toggle('chosen-slot', first?.player_id === playerId && first.card_index === index);
}

/**
 * Route a clicked card into the currently active ability-selection flow.
 */
function handleCardClick(playerId, cardIndex, isOwnCard) {
    if (!selectingTargets) return;

    // Add target
    selectedTargets.push({ player_id: playerId, card_index: cardIndex });
    renderBoard(latestRoomState, playerContext.playerId); // Update UI

    // Check if we have enough targets
    if (pendingAbility === 'peek_self') {
        if (!isOwnCard) {
            alert("Please select one of YOUR cards.");
            selectedTargets = [];
            return;
        }
        sendMessage('use_ability', { card_index: cardIndex });
        selectingTargets = false;
        pendingAbility = null; // Wait for result
    } else if (pendingAbility === 'peek_other') {
        if (isOwnCard) {
            alert("Please select an OPPONENT'S card.");
            selectedTargets = [];
            return;
        }
        sendMessage('use_ability', { target_player_id: playerId, card_index: cardIndex });
        selectingTargets = false;
        pendingAbility = null;
    } else if (pendingAbility === 'blind_swap') {
        if (selectedTargets.length === 1) {
            notify("Select a second card to swap with.");
        } else if (selectedTargets.length === 2) {
            const first = selectedTargets[0];
            const second = selectedTargets[1];
            if (first.player_id === second.player_id) {
                notify('Choose the second card from a different player.');
                selectedTargets = [first];
                renderBoard(latestRoomState, playerContext.playerId);
                return;
            }

            // Immunity Check: Cannot target a player who called Cambio
            if (latestRoomState.game_state.cambio_caller) {
                const caller = latestRoomState.game_state.cambio_caller;
                if (first.player_id === caller || second.player_id === caller) {
                    alert("One of the targets has called Cambio and is immune!");
                    selectedTargets = [];
                    return;
                }
            }

            sendMessage('use_ability', {
                source_player_id: first.player_id,
                source_card_index: first.card_index,
                target_player_id: second.player_id,
                target_card_index: second.card_index
            });
            selectingTargets = false;
            pendingAbility = null;
        }
    } else if (pendingAbility === 'look_and_swap') {
        if (selectedTargets.length < 2) {
            notify(`Selected ${selectedTargets.length}/2 cards.`);
        } else {
            if (selectedTargets[0].player_id === selectedTargets[1].player_id) {
                notify('Choose the second card from a different player.');
                selectedTargets = [selectedTargets[0]];
                renderBoard(latestRoomState, playerContext.playerId);
                return;
            }

            // Immunity Check: Cannot target a player who called Cambio
            if (latestRoomState.game_state.cambio_caller) {
                const caller = latestRoomState.game_state.cambio_caller;
                if (selectedTargets[0].player_id === caller || selectedTargets[1].player_id === caller) {
                    alert("One of the targets has called Cambio and is immune!");
                    selectedTargets = [];
                    return;
                }
            }

            // Just send the targets. The decision comes later.
            sendMessage('use_ability', {
                first_target: selectedTargets[0],
                second_target: selectedTargets[1]
            });
            selectingTargets = false;
            pendingAbility = null;
        }
    }
}

function getVisualOrder(totalCards) {
    // General N-card layout for 2 rows.
    // Top Row: Indices 0 to (N/2 - 1)
    // Bottom Row: Indices N/2 to N-1
    // CSS Grid (grid-auto-flow: column; rows: 2) fills: Col1(Row1, Row2), Col2(Row1, Row2)...
    // So DOM Order must be: Top[0], Bottom[0], Top[1], Bottom[1]...

    const indices = [];
    const half = Math.ceil(totalCards / 2);

    for (let i = 0; i < half; i++) {
        // Top card in column i
        if (i < totalCards) indices.push(i);
        // Bottom card in column i (index i + half)
        if (i + half < totalCards) indices.push(i + half);
    }

    // Sort logic check:
    // 4 cards (half=2): i=0 -> push(0), push(2). i=1 -> push(1), push(3). Result: [0, 2, 1, 3]. Correct.
    // 6 cards (half=3): i=0 -> push(0), push(3). i=1 -> push(1), push(4). i=2 -> push(2), push(5). Result: [0, 3, 1, 4, 2, 5]. Correct.

    return indices;
}

function getOpponentSeatClass(totalOpponents, opponentIndex) {
    const layouts = {
        1: ['seat-top-center'],
        2: ['seat-top-left', 'seat-top-right'],
        3: ['seat-top-left', 'seat-top-center', 'seat-top-right'],
        4: ['seat-top-left', 'seat-top-right', 'seat-left-middle', 'seat-right-middle'],
        5: ['seat-top-left', 'seat-top-center', 'seat-top-right', 'seat-left-middle', 'seat-right-middle']
    };

    const layout = layouts[totalOpponents];
    return layout ? layout[opponentIndex] || null : null;
}

function getTiebreakCardValue(card, numDecks = 1) {
    if (!card) return null;
    if (card.rank === 'Joker') return 0;
    if (card.rank === 'Ace') return 1;
    if (/^(?:[2-9]|10)$/.test(String(card.rank))) return Number(card.rank);
    if (card.rank === 'King' && ['Hearts', 'Diamonds'].includes(card.suit)) {
        return Number(numDecks) === 2 ? -1 : -2;
    }
    return 10;
}

function renderTiebreakPanel(room, yourPlayerId) {
    const panel = document.getElementById('tiebreak-panel');
    const results = document.getElementById('tiebreak-results');
    const status = document.getElementById('tiebreak-status');
    const drawButton = document.getElementById('tiebreak-draw-btn');
    if (!panel || !results || !status || !drawButton) return;

    const isTiebreak = room?.status?.toLowerCase() === GAME_STATUS.TIEBREAK;
    panel.style.display = isTiebreak ? 'block' : 'none';
    if (!isTiebreak) return;

    const participantIds = room.game_state?.tiebreak_player_ids || [];
    const draws = room.game_state?.tiebreak_draws || {};
    const round = room.game_state?.tiebreak_round || 1;
    const drawnCount = participantIds.filter(pid => draws[pid]).length;
    status.textContent = `Round ${round}: ${drawnCount}/${participantIds.length} cards revealed. Lowest value wins; equal lowest values draw again.`;
    results.innerHTML = '';

    participantIds.forEach(pid => {
        const player = room.players.find(candidate => candidate.player_id === pid);
        if (!player) return;

        const playerResult = document.createElement('div');
        playerResult.className = 'tiebreak-player-result';

        const name = document.createElement('strong');
        name.textContent = player.username + (pid === yourPlayerId ? ' (You)' : '');
        playerResult.appendChild(name);

        const card = draws[pid];
        const cardElement = document.createElement('div');
        cardElement.className = 'game-card pile-card tiebreak-card';
        if (card) {
            renderCardContent(cardElement, card);
            cardElement.title = formatCard(card);
        } else {
            cardElement.classList.add('card-back');
            cardElement.textContent = '🂠';
            cardElement.title = `${player.username} has not drawn yet`;
        }
        playerResult.appendChild(cardElement);

        const value = document.createElement('span');
        value.className = 'tiebreak-card-value';
        value.textContent = card
            ? `${formatCard(card)} · value ${getTiebreakCardValue(card, room.num_decks)}`
            : 'Waiting to draw…';
        playerResult.appendChild(value);
        results.appendChild(playerResult);
    });

    const isParticipant = participantIds.includes(yourPlayerId);
    const alreadyDrew = !!draws[yourPlayerId];
    drawButton.style.display = isParticipant ? 'inline-block' : 'none';
    drawButton.disabled = alreadyDrew;
    drawButton.textContent = alreadyDrew
        ? 'Card revealed — waiting for the other draw'
        : 'Draw and Reveal My Card';
}

function drawTiebreakCard() {
    sendMessage('tiebreak_draw');
}

/**
 * Render the full lobby/game board from the latest server room snapshot.
 *
 * This is the main view function. It intentionally derives as much as possible
 * from server state so reconnects, broadcasts, and animations converge on the
 * same authoritative room model.
 */
function renderBoard(room, yourPlayerId) {
    if (!room) {
        return;
    }
    latestRoomState = room;
    const lobby = document.getElementById('lobby');
    const board = document.getElementById('game-board');
    const title = document.querySelector('h1');
    if (lobby && board) {
        lobby.style.display = 'none';
        board.style.display = 'block';
        if (title) title.style.display = 'none';
        document.body.classList.add('in-game');
        board.classList.toggle('table-live', [GAME_STATUS.PLAYING, GAME_STATUS.GRACE_PERIOD].includes(room.status));
    }

    // Update room ID display
    const roomIdDisplay = document.getElementById('room-id-display');
    if (roomIdDisplay && room.room_id) {
        roomIdDisplay.innerText = String(room.room_id).toUpperCase();
    }

    // Update player list
    const playerListContainer = document.getElementById('player-list');
    if (playerListContainer) {
        playerListContainer.innerHTML = '';
        const listTitle = document.createElement('h3');
        listTitle.innerText = `Players (${room.players.length}/${room.max_players})`;
        playerListContainer.appendChild(listTitle);
        const list = document.createElement('ul');
        list.style.listStyle = 'none';
        list.style.padding = '0';
        room.players.forEach(player => {
            const item = document.createElement('li');
            item.style.padding = '8px';
            item.style.margin = '5px 0';
            item.style.backgroundColor = player.player_id === yourPlayerId ? '#e3f2fd' : '#f5f5f5';
            item.style.borderRadius = '4px';
            item.textContent = player.username + (player.player_id === yourPlayerId ? ' (You)' : '') + (player.is_bot ? ' (Bot)' : '');
            const statusDot = document.createElement('span');
            if (player.is_connected) {
                statusDot.style.color = 'green';
                statusDot.textContent = ' ●';
            } else {
                // Still seated (not removed) - just dropped, and has a
                // reconnect grace period server-side before losing the seat.
                statusDot.style.color = '#e6a100';
                statusDot.textContent = ' ● reconnecting…';
            }
            item.appendChild(statusDot);
            list.appendChild(item);
        });
        playerListContainer.appendChild(list);
    }
    renderActionFeed();
    renderRoomSettings(room);

    // Show/hide Start Game button based on game status
    const startGameBtn = document.getElementById('start-game-btn');
    if (startGameBtn) {
        const isWaiting = room.status?.toLowerCase() === GAME_STATUS.WAITING;
        const isFinished = room.status?.toLowerCase() === GAME_STATUS.FINISHED;

        if (isWaiting) {
            if (room.players.length >= room.min_players) {
                startGameBtn.style.display = 'block';
                startGameBtn.disabled = false;
                startGameBtn.title = 'Click to start the game';
                startGameBtn.innerText = 'Start Game';
                startGameBtn.onclick = startGame;
            } else {
                startGameBtn.style.display = 'block';
                startGameBtn.disabled = true;
                startGameBtn.title = `Need at least ${room.min_players} players to start (currently ${room.players.length})`;
                startGameBtn.innerText = 'Start Game';
                startGameBtn.onclick = null;
            }
        } else if (isFinished) {
            startGameBtn.style.display = 'block';
            startGameBtn.disabled = false;
            startGameBtn.innerText = 'Play Again';
            startGameBtn.onclick = playAgain;
            startGameBtn.title = 'Click to return to lobby and play again';
        } else {
            startGameBtn.style.display = 'none';
        }
    }

    const turnIndicator = document.getElementById('turn-indicator');
    if (turnIndicator) {
        clearTurnTimerDisplay();
        const isWaiting = room.status?.toLowerCase() === GAME_STATUS.WAITING;
        const isViewingPhase = room.game_state?.viewing_phase;
        if (isWaiting) {
            turnIndicator.innerText = `Waiting for players to join... (${room.players.length}/${room.max_players})`;
        } else if (room.status?.toLowerCase() === GAME_STATUS.TIEBREAK) {
            turnIndicator.style.backgroundColor = '#7E22CE';
            turnIndicator.innerText = `Final Tie-Break · Draw Round ${room.game_state?.tiebreak_round || 1}`;
        } else if (isViewingPhase) {
            turnIndicator.innerText = 'Memorize your bottom 2 cards! (5 seconds)';
            turnIndicator.style.backgroundColor = '#FF9800';
        } else if (room.status?.toLowerCase() === GAME_STATUS.GRACE_PERIOD) {
            turnIndicator.style.backgroundColor = '#9C27B0';
            turnIndicator.innerHTML = 'Grace Period! Eliminate matching cards (<span id="grace-countdown">10</span>s) <br>';

            const tallyBtn = document.createElement('button');
            tallyBtn.id = 'tally-scores-btn';
            tallyBtn.innerText = 'Tally Scores & End Game';
            tallyBtn.onclick = tallyScores;
            tallyBtn.style.backgroundColor = '#E91E63';
            tallyBtn.style.color = 'white';
            tallyBtn.style.border = 'none';
            tallyBtn.style.padding = '8px 16px';
            tallyBtn.style.borderRadius = '20px';
            tallyBtn.style.fontWeight = 'bold';
            tallyBtn.style.marginTop = '10px';
            tallyBtn.style.cursor = 'pointer';
            turnIndicator.appendChild(tallyBtn);
        } else {
            turnIndicator.style.backgroundColor = '#2196F3';
            const currentPlayer = room.players.find((p) => p.player_id === room.game_state.current_turn);
            if (currentPlayer) {
                if (currentPlayer.player_id === yourPlayerId) {
                    turnIndicator.innerText = hasPendingDraw(room) || hasBlockedTurnInteraction(room)
                        ? 'Your turn' : 'Your turn · Draw a card';
                } else {
                    turnIndicator.innerText = `${currentPlayer.username}’s turn`;
                }
                startTurnTimerDisplay(room, turnIndicator);
                startTurnGraceDisplay(room, turnIndicator);
            } else {
                turnIndicator.innerText = 'Waiting for players...';
            }
        }
    }

    // Only show game elements when game is playing (or in viewing phase for cards)
    const discardPileContainer = document.getElementById('discard-pile');
    const deckPileContainer = document.getElementById('deck-pile');
    const cambioContainer = document.getElementById('cambio-container');
    const myHandContainer = document.getElementById('my-hand');
    const opponentsHandsContainer = document.getElementById('opponents-hands');
    const actionButtons = document.querySelector('.action-buttons');
    const isTiebreak = room.status?.toLowerCase() === GAME_STATUS.TIEBREAK;
    const isPlaying = room.status?.toLowerCase() === GAME_STATUS.PLAYING || room.status?.toLowerCase() === GAME_STATUS.GRACE_PERIOD;
    const isViewingPhase = room.game_state?.viewing_phase;
    renderTiebreakPanel(room, yourPlayerId);

    // Hide countdown when not in viewing phase
    const countdownEl = document.getElementById('viewing-countdown');
    if (countdownEl && !isViewingPhase) countdownEl.style.display = 'none';

    if (isTiebreak) {
        if (discardPileContainer) discardPileContainer.style.display = 'none';
        if (deckPileContainer) deckPileContainer.style.display = 'none';
        if (cambioContainer) cambioContainer.style.display = 'none';
        if (myHandContainer) myHandContainer.style.display = 'none';
        if (opponentsHandsContainer) opponentsHandsContainer.style.display = 'none';
        if (actionButtons) actionButtons.style.display = 'none';
        return;
    }

    if (isPlaying) {
        if (discardPileContainer) discardPileContainer.style.display = isViewingPhase ? 'none' : 'block';
        if (deckPileContainer) deckPileContainer.style.display = isViewingPhase ? 'none' : 'block';
        if (cambioContainer) cambioContainer.style.display = isViewingPhase ? 'none' : 'block';
        if (myHandContainer) {
            myHandContainer.style.display = 'block';
            myHandContainer.classList.toggle('active-seat', room.status === GAME_STATUS.PLAYING && !isViewingPhase && room.game_state.current_turn === yourPlayerId);
        }
        if (opponentsHandsContainer) opponentsHandsContainer.style.display = isViewingPhase ? 'none' : 'block';
        if (actionButtons) actionButtons.style.display = isViewingPhase ? 'none' : 'flex';

        // Draw choice panel - show when we have a pending drawn card
        const drawChoicePanel = document.getElementById('draw-choice-panel');
        const drawnCardDisplay = document.getElementById('drawn-card-display');
        const drawSourceNote = document.getElementById('draw-source-note');
        const discardDrawnBtn = document.getElementById('discard-drawn-btn');
        const drawCardBtn = document.getElementById('draw-card-btn');
        if (drawChoicePanel && drawnCardDisplay) {
            if (pendingDrawnCard) {
                drawChoicePanel.hidden = false;
                drawnCardDisplay.innerHTML = '';
                const drawnPreview = document.createElement('div');
                drawnPreview.className = 'game-card drawn-card-preview';
                drawnPreview.title = formatCard(pendingDrawnCard);
                renderCardContent(drawnPreview, pendingDrawnCard);
                drawnCardDisplay.appendChild(drawnPreview);

                // If drawn from discard pile, you cannot discard it again
                if (discardDrawnBtn) {
                    // Check if last draw source was discard
                    const me = room.players.find(p => p.player_id === yourPlayerId);
                    if (me && me.last_draw_source === 'discard') {
                        discardDrawnBtn.style.display = 'none';
                        if (drawSourceNote) {
                            drawSourceNote.innerText = 'Tap a card in your hand to swap.';
                        }
                    } else {
                        discardDrawnBtn.style.display = 'inline-block';
                        if (drawSourceNote) drawSourceNote.innerText = 'Tap a hand card to swap, or discard your draw.';
                    }
                }

                if (drawCardBtn) drawCardBtn.disabled = true;
                const drawDiscardBtn = document.getElementById('draw-discard-btn');
                if (drawDiscardBtn) drawDiscardBtn.disabled = true;
            } else {
                drawChoicePanel.hidden = true;
                if (drawCardBtn) drawCardBtn.disabled = false;
                const drawDiscardBtn = document.getElementById('draw-discard-btn');
                if (drawDiscardBtn) drawDiscardBtn.disabled = false;
            }
        }

        // Ability panel visibility
        const abilityPanel = document.getElementById('ability-panel');
        if (abilityPanel) {
            const skipAbilityBtn = document.getElementById('skip-ability-btn');
            if (pendingSwapDecision) {
                abilityPanel.style.display = 'block';
                const nameDisplay = document.getElementById('ability-name-display');
                const desc = document.getElementById('ability-desc');
                const controls = document.getElementById('ability-controls');

                if (nameDisplay) nameDisplay.innerText = "Swap Decision";
                if (desc) desc.innerText = "Do you want to swap the cards you just saw?";
                if (controls) {
                    controls.innerHTML = '';
                    const swapBtn = document.createElement('button');
                    swapBtn.textContent = 'Swap';
                    swapBtn.style.backgroundColor = '#4CAF50';
                    swapBtn.style.marginRight = '10px';
                    swapBtn.addEventListener('click', () => resolveSwapDecision(true));

                    const keepBtn = document.createElement('button');
                    keepBtn.textContent = 'Keep';
                    keepBtn.style.backgroundColor = '#f44336';
                    keepBtn.addEventListener('click', () => resolveSwapDecision(false));

                    controls.appendChild(swapBtn);
                    controls.appendChild(keepBtn);
                }
                if (skipAbilityBtn) skipAbilityBtn.style.display = 'none';
            } else {
                abilityPanel.style.display = pendingAbility ? 'block' : 'none';
                if (skipAbilityBtn) skipAbilityBtn.style.display = '';
                // Clear controls if not decision
                const controls = document.getElementById('ability-controls');
                if (controls && !pendingAbility) controls.innerHTML = '';
            }
        }

        const callCambioBtn = document.getElementById('call-cambio-btn');
        if (callCambioBtn) {
            // Can only call if:
            // 1. It is my turn
            // 2. I haven't drawn a card yet (pendingDrawnCard is null)
            // 3. I don't have a pending ability
            // 4. Cambio hasn't been called yet
            const isMyTurn = room.game_state.current_turn === yourPlayerId;
            const canCall = isMyTurn && !pendingDrawnCard && !pendingAbility && !room.game_state.cambio_called;

            callCambioBtn.disabled = !canCall;
            if (room.game_state.cambio_called) {
                callCambioBtn.title = "Cambio has already been called";
            } else if (!isMyTurn) {
                callCambioBtn.title = "Wait for your turn";
            } else if (pendingDrawnCard || pendingAbility) {
                callCambioBtn.title = "Cannot call Cambio after drawing or during ability";
            } else {
                callCambioBtn.title = "Call Cambio to end your turn and start final round";
            }
        }

        if (deckPileContainer) {
            const canDrawDeck = canDrawFromDeck(room);
            deckPileContainer.style.opacity = canDrawDeck ? '1' : '0.65';
            deckPileContainer.style.cursor = canDrawDeck ? 'pointer' : 'not-allowed';
            deckPileContainer.title = canDrawDeck ? 'Draw from deck' : 'Finish your current action before drawing from the deck';
        }

        if (discardPileContainer) {
            const canUseDiscard = canUseDiscardPile(room);
            const me = getCurrentPlayerState(room);
            discardPileContainer.style.opacity = canUseDiscard ? '1' : '0.65';
            discardPileContainer.style.cursor = canUseDiscard ? 'pointer' : 'not-allowed';
            if (hasBlockedTurnInteraction(room)) {
                discardPileContainer.title = 'Finish your current ability or action first';
            } else if (hasPendingDraw(room) && me?.last_draw_source !== 'deck') {
                discardPileContainer.title = 'You must swap after drawing from the discard pile';
            } else if (!isMyTurn(room)) {
                discardPileContainer.title = 'Wait for your turn';
            } else {
                discardPileContainer.title = hasPendingDraw(room) ? 'Discard your drawn card' : 'Draw from discard pile';
            }
        }

        const topCardContainer = document.getElementById('top-card');
        if (topCardContainer) {
            topCardContainer.innerHTML = '';
            const topCard = room.game_state.discard_pile.slice(-1)[0];
            if (topCard) {
                const cardDiv = document.createElement('div');
                cardDiv.className = 'game-card pile-card';

                renderCardContent(cardDiv, topCard);
                topCardContainer.appendChild(cardDiv);

                // Remove default padding/border of container if card is present
                topCardContainer.style.padding = "0";
                topCardContainer.style.border = "none";
                topCardContainer.style.background = "transparent";
            } else {
                topCardContainer.innerText = 'Empty Pile';
                topCardContainer.style.padding = "20px";
                topCardContainer.style.border = "2px solid #333";
                topCardContainer.style.backgroundColor = "white";
            }
        }

        const cardContainer = document.getElementById('card-container');
        if (cardContainer) {
            cardContainer.innerHTML = '';
            cardContainer.className = ''; // reset
            const me = room.players.find((p) => p.player_id === yourPlayerId);

            // Check for viewing phase - show bottom 2 cards for 5 seconds
            if (isViewingPhase && !document.getElementById('viewing-timer-active')) {
                // Mark timer as active to prevent duplicates
                const marker = document.createElement('div');
                marker.id = 'viewing-timer-active';
                document.body.appendChild(marker);

                // Countdown display
                const countdownEl = document.getElementById('viewing-countdown');
                if (countdownEl) {
                    let secs = 5;
                    countdownEl.textContent = secs;
                    countdownEl.style.display = 'block';
                    const countInterval = setInterval(() => {
                        secs--;
                        countdownEl.textContent = secs;
                        if (secs <= 0) clearInterval(countInterval);
                    }, 1000);
                }

                setTimeout(() => {
                    try { sendMessage('end_viewing'); } catch (e) { /* ws may be closed */ }
                    if (marker.parentNode) marker.parentNode.removeChild(marker);
                    const ce = document.getElementById('viewing-countdown');
                    if (ce) ce.style.display = 'none';
                }, 5000);
            }

            if (me) {
                const isAwaitingDrawChoice = !!pendingDrawnCard;

                // Insert cards in index order 0,1,2,3...
                // We enforce visual layout: Column 1 has Index 0 (Top), Index 1 (Bottom)
                // Column 2 has Index 2 (Top), Index 3 (Bottom), etc.
                me.hand.forEach((card, index) => {
                    const btn = document.createElement('button');
                    btn.setAttribute('data-index', index);
                    btn.setAttribute('data-card-number', index + 1);

                    // Explicitly set grid position to prevent reflow issues
                    const col = Math.floor(index / 2) + 1;
                    const row = (index % 2) + 1;
                    btn.style.gridColumn = col;
                    btn.style.gridRow = row;

                    if (!card) {
                        // Empty slot (hole)
                        btn.innerText = "";
                        btn.disabled = true;
                        btn.style.border = "1px dashed #ccc";
                        btn.style.background = "transparent";
                        btn.style.cursor = "default";
                    } else {
                        // Bottom row = odd indices (1, 3, 5...) in column-flow layout
                        const isBottomCard = (index % 2) === 1;
                        const isVisible = (isViewingPhase && isBottomCard) || (activeLookIndicators[yourPlayerId] && activeLookIndicators[yourPlayerId][index] === "PERSIST");

                        // Clear old classes
                        btn.classList.remove('card-back', 'card-red', 'card-black', 'card-special-king');

                        if (isVisible) {
                            renderCardContent(btn, card);
                        } else {
                            btn.innerHTML = ''; // Clear structure
                            btn.classList.add('card-back');
                            btn.setAttribute('aria-label', `Your face-down card #${index + 1}`);
                            btn.title = isViewingPhase ? (isBottomCard ? 'Memorize this card!' : 'Face down') : (isAwaitingDrawChoice ? `Click to swap with drawn card` : `Card #${index + 1}`);
                        }
                    }

                    if (card && !isViewingPhase && !pendingSwapDecision) {
                        // Priority 1: Selecting targets (Abilities)
                        if (selectingTargets) {
                            btn.addEventListener('click', (e) => {
                                e.stopPropagation(); // Stop bubbling
                                handleCardClick(yourPlayerId, index, true);
                            });
                            markAbilityTarget(btn, yourPlayerId, index);
                        }
                        // Priority 2: Swapping drawn card (Draw phase)
                        else if (isAwaitingDrawChoice) {
                            btn.classList.add('selectable-slot');
                            btn.addEventListener('click', () => resolveDraw('swap', index));
                        }
                        // Priority 3: Selecting replacement card for elimination
                        else if (eliminationTarget) {
                            btn.addEventListener('click', () => completeElimination(index));
                            btn.style.borderColor = "#ff9800"; // Orange highlight
                            btn.style.cursor = "pointer";
                            btn.innerText = "Give";
                            btn.title = "Give this card to replace the eliminated one";
                        }
                        // Priority 4: Default play/eliminate (Normal phase)
                        else {
                            btn.addEventListener('click', () => playCard(card, index));
                        }
                    } else {
                        // A stray click here must not fall through to the
                        // default play/eliminate handler while the player is
                        // still looking at their "Swap or Keep" decision -
                        // that used to fire a real elimination attempt.
                        btn.style.cursor = 'default';
                        btn.disabled = true;
                    }
                    cardContainer.appendChild(btn);
                });
            }
        }

        // Opponents' hands - face down, clickable to eliminate when it's your turn
        const opponentsContainer = document.getElementById('opponents-container');
        if (opponentsContainer && !isViewingPhase) {
            opponentsContainer.innerHTML = '';
            const mySeat = room.players.findIndex(player => player.player_id === yourPlayerId);
            const opponents = mySeat < 0 ? room.players : [...room.players.slice(mySeat + 1), ...room.players.slice(0, mySeat)];
            opponentsContainer.dataset.layout = opponents.length <= 5 ? 'table' : 'grid';
            opponentsContainer.classList.toggle('shared-row', opponents.length > 1);
            const mustResolveDraw = !!pendingDrawnCard;
            opponents.forEach((player, opponentIndex) => {
                const section = document.createElement('div');
                section.className = 'opponent-hand';
                section.dataset.playerId = player.player_id;
                section.classList.toggle('active-seat', room.status === GAME_STATUS.PLAYING && room.game_state.current_turn === player.player_id);
                const seatClass = getOpponentSeatClass(opponents.length, opponentIndex);
                if (seatClass) {
                    section.classList.add(seatClass);
                }
                const nameEl = document.createElement('div');
                nameEl.className = 'opponent-name';
                nameEl.innerText = player.username + (player.is_connected ? ' ●' : ' ● reconnecting…');
                if (holdingPlayerId === player.player_id) {
                    const held = document.createElement('span');
                    held.className = 'held-card';
                    held.setAttribute('aria-label', 'Holding a drawn card');
                    nameEl.appendChild(held);
                }
                section.appendChild(nameEl);
                const cardsDiv = document.createElement('div');
                cardsDiv.className = 'opponent-cards';
                section.style.setProperty('--card-columns', Math.max(1, Math.ceil(player.hand.length / 2)));

                // Insert in index order - enforce column-major layout
                player.hand.forEach((_, index) => {
                    const card = player.hand[index];
                    const btn = document.createElement('button');
                    btn.setAttribute('data-index', index);
                    btn.setAttribute('data-card-number', index + 1);

                    // Explicitly set grid position to prevent reflow issues
                    const col = Math.floor(index / 2) + 1;
                    const row = (index % 2) + 1;
                    btn.style.gridColumn = col;
                    btn.style.gridRow = row;

                    if (!card) {
                        // Empty slot
                        btn.innerText = "";
                        btn.disabled = true;
                        btn.style.border = "1px dashed #ccc";
                        btn.style.background = "transparent";
                        btn.style.cursor = "default";
                    } else {
                        const isRevealed = (activeLookIndicators[player.player_id] && activeLookIndicators[player.player_id][index] === "PERSIST");
                        if (isRevealed) {
                            renderCardContent(btn, card);
                            btn.style.backgroundColor = "white";
                            btn.classList.remove('card-back');
                        } else {
                            btn.innerText = '🂠';
                            btn.classList.add('card-back');
                            btn.setAttribute('aria-label', `${player.username}’s face-down card #${index + 1}`);
                        }
                        btn.title = !mustResolveDraw ? `Try to eliminate ${player.username}'s card #${index + 1} (must match discard)` : (mustResolveDraw ? 'Resolve your drawn card first' : 'Face down');
                    }

                    // Priority 1: Selecting targets (Abilities)
                    if (card && selectingTargets && !pendingSwapDecision) {
                        btn.addEventListener('click', (e) => {
                            e.stopPropagation(); // Stop bubbling
                            handleCardClick(player.player_id, index, false);
                        });
                        markAbilityTarget(btn, player.player_id, index);
                    }
                    // Priority 2: Elimination (Normal phase, if no draw pending)
                    else if (!mustResolveDraw && !pendingSwapDecision) {
                        if (eliminationTarget && eliminationTarget.pid === player.player_id && eliminationTarget.idx === index) {
                            // Already selected as target
                            btn.style.borderColor = "#ff9800";
                            btn.style.borderWidth = "4px";
                        }
                        btn.addEventListener('click', () => startElimination(player.player_id, index));
                    } else {
                        // A stray click must not reach startElimination while
                        // the player is still looking at their own "Swap or
                        // Keep" decision panel.
                        btn.disabled = true;
                    }
                    cardsDiv.appendChild(btn);
                });
                section.appendChild(cardsDiv);
                opponentsContainer.appendChild(section);
            });
        } else if (opponentsContainer && isViewingPhase) {
            opponentsContainer.innerHTML = '';
        }
    } else {
        if (discardPileContainer) discardPileContainer.style.display = 'none';
        if (deckPileContainer) deckPileContainer.style.display = 'none';
        if (cambioContainer) cambioContainer.style.display = 'none';
        if (myHandContainer) myHandContainer.style.display = 'none';
        if (opponentsHandsContainer) opponentsHandsContainer.style.display = 'none';
    }
    // Deck/Discard Handlers
    const deckPile = document.getElementById('deck-pile');
    if (deckPile) {
        deckPile.onclick = () => {
            if (!canDrawFromDeck()) {
                if (hasBlockedTurnInteraction()) {
                    notify('Finish your current ability or action first.');
                } else if (hasPendingDraw()) {
                    notify('Resolve your drawn card first.');
                } else {
                    notify('Wait for your turn to draw.');
                }
                return;
            }
            drawCard();
        };
    }
    const discardPile = document.getElementById('discard-pile');
    if (discardPile) {
        discardPile.onclick = () => {
            if (!canUseDiscardPile()) {
                const me = getCurrentPlayerState();
                if (hasBlockedTurnInteraction()) {
                    notify('Finish your current ability or action first.');
                } else if (hasPendingDraw() && me?.last_draw_source === 'discard') {
                    alert("You must swap when drawing from discard pile");
                } else if (hasPendingDraw()) {
                    notify('Resolve your drawn card first.');
                } else {
                    notify('Wait for your turn to use the discard pile.');
                }
                return;
            }

            if (latestRoomState) {
                const me = getCurrentPlayerState(latestRoomState);
                if (me && me.pending_drawn_card) {
                    resolveDraw('discard');
                    return;
                }
            }

            drawFromDiscard();
        };
    }

    applyIndicators();
    if (isPlaying) applyPrivateReveal(room);
}

function startTurnGraceDisplay(room, container) {
    if (turnGraceInterval !== null) clearInterval(turnGraceInterval);
    const readyAt = parseServerTimestamp(room?.game_state?.turn_ready_at);
    if (!Number.isFinite(readyAt) || readyAt <= Date.now()) return;
    const line = document.createElement('div');
    line.className = 'turn-grace-line';
    container.appendChild(line);
    const update = () => {
        const remaining = Math.max(0, readyAt - Date.now());
        if (!remaining) {
            clearInterval(turnGraceInterval);
            turnGraceInterval = null;
            if (latestRoomState) renderBoard(latestRoomState, playerContext.playerId);
            return;
        }
        line.textContent = `Get ready… ${(remaining / 1000).toFixed(1)}s`;
    };
    update();
    turnGraceInterval = setInterval(update, 100);
}

/**
 * Stop the local turn countdown interval, if one is active.
 */
function clearTurnTimerDisplay() {
    if (turnTimerInterval !== null) {
        clearInterval(turnTimerInterval);
        turnTimerInterval = null;
    }
}

/**
 * Render and update the optional turn countdown inside the turn indicator.
 */
function startTurnTimerDisplay(room, container) {
    if (!room?.turn_timer_enabled || !room?.game_state?.turn_started_at || room.status?.toLowerCase() !== GAME_STATUS.PLAYING) {
        return;
    }

    const line = document.createElement('div');
    line.className = 'turn-timer-line';
    line.innerHTML = 'Timer: <span id="turn-countdown">60</span>s';
    container.appendChild(line);

    const countdown = line.querySelector('#turn-countdown');
    const startedAt = parseServerTimestamp(room.game_state.turn_started_at);
    if (!Number.isFinite(startedAt)) {
        return;
    }
    const seconds = Number(room.turn_timer_seconds || 60);

    const update = () => {
        const elapsed = Math.floor((Date.now() - startedAt) / 1000);
        const remaining = Math.min(seconds, Math.max(0, seconds - elapsed));
        if (countdown) countdown.textContent = String(remaining);
    };

    update();
    turnTimerInterval = setInterval(update, 1000);
}

function formatCard(card) {
    return `${card.rank} of ${card.suit}`;
}

function getCardColor(card) {
    if (['Hearts', 'Diamonds'].includes(card.suit)) return 'red';
    if (['Clubs', 'Spades'].includes(card.suit)) return 'black';
    return 'black';
}

function getSuitSymbol(suit) {
    switch (suit) {
        case 'Hearts': return '♥';
        case 'Diamonds': return '♦';
        case 'Clubs': return '♣';
        case 'Spades': return '♠';
        case 'Joker': return '🃏';
        default: return '?';
    }
}

function getShareCardRank(card) {
    if (!card) return 'X';
    if (card.rank === 'Ace') return 'A';
    if (card.rank === 'Jack') return 'J';
    if (card.rank === 'Queen') return 'Q';
    if (card.rank === 'King') return 'K';
    if (card.rank === 'Joker') return 'Joker';
    return String(card.rank);
}

function getShareCardMarker(card) {
    if (!card) return '✖';
    if (card.suit === 'Joker' || card.rank === 'Joker') return '🃏';
    return getCardColor(card) === 'red' ? '🔴' : '⚫';
}

function formatCardForShare(card) {
    if (!card) return '✖';
    return `${getShareCardMarker(card)}${getShareCardRank(card)}`;
}

function formatHandForShare(player) {
    if (!player?.hand?.length) return 'No cards';
    return player.hand.map(formatCardForShare).join(' ');
}

function countRemainingCards(player) {
    return player?.hand?.filter(Boolean).length || 0;
}

function comparePlayersForStandings(room) {
    const cambioCaller = room?.game_state?.cambio_caller;
    return (a, b) => {
        const scoreDiff = Number(a.score || 0) - Number(b.score || 0);
        if (scoreDiff !== 0) return scoreDiff;

        const cardDiff = countRemainingCards(a) - countRemainingCards(b);
        if (cardDiff !== 0) return cardDiff;

        if (a.player_id === cambioCaller && b.player_id !== cambioCaller) return -1;
        if (b.player_id === cambioCaller && a.player_id !== cambioCaller) return 1;

        if (a.player_id === room?.last_winner_id && b.player_id !== room?.last_winner_id) return -1;
        if (b.player_id === room?.last_winner_id && a.player_id !== room?.last_winner_id) return 1;

        return String(a.username || '').localeCompare(String(b.username || ''));
    };
}

function getOrdinal(position) {
    const mod100 = position % 100;
    if (mod100 >= 11 && mod100 <= 13) return `${position}th`;
    switch (position % 10) {
        case 1: return `${position}st`;
        case 2: return `${position}nd`;
        case 3: return `${position}rd`;
        default: return `${position}th`;
    }
}

function buildResultShareText(room) {
    if (!room?.players?.length) return '';

    const sortedPlayers = [...room.players].sort(comparePlayersForStandings(room));
    const winner = sortedPlayers[0];
    const lines = sortedPlayers.map((player, index) => {
        const position = getOrdinal(index + 1);
        const hand = formatHandForShare(player);
        const cards = countRemainingCards(player);
        return `${position} - ${player.username}: ${player.score} pts, ${cards} card${cards === 1 ? '' : 's'} | ${hand}`;
    });

    return [
        `Cambio results${winner ? ` - ${winner.username} won!` : ''}`,
        'Legend: 🔴 red card, ⚫ black card, 🃏 Joker, ✖ eliminated',
        ...lines
    ].join('\n');
}

/**
 * Render a visible card face into an existing card element.
 */
function renderCardContent(element, card) {
    element.innerHTML = '';
    element.setAttribute('aria-label', formatCard(card));

    // Add color classes
    const color = getCardColor(card);
    element.classList.add(color === 'red' ? 'card-red' : 'card-black');

    // Check for Red King special highlight
    if (card.rank === 'King' && color === 'red') {
        element.classList.add('card-special-king');
    }

    const symbol = getSuitSymbol(card.suit);
    // Short rank: 10 stays 10. Others take first char (A, K, Q, J). Joker -> JK.
    let rankShort = card.rank;
    if (card.rank === 'Joker') rankShort = 'JK';
    else if (card.rank !== '10') rankShort = card.rank[0];

    // Top Corner
    const topDiv = document.createElement('div');
    topDiv.className = 'card-corner-top';
    const topRank = document.createElement('span');
    topRank.textContent = rankShort;
    const topSymbol = document.createElement('span');
    topSymbol.textContent = symbol;
    topDiv.appendChild(topRank);
    topDiv.appendChild(topSymbol);
    element.appendChild(topDiv);

    // Center
    const centerDiv = document.createElement('div');
    centerDiv.className = 'card-center';
    centerDiv.textContent = symbol;
    element.appendChild(centerDiv);

    // Bottom Corner
    const bottomDiv = document.createElement('div');
    bottomDiv.className = 'card-corner-bottom';
    const bottomRank = document.createElement('span');
    bottomRank.textContent = rankShort;
    const bottomSymbol = document.createElement('span');
    bottomSymbol.textContent = symbol;
    bottomDiv.appendChild(bottomRank);
    bottomDiv.appendChild(bottomSymbol);
    element.appendChild(bottomDiv);
}

/**
 * Add a human-readable event to the local recent-actions feed.
 */
function recordAction(text, type = 'info') {
    if (!text) return;
    document.getElementById('last-table-action').textContent = text;
    actionHistory.unshift({
        text,
        type,
        at: new Date()
    });
    if (actionHistory.length > 8) actionHistory.pop();
    renderActionFeed();
}

function renderActionFeed() {
    const feed = document.getElementById('action-feed-list');
    if (!feed) return;

    feed.innerHTML = '';
    if (!actionHistory.length) {
        const empty = document.createElement('div');
        empty.className = 'action-feed-empty';
        empty.innerText = 'Actions will appear here during the game.';
        feed.appendChild(empty);
        return;
    }

    actionHistory.forEach(action => {
        const item = document.createElement('div');
        item.className = `action-feed-item ${action.type || 'info'}`;
        const time = action.at instanceof Date
            ? action.at.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' })
            : '';
        item.innerText = time ? `${time} - ${action.text}` : action.text;
        feed.appendChild(item);
    });
}

/**
 * Sync the between-round settings panel with the current room state.
 */
function renderRoomSettings(room) {
    const panel = document.getElementById('room-settings');
    const handSelect = document.getElementById('game-hand-size-select');
    const decksSelect = document.getElementById('game-num-decks-select');
    const timerToggle = document.getElementById('game-turn-timer-enabled');
    const redKingNote = document.getElementById('red-king-note');
    const leaveBtn = document.getElementById('leave-room-btn');
    const addBotBtn = document.getElementById('add-bot-btn');
    if (!room) return;

    const canEditSettings = room.status?.toLowerCase() === GAME_STATUS.WAITING ||
        room.status?.toLowerCase() === GAME_STATUS.FINISHED;

    if (panel) panel.style.display = canEditSettings ? 'block' : 'none';
    if (handSelect) {
        handSelect.value = String(room.initial_hand_size || 4);
        handSelect.disabled = !canEditSettings;
    }
    if (decksSelect) {
        decksSelect.value = String(room.num_decks || 1);
        decksSelect.disabled = !canEditSettings;
    }
    if (timerToggle) {
        timerToggle.checked = !!room.turn_timer_enabled;
        timerToggle.disabled = !canEditSettings;
    }
    if (redKingNote) {
        redKingNote.textContent = Number(room.num_decks) === 2
            ? 'Red Kings score -1 with two decks.'
            : 'Red Kings score -2 with one deck.';
    }
    if (leaveBtn) {
        // Leaving is always allowed now - a deliberate leave is immediate
        // and permanent, distinct from a dropped connection's reconnect
        // grace period.
        leaveBtn.disabled = false;
        leaveBtn.title = canEditSettings ? 'Leave this room' : 'Leave this room for good (you will not be able to rejoin)';
    }
    if (addBotBtn) {
        const hasBot = room.players.some(p => p.is_bot);
        addBotBtn.disabled = !canEditSettings || hasBot || room.players.length >= room.max_players;
        addBotBtn.style.display = canEditSettings && !hasBot ? 'inline-block' : 'none';
    }
}

/**
 * Send editable room settings to the backend.
 */
function updateRoomSettings() {
    if (!latestRoomState) return;

    const status = latestRoomState.status?.toLowerCase();
    if (status !== GAME_STATUS.WAITING && status !== GAME_STATUS.FINISHED) {
        notify('Settings can only be changed between rounds.');
        renderRoomSettings(latestRoomState);
        return;
    }

    const handSize = parseInt(document.getElementById('game-hand-size-select')?.value || latestRoomState.initial_hand_size || 4);
    const numDecks = parseInt(document.getElementById('game-num-decks-select')?.value || latestRoomState.num_decks || 1);
    const turnTimerEnabled = document.getElementById('game-turn-timer-enabled')?.checked || false;
    sendMessage('update_settings', {
        initial_hand_size: handSize,
        num_decks: numDecks,
        turn_timer_enabled: turnTimerEnabled
    });
}

/**
 * Request a practice bot for the current waiting room.
 */
function addBotToRoom() {
    if (!latestRoomState) return;
    sendMessage('add_bot', { bot_name: 'Edward' });
}

function leaveRoom() {
    if (!latestRoomState) return;

    const status = latestRoomState.status?.toLowerCase();
    const midGame = status !== GAME_STATUS.WAITING && status !== GAME_STATUS.FINISHED;
    const confirmMessage = midGame
        ? "Leave this room? You'll be removed from the active game for good - this can't be undone by reconnecting."
        : 'Leave this room?';

    if (confirm(confirmMessage)) {
        sendMessage('leave_room');
    }
}

/**
 * Clear local state and return the browser UI to the lobby.
 */
function clearTableActivity() {
    clearTimeout(tableNoticeTimer);
    holdingPlayerId = null;
    privateReveal = null;
    actionHistory.length = 0;
    document.getElementById('notifications').replaceChildren();
    document.getElementById('last-table-action').textContent = '';
    document.getElementById('table-notice').textContent = '';
    document.getElementById('action-history-toggle').open = !window.matchMedia('(max-width: 768px), (pointer: coarse) and (max-height: 500px)').matches;
    clearTableMotion();
}

function resetToLobby() {
    clearTableActivity();
    clearTurnTimerDisplay();
    intentionalDisconnect = true;
    clearSession();
    if (reconnectTimer) {
        clearTimeout(reconnectTimer);
        reconnectTimer = null;
    }
    reconnectAttempts = 0;
    if (socket) {
        socket.close();
        socket = null;
    }

    playerContext = {
        username: null,
        roomId: null,
        playerId: null,
    };
    latestRoomState = null;
    pendingDrawnCard = null;
    pendingAbility = null;
    selectingTargets = false;
    selectedTargets = [];
    pendingSwapDecision = false;
    eliminationTarget = null;
    activeLookIndicators = {};

    const lobby = document.getElementById('lobby');
    const board = document.getElementById('game-board');
    const title = document.querySelector('h1');
    const gameOverModal = document.getElementById('game-over-modal');
    if (lobby) lobby.style.display = 'block';
    if (board) board.style.display = 'none';
    if (title) title.style.display = '';
    if (gameOverModal) gameOverModal.style.display = 'none';
    document.body.classList.remove('in-game');
    updateStatus('Left room');
}

function notify(text, duration = 3000) { // Set default duration to 3000ms
    console.log(text);
    const notice = document.getElementById('table-notice');
    clearTimeout(tableNoticeTimer);
    notice.textContent = text;
    if (duration) tableNoticeTimer = setTimeout(() => { notice.textContent = ''; }, duration);
    const area = document.getElementById('notifications');
    if (area) {
        const item = document.createElement('div');
        item.innerText = text;
        area.prepend(item);

        if (duration) {
            setTimeout(() => {
                if (item.parentNode) {
                    item.parentNode.removeChild(item);
                }
            }, duration);
        }
    }
}

function updateStatus(status) {
    const statusEl = document.getElementById('status');
    if (statusEl) {
        statusEl.innerText = status;
    }
}

/**
 * Copy the full join link for the current room to the clipboard.
 */
function copyRoomId() {
    const roomId = playerContext.roomId;
    if (!roomId) {
        alert('No room ID available');
        return;
    }
    const roomLink = getJoinUrl(roomId);

    const showCopiedFeedback = () => {
        const button = document.getElementById('copy-room-id');
        if (button) {
            const originalText = button.getAttribute('data-original-text') || button.innerText;
            if (!button.getAttribute('data-original-text')) {
                button.setAttribute('data-original-text', originalText);
            }
            button.innerText = 'Copied!';
            button.classList.add('copied');
            setTimeout(() => {
                button.innerText = originalText;
                button.classList.remove('copied');
            }, 2000);
        }
        notify('Join link copied to clipboard!');
    };

    // Try modern Clipboard API first
    if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(roomLink).then(showCopiedFeedback).catch(err => {
            console.warn('Clipboard API failed, trying fallback', err);
            fallbackCopy(roomLink, showCopiedFeedback);
        });
    } else {
        fallbackCopy(roomLink, showCopiedFeedback);
    }
}

/**
 * Clipboard fallback for browsers that do not support navigator.clipboard.
 */
function fallbackCopy(text, onSuccess) {
    const textarea = document.createElement('textarea');
    textarea.value = text;
    // Move offscreen but keep visible to ensure copy works
    textarea.style.position = 'fixed';
    textarea.style.left = '-9999px';
    textarea.style.top = '0';
    document.body.appendChild(textarea);
    textarea.focus();
    textarea.select();

    try {
        const successful = document.execCommand('copy');
        if (successful) {
            onSuccess();
        } else {
            prompt("Copy this Room ID:", text);
        }
    } catch (err) {
        prompt("Copy this Room ID:", text);
    }

    document.body.removeChild(textarea);
}

async function handleJoin() {
    const usernameInput = document.getElementById('username');
    const roomInput = document.getElementById('room-id');
    const username = usernameInput ? usernameInput.value.trim() : '';
    const roomId = roomInput ? roomInput.value.trim() : null;
    try {
        await joinGame(username, roomId || null);
        updateStatus(`Joined room ${playerContext.roomId}`);
    } catch (error) {
        alert(error.message);
    }
}

async function handleCreateRoom() {
    const usernameInput = document.getElementById('username');
    const username = usernameInput ? usernameInput.value.trim() : '';
    if (!username) {
        alert('Enter your name before creating a room.');
        usernameInput?.focus();
        return;
    }

    try {
        await joinGame(username, null);
        updateStatus(`Created room ${playerContext.roomId}`);
    } catch (error) {
        alert(error.message);
    }
}

/**
 * Create a new room that includes the practice bot.
 */
async function handlePracticeBot() {
    const usernameInput = document.getElementById('username');
    const username = usernameInput ? usernameInput.value.trim() : '';
    if (!username) {
        alert('Enter your name before starting practice.');
        usernameInput?.focus();
        return;
    }

    try {
        await joinGame(username, null, { playWithBot: true });
        updateStatus(`Created practice room ${playerContext.roomId}`);
    } catch (error) {
        alert(error.message);
    }
}

/**
 * Join an existing room from the lobby form or a pre-filled /join/:code link.
 */
async function handleJoinRoom() {
    const usernameInput = document.getElementById('join-username');
    const roomInput = document.getElementById('room-id');
    const fallbackUsernameInput = document.getElementById('username');
    const username = usernameInput ? usernameInput.value.trim() : '';
    const roomId = roomInput ? roomInput.value.trim() : '';

    if (!username) {
        alert('Enter your name before joining a room.');
        usernameInput?.focus();
        return;
    }
    if (!roomId) {
        alert('Enter the room code you were given.');
        roomInput?.focus();
        return;
    }
    if (fallbackUsernameInput && !fallbackUsernameInput.value.trim()) {
        fallbackUsernameInput.value = username;
    }

    try {
        await joinGame(username, roomId);
        updateStatus(`Joined room ${playerContext.roomId}`);
    } catch (error) {
        alert(error.message);
    }
}

/**
 * Share or copy the final score summary after a game ends.
 */
function shareGameResult() {
    const room = latestRoomState;
    if (!room?.players?.length) return;

    const text = buildResultShareText(room);

    if (navigator.share) {
        navigator.share({ title: 'Cambio results', text }).catch(() => {});
        return;
    }

    if (navigator.clipboard?.writeText) {
        navigator.clipboard.writeText(text)
            .then(() => notify('Results copied to clipboard.'))
            .catch(() => prompt('Copy results:', text));
        return;
    }

    prompt('Copy results:', text);
}

let gracePeriodTimer = null;

/**
 * Show the short grace-period countdown and tally scores when it expires.
 */
function startGracePeriodCountdown(seconds) {
    // Clear any existing timer
    if (gracePeriodTimer !== null) {
        clearInterval(gracePeriodTimer);
        gracePeriodTimer = null;
    }

    let remaining = seconds;

    gracePeriodTimer = setInterval(() => {
        remaining -= 1;

        const el = document.getElementById('grace-countdown');
        if (el) el.textContent = remaining;

        if (remaining <= 0) {
            clearInterval(gracePeriodTimer);
            gracePeriodTimer = null;
            tallyScores();
        }
    }, 1000);
}

function tallyScores() {
    sendMessage('tally_scores');
}

window.tallyScores = tallyScores;
window.joinGame = joinGame;
window.handleJoin = handleJoin;
window.handleCreateRoom = handleCreateRoom;
window.handlePracticeBot = handlePracticeBot;
window.handleJoinRoom = handleJoinRoom;
window.drawCard = drawCard;
window.drawFromDiscard = drawFromDiscard;
window.drawTiebreakCard = drawTiebreakCard;
window.playCard = playCard;
// window.eliminateCard = eliminateCard; // Removed direct access
window.resolveDraw = resolveDraw;
window.callCambio = callCambio;
window.copyRoomId = copyRoomId;
window.startGame = startGame;
window.playAgain = playAgain;
window.shareGameResult = shareGameResult;
window.skipAbility = skipAbility;
window.updateRoomSettings = updateRoomSettings;
window.leaveRoom = leaveRoom;
window.addBotToRoom = addBotToRoom;

window.addEventListener('DOMContentLoaded', () => {
    // A refresh (or a tab that was briefly backgrounded and dropped its
    // connection) should rejoin the same seat automatically rather than
    // dumping the player back at the lobby form.
    const session = loadSession();
    if (session && session.roomId && session.playerId && session.username) {
        playerContext = {
            username: session.username,
            roomId: session.roomId,
            playerId: session.playerId
        };
        updateStatus(`Reconnecting to room ${session.roomId}...`);
        setupWebSocket(session.roomId, session.playerId);
        return;
    }

    const linkedRoomId = getRoomIdFromPath();
    if (!linkedRoomId) return;

    const roomInput = document.getElementById('room-id');
    const joinNameInput = document.getElementById('join-username');
    if (roomInput) roomInput.value = linkedRoomId;
    if (joinNameInput) joinNameInput.focus();
    updateStatus(`Joining room ${linkedRoomId}. Enter your name to continue.`);
});

/**
 * Temporarily highlight a card that was swapped or otherwise affected.
 */
function highlightCard(pid, idx, duration = 3000) {
    const btn = findCardElement(pid, idx);
    if (btn) {
        btn.classList.add('swapped-highlight');
        setTimeout(() => btn.classList.remove('swapped-highlight'), duration);
    }
}


/**
 * Locate a rendered card button for animation and visual indicators.
 */
function findCardElement(pid, idx) {
    // Check if idx is undefined or null
    if (idx === undefined || idx === null) {
        console.warn('findCardElement: Invalid index', idx);
        return null;
    }

    return document.querySelector(handSlot(pid, idx));
}

function handSlot(playerId, index) {
    const hand = playerId === playerContext.playerId
        ? '#card-container'
        : `.opponent-hand[data-player-id="${CSS.escape(playerId)}"] .opponent-cards`;
    return `${hand} button[data-index="${index}"]`;
}

function heldCard(playerId) {
    return playerId === playerContext.playerId
        ? '#drawn-card-display .game-card'
        : `.opponent-hand[data-player-id="${CSS.escape(playerId)}"] .held-card`;
}

function captureTableMoves({ type, data }) {
    if (!data || !latestRoomState) return [];
    const discard = '#top-card';
    const pile = (data.draw_source || data.source) === 'discard' ? discard : '#deck-card';
    const moves = [];
    const add = (from, to, label, face = null) => {
        const rect = document.querySelector(from)?.getBoundingClientRect();
        if (rect?.width && rect.height) moves.push({ rect, to, label, face });
    };
    if (type === 'card_drawn' || type === 'player_drew_card') {
        add(pile, heldCard(data.player_id || playerContext.playerId), 'Draw');
    } else if (type === 'draw_discarded') {
        add(heldCard(data.player_id), discard, 'Discard', data.card);
    } else if (type === 'cards_swapped' || type === 'replacement_given') {
        if (data.player1_id == null || data.card1_index == null) return moves;
        const first = handSlot(data.player1_id, data.card1_index);
        if (data.player2_id != null && data.card2_index != null) {
            const second = handSlot(data.player2_id, data.card2_index);
            add(first, second, type === 'replacement_given' ? 'Give' : 'Swap');
            if (type === 'cards_swapped') add(second, first, 'Swap');
        } else if (data.draw_source) {
            const held = heldCard(data.player1_id);
            add(document.querySelector(held)?.getBoundingClientRect().width ? held : pile, first, 'Into hand');
            add(first, discard, 'To discard', data.room.game_state.discard_pile.at(-1));
        }
    } else if (type === 'card_eliminated' || type === 'card_played') {
        const playerId = data.target_player_id || data.player_id;
        if (playerId && data.card_index != null) add(handSlot(playerId, data.card_index), discard, 'Match', data.removed_card || data.card);
    }
    return moves;
}

let motionFrame = 0;
function clearTableMotion() {
    cancelAnimationFrame(motionFrame);
    document.getElementById('table-motion').replaceChildren();
}

// Flights are decorative. The live board accepts the next event immediately.
// Resolve destinations each frame because turn changes rebuild the seats.
function playTableMoves(moves) {
    if (!moves.length || document.hidden) return;
    clearTableMotion();
    const layer = document.getElementById('table-motion');
    const reduced = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    const flights = moves.map(move => {
        const card = document.createElement('div');
        card.className = 'flight-card';
        if (move.face) {
            card.classList.add('public-card');
            card.textContent = getShareCardRank(move.face) + getSuitSymbol(move.face.suit);
            card.classList.add(getCardColor(move.face) === 'red' ? 'card-red' : 'card-black');
        } else {
            card.classList.add('card-back');
        }
        const label = document.createElement('span');
        label.className = 'flight-label';
        label.textContent = move.label;
        card.appendChild(label);
        layer.appendChild(card);
        return { ...move, card };
    });
    const start = performance.now();
    function frame(now) {
        const progress = Math.min(1, Math.max(0, (now - start - 130) / 650));
        const t = reduced ? 1 : progress * progress * (3 - 2 * progress);
        for (const { rect, to, card } of flights) {
            const end = document.querySelector(to)?.getBoundingClientRect();
            if (!end?.width || !end.height) { card.hidden = true; continue; }
            card.hidden = false;
            const x = rect.left + (end.left - rect.left) * t;
            const y = rect.top + (end.top - rect.top) * t;
            card.style.transform = `translate(${x}px, ${y}px)`;
            card.style.width = `${rect.width + (end.width - rect.width) * t}px`;
            card.style.height = `${rect.height + (end.height - rect.height) * t}px`;
            card.classList.toggle('landed', t === 1);
        }
        if (now - start < (reduced ? 650 : 1150)) motionFrame = requestAnimationFrame(frame);
        else layer.replaceChildren();
    }
    frame(start);
}

window.addEventListener('resize', clearTableMotion);
window.addEventListener('scroll', clearTableMotion, { capture: true, passive: true });

/**
 * Re-apply persistent look/peek indicators after a board re-render.
 */
function applyIndicators() {
    for (const [pid, indices] of Object.entries(activeLookIndicators)) {
        for (const idx of Object.keys(indices)) {
            const btn = findCardElement(pid, parseInt(idx));
            if (btn) btn.classList.add('being-looked-at');
        }
    }
}
