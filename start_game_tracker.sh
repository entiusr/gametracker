#!/usr/bin/env bash
# Steam Deck / Linux launcher. In Desktop Mode: right-click > Properties > Permissions > "Is executable",
# then double-click (or run: bash start_game_tracker.sh). Use --report to only send this device's games.
cd "$(dirname "$0")"
exec python3 game_tracker.py "$@"
