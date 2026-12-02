# Asterisk 22 LTS with PJSIP, AudioSocket and CURL, built from the official release.
FROM debian:bookworm-slim AS build
ARG ASTERISK_VERSION=22.12.0
RUN apt-get update && apt-get install -y --no-install-recommends \
        build-essential pkg-config ca-certificates curl bzip2 patch python3 \
        libedit-dev libjansson-dev libxml2-dev uuid-dev libsqlite3-dev libssl-dev \
        libcurl4-openssl-dev libsrtp2-dev \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /usr/src
RUN curl -fsSL -o asterisk.tar.gz \
        "https://github.com/asterisk/asterisk/releases/download/${ASTERISK_VERSION}/asterisk-${ASTERISK_VERSION}.tar.gz" \
    && tar xzf asterisk.tar.gz && rm asterisk.tar.gz
WORKDIR /usr/src/asterisk-${ASTERISK_VERSION}
RUN ./configure --with-pjproject-bundled > /dev/null \
    && make menuselect.makeopts > /dev/null \
    && menuselect/menuselect \
        --disable-category MENUSELECT_CORE_SOUNDS --disable-category MENUSELECT_MOH \
        --disable-category MENUSELECT_EXTRA_SOUNDS \
        --enable res_audiosocket --enable app_audiosocket --enable func_curl --enable res_curl \
        --enable func_shell --enable res_pjsip_outbound_registration \
        menuselect.makeopts \
    && make -j"$(nproc)" > /dev/null \
    && make install DESTDIR=/opt/asterisk-root > /dev/null

FROM debian:bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates gettext-base \
        libedit2 libjansson4 libxml2 libuuid1 libsqlite3-0 libssl3 libcurl4 libsrtp2-1 \
    && rm -rf /var/lib/apt/lists/*
COPY --from=build /opt/asterisk-root/ /
RUN ldconfig && mkdir -p /etc/asterisk /var/lib/asterisk /var/spool/asterisk /var/run/asterisk /var/log/asterisk
COPY conf/ /opt/akd/conf/
COPY entrypoint.sh /usr/local/bin/entrypoint.sh
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s \
    CMD asterisk -rx "pjsip show registrations" | grep -q Registered || exit 1
ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
