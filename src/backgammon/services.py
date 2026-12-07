from __future__ import annotations

import secrets
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from django.db.models import F, QuerySet
from django.utils import timezone

from .app_settings import (
    DICE_MODE_PLAYER_BAG,
    DOUBLES_SELECTION_MIN,
    DOUBLES_SELECTION_MAX,
    GameRuntimeSettings,
    backgammon_dice_mode,
    backgammon_doubles_selection_mode,
    backgammon_game_runtime_settings,
    backgammon_notification_display_ms,
    backgammon_quick_notifications_enabled,
)
from .models import (
    Board,
    Game,
    GameMove,
    GamePositionSet,
    GameNotification,
    PlayerStats,
    QuickNotificationPreset,
)

PlayerPayload = dict[str, Any] | None
MovePayload = dict[str, Any]
MarkerPayload = dict[str, Any]
NotificationPayload = dict[str, Any]


@dataclass(frozen=True)
class GameProjectionContext:
    """Request-scoped inputs shared by all game state projections."""

    game: Game
    viewer: Any
    viewer_color: Game.Color | None
    runtime_settings: GameRuntimeSettings
    events: list[dict[str, Any]]
    dice_statistics: dict[str, dict[str, int]]
    skipped_statistics: dict[str, dict[str, int]]


PATHS: dict[Game.Color, list[int]] = {
    Game.Color.WHITE: list(range(24)),
    Game.Color.BLACK: list(range(12, 24)) + list(range(12)),
}
HEADS: dict[Game.Color, int] = {
    Game.Color.WHITE: 0,
    Game.Color.BLACK: 12,
}
HOME_START = 18
DICE_PAIR_BAG: tuple[tuple[int, int], ...] = tuple(
    (left, right) for left in range(1, 7) for right in range(1, 7)
)


class GameError(ValueError):
    """Raised when a requested game action violates the rules."""


def roll_die() -> int:
    """Return one fair die value using the operating system RNG."""
    return secrets.randbelow(6) + 1


def roll_dice() -> list[int]:
    """Return two independent fair dice values."""
    return [roll_die(), roll_die()]


def roll_dice_from_player_bag(game: Game, user: Any) -> list[int]:
    """Return dice from a per-player bag of all 36 ordered dice pairs."""
    previous_rolls = list(
        event["dice"]
        for event in effective_game_history(game_history(game))
        if event["player_id"] == user.id and event["action"] == GameMove.Action.ROLL
    )
    previous_pairs = [
        tuple(dice)
        for dice in previous_rolls
        if isinstance(dice, list) and len(dice) == 2
    ]
    cycle_size = len(previous_pairs) % len(DICE_PAIR_BAG)
    current_cycle = previous_pairs[-cycle_size:] if cycle_size else []
    remaining = list(DICE_PAIR_BAG)
    for pair in current_cycle:
        if pair in remaining:
            remaining.remove(pair)
    return list(secrets.choice(remaining or list(DICE_PAIR_BAG)))


def roll_dice_for_game(game: Game, user: Any) -> list[int]:
    """Return dice using the configured game dice mode."""
    if game.doubles_only:
        mode = backgammon_doubles_selection_mode()
        dice = roll_dice()
        if mode == DOUBLES_SELECTION_MIN:
            die = min(dice)
        elif mode == DOUBLES_SELECTION_MAX:
            die = max(dice)
        else:
            die = dice[0]
        return [die, die]
    if backgammon_dice_mode() == DICE_MODE_PLAYER_BAG:
        return roll_dice_from_player_bag(game, user)
    return roll_dice()


def opponent_color(color: Game.Color) -> Game.Color:
    """Return the opposite checker color."""
    return Game.Color.BLACK if color == Game.Color.WHITE else Game.Color.WHITE


def point_label(index: int) -> int:
    """Return the human-readable one-based point number."""
    return index + 1


def color_name(color: Game.Color) -> str:
    """Return the Russian display name for a checker color."""
    return "Белые" if color == Game.Color.WHITE else "Черные"


def player_payload(user: Any) -> PlayerPayload:
    """Serialize a user for JSON responses without exposing extra fields."""
    if not user:
        return None
    return {
        "id": user.id,
        "username": user.username,
        "display_name": user.get_full_name() or user.username,
    }


def datetime_payload(value: Any) -> str | None:
    """Serialize datetimes for the browser without assuming local timezone."""
    return value.isoformat() if value else None


def game_history(game: Game) -> list[dict[str, Any]]:
    """Load ordered audit events needed by a projection without board snapshots."""
    events: list[dict[str, Any]] = [
        dict(event.items())
        for event in game.moves.order_by("created_at", "pk").values(
            "pk",
            "player_id",
            "action",
            "dice",
            "source_point",
            "target_point",
            "distance",
            "turn_number",
            "reverted_move_id",
            "metadata",
            "created_at",
        )
    ]
    boundaries = (
        game.position_sets.order_by("created_at", "pk").values(
            "pk", "player_id", "turn_number", "metadata", "created_at"
        )
        if game.status == Game.Status.ACTIVE
        else []
    )
    for boundary in boundaries:
        events.append(
            {
                "pk": 1_000_000_000 + boundary["pk"],
                "player_id": boundary["player_id"],
                "action": GameMove.Action.POSITION_SET,
                "dice": [],
                "source_point": None,
                "target_point": None,
                "distance": None,
                "turn_number": boundary["turn_number"],
                "reverted_move_id": None,
                "metadata": boundary["metadata"],
                "created_at": boundary["created_at"],
            }
        )
    return sorted(events, key=lambda event: (event["created_at"], event["pk"]))


