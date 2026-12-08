# Live Runner adapter

The adapter runs in the Fal and tool servers. Standalone servers admit sessions
from Node reservation callbacks. Control Center servers admit sessions on their
assigned app paths and runner IDs. Each session owns one backend job, and only
the SDK heartbeat renews its lease.
