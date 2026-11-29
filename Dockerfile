# syntax=docker/dockerfile:1.7
ARG BASE_IMAGE=debian:13-slim@sha256:8aa5a7bf5a1955bddbe7d74fcdd0b91ab30e74362a8b73af672b0481b35b44a0

FROM ${BASE_IMAGE} AS build

ARG POSTFIX_VERSION
ARG POSTFIX_SHA256
ARG POSTFIX_MIRROR=https://postfix.mirrors.ovh.net/postfix-release

ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        build-essential \
        ca-certificates \
        curl \
        gnupg \
        liblmdb-dev \
        libsasl2-dev \
        libssl-dev \
        m4 \
        pkg-config \
    && rm -rf /var/lib/apt/lists/*

COPY keys/wietse.gpg /tmp/wietse.gpg
COPY scripts/fetch-postfix.sh /usr/local/bin/fetch-postfix
RUN chmod 0755 /usr/local/bin/fetch-postfix \
    && fetch-postfix "$POSTFIX_VERSION" "$POSTFIX_SHA256" /tmp/postfix.tar.gz \
    && mkdir /src \
    && tar -xzf /tmp/postfix.tar.gz -C /src --strip-components=1 \
    && rm -f /tmp/postfix.tar.gz /tmp/postfix.tar.gz.gpg2 /tmp/wietse.gpg

WORKDIR /src
RUN make makefiles \
        CCARGS="-DHAS_SSL -DUSE_TLS -DHAS_SASL -DUSE_SASL_AUTH -DHAS_LMDB -DNO_DB -DNO_NIS -I/usr/include -I/usr/include/sasl -D_FORTIFY_SOURCE=2 -fstack-protector-strong -fstack-clash-protection" \
        AUXLIBS="-lssl -lcrypto -lsasl2 -Wl,-z,relro,-z,now,-z,noexecstack" \
        AUXLIBS_LMDB="-llmdb" \
        OPT="-O2" \
        DEBUG= \
        pie=yes \
        shared=yes \
        default_database_type=lmdb \
        default_cache_db_type=lmdb \
        shlib_directory=/usr/lib/postfix \
        command_directory=/usr/sbin \
        config_directory=/etc/postfix \
        daemon_directory=/usr/libexec/postfix \
        data_directory=/var/lib/postfix \
        html_directory=no \
        mailq_path=/usr/bin/mailq \
        manpage_directory=/usr/share/man \
        newaliases_path=/usr/bin/newaliases \
        queue_directory=/var/spool/postfix \
        readme_directory=no \
        sendmail_path=/usr/sbin/sendmail \
        mail_owner=postfix \
        setgid_group=postdrop \
    && make -j"$(nproc)" \
    && make non-interactive-package install_root=/stage \
        shlib_directory=/usr/lib/postfix \
        command_directory=/usr/sbin \
        config_directory=/etc/postfix \
        daemon_directory=/usr/libexec/postfix \
        data_directory=/var/lib/postfix \
        html_directory=no \
        mailq_path=/usr/bin/mailq \
        manpage_directory=/usr/share/man \
        newaliases_path=/usr/bin/newaliases \
        queue_directory=/var/spool/postfix \
        readme_directory=no \
        sendmail_path=/usr/sbin/sendmail \
        mail_owner=postfix \
        setgid_group=postdrop \
    && rm -rf /stage/usr/share/doc/postfix/proto

FROM ${BASE_IMAGE} AS runtime

ARG POSTFIX_VERSION

ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        liblmdb0 \
        libsasl2-2 \
        libsasl2-modules \
        libssl3t64 \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --system --gid 10000 postfix \
    && groupadd --system --gid 10001 postdrop \
    && useradd --system --uid 10000 --gid postfix \
        --home-dir /var/spool/postfix --no-create-home \
        --shell /usr/sbin/nologin postfix

COPY --from=build /stage/ /
COPY LICENSE /usr/share/doc/postfix/LICENSE
COPY config/main.cf /etc/postfix/main.cf
COPY config/master.cf /etc/postfix/master.cf
COPY scripts/docker-entrypoint.sh /usr/local/bin/docker-entrypoint

RUN chmod 0755 /usr/local/bin/docker-entrypoint \
    && cp /etc/postfix/aliases /etc/aliases \
    && postfix set-permissions \
    && newaliases \
    && postfix check

VOLUME ["/var/spool/postfix", "/var/lib/postfix"]
EXPOSE 25

LABEL org.opencontainers.image.title="Postfix container image" \
      org.opencontainers.image.description="Containerized Postfix built from verified upstream source" \
      org.opencontainers.image.source="https://github.com/JensErat/docker-postfix" \
      org.opencontainers.image.licenses="EPL-2.0 OR IPL-1.0" \
      org.opencontainers.image.version="${POSTFIX_VERSION}"

ENTRYPOINT ["/usr/local/bin/docker-entrypoint"]
CMD []
