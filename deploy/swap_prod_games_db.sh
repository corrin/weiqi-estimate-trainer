#!/usr/bin/env bash
# Remote half of the prod games.db deploy. Runs on docketworks.site (as ubuntu).
# Swaps in /tmp/games.db.new, backing up the current DB to games.db.bak.
# Only games.db is touched — app.db (user accounts/guesses) is never modified.
# weiqi is stopped for the copy so no request reads a torn file (games.db is
# read-only to the app, but the copy is not atomic).
set -euo pipefail
sudo systemctl stop weiqi
sudo bash -c '
  set -euo pipefail
  cp -a /opt/weiqi/app/games.db /opt/weiqi/app/games.db.bak
  rm -f /opt/weiqi/app/games.db-wal /opt/weiqi/app/games.db-shm
  cp /tmp/games.db.new /opt/weiqi/app/games.db
  chown weiqi:weiqi /opt/weiqi/app/games.db
'
sudo systemctl start weiqi
sleep 2
echo -n "service: "; systemctl is-active weiqi
echo -n "stats:   "; curl -fsS https://weiqi.docketworks.site/api/stats; echo
