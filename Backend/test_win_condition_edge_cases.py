"""Scoring edge cases for rooms and hands with no remaining cards."""

import pytest

from Backend.backend import Card, GameRoomManager, GameStatus


def test_missing_room_has_no_score_winner():
    manager = GameRoomManager()
    assert manager.tally_scores("MISSING") is None


def test_empty_room_has_no_score_winner():
    manager = GameRoomManager()
    room = manager.create_room("Player 1")
    room.players.clear()
    manager.start_grace_period(room.room_id)

    assert manager.tally_scores(room.room_id) is None
    assert room.last_winner_id is None
    assert room.status == GameStatus.GRACE_PERIOD


@pytest.mark.parametrize(
    ("opponent_card", "empty_hand_wins"),
    [(Card(suit="Spades", rank="2"), True), (Card(suit="Hearts", rank="King"), False)],
)
def test_empty_hand_scores_zero_at_tally(opponent_card, empty_hand_wins):
    manager = GameRoomManager()
    room = manager.create_room("Player 1", num_decks=1)
    manager.join_room(room.room_id, "Player 2")
    empty, opponent = room.players
    empty.hand = [None, None]
    opponent.hand = [opponent_card]
    manager.start_grace_period(room.room_id)

    winner = manager.tally_scores(room.room_id)

    assert empty.score == 0
    assert winner == (empty if empty_hand_wins else opponent).player_id
    assert room.status == GameStatus.FINISHED
