#!/usr/bin/with-contenv sh
# with-contenv imports the container environment (SUPERVISOR_TOKEN etc.)
# that s6 otherwise strips. Options are read by the server from
# /data/options.json (written by Supervisor).
exec python3 /app/server.py
