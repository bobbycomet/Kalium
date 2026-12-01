"""Game detection entry point."""

from __future__ import annotations

from kalium.game_finder.models import GameScanResult


def detect_all_games() -> GameScanResult:
    games = []
    steam_count = heroic_count = bottles_count = 0
    try:
        from kalium.game_finder.steam_games import detect_steam_games
        sg = detect_steam_games()
        games.extend(sg)
        steam_count = len(sg)
    except Exception:
        pass
    try:
        from kalium.game_finder.heroic import detect_heroic_games
        hg = detect_heroic_games()
        games.extend(hg)
        heroic_count = len(hg)
    except Exception:
        pass
    try:
        from kalium.game_finder.bottles import detect_bottles_games
        bg = detect_bottles_games()
        games.extend(bg)
        bottles_count = len(bg)
    except Exception:
        pass

    # A game can be visible through more than one launcher. Keep the first
    # detected copy, preferably Steam, and expose it only once to the UI.
    deduplicated = []
    seen_paths: set[str] = set()
    seen_names: set[str] = set()
    try:
        from kalium.game_finder.known_games import find_by_title

        for game in games:
            try:
                canon_path = str(game.install_path.resolve())
            except (OSError, RuntimeError):
                canon_path = str(game.install_path)
            known = find_by_title(game.name)
            canon_name = known.name if known else " ".join(game.name.lower().split())
            if canon_path in seen_paths or canon_name in seen_names:
                continue
            seen_paths.add(canon_path)
            seen_names.add(canon_name)
            deduplicated.append(game)
    except Exception:
        deduplicated = games
    return GameScanResult(
        games=deduplicated,
        steam_count=steam_count,
        heroic_count=heroic_count,
        bottles_count=bottles_count,
    )
