#!/usr/bin/env bash
# build-server.sh - build, install and test the eg experiment server image.
#
#   bash docker/server/build-server.sh build   --arch amd64
#   bash docker/server/build-server.sh install --arch amd64 --name egserver
#   bash docker/server/build-server.sh test    --arch amd64
#
# build   : docker build from docker/server/Dockerfile
# install : run the image, install an ssh key, wait until the services answer
# test    : run a throwaway container, check it, remove it
#
# Defaults reproduce the server the measurements came from:
# Ubuntu 26.04, nginx 1.28.3, PHP 8.5.4, MariaDB 11.8.6, WordPress 7.1.5,
# database wp_test, user wp_user, ssh on host port 2222.
#
# Exit code: 0 on success, 1 on any failure.

set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(dirname "$(dirname "$HERE")")"

ARCH="amd64"
BASE="ubuntu:26.04"
TAG=""
NAME="egserver"
WP_VERSION="7.1.5"
WP_URL="http://127.0.0.1"
WP_TITLE="eg experiment"
WP_DB="wp_test"
WP_USER="wp_user"
WP_PASS="changeme"
WP_ADMIN="admin"
WP_ADMIN_PASS="changeme"
WP_ADMIN_EMAIL="admin@example.com"
SSH_PORT=2222
HTTP_PORT=80
HTTPS_PORT=443
SSH_KEY=""
KEY_DIR="$HERE/keys"
SAVE=""
FORCE=0
KEEP=0
WAIT=90

# Pinned package versions, verified on the running egserver container.
NGINX_PIN="=1.28.3-2ubuntu1.14"
PHP_PIN="=8.5.4-0ubuntu1.6"
MARIADB_PIN="=1:11.8.6-5ubuntu0.1"

SUDO=""
FAILED=0

die() { echo "error: $*" >&2; exit 1; }

usage() {
    sed -n '2,20p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
    exit 1
}

while [ $# -gt 0 ]; do
    case "$1" in
        build|install|test) ACTION="$1"; shift ;;
        --arch) ARCH="$2"; shift 2 ;;
        --tag) TAG="$2"; shift 2 ;;
        --base) BASE="$2"; shift 2 ;;
        --name) NAME="$2"; shift 2 ;;
        --wp-version) WP_VERSION="$2"; shift 2 ;;
        --wp-url) WP_URL="$2"; shift 2 ;;
        --wp-title) WP_TITLE="$2"; shift 2 ;;
        --wp-db) WP_DB="$2"; shift 2 ;;
        --wp-user) WP_USER="$2"; shift 2 ;;
        --wp-pass) WP_PASS="$2"; shift 2 ;;
        --wp-admin) WP_ADMIN="$2"; shift 2 ;;
        --wp-admin-pass) WP_ADMIN_PASS="$2"; shift 2 ;;
        --wp-admin-email) WP_ADMIN_EMAIL="$2"; shift 2 ;;
        --ssh-port) SSH_PORT="$2"; shift 2 ;;
        --http-port) HTTP_PORT="$2"; shift 2 ;;
        --https-port) HTTPS_PORT="$2"; shift 2 ;;
        --ssh-key) SSH_KEY="$2"; shift 2 ;;
        --key-dir) KEY_DIR="$2"; shift 2 ;;
        --save) SAVE="$2"; shift 2 ;;
        --no-pin) NGINX_PIN=""; PHP_PIN=""; MARIADB_PIN=""; shift ;;
        --force) FORCE=1; shift ;;
        --keep) KEEP=1; shift ;;
        --wait) WAIT="$2"; shift 2 ;;
        -h|--help) usage ;;
        *) die "unknown argument: $1" ;;
    esac
done

[ -z "$TAG" ] && TAG="egserver:$ARCH"
if [ -z "$SSH_KEY" ]; then
    SSH_KEY="$KEY_DIR/egserver_ed25519.pub"
fi

case "$ARCH" in
    amd64|arm64) ;;
    *) die "--arch must be amd64 or arm64" ;;
esac

# docker may need sudo on some hosts.
if docker ps >/dev/null 2>&1; then
    SUDO=""
elif sudo -n docker ps >/dev/null 2>&1; then
    SUDO="sudo"
else
    die "docker is not reachable (try: sudo docker ps)"
fi

dc() { $SUDO docker "$@"; }

