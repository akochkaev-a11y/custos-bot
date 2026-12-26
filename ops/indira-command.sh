#!/usr/bin/env bash
set -euo pipefail
umask 077
task_dir=$(mktemp -d /var/lib/atolin-download-diagnosis.XXXXXX)
date -u
printf 'PRIVATE_DIAGNOSTICS=%s\n' "$task_dir"
for service in atolin-assistant nginx geostrategy geostrategy-apk; do
  printf 'SERVICE %s ' "$service"
  systemctl is-active "$service" || true
done
printf 'LISTENERS\n'
ss -ltn '( sport = :22 or sport = :80 or sport = :443 or sport = :3001 )'
if nginx -t > "$task_dir/nginx-test.log" 2>&1; then
  printf 'NGINX_CONFIG=valid\n'
else
  printf 'NGINX_CONFIG=invalid_details_retained_privately\n'
fi
nginx -T > "$task_dir/nginx-config.txt" 2>&1 || true
curl --silent --show-error --connect-timeout 3 --max-time 5 http://127.0.0.1:3001/health -o "$task_dir/health.body" -w 'BACKEND_HTTP=%{http_code}\n' || true
for name in 87.228.13.236 87-228-13-236.sslip.io; do
  cert="/etc/letsencrypt/live/$name/fullchain.pem"
  if test -r "$cert"; then
    printf 'CERTIFICATE %s\n' "$name"
    openssl x509 -in "$cert" -noout -dates -ext subjectAltName -fingerprint -sha256
  fi
done
python3 - <<'PY'
import json,pathlib
root=pathlib.Path('/var/lib/atolin-downloads/current')
print('DOWNLOAD_CURRENT_EXISTS',root.exists())
if root.exists():
    print('DOWNLOAD_CURRENT_PATH',str(root.resolve()))
    manifest=root/'manifest.json'
    if manifest.exists():
        data=json.loads(manifest.read_text())
        print('DOWNLOAD_MANIFEST',json.dumps({k:data.get(k) for k in ('package','versionCode','versionName','sha256','size','certificateSha256','sourceCommit')}))
    apk=root/'Atolin-Assistant.apk'
    print('APK_EXISTS',apk.exists())
    if apk.exists():print('APK_SIZE',apk.stat().st_size)
PY
printf 'DOWNLOAD_SYNC_TIMER '
systemctl is-active atolin-download-sync.timer || true
journalctl -u nginx -u atolin-download-sync.service --since '2 hours ago' --no-pager > "$task_dir/service-journal.log" 2>&1 || true
df -h /var/lib/atolin-downloads
free -m
printf 'Diagnosis finished without restarting services.\n'
