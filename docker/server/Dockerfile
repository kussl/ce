# syntax=docker/dockerfile:1
#
# egserver - the experiment server. Ubuntu + nginx + PHP 8.5-FPM + MariaDB +
# WordPress + the monitor stack (monitor.py, manager/).
#
# Build context is the repo root, so manager/ and monitor.py are available.
# docker/server/build-server.sh is the front end, every ARG below has a flag.

ARG BASE_IMAGE=ubuntu:26.04
FROM ${BASE_IMAGE}

ARG WP_VERSION=7.1.5
ARG WP_CLI_URL=https://raw.githubusercontent.com/wp-cli/builds/gh-pages/phar/wp-cli.phar

# Pin suffixes. "=1.28.3-2ubuntu1.14" pins that exact build, an empty string
# lets apt take the current one. build-server.sh sets these, --no-pin clears them.
ARG NGINX_PIN=
ARG PHP_PIN=
ARG MARIADB_PIN=

ENV DEBIAN_FRONTEND=noninteractive
ENV EG_WP_URL=http://127.0.0.1
ENV EG_WP_TITLE="eg experiment"
ENV EG_WP_DB=wp_test
ENV EG_WP_USER=wp_user
ENV EG_WP_PASS=changeme
ENV EG_WP_ADMIN=admin
ENV EG_WP_ADMIN_PASS=changeme
ENV EG_WP_ADMIN_EMAIL=admin@example.com

RUN apt-get update && apt-get install -y --no-install-recommends \
        nginx${NGINX_PIN} \
        mariadb-server${MARIADB_PIN} \
        mariadb-client${MARIADB_PIN} \
        php8.5-fpm${PHP_PIN} \
        php8.5-cli${PHP_PIN} \
        php8.5-mysql${PHP_PIN} \
        php8.5-curl${PHP_PIN} \
        php8.5-gd${PHP_PIN} \
        php8.5-mbstring${PHP_PIN} \
        php8.5-xml${PHP_PIN} \
        python3 \
        python3-yaml \
        python3-psutil \
        openssh-server \
        sudo \
        rsync \
        curl \
        unzip \
        git \
        ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Server configs, taken byte-for-byte from the running egserver container.
COPY manager/nginx_default.conf /etc/nginx/nginx.conf
COPY docker/server/seeds/wordpress-site.conf /etc/nginx/sites-available/wordpress
COPY docker/server/seeds/www.conf /etc/php/8.5/fpm/pool.d/www.conf
COPY docker/server/seeds/50-server.cnf /etc/mysql/mariadb.conf.d/50-server.cnf
RUN rm -f /etc/nginx/sites-enabled/default \
    && ln -sf /etc/nginx/sites-available/wordpress /etc/nginx/sites-enabled/wordpress

# The monitor stack, baked in. update_server.py keeps it in sync afterwards.
RUN mkdir -p /home/ubuntu/eg
COPY monitor.py /home/ubuntu/eg/monitor.py
COPY manager/ /home/ubuntu/eg/manager/
RUN chown -R ubuntu:ubuntu /home/ubuntu/eg

# wp-cli and the WordPress files. The database and the admin user are created
# on first start by the entrypoint.
RUN curl -fsSL ${WP_CLI_URL} -o /usr/local/bin/wp && chmod 755 /usr/local/bin/wp
RUN curl -fsSL "https://wordpress.org/wordpress-${WP_VERSION}.zip" -o /tmp/wp.zip \
    && unzip -q /tmp/wp.zip -d /var/www \
    && rm /tmp/wp.zip \
    && chown -R www-data:www-data /var/www/wordpress

RUN ssh-keygen -A \
    && mkdir -p /run/sshd /etc/egserver_keys \
    && echo 'ubuntu ALL=(ALL) NOPASSWD:ALL' > /etc/sudoers.d/ubuntu \
    && chmod 440 /etc/sudoers.d/ubuntu

# Provenance: what this image actually contains.
RUN { echo "built: $(date -u)"; nginx -v 2>&1; php -v | head -1; mariadb --version; \
      wp --version 2>&1 || true; \
      dpkg -l | grep -E '^ii  (nginx|mariadb-server|php8\.5|python3|openssh-server)'; } \
      > /etc/egserver-provenance.txt

COPY docker/server/entrypoint.sh /usr/local/bin/egserver-entrypoint
RUN chmod 755 /usr/local/bin/egserver-entrypoint

ENTRYPOINT ["/usr/local/bin/egserver-entrypoint"]