# A cross-arch build or run needs qemu registered in binfmt.
check_arch() {
    if [ "$ARCH" = "$(uname -m)" ]; then
        return
    fi
    if ! dc run --platform "linux/$ARCH" --rm "$BASE" uname -m >/dev/null 2>&1; then
        die "linux/$ARCH needs qemu on this host. Install it with: sudo apt-get install -y qemu-user-static binfmt-support, then sudo systemctl restart docker"
    fi
}

build() {
    check_arch
    echo "building $TAG ($ARCH) from $BASE"
    dc build --platform "linux/$ARCH" -t "$TAG" -f "$HERE/Dockerfile" "$ROOT" \
        --build-arg BASE_IMAGE="$BASE" \
        --build-arg WP_VERSION="$WP_VERSION" \
        --build-arg NGINX_PIN="$NGINX_PIN" \
        --build-arg PHP_PIN="$PHP_PIN" \
        --build-arg MARIADB_PIN="$MARIADB_PIN"
    if [ -n "$SAVE" ]; then
        dc save -o "$SAVE" "$TAG"
        echo "saved image to $SAVE"
    fi
    dc run --rm --entrypoint cat "$TAG" /etc/egserver-provenance.txt
}

# Generate the ssh key pair, then put the public half in the container.
install_key() {
    mkdir -p "$KEY_DIR"
    if [ ! -f "$SSH_KEY" ]; then
        private="${SSH_KEY%.pub}"
        ssh-keygen -q -t ed25519 -f "$private" -N "" -C "egserver"
        echo "generated key pair:"
        echo "  private: $private"
        echo "  public:  $SSH_KEY"
    fi
    dc cp "$SSH_KEY" "$NAME:/etc/egserver_keys/egserver.pub"
    dc exec "$NAME" bash -c '
        mkdir -p /home/ubuntu/.ssh
        chmod 700 /home/ubuntu/.ssh
        key=/etc/egserver_keys/egserver.pub
        if ! grep -qxF "$(cat "$key")" /home/ubuntu/.ssh/authorized_keys 2>/dev/null; then
            cat "$key" >> /home/ubuntu/.ssh/authorized_keys
        fi
        chown ubuntu:ubuntu /home/ubuntu/.ssh /home/ubuntu/.ssh/authorized_keys
        chmod 600 /home/ubuntu/.ssh/authorized_keys'
}

wait_ready() {
    for _ in $(seq 1 "$WAIT"); do
        if dc exec "$NAME" bash -c 'pgrep -x sshd >/dev/null && pgrep -x mariadbd >/dev/null && pgrep -x nginx >/dev/null && pgrep -f php-fpm >/dev/null && test -f /var/www/wordpress/.eg_installed && mariadb -e "SELECT 1" >/dev/null 2>&1'; then
            return 0
        fi
        sleep 2
    done
    return 1
}

run_container() {
    dc run -dit --init --name "$NAME" --hostname egserver \
        --restart unless-stopped \
        -p "$SSH_PORT":22 -p "$HTTP_PORT":80 -p "$HTTPS_PORT":443 \
        -e EG_WP_URL="$WP_URL" \
        -e EG_WP_TITLE="$WP_TITLE" \
        -e EG_WP_DB="$WP_DB" \
        -e EG_WP_USER="$WP_USER" \
        -e EG_WP_PASS="$WP_PASS" \
        -e EG_WP_ADMIN="$WP_ADMIN" \
        -e EG_WP_ADMIN_PASS="$WP_ADMIN_PASS" \
        -e EG_WP_ADMIN_EMAIL="$WP_ADMIN_EMAIL" \
        "$TAG"
}

install() {
    if dc ps --format '{{.Names}}' | grep -qx "$NAME"; then
        if [ "$FORCE" = 1 ]; then
            dc rm -f "$NAME"
        else
            die "$NAME is already running. Use --force to remove it, or --name to pick another."
        fi
    fi
    check_arch
    echo "running $TAG as $NAME (ssh $SSH_PORT, http $HTTP_PORT, https $HTTPS_PORT)"
    run_container
    install_key
    if ! wait_ready; then
        dc logs "$NAME" | tail -30
        die "services did not come up within ${WAIT}s"
    fi
    echo "WordPress install:"
    dc exec "$NAME" bash -c 'cd /var/www/wordpress && HOME=/root wp --allow-root core is-installed && HOME=/root wp --allow-root user list'
    dc exec "$NAME" cat /etc/egserver-provenance.txt
    echo
    echo "add to ~/.ssh/config:"
    echo "  Host egs"
    echo "    HostName 127.0.0.1"
    echo "    Port $SSH_PORT"
    echo "    User ubuntu"
    echo "    IdentityFile ${SSH_KEY%.pub}"
    echo "    IdentitiesOnly yes"
    echo "WordPress admin: $WP_ADMIN / $WP_ADMIN_PASS at $WP_URL"
}

