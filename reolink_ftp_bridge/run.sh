#!/bin/sh
# Options are read by the server from /data/options.json (written by Supervisor).
exec python3 /app/server.py
