# usage-sidebar

A Claude Code mod that adds a **Claude usage** pane beside the chat in the Claude desktop app (and the terminal). It reads the local Claude Usage Monitor (`usage_monitor.py` / Claude Usage Monitor.app, default `http://127.0.0.1:8765`) and shows:

- each Claude plan limit (session, weekly, ...) as a coloured bar with its reset time
- today's estimated spend, tokens and requests, plus the top models by cost

It refreshes every minute and after each turn. `/usage-pane` reopens the pane; the address is the `monitorUrl` option.

The monitor must be running on the same computer as the Claude session, so use it in local sessions on your Mac.
