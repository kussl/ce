#!/usr/bin/env bash
# entrypoint.sh - start ssh, MariaDB, php-fpm and nginx, and run the WordPress
# install the first time a fresh container comes up.
#
# Credentials come from the EG_WP_* variables that build-server.sh passes. The
# public half of the ssh key is dropped in /etc/egserver_keys at install time.
set -e

WP_URL="${EG_WP_URL:-http://127.0.0.1}"
WP_TITLE="${EG_WP_TITLE:-eg experiment}"
WP_DB="${EG_WP_DB:-wp_test}"
WP_USER="${EG_WP_USER:-wp_user}"
WP_PASS="${EG_WP_PASS:-changeme}"
WP_ADMIN="${EG_WP_ADMIN:-admin}"
WP_ADMIN_PASS="${EG_WP_ADMIN_PASS:-changeme}"
WP_ADMIN_EMAIL="${EG_WP_ADMIN_EMAIL:-admin@example.com}"

mkdir -p /run/sshd /home/ubuntu/.ssh
chown ubuntu:ubuntu /home/ubuntu/.ssh
chmod 700 /home/ubuntu/.ssh
for pub in /etc/egserver_keys/*.pub; do
    if [ -f "$pub" ]; then
        if ! grep -qxF "$(cat "$pub")" /home/ubuntu/.ssh/authorized_keys 2>/dev/null; then
            cat "$pub" >> /home/ubuntu/.ssh/authorized_keys
            chown ubuntu:ubuntu /home/ubuntu/.ssh/authorized_keys
            chmod 600 /home/ubuntu/.ssh/authorized_keys
        fi
    fi
done

service ssh start
service mariadb start
for _ in $(seq 1 60); do
    mariadb -e "SELECT 1" >/dev/null 2>&1 && break
    sleep 1
done

mariadb -e "CREATE DATABASE IF NOT EXISTS \`${WP_DB}\`; CREATE USER IF NOT EXISTS '${WP_USER}'@'localhost' IDENTIFIED BY '${WP_PASS}'; GRANT ALL PRIVILEGES ON \`${WP_DB}\`.* TO '${WP_USER}'@'localhost'; FLUSH PRIVILEGES;"

service php8.5-fpm start
service nginx start

if [ ! -f /var/www/wordpress/.eg_installed ]; then
    cd /var/www/wordpress
    if [ ! -f wp-config.php ]; then
        HOME=/root wp --allow-root config create \
            --dbname="$WP_DB" --dbuser="$WP_USER" --dbpass="$WP_PASS" \
            --dbhost=127.0.0.1
    fi
    if HOME=/root wp --allow-root core is-installed >/dev/null 2>&1; then
        echo "WordPress is already installed"
    else
        HOME=/root wp --allow-root core install \
            --url="$WP_URL" --title="$WP_TITLE" \
            --admin_user="$WP_ADMIN" --admin_password="$WP_ADMIN_PASS" \
            --admin_email="$WP_ADMIN_EMAIL"
    fi
    touch /var/www/wordpress/.eg_installed
fi

echo "egserver ready: $(nginx -v 2>&1), $(php -v | head -1), $(mariadb --version)"
sleep infinity
