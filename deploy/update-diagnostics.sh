#!/usr/bin/env bash
set -euo pipefail
umask 077
test "$(id -u)" -eq 0
cd -- "$(dirname -- "$0")/.."
python3 -m py_compile custos.py
# Refuse to overwrite unrelated edits on the running server.
python3 - <<'PY'
import hashlib
from pathlib import Path
current=hashlib.sha256(Path('/opt/custos/custos.py').read_bytes()).hexdigest()
incoming=hashlib.sha256(Path('custos.py').read_bytes()).hexdigest()
assert current in ('9712615991c3d403348c79d57e0489a76636d4d652b94f345127f12318804f6a',incoming), 'Server code differs; inspect before replacing'
PY
backup_dir="$(mktemp -d /var/lib/custos/diagnostic-upgrade-XXXXXXXX)"
chmod 700 "$backup_dir"
cp -p /opt/custos/custos.py "$backup_dir/custos.py"
systemctl stop custos.service
rollback() {
  install -m 644 "$backup_dir/custos.py" /opt/custos/custos.py
  systemctl restart custos.service
  echo 'CUSTOS_DIAGNOSTIC_ROLLED_BACK: previous code restored; archive retained'
}
trap rollback ERR
python3 - "$backup_dir" <<'PY'
import json,sqlite3,sys
from pathlib import Path
config=json.loads(Path('/etc/custos/config.json').read_text())
source=sqlite3.connect('file:'+config.get('data_dir','/var/lib/custos')+'/archive.sqlite3?mode=ro',uri=True)
dest=sqlite3.connect(str(Path(sys.argv[1])/'archive.sqlite3'))
source.backup(dest)
dest.close(); source.close()
print('CUSTOS_ARCHIVE_BACKUP_READY')
PY
install -m 644 custos.py /opt/custos/custos.py
runuser -u custos -- python3 - <<'PY'
import json,sys
from pathlib import Path
sys.path.insert(0,'/opt/custos')
from custos import API,Custos
config=json.loads(Path('/etc/custos/config.json').read_text())
bot=Custos(config.get('data_dir','/var/lib/custos'),API(config['token']),config['setup_code'])
assert bot.db.execute('PRAGMA quick_check').fetchone()[0]=='ok'
assert int(bot.get('owner'))>0
assert bot.db.execute("SELECT count(*) FROM sqlite_master WHERE name IN ('diagnostic_events','diagnostic_errors')").fetchone()[0]==2
bot.db.close()
print('CUSTOS_DIAGNOSTIC_SCHEMA_READY')
PY
systemctl start custos.service
sleep 15
systemctl is-active --quiet custos.service
runuser -u custos -- python3 - <<'PY'
import json,sqlite3,sys
from pathlib import Path
sys.path.insert(0,'/opt/custos')
from custos import API
config=json.loads(Path('/etc/custos/config.json').read_text())
me=API(config['token']).call('getMe')
assert me.get('username')=='custos_dialog_bot'
db=sqlite3.connect('file:'+config.get('data_dir','/var/lib/custos')+'/archive.sqlite3?mode=ro',uri=True)
assert db.execute('PRAGMA quick_check').fetchone()[0]=='ok'
print('CUSTOS_DIAGNOSTICS_ACTIVE: schema and Telegram identity verified')
print('DIAGNOSTIC_RECEIPTS',db.execute('SELECT count(*) FROM diagnostic_events').fetchone()[0])
print('PENDING_INBOX',db.execute('SELECT count(*) FROM inbox WHERE done=0').fetchone()[0])
db.close()
PY
trap - ERR
systemctl show custos.service -p ActiveState -p NRestarts -p MemoryCurrent --no-pager
