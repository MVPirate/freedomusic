#!/bin/sh
set -eu

cd /root/music-bot
chown root:root soundcloud_cookies.txt
chmod 600 soundcloud_cookies.txt
touch /var/log/refresh_cookies.log
chown root:root /var/log/refresh_cookies.log
chmod 600 /var/log/refresh_cookies.log

# OAuth access tokens can expire within an hour. The script refreshes only near expiry.
entry='*/10 * * * * cd /root/music-bot && /usr/bin/python3 backend/refresh_soundcloud_cookies.py >> /var/log/refresh_cookies.log 2>&1'
current=$(crontab -l 2>/dev/null || true)
if ! printf '%s\n' "$current" | grep -Fqx "$entry"; then
    printf '%s\n%s\n' "$current" "$entry" | crontab -
fi