def effective_game_history(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Reduce append-only audit rows to events that still affect the game.

    Legacy rows have no turn number or metadata and remain effective unchanged.
    An undo invalidates its referenced checker event; a position setup remains a
    boundary event so callers can drop an obsolete unfinished turn while keeping
    earlier diagnostic history available in the database.
    """
    reset_index = max(
        (
            index
            for index, event in enumerate(events)
            if event["action"] == GameMove.Action.POSITION_SET
            and isinstance(event.get("metadata"), dict)
            and event["metadata"].get("reset_statistics")
        ),
        default=None,
    )
    effective_audit = events[reset_index:] if reset_index is not None else events
    reverted_move_ids = {
        event["reverted_move_id"]
        for event in effective_audit
        if event["action"] == GameMove.Action.UNDO and event["reverted_move_id"]
    }
    return [
        event
        for event in effective_audit
        if event["action"] != GameMove.Action.UNDO
        and event["pk"] not in reverted_move_ids
    ]


def record_game_event(
    game: Game,
    player: Any,
    action: GameMove.Action,
    *,
    dice: list[int] | None = None,
    source_point: int | None = None,
    target_point: int | None = None,
    distance: int | None = None,
    metadata: dict[str, Any] | None = None,
    reverted_move: GameMove | None = None,
) -> GameMove:
    """Append one audit event using the current game snapshot and turn number."""
    return GameMove.objects.create(
        game=game,
        player=player,
        action=action,
        dice=game.dice if dice is None else dice,
        source_point=source_point,
        target_point=target_point,
        distance=distance,
        board=game.board,
        turn_number=game.turn_number,
        metadata=metadata or {},
        reverted_move=reverted_move,
    )


def record_debug_position_set(
    game: Game,
    user: Any,
    preset: str,
    *,
    reset_statistics: bool,
) -> GamePositionSet:
    """Append a debug boundary without deleting previous audit snapshots."""
    return GamePositionSet.objects.create(
        game=game,
        player=user,
        turn_number=game.turn_number,
        metadata={"preset": preset, "reset_statistics": reset_statistics},
    )


def history_color(game: Game, player_id: int | None) -> Game.Color | None:
    """Resolve a checker color from a history row without loading its player."""
    if player_id == game.white_player_id:
        return Game.Color.WHITE
    if player_id == game.black_player_id:
        return Game.Color.BLACK
    return None


def valid_roll_dice(value: Any) -> list[int] | None:
    """Return a valid two-die roll while retaining legacy malformed-row handling."""
    if not isinstance(value, list) or len(value) != 2:
        return None
    return value if all(isinstance(die, int) for die in value) else None


def history_statistics(
    game: Game, events: list[dict[str, Any]]
) -> tuple[dict[str, dict[str, int]], dict[str, dict[str, int]]]:
    """Calculate dice and skipped-move statistics in one ordered history pass."""

    def empty_dice_statistics() -> dict[str, dict[str, int]]:
        return {
            color: {
                "total_points": 0,
                "double_rolls": 0,
                "double_moves_used": 0,
                "double_moves_available": 0,
            }
            for color in Game.Color.values
        }

    def empty_skipped_statistics() -> dict[str, dict[str, int]]:
        return {
            color: {"turns": 0, "moves": 0, "points": 0} for color in Game.Color.values
        }

    dice_statistics = empty_dice_statistics()
    skipped_statistics = empty_skipped_statistics()
    current_roll: dict[str, Any] | None = None
    used_distances: list[int] = []
    latest_rolls: dict[int, dict[str, Any]] = {}
    double_usage_before_roll: dict[int, dict[str, int]] = {}

    def count_unspent_dice(roll: dict[str, Any] | None) -> None:
        if not roll:
            return
        color = history_color(game, roll["player_id"])
        dice = valid_roll_dice(roll["dice"])
        if not color or not dice:
            return
        available_dice = [dice[0]] * 4 if dice[0] == dice[1] else dice[:]
        for distance in used_distances:
            if distance in available_dice:
                available_dice.remove(distance)
        skipped_statistics[color]["turns"] += len(available_dice)
        skipped_statistics[color]["moves"] += len(available_dice)
        skipped_statistics[color]["points"] += sum(available_dice)

    for event in events:
        action = event["action"]
        player_id = event["player_id"]
        color = history_color(game, player_id)
        if action == GameMove.Action.POSITION_SET:
            current_roll = None
            used_distances = []
            if event.get("metadata", {}).get("reset_statistics"):
                dice_statistics = empty_dice_statistics()
                skipped_statistics = empty_skipped_statistics()
                latest_rolls = {}
                double_usage_before_roll = {}
            continue
        if action == GameMove.Action.ROLL:
            count_unspent_dice(current_roll)
            current_roll = event
            used_distances = []
            latest_rolls[player_id] = event
            double_usage_before_roll[event["pk"]] = {
                color: dice_statistics[color]["double_moves_used"]
                for color in Game.Color.values
            }
            dice = valid_roll_dice(event["dice"])
            if not color or not dice:
                continue
            rolled_points = sum(dice)
            if dice[0] == dice[1]:
                rolled_points *= 2
                dice_statistics[color]["double_rolls"] += 1
                dice_statistics[color]["double_moves_available"] += 4
            dice_statistics[color]["total_points"] += rolled_points
        elif (
            current_roll
            and player_id == current_roll["player_id"]
            and action in [GameMove.Action.MOVE, GameMove.Action.BEAR_OFF]
            and isinstance(event["distance"], int)
        ):
            used_distances.append(event["distance"])

        if action in [GameMove.Action.MOVE, GameMove.Action.BEAR_OFF]:
            dice = event["dice"]
            if (
                color
                and isinstance(dice, list)
                and dice
                and all(isinstance(die, int) and die == dice[0] for die in dice)
            ):
                dice_statistics[color]["double_moves_used"] += 1

        if (
            game.status == Game.Status.FINISHED
            and action == GameMove.Action.FINISH
            and event["dice"]
        ):
            terminal_roll = latest_rolls.get(player_id)
            if not terminal_roll:
                continue
            terminal_dice = valid_roll_dice(terminal_roll["dice"])
            terminal_color = history_color(game, terminal_roll["player_id"])
            if terminal_dice and terminal_color:
                rolled_points = sum(terminal_dice)
                if terminal_dice[0] == terminal_dice[1]:
                    rolled_points *= 2
                    dice_statistics[terminal_color]["double_rolls"] -= 1
                    dice_statistics[terminal_color]["double_moves_available"] -= 4
                dice_statistics[terminal_color]["total_points"] -= rolled_points
            for color_name, used_count in double_usage_before_roll[
                terminal_roll["pk"]
            ].items():
                dice_statistics[color_name]["double_moves_used"] = used_count

    return dice_statistics, skipped_statistics


def persist_finished_statistics(game: Game) -> None:
    """Store finished statistics without changing the last gameplay timestamp."""
    events = effective_game_history(game_history(game))
    dice_statistics, skipped_statistics = history_statistics(game, events)
    game.finished_dice_statistics = dice_statistics
    game.finished_skipped_statistics = skipped_statistics
    game.save(
        update_fields=[
            "finished_dice_statistics",
            "finished_skipped_statistics",
        ]
    )


def dice_statistics_by_color(game: Game) -> dict[str, dict[str, int]]:
    """Return rolled points and double usage grouped by checker color."""
    return history_statistics(game, effective_game_history(game_history(game)))[0]


def skipped_statistics_by_color(game: Game) -> dict[str, dict[str, int]]:
    """Return unspent dice moves and points grouped by rolling color."""
    return history_statistics(game, effective_game_history(game_history(game)))[1]


def skipped_turns_by_color(game: Game) -> dict[str, int]:
    """Return unspent dice-move counts grouped by rolling color."""
    statistics = skipped_statistics_by_color(game)
    return {color: statistics[color]["turns"] for color in Game.Color.values}


def double_rolls_by_color(game: Game) -> dict[str, int]:
    """Return double-roll counts grouped by checker color."""
    statistics = dice_statistics_by_color(game)
    return {color: statistics[color]["double_rolls"] for color in Game.Color.values}


def path_position(color: Game.Color, point: int) -> int:
    """Return a point's zero-based position in a color's movement path."""
    return PATHS[color].index(point)


def point_has_color(board: Board, point: int, color: Game.Color) -> bool:
    """Check whether a board point contains at least one checker of a color."""
    stack = board[point]
    return bool(stack and stack.get("color") == color and stack.get("count", 0) > 0)


def all_checkers_in_home(
    board: Board,
    borne_off: dict[str, int],
    color: Game.Color,
    checker_count: int,
) -> bool:
    """Return whether all remaining checkers of a color are in its home board."""
    if borne_off.get(color, 0) >= checker_count:
        return True
    for point in range(24):
        if (
            point_has_color(board, point, color)
            and path_position(color, point) < HOME_START
        ):
            return False
    return True


def max_distance_to_bear_off(board: Board, color: Game.Color) -> int:
    """Return the farthest bear-off distance among checkers in home."""
    distances: list[int] = []
    for point in range(24):
        if point_has_color(board, point, color):
            position = path_position(color, point)
            if position >= HOME_START:
                distances.append(24 - position)
    return max(distances) if distances else 0


def is_first_turn_for_color(game: Game, user: Any) -> bool:
    """Return whether the current roll is the first turn for this user's color."""
    latest_roll = (
        game.moves.filter(player=user, action=GameMove.Action.ROLL)
        .order_by("-created_at", "-pk")
        .first()
    )
    if latest_roll:
        return not game.moves.filter(
            player=user,
            action=GameMove.Action.ROLL,
            pk__lt=latest_roll.pk,
        ).exists()
    return True


def base_allowed_head_moves(game: Game, user: Any) -> int:
    """Return the regular number of checkers allowed to leave the head."""
    if (
        is_first_turn_for_color(game, user)
        and len(game.dice) == 2
        and game.dice[0] == game.dice[1]
        and game.dice[0] in [3, 4, 6]
    ):
        return 2
    return 1


def allowed_head_moves(game: Game, user: Any) -> int:
    """Return how many checkers may leave the head this turn."""
    allowed = base_allowed_head_moves(game, user)
    if can_take_extra_head_checker(game, user, allowed):
        return allowed + 1
    return allowed


def blocking_event_points(board: Board, color: Game.Color) -> list[int]:
    """Return the first illegal six-point block for a color, if present."""
    path = PATHS[color]
    opponent = opponent_color(color)
    for start in range(len(path) - 5):
        points = path[start : start + 6]
        if not all(point_has_color(board, point, color) for point in points):
            continue
        opponent_path = PATHS[opponent]
        opponent_positions = sorted(opponent_path.index(point) for point in points)
        block_end = opponent_positions[0]
        for position in opponent_positions[1:]:
            if position != block_end + 1:
                break
            block_end = position
        has_opponent_ahead = any(
            point_has_color(board, point, opponent)
            for point in opponent_path[block_end + 1 :]
        )
        if not has_opponent_ahead:
            return points
    return []


def has_blocking_event(board: Board, color: Game.Color) -> bool:
    """Return whether a color currently traps the opponent with a six-block."""
    return bool(blocking_event_points(board, color))


def validate_block_rule(board: Board, color: Game.Color) -> None:
    """Reject illegal six-checker blocks that fully trap the opponent."""
    if has_blocking_event(board, color):
        raise GameError(
            "Нельзя строить блок из 6 шашек, если впереди блока нет шашки соперника."
        )


def clone_board(board: Board) -> Board:
    """Return a shallow copy of the JSON board stacks."""
    return [stack.copy() if stack else None for stack in board]


def remove_checker(board: Board, point: int) -> None:
    """Remove one checker from a point, clearing the point when empty."""
    stack = board[point]
    if not stack:
        raise GameError("На выбранном пункте нет шашки.")
    stack["count"] -= 1
    if stack["count"] <= 0:
        board[point] = None


def add_checker(board: Board, point: int, color: Game.Color) -> None:
    """Add one checker of a color to a point."""
    stack = board[point]
    if stack:
        stack["count"] += 1
    else:
        board[point] = {"color": color, "count": 1}


def checker_total(
    board: Board,
    borne_off: dict[str, int],
    color: Game.Color,
) -> int:
    """Return all checkers of a color on and off the board."""
    return int(borne_off.get(color, 0)) + sum(
        int(stack.get("count", 0))
        for stack in board
        if stack and stack.get("color") == color
    )


def place_debug_checker(
    game: Game,
    user: Any,
    color: str,
    point: Any,
) -> None:
    """Relocate a checker and start a fresh debug turn for the requesting player."""
    if game.status != Game.Status.ACTIVE:
        raise GameError("Расставлять шашки можно только в активной игре.")
    if not game.color_for(user):
        raise GameError("Вы не участвуете в этой игре.")
    if color not in Game.Color.values:
        raise GameError("Некорректный цвет шашки.")
    checker_color = Game.Color(color)
    if isinstance(point, bool) or not isinstance(point, int) or not 0 <= point < 24:
        raise GameError("Некорректный пункт.")

    board = clone_board(game.board)
    borne_off = {
        candidate: int(game.borne_off.get(candidate, 0))
        for candidate in Game.Color.values
    }
    for candidate in Game.Color:
        if checker_total(board, borne_off, candidate) != game.checker_count:
            raise GameError("Нельзя изменить несогласованную расстановку шашек.")

    target_stack = board[point]
    if target_stack and target_stack.get("color") != color:
        displaced_color = target_stack["color"]
        borne_off[displaced_color] += int(target_stack.get("count", 0))
        board[point] = None

    if borne_off[color] > 0:
        borne_off[color] -= 1
    else:
        donor_points = [
            index
            for index, stack in enumerate(board)
            if index != point and stack and stack.get("color") == color
        ]
        if not donor_points:
            raise GameError("Все шашки этого цвета уже находятся на выбранном пункте.")
        donor_point = max(
            donor_points,
            key=lambda index: int((board[index] or {}).get("count", 0)),
        )
        remove_checker(board, donor_point)

    add_checker(board, point, checker_color)
    for candidate in Game.Color:
        if checker_total(board, borne_off, candidate) != game.checker_count:
            raise GameError("Не удалось сохранить количество шашек.")

    game.board = board
    game.borne_off = borne_off
    # A hand-edited board cannot safely share the previous unfinished turn:
    # its dice, head counter and undo record refer to the old position.  This
    # normalization is deliberately confined to the debug-only action above;
    # regular moves retain their normal turn and undo behaviour.
    game.current_player = user
    game.dice = []
    game.remaining_moves = []
    game.has_rolled = False
    game.head_moves_this_turn = 0
    game.save(
        update_fields=[
            "board",
            "borne_off",
            "current_player",
            "dice",
            "remaining_moves",
            "has_rolled",
            "head_moves_this_turn",
            "updated_at",
        ]
    )


def remove_color_from_board(board: Board, color: Game.Color) -> int:
    """Remove all checkers of a color from the board and return their count."""
    removed = 0
    for point, stack in enumerate(board):
        if stack and stack.get("color") == color:
            removed += stack.get("count", 0)
            board[point] = None
    return removed


def home_points(color: Game.Color) -> list[int]:
    """Return board points that form a color's home area."""
    return PATHS[color][HOME_START:]


def has_six_point_block_outside_home(board: Board, color: Game.Color) -> bool:
    """Return whether a color has six consecutive occupied points outside home."""
    path = PATHS[color]
    home = set(home_points(color))
    for start in range(24):
        points = [path[(start + offset) % 24] for offset in range(6)]
        if any(point in home for point in points):
            continue
        if all(point_has_color(board, point, color) for point in points):
            return True
    return False


def surrender_mars_available(game: Game, loser: Any) -> bool:
    """Return whether a surrendering player may mark the loss as mars."""
    loser_color = game.color_for(loser)
    if not loser_color:
        return False
    winner_color = opponent_color(loser_color)
    return has_six_point_block_outside_home(game.board, winner_color)


def arrange_checkers_in_home(game: Game, user: Any) -> None:
    """Move all of a user's remaining checkers into home for finish testing."""
    if game.status != Game.Status.ACTIVE:
        raise GameError("Раскладку можно подготовить только в активной игре.")

    color = game.color_for(user)
    if not color:
        raise GameError("Вы не участвуете в этой игре.")

    remaining = game.checker_count - game.borne_off.get(color, 0)
    remove_color_from_board(game.board, color)
    available_home_points = [
        point
        for point in home_points(color)
        if not game.board[point] or game.board[point].get("color") == color
    ]
    if not available_home_points:
        raise GameError("В доме нет свободных пунктов для тестовой раскладки.")
    for offset in range(remaining):
        add_checker(
            game.board,
            available_home_points[offset % len(available_home_points)],
            color,
        )

    game.current_player = user
    game.dice = []
    game.remaining_moves = []
    game.has_rolled = False
    game.head_moves_this_turn = 0
    game.save()
    record_debug_position_set(game, user, "prepare_bear_off", reset_statistics=False)


def arrange_checkers_for_victory_test(game: Game, user: Any) -> None:
    """Leave one or two user checkers in home and mark the rest borne off."""
    if game.status != Game.Status.ACTIVE:
        raise GameError("Тест победы можно подготовить только в активной игре.")

    color = game.color_for(user)
    if not color:
        raise GameError("Вы не участвуете в этой игре.")

    remove_color_from_board(game.board, color)
    available_home_points = [
        point
        for point in home_points(color)
        if not game.board[point] or game.board[point].get("color") == color
    ]
    home_checkers = min(2, game.checker_count)
    if len(available_home_points) < home_checkers:
        raise GameError("В доме нет свободных пунктов для теста победы.")

    game.borne_off[color] = game.checker_count - home_checkers
    for offset in range(home_checkers):
        add_checker(game.board, available_home_points[-(offset + 1)], color)
    game.current_player = user
    game.dice = []
    game.remaining_moves = []
    game.has_rolled = False
    game.head_moves_this_turn = 0
    game.save()
    record_debug_position_set(game, user, "prepare_victory", reset_statistics=False)


def arrange_final_double_test(game: Game, user: Any) -> None:
    """Prepare one checker for a winning 4/4 bear-off statistics test."""
    if game.status != Game.Status.ACTIVE:
        raise GameError(
            "Тест финального дубля можно подготовить только в активной игре."
        )

    color = game.color_for(user)
    if not color:
        raise GameError("Вы не участвуете в этой игре.")

    remove_color_from_board(game.board, color)
    game.borne_off[color] = game.checker_count - 1
    add_checker(game.board, PATHS[color][22], color)
    game.current_player = user
    game.dice = [4, 4]
    game.remaining_moves = [4, 4, 4, 4]
    game.has_rolled = True
    game.head_moves_this_turn = 0
    game.started_at = timezone.now()
    game.save()
    record_debug_position_set(game, user, "prepare_final_double", reset_statistics=True)
    record_game_event(game, user, GameMove.Action.ROLL, dice=game.dice)


def arrange_extra_head_move_test(game: Game, user: Any) -> None:
    """Prepare a first-turn position where only an extra head move is possible."""
    if game.status != Game.Status.ACTIVE:
        raise GameError("Тест головы можно подготовить только в активной игре.")

    color = game.color_for(user)
    if not color:
        raise GameError("Вы не участвуете в этой игре.")

    opponent = opponent_color(color)
    blocked_target = PATHS[color][10]

    game.board = [None for _ in range(24)]
    game.board[HEADS[color]] = {"color": color, "count": game.checker_count}
    if game.checker_count > 1:
        game.board[HEADS[opponent]] = {
            "color": opponent,
            "count": game.checker_count - 1,
        }
    if game.checker_count > 0:
        game.board[blocked_target] = {"color": opponent, "count": 1}
    game.borne_off = {Game.Color.WHITE: 0, Game.Color.BLACK: 0}
    game.current_player = user
    game.dice = [5, 5]
    game.remaining_moves = [5, 5, 5, 5]
    game.has_rolled = True
    game.head_moves_this_turn = 0
    game.turn_number = 1
    game.started_at = timezone.now()
    game.save()
    record_debug_position_set(game, user, "prepare_extra_head", reset_statistics=True)
    record_game_event(game, user, GameMove.Action.ROLL, dice=game.dice)


def arrange_blocking_event_test(game: Game, user: Any) -> None:
    """Prepare a turn that cannot be finished until the user breaks a block."""
    if game.status != Game.Status.ACTIVE:
        raise GameError("Тест блока можно подготовить только в активной игре.")

    color = game.color_for(user)
    if not color:
        raise GameError("Вы не участвуете в этой игре.")

    opponent = opponent_color(color)
    path = PATHS[color]
    game.board = [None for _ in range(24)]
    block_size = min(6, game.checker_count)
    for point in path[:block_size]:
        game.board[point] = {"color": color, "count": 1}
    remaining = game.checker_count - block_size
    if remaining:
        game.board[path[10]] = {"color": color, "count": remaining}
    game.borne_off = {color: 0, opponent: game.checker_count}
    game.current_player = user
    game.dice = [1]
    game.remaining_moves = []
    game.has_rolled = True
    game.head_moves_this_turn = 0
    game.started_at = timezone.now()
    game.save()
    record_debug_position_set(
        game, user, "prepare_blocking_event", reset_statistics=True
    )
    record_game_event(game, user, GameMove.Action.ROLL, dice=game.dice)
    record_game_event(
        game,
        user,
        GameMove.Action.MOVE,
        dice=game.dice,
        source_point=path[4],
        target_point=path[5],
        distance=1,
    )


def validate_move(
    game: Game,
    user: Any,
    source_point: int | None,
    distance: int,
    enforce_head_limit: bool = True,
) -> MovePayload:
    """Validate a move request and return the resulting action metadata."""
    if game.status != Game.Status.ACTIVE:
        raise GameError("Игра еще не активна или уже завершена.")
    if game.current_player_id != user.id:
        raise GameError("Сейчас ход другого игрока.")
    if not game.has_rolled:
        raise GameError("Сначала бросьте кубики.")
    if distance not in game.remaining_moves:
        raise GameError("Такого значения уже нет среди доступных ходов.")
    if source_point is None or source_point < 0 or source_point > 23:
        raise GameError("Некорректный пункт.")

    color = game.color_for(user)
    if not color:
        raise GameError("Вы не участвуете в этой игре.")
    if not point_has_color(game.board, source_point, color):
        raise GameError("На выбранном пункте нет вашей шашки.")

    if (
        enforce_head_limit
        and source_point == HEADS[color]
        and game.head_moves_this_turn >= allowed_head_moves(game, user)
    ):
        raise GameError("За один ход можно снять с головы только одну шашку.")

    position = path_position(color, source_point)
    target_position = position + distance

    if target_position < 24:
        target_point = PATHS[color][target_position]
        target_stack = game.board[target_point]
        if target_stack and target_stack.get("color") != color:
            raise GameError("Нельзя ставить шашку на пункт, занятый соперником.")

        candidate = clone_board(game.board)
        remove_checker(candidate, source_point)
        add_checker(candidate, target_point, color)
        validate_block_rule(candidate, color)
        return {"action": GameMove.Action.MOVE, "target_point": target_point}

    if not all_checkers_in_home(game.board, game.borne_off, color, game.checker_count):
        raise GameError("Выбрасывать шашки можно только когда все ваши шашки в доме.")
    if position < HOME_START:
        raise GameError("Эта шашка еще не в доме.")

    distance_to_off = 24 - position
    max_distance = max_distance_to_bear_off(game.board, color)
    if distance == distance_to_off or (
        distance > distance_to_off and distance_to_off == max_distance
    ):
        return {"action": GameMove.Action.BEAR_OFF, "target_point": None}

    raise GameError("Этим кубиком нельзя выбросить выбранную шашку.")


def has_non_head_legal_move(game: Game, user: Any) -> bool:
    """Return whether the player can move any checker that is not on the head."""
    color = game.color_for(user)
    if not color:
        return False
    for source_point in range(24):
        if source_point == HEADS[color] or not point_has_color(
            game.board, source_point, color
        ):
            continue
        for distance in sorted(set(game.remaining_moves)):
            try:
                validate_move(game, user, source_point, distance)
            except GameError:
                continue
            return True
    return False


def can_take_extra_head_checker(
    game: Game, user: Any, regular_head_moves: int | None = None
) -> bool:
    """Return whether a first-turn block allows one extra checker from the head."""
    color = game.color_for(user)
    if not color or not is_first_turn_for_color(game, user):
        return False
    regular_head_moves = (
        regular_head_moves
        if regular_head_moves is not None
        else base_allowed_head_moves(game, user)
    )
    if regular_head_moves != 1 or game.head_moves_this_turn != regular_head_moves:
        return False
    if has_non_head_legal_move(game, user):
        return False
    if not point_has_color(game.board, HEADS[color], color):
        return False
    for distance in sorted(set(game.remaining_moves)):
        try:
            validate_move(
                game,
                user,
                HEADS[color],
                distance,
                enforce_head_limit=False,
            )
        except GameError:
            continue
        return True
    return False


def legal_moves(game: Game, user: Any) -> list[MovePayload]:
    """Return all currently legal checker moves for a user."""
    color = game.color_for(user)
    if not color or game.current_player_id != user.id or not game.has_rolled:
        return []

    moves = []
    for source_point in range(24):
        if not point_has_color(game.board, source_point, color):
            continue
        for distance in sorted(set(game.remaining_moves)):
            try:
                move = validate_move(game, user, source_point, distance)
            except GameError:
                continue
            moves.append(
                {
                    "source": source_point,
                    "source_label": point_label(source_point),
                    "target": move["target_point"],
                    "target_label": (
                        point_label(move["target_point"])
                        if move["target_point"] is not None
                        else None
                    ),
                    "distance": distance,
                    "action": move["action"],
                }
            )
    return moves


def checker_moves_for_current_roll(game: Game, user: Any) -> QuerySet[GameMove]:
    """Return checker moves made by a user since their latest roll."""
    latest_roll = last_roll_for(game, user)
    queryset = game.moves.filter(
        player=user,
        action__in=[GameMove.Action.MOVE, GameMove.Action.BEAR_OFF],
    )
    if latest_roll:
        queryset = queryset.filter(pk__gt=latest_roll.pk)
    return queryset.order_by("created_at", "pk")


def checker_move_events_for_current_roll(
    events: list[dict[str, Any]], player_id: int
) -> list[dict[str, Any]]:
    """Return one player's checker events after their latest recorded roll."""
    latest_position_pk = max(
        (
            event["pk"]
            for event in events
            if event["action"] == GameMove.Action.POSITION_SET
        ),
        default=None,
    )
    latest_roll_pk = max(
        (
            event["pk"]
            for event in events
            if event["player_id"] == player_id
            and event["action"] == GameMove.Action.ROLL
            and (latest_position_pk is None or event["pk"] > latest_position_pk)
        ),
        default=None,
    )
    return [
        event
        for event in events
        if event["player_id"] == player_id
        and event["action"] in [GameMove.Action.MOVE, GameMove.Action.BEAR_OFF]
        and (latest_roll_pk is None or event["pk"] > latest_roll_pk)
    ]


def move_marker_player(game: Game, viewer: Any) -> Any | None:
    """Return whose moved checkers should be highlighted for a viewer."""
    if game.status != Game.Status.ACTIVE or not game.color_for(viewer):
        return None

    if game.current_player_id == viewer.id:
        return viewer if game.has_rolled else game.opponent_for(viewer)
    if game.has_rolled:
        return game.current_player
    return None


def last_move_markers(game: Game, viewer: Any) -> list[MarkerPayload]:
    """Group all moved-checker highlights visible to the viewer."""
    return last_move_markers_from_events(game, viewer, game_history(game))


def last_move_markers_from_events(
    game: Game, viewer: Any, events: list[dict[str, Any]]
) -> list[MarkerPayload]:
    """Group visible highlights using the history already loaded for a projection."""
    marker_player = move_marker_player(game, viewer)
    if not marker_player:
        return []

    color = game.color_for(marker_player)
    markers_by_target: dict[int, MarkerPayload] = {}
    for event in checker_move_events_for_current_roll(events, marker_player.id):
        if event["target_point"] is None:
            continue
        marker = markers_by_target.setdefault(
            event["target_point"],
            {
                "player": player_payload(marker_player),
                "color": color,
                "target": event["target_point"],
                "count": 0,
                "moves": [],
            },
        )
        marker["count"] += 1
        marker["moves"].append(
            {
                "id": event["pk"],
                "source": event["source_point"],
                "target": event["target_point"],
                "distance": event["distance"],
                "action": event["action"],
            }
        )

    return list(markers_by_target.values())


def last_move_steps(game: Game, viewer: Any) -> list[MovePayload]:
    """Return visible checker moves in chronological order for UI animation."""
    return last_move_steps_from_events(game, viewer, game_history(game))


def last_move_steps_from_events(
    game: Game, viewer: Any, events: list[dict[str, Any]]
) -> list[MovePayload]:
    """Return visible animation steps from the shared projection history."""
    marker_player = move_marker_player(game, viewer)
    if not marker_player:
        return []

    color = game.color_for(marker_player)
    return [
        {
            "id": move["pk"],
            "player": player_payload(marker_player),
            "color": color,
            "source": move["source_point"],
            "target": move["target_point"],
            "distance": move["distance"],
            "action": move["action"],
        }
        for move in checker_move_events_for_current_roll(events, marker_player.id)
    ]


def last_move_marker(game: Game, viewer: Any) -> MarkerPayload | None:
    """Return the final visible move marker for legacy frontend callers."""
    markers = last_move_markers(game, viewer)
    return markers[-1] if markers else None


def quick_notification_payload(
    notification: GameNotification,
) -> NotificationPayload:
    """Return a quick-notification payload for browser rendering."""
    return {
        "id": notification.id,
        "text": notification.text,
        "sender": player_payload(notification.sender),
        "created_at": datetime_payload(notification.created_at),
    }


def quick_notifications_for_viewer(
    game: Game,
    viewer: Any,
    *,
    enabled: bool | None = None,
    display_ms: int | None = None,
) -> list[NotificationPayload]:
    """Return recent notifications addressed to the viewer."""
    if enabled is None:
        enabled = backgammon_quick_notifications_enabled()
    if not enabled or game.status != Game.Status.ACTIVE or not game.color_for(viewer):
        return []
    if display_ms is None:
        display_ms = backgammon_notification_display_ms()
    visible_since = timezone.now() - timedelta(milliseconds=display_ms)
    notifications = (
        game.notifications.select_related("sender")
        .filter(recipient=viewer, created_at__gte=visible_since)
        .order_by("created_at", "pk")
    )
    return [quick_notification_payload(notification) for notification in notifications]


def quick_notification_options() -> list[dict[str, str]]:
    """Return admin-configured notification controls in display order."""
    return [
        {"text": item["text"], "emoji": item["emoji"]}
        for item in QuickNotificationPreset.objects.values("text", "emoji")
    ]


def create_quick_notification(
    game: Game,
    sender: Any,
    text: str,
) -> GameNotification:
    """Persist a predefined quick notification for the sender's opponent."""
    if not backgammon_quick_notifications_enabled():
        raise GameError("Быстрые уведомления выключены.")
    if game.status != Game.Status.ACTIVE:
        raise GameError("Уведомления доступны только в активной игре.")
    if not game.color_for(sender):
        raise GameError("Вы не участвуете в этой игре.")
    recipient = game.opponent_for(sender)
    if not recipient:
        raise GameError("Некому отправить уведомление.")
    normalized_text = (text or "").strip()
    if not QuickNotificationPreset.objects.filter(text=normalized_text).exists():
        raise GameError("Неизвестное быстрое уведомление.")
    notification = GameNotification.objects.create(
        game=game,
        sender=sender,
        recipient=recipient,
        text=normalized_text,
    )
    game.save(update_fields=["updated_at"])
    return notification


def common_game_projection(context: GameProjectionContext) -> dict[str, Any]:
    """Build the status-independent portion of the browser state contract."""
    game = context.game
    viewer_color = context.viewer_color
    return {
        "id": game.id,
        "party_number": game.party_number,
        "status": game.status,
        "victory_type": game.victory_type,
        "white_player": player_payload(game.white_player),
        "black_player": player_payload(game.black_player),
        "planned_opponent": player_payload(game.planned_opponent),
        "current_player": player_payload(game.current_player),
        "winner": player_payload(game.winner),
        "viewer_color": viewer_color,
        "viewer_color_name": color_name(viewer_color) if viewer_color else None,
        "created_at": datetime_payload(game.created_at),
        "updated_at": datetime_payload(game.updated_at),
        "started_at": datetime_payload(game.started_at),
        "finished_at": datetime_payload(game.finished_at),
        "double_rolls": {
            color: context.dice_statistics[color]["double_rolls"]
            for color in Game.Color.values
        },
        "dice_statistics": context.dice_statistics,
        "skipped_turns": {
            color: context.skipped_statistics[color]["turns"]
            for color in Game.Color.values
        },
        "skipped_moves": {
            color: context.skipped_statistics[color]["moves"]
            for color in Game.Color.values
        },
        "skipped_points": {
            color: context.skipped_statistics[color]["points"]
            for color in Game.Color.values
        },
        "checker_count": game.checker_count,
        "doubles_only": game.doubles_only,
        "board": game.board,
        "borne_off": game.borne_off,
        "show_borne_off": any(
            all_checkers_in_home(game.board, game.borne_off, color, game.checker_count)
            for color in Game.Color
        ),
        "dice": game.dice,
        "remaining_moves": game.remaining_moves,
        "has_rolled": game.has_rolled,
        "turn_number": game.turn_number,
    }


def inactive_game_projection(context: GameProjectionContext) -> dict[str, Any]:
    """Build fields shared by waiting and immutable finished games."""
    return {
        "can_surrender": False,
        "surrender_mars_available": False,
        "blocking_event": False,
        "blocking_event_points": [],
        "can_roll": False,
        "can_end_turn": False,
        "can_undo": False,
        "can_send_quick_notifications": False,
        "notification_display_ms": context.runtime_settings.notification_display_ms,
        "quick_notifications": [],
        "last_move_marker": None,
        "last_move_markers": [],
        "last_move_steps": [],
        "legal_moves": [],
    }


def waiting_game_projection(context: GameProjectionContext) -> dict[str, Any]:
    """Build the waiting-game portion of the existing state contract."""
    return inactive_game_projection(context)


def finished_game_projection(context: GameProjectionContext) -> dict[str, Any]:
    """Build the immutable finished-game portion without active-game work."""
    return inactive_game_projection(context)


def active_game_projection(context: GameProjectionContext) -> dict[str, Any]:
    """Build fields that depend on the viewer's current active turn."""
    game = context.game
    viewer = context.viewer
    viewer_color = context.viewer_color
    viewer_moves = legal_moves(game, viewer)
    viewer_blocking_event = (
        game.current_player_id == viewer.id
        and game.has_rolled
        and viewer_color is not None
        and has_blocking_event(game.board, viewer_color)
    )
    last_move_markers_payload = last_move_markers_from_events(
        game, viewer, context.events
    )
    last_move_steps_payload = last_move_steps_from_events(game, viewer, context.events)
    can_send_quick_notifications = (
        context.runtime_settings.quick_notifications_enabled
        and bool(viewer_color)
        and bool(game.opponent_for(viewer))
    )
    return {
        "can_surrender": bool(viewer_color) and bool(game.opponent_for(viewer)),
        "surrender_mars_available": surrender_mars_available(game, viewer),
        "blocking_event": viewer_blocking_event,
        "blocking_event_points": (
            blocking_event_points(game.board, viewer_color)
            if viewer_blocking_event and viewer_color is not None
            else []
        ),
        "can_roll": game.current_player_id == viewer.id and not game.has_rolled,
        "can_end_turn": (
            game.current_player_id == viewer.id
            and game.has_rolled
            and not viewer_moves
            and not viewer_blocking_event
        ),
        "can_undo": can_undo_last_move_from_events(game, viewer, context.events),
        "can_send_quick_notifications": can_send_quick_notifications,
        "notification_display_ms": context.runtime_settings.notification_display_ms,
        "quick_notifications": quick_notifications_for_viewer(
            game,
            viewer,
            enabled=context.runtime_settings.quick_notifications_enabled,
            display_ms=context.runtime_settings.notification_display_ms,
        ),
        "last_move_marker": (
            last_move_markers_payload[-1] if last_move_markers_payload else None
        ),
        "last_move_markers": last_move_markers_payload,
        "last_move_steps": last_move_steps_payload,
        "legal_moves": viewer_moves,
    }


def serialize_game(game: Game, viewer: Any) -> dict[str, Any]:
    """Serialize a game through its common and status-specific projections."""
    runtime_settings = backgammon_game_runtime_settings(
        finished=game.status == Game.Status.FINISHED
    )
    if (
        game.status == Game.Status.FINISHED
        and isinstance(game.finished_dice_statistics, dict)
        and isinstance(game.finished_skipped_statistics, dict)
    ):
        events = (
            effective_game_history(game_history(game))
            if runtime_settings.debug_tools
            else []
        )
        dice_statistics = game.finished_dice_statistics
        skipped_statistics = game.finished_skipped_statistics
    else:
        events = effective_game_history(game_history(game))
        dice_statistics, skipped_statistics = history_statistics(game, events)
    context = GameProjectionContext(
        game=game,
        viewer=viewer,
        viewer_color=game.color_for(viewer),
        runtime_settings=runtime_settings,
        events=events,
        dice_statistics=dice_statistics,
        skipped_statistics=skipped_statistics,
    )
    payload = common_game_projection(context)
    if game.status == Game.Status.ACTIVE:
        payload.update(active_game_projection(context))
    elif game.status == Game.Status.WAITING:
        payload.update(waiting_game_projection(context))
    else:
        payload.update(finished_game_projection(context))
    if runtime_settings.debug_tools:
        payload["debug_move_history"] = list(
            {
                "action": event["action"],
                "dice": event["dice"],
                "player_id": event["player_id"],
                "distance": event["distance"],
            }
            for event in context.events
            if event["action"] != GameMove.Action.POSITION_SET
        )
    return payload


def can_undo_last_move(game: Game, user: Any) -> bool:
    """Return whether a viewer may undo their latest move in this turn."""
    return can_undo_last_move_from_events(
        game, user, effective_game_history(game_history(game))
    )


def can_undo_last_move_from_events(
    game: Game, user: Any, events: list[dict[str, Any]]
) -> bool:
    """Return undo capability from the projection's already loaded history."""
    if (
        game.status != Game.Status.ACTIVE
        or game.current_player_id != user.id
        or not game.has_rolled
    ):
        return False
    latest_move = events[-1] if events else None
    return bool(
        latest_move
        and latest_move["player_id"] == user.id
        and latest_move["action"] in [GameMove.Action.MOVE, GameMove.Action.BEAR_OFF]
    )


def create_roll(game: Game, user: Any) -> list[int]:
    """Roll dice for the current player and persist available moves."""
    if game.status != Game.Status.ACTIVE:
        raise GameError("Игра еще не активна или уже завершена.")
    if game.current_player_id != user.id:
        raise GameError("Сейчас ход другого игрока.")
    if game.has_rolled:
        raise GameError("Кубики уже брошены.")

    dice = roll_dice_for_game(game, user)
    game.dice = dice
    game.remaining_moves = [dice[0]] * 4 if dice[0] == dice[1] else dice[:]
    game.has_rolled = True
    update_fields = ["dice", "remaining_moves", "has_rolled", "updated_at"]
    if game.started_at is None:
        game.started_at = timezone.now()
        update_fields.append("started_at")
    game.save(update_fields=update_fields)
    record_game_event(game, user, GameMove.Action.ROLL, dice=dice)
    return dice


def switch_turn(game: Game) -> None:
    """Advance the game to the opponent and clear turn-local state."""
    next_player = game.opponent_for(game.current_player)
    game.current_player = next_player
    game.dice = []
    game.remaining_moves = []
    game.has_rolled = False
    game.head_moves_this_turn = 0
    game.turn_number += 1


def update_stats(game: Game, winner: Any) -> None:
    """Increment aggregate stats after a finished game."""
    loser = game.opponent_for(winner)
    winner_stats, _ = PlayerStats.objects.get_or_create(user=winner)
    loser_stats, _ = PlayerStats.objects.get_or_create(user=loser)

    PlayerStats.objects.filter(pk=winner_stats.pk).update(
        games_played=F("games_played") + 1,
        wins=F("wins") + 1,
        oin_wins=F("oin_wins")
        + (1 if game.victory_type == Game.VictoryType.OIN else 0),
        mars_wins=F("mars_wins")
        + (1 if game.victory_type == Game.VictoryType.MARS else 0),
    )
    PlayerStats.objects.filter(pk=loser_stats.pk).update(
        games_played=F("games_played") + 1,
        losses=F("losses") + 1,
        oin_losses=F("oin_losses")
        + (1 if game.victory_type == Game.VictoryType.OIN else 0),
        mars_losses=F("mars_losses")
        + (1 if game.victory_type == Game.VictoryType.MARS else 0),
    )


def surrender_game(
    game: Game, loser: Any, requested_victory_type: str | None = None
) -> None:
    """Finish an active game when a player resigns."""
    if game.status != Game.Status.ACTIVE:
        raise GameError("Сдаться можно только в активной игре.")
    if not game.color_for(loser):
        raise GameError("Вы не участвуете в этой игре.")
    winner = game.opponent_for(loser)
    if not winner:
        raise GameError("У этой игры еще нет соперника.")

    victory_type = Game.VictoryType.OIN
    if requested_victory_type == Game.VictoryType.MARS:
        if not surrender_mars_available(game, loser):
            raise GameError("Марс при сдаче доступен только при блоке из 6 пунктов.")
        victory_type = Game.VictoryType.MARS

    game.mark_finished(winner, victory_type)
    game.dice = []
    game.remaining_moves = []
    game.has_rolled = False
    update_stats(game, winner)
    game.save()
    record_game_event(game, loser, GameMove.Action.FINISH, dice=[])
    persist_finished_statistics(game)


def apply_move(game: Game, user: Any, source_point: int, distance: int) -> None:
    """Apply one validated checker move or bear-off to the board."""
    color = game.color_for(user)
    move = validate_move(game, user, source_point, distance)
    if color is None:
        raise GameError("Вы не участвуете в этой игре.")
    dice_before_move = game.dice[:]

    remove_checker(game.board, source_point)
    if move["action"] == GameMove.Action.BEAR_OFF:
        game.borne_off[color] = game.borne_off.get(color, 0) + 1
    else:
        add_checker(game.board, move["target_point"], color)

    game.remaining_moves.remove(distance)
    if source_point == HEADS[color]:
        game.head_moves_this_turn += 1

    if game.borne_off.get(color, 0) >= game.checker_count:
        loser_color = opponent_color(color)
        victory_type = (
            Game.VictoryType.MARS
            if game.borne_off.get(loser_color, 0) == 0
            else Game.VictoryType.OIN
        )
        game.mark_finished(user, victory_type)
        update_stats(game, user)

    game.save()
    record_game_event(
        game,
        user,
        move["action"],
        dice=dice_before_move,
        source_point=source_point,
        target_point=move["target_point"],
        distance=distance,
    )

    if game.status == Game.Status.FINISHED:
        record_game_event(game, user, GameMove.Action.FINISH, dice=game.dice)
        persist_finished_statistics(game)


def last_roll_event_for(
    events: list[dict[str, Any]], user_id: int
) -> dict[str, Any] | None:
    """Return the latest effective roll after the latest position boundary."""
    latest_position_pk = max(
        (
            event["pk"]
            for event in events
            if event["action"] == GameMove.Action.POSITION_SET
        ),
        default=None,
    )
    return next(
        (
            event
            for event in reversed(events)
            if event["player_id"] == user_id
            and event["action"] == GameMove.Action.ROLL
            and (latest_position_pk is None or event["pk"] > latest_position_pk)
        ),
        None,
    )


def last_roll_for(game: Game, user: Any) -> GameMove | None:
    """Return the latest effective roll for callers that need a model row."""
    event = last_roll_event_for(effective_game_history(game_history(game)), user.id)
    return game.moves.filter(pk=event["pk"]).first() if event else None


def restore_head_moves_count(
    game: Game,
    user: Any,
    undone_move: GameMove,
    events: list[dict[str, Any]],
) -> None:
    """Recompute head moves from the current effective turn before appending undo."""
    color = game.color_for(user)
    if color is None:
        raise GameError("Вы не участвуете в этой игре.")
    latest_roll = last_roll_event_for(events, user.id)
    if not latest_roll:
        game.head_moves_this_turn = 0
        return

    game.head_moves_this_turn = sum(
        1
        for event in checker_move_events_for_current_roll(events, user.id)
        if event["pk"] != undone_move.pk and event["source_point"] == HEADS[color]
    )


def undo_last_move(game: Game, user: Any) -> None:
    """Undo the user's latest checker move during their unfinished turn."""
    if game.status != Game.Status.ACTIVE:
        raise GameError("Завершенную игру нельзя откатить.")
    if game.current_player_id != user.id or not game.has_rolled:
        raise GameError("Отменить ход можно только до завершения вашего текущего хода.")
    events = effective_game_history(game_history(game))
    latest_event = events[-1] if events else None
    if not latest_event or latest_event["player_id"] != user.id:
        raise GameError("Отменить можно только ваш последний ход.")
    if latest_event["action"] not in [GameMove.Action.MOVE, GameMove.Action.BEAR_OFF]:
        raise GameError("Последнее действие нельзя отменить.")
    latest_move = game.moves.get(pk=latest_event["pk"])
    if latest_move.source_point is None or latest_move.distance is None:
        raise GameError("Не удалось отменить некорректный ход.")

    color = game.color_for(user)
    if not color:
        raise GameError("Вы не участвуете в этой игре.")

    if not game.dice:
        latest_roll = last_roll_event_for(events, user.id)
        game.dice = latest_move.dice or (
            latest_roll["dice"] if latest_roll else [latest_move.distance]
        )

    if latest_move.action == GameMove.Action.BEAR_OFF:
        if game.borne_off.get(color, 0) <= 0:
            raise GameError("Не удалось отменить выброс шашки.")
        game.borne_off[color] -= 1
        add_checker(game.board, latest_move.source_point, color)
    else:
        if latest_move.target_point is None or not point_has_color(
            game.board, latest_move.target_point, color
        ):
            raise GameError("Не удалось найти шашку для отката.")
        remove_checker(game.board, latest_move.target_point)
        add_checker(game.board, latest_move.source_point, color)

    game.remaining_moves.append(latest_move.distance)
    restore_head_moves_count(game, user, latest_move, events)
    game.save()
    record_game_event(
        game,
        user,
        GameMove.Action.UNDO,
        dice=game.dice,
        metadata={"reverted_action": latest_move.action},
        reverted_move=latest_move,
    )


def finish_blocked_turn(game: Game, user: Any) -> None:
    """Finish the current turn when the player has no legal moves left."""
    if game.status != Game.Status.ACTIVE:
        raise GameError("Игра еще не активна или уже завершена.")
    if game.current_player_id != user.id:
        raise GameError("Сейчас ход другого игрока.")
    if not game.has_rolled:
        raise GameError("Кубики еще не брошены.")
    color = game.color_for(user)
    if not color:
        raise GameError("Вы не участвуете в этой игре.")
    if has_blocking_event(game.board, color):
        raise GameError(
            "Нельзя завершить ход: разбейте блок из 6 пунктов без шашки соперника впереди."
        )
    if legal_moves(game, user):
        raise GameError("У вас еще есть допустимые ходы.")

    switch_turn(game)
    game.save()
