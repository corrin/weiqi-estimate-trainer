# Ship the local games.db to prod. Only games.db is deployed; app.db (prod
# user data) is never touched. Run from Windows (uses the native ssh/scp that
# can reach the Windows ssh-agent — Git-Bash ssh cannot).
#
#   powershell -File deploy\deploy_games_db.ps1
#
$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
$snap = Join-Path $env:TEMP 'weiqi_games_snapshot.db'

# 1. Consistent snapshot of the live dev DB (safe even while phase4 is writing).
& "$repo\.venv\Scripts\python.exe" -c "import sqlite3,sys; s=sqlite3.connect(sys.argv[1]); d=sqlite3.connect(sys.argv[2]); s.backup(d); d.close(); s.close()" "$repo\games.db" "$snap"

# 2. Upload snapshot + remote swap script to the server's /tmp.
scp "$snap" ubuntu@docketworks.site:/tmp/games.db.new
scp "$PSScriptRoot\swap_prod_games_db.sh" ubuntu@docketworks.site:/tmp/

# 3. Run the swap on prod (stops weiqi, backs up, swaps games.db, starts weiqi,
#    prints service status + /api/stats).
ssh ubuntu@docketworks.site bash /tmp/swap_prod_games_db.sh