# The checks that have to pass before the image is published.
test() {
    # Test ports avoid the live egserver container.
    NAME="egserver-test"
    SSH_PORT=2223
    HTTP_PORT=8080
    HTTPS_PORT=4443

    if dc ps --format '{{.Names}}' | grep -qx "$NAME"; then
        dc rm -f "$NAME"
    fi
    check_arch
    echo "testing $TAG as $NAME (ssh $SSH_PORT, http $HTTP_PORT)"
    run_container
    install_key
    if ! wait_ready; then
        dc logs "$NAME" | tail -30
        dc rm -f "$NAME"
        die "services did not come up within ${WAIT}s"
    fi

    check() {
        label="$1"
        cmd="$2"
        if dc exec "$NAME" bash -c "$cmd" >/dev/null 2>&1; then
            echo "  PASS  $label"
        else
            echo "  FAIL  $label"
            FAILED=1
        fi
    }

    echo "checks:"
    check "sshd running"                     'pgrep -x sshd'
    check "mariadbd running"                 'pgrep -x mariadbd'
    check "php-fpm running"                  'pgrep -f php-fpm'
    check "nginx running"                    'pgrep -x nginx'
    check "nginx config valid"               'nginx -t'
    check "php-fpm socket present"           'test -e /run/php/php8.5-fpm.sock'
    check "wordpress site enabled in nginx"  'test -e /etc/nginx/sites-enabled/wordpress'
    check "mariadb reachable"                'mariadb -e "SELECT 1"'
    check "wordpress database exists"        "mariadb -e \"SHOW DATABASES\" | grep -qx '$WP_DB'"
    check "wordpress core installed"         'cd /var/www/wordpress && HOME=/root wp --allow-root core is-installed'
    check "wordpress admin user exists"      "cd /var/www/wordpress && HOME=/root wp --allow-root user get '$WP_ADMIN'"
    check "home page returns 200"            "test \"\$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1/)\" = 200"
    check "php mysqli extension loaded"      'php -m | grep -qx mysqli'
    check "python3 yaml and psutil import"   'python3 -c "import yaml, psutil"'
    check "monitor.py deployed"              'test -f /home/ubuntu/eg/monitor.py'
    check "manager scripts deployed"         'test -f /home/ubuntu/eg/manager/nginx_manager.py && test -f /home/ubuntu/eg/manager/php_manager.py && test -f /home/ubuntu/eg/manager/mariadb_manager.py'
    check "ubuntu has passwordless sudo"     'su - ubuntu -c "sudo -n -l" >/dev/null'
    check "nginx.conf matches manager/nginx_default.conf" \
        "md5sum /etc/nginx/nginx.conf | cut -d' ' -f1 | grep -qx \"$(md5sum "$ROOT/manager/nginx_default.conf" | cut -d' ' -f1)\""
    check "www.conf matches seeds/www.conf" \
        "md5sum /etc/php/8.5/fpm/pool.d/www.conf | cut -d' ' -f1 | grep -qx \"$(md5sum "$HERE/seeds/www.conf" | cut -d' ' -f1)\""
    check "50-server.cnf matches seeds/50-server.cnf" \
        "md5sum /etc/mysql/mariadb.conf.d/50-server.cnf | cut -d' ' -f1 | grep -qx \"$(md5sum "$HERE/seeds/50-server.cnf" | cut -d' ' -f1)\""

    if ssh -o BatchMode=yes -o ConnectTimeout=6 -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -i "${SSH_KEY%.pub}" -p "$SSH_PORT" ubuntu@127.0.0.1 'echo SSH_OK' >/dev/null 2>&1; then
        echo "  PASS  ssh from this host on port $SSH_PORT"
    else
        echo "  FAIL  ssh from this host on port $SSH_PORT"
        FAILED=1
    fi

    if [ "$KEEP" = 0 ]; then
        dc rm -f "$NAME"
        echo "container $NAME removed"
    else
        echo "container $NAME left running"
    fi

    if [ "$FAILED" = 1 ]; then
        echo "test failed"
        exit 1
    fi
    echo "test passed"
}

case "${ACTION:-}" in
    build) build ;;
    install) install ;;
    test) test ;;
    *) usage ;;
esac
