# syntax=docker/dockerfile:1

# Versions of what the image is built from. The upstream versions are
# checked weekly by .github/workflows/upstream.yml, the base images by
# Dependabot. The base images are pinned by the digest of their multi-arch
# index: a tag moved upstream cannot change the build. Written out in each
# FROM (no ARG), so that Dependabot can update them.
# Each tag with the commit it must point to: a tag moved upstream fails the build.
ARG HDDFANCONTROL_VERSION=2.1.2
ARG HDDFANCONTROL_COMMIT=4a6de520a71d9f6e2f7434287fe5d0b28e734ff4
ARG HDIDLE_VERSION=v1.21
ARG HDIDLE_COMMIT=8f720ada2f202327495ff07948b18232259eb0a3
ARG SDPARM_VERSION=1.12
ARG SDPARM_SHA256=c4c9efafdbeb662e2f9712707ec490932bd4d010bb1129ae7a99526546eeadbe

# --- hddfancontrol, static, so the same file also ships in the bare metal tarball.
# With one change, which lets it go on while a SAS drive sleeps (docs/fan-control.md, Spin-down).
FROM alpine:3.25@sha256:deacde40308b959536d03736c06b3d40e090189155a25fe244ec5c606cf9dc2e AS hddfancontrol
ARG HDDFANCONTROL_VERSION
ARG HDDFANCONTROL_COMMIT
# A failing command inside a pipe must fail the build.
SHELL ["/bin/ash", "-eo", "pipefail", "-c"]
RUN apk add --no-cache cargo git musl-dev
COPY packaging/hddfancontrol.patch /
WORKDIR /src
RUN git clone --depth 1 --branch "${HDDFANCONTROL_VERSION}" https://github.com/desbma/hddfancontrol.git . \
 && test "$(git rev-parse HEAD)" = "${HDDFANCONTROL_COMMIT}" \
 && git apply /hddfancontrol.patch
# With an explicit --target, RUSTFLAGS reaches only the program: the proc
# macros and build scripts are built for the host and cannot be static.
ENV RUSTFLAGS="-C target-feature=+crt-static" \
    CARGO_PROFILE_RELEASE_STRIP=true
RUN target="$(rustc -vV | sed -n 's/^host: //p')" \
 && cargo build --release --locked --target "${target}" \
 && install -D "target/${target}/release/hddfancontrol" /out/hddfancontrol

# --- hd-idle, cross-compiled: Go needs no emulation for other architectures.
# With one change, which counts all the I/O of a disk (docs/fan-control.md, Spin-down).
FROM --platform=$BUILDPLATFORM golang:1.27-alpine3.25@sha256:8a75a689dd0c842764e6df05ff6d8a06fd2c2824f3668352f747bef28e6b39fa AS hdidle
ARG HDIDLE_VERSION
ARG HDIDLE_COMMIT
ARG TARGETOS
ARG TARGETARCH
ARG TARGETVARIANT
RUN apk add --no-cache git
COPY packaging/hd-idle.patch /
WORKDIR /src
RUN git clone --depth 1 --branch "${HDIDLE_VERSION}" https://github.com/adelolmo/hd-idle.git . \
 && test "$(git rev-parse HEAD)" = "${HDIDLE_COMMIT}" \
 && git apply /hd-idle.patch \
 && CGO_ENABLED=0 go test ./diskstats \
 && CGO_ENABLED=0 GOOS="${TARGETOS}" GOARCH="${TARGETARCH}" GOARM="${TARGETVARIANT#v}" \
    go build -trimpath -ldflags="-s -w" -o /out/hd-idle .

# --- sdparm: hddfancontrol uses it for the state of SAS drives. Alpine has it
# only in edge/testing, so it is built from the Debian copy of the release.
FROM alpine:3.25@sha256:deacde40308b959536d03736c06b3d40e090189155a25fe244ec5c606cf9dc2e AS sdparm
ARG SDPARM_VERSION
ARG SDPARM_SHA256
SHELL ["/bin/ash", "-eo", "pipefail", "-c"]
RUN apk add --no-cache build-base linux-headers
WORKDIR /src
RUN wget -q -O sdparm.tar.xz "https://deb.debian.org/debian/pool/main/s/sdparm/sdparm_${SDPARM_VERSION}.orig.tar.xz" \
 && echo "${SDPARM_SHA256}  sdparm.tar.xz" | sha256sum -c - \
 && tar xJf sdparm.tar.xz --strip-components=1 \
 && ./configure --quiet LDFLAGS=-static \
 && make -s \
 && install -D -s src/sdparm /out/sdparm

# --- the static programs alone, for the bare metal tarball of the release
FROM scratch AS binaries
COPY --from=hddfancontrol /out/hddfancontrol /
COPY --from=hdidle /out/hd-idle /
COPY --from=sdparm /out/sdparm /

# --- the image
FROM alpine:3.25@sha256:deacde40308b959536d03736c06b3d40e090189155a25fe244ec5c606cf9dc2e
ARG APP_VERSION=dev
# python3 and aiohttp come built from Alpine for every architecture: no
# compiler, no pip, nothing downloaded at start. Without tzdata a TZ such as
# Europe/Rome is silently UTC.
# The packages of the base image are as old as it is: apk upgrade takes what
# Alpine has fixed since. This runs again for every image that is published,
# never from a cached layer: APP_VERSION above is another one each time.
RUN apk upgrade --no-cache \
 && apk add --no-cache \
      hdparm \
      ipmitool \
      kmod \
      lm-sensors-detect \
      nvme-cli \
      openssl \
      py3-aiohttp \
      python3 \
      smartmontools \
      tini \
      tzdata
COPY --from=hddfancontrol /out/hddfancontrol /usr/local/bin/
COPY --from=hdidle /out/hd-idle /usr/local/bin/
COPY --from=sdparm /out/sdparm /usr/local/bin/
# Without this folder, a sign of udev, sensors-detect gives up when /dev/i2c-0 is missing (the module i2c-dev could
# not be loaded), before it looks for the fan chips, which are not on that bus.
RUN mkdir -p /run/udev
# The gateway (the part the network reaches) runs as this user, not root.
RUN addgroup -S -g 10001 hddfancontrol-webui \
 && adduser -S -D -H -u 10001 -G hddfancontrol-webui -h /nonexistent -s /sbin/nologin hddfancontrol-webui
COPY hddfancontrol_webui /app/hddfancontrol_webui
# The root file system can be read only: compile the bytecode now.
RUN python3 -m compileall -q /app/hddfancontrol_webui
# Unraid makes the WebUI entry of the container and its icon from the last two.
LABEL org.opencontainers.image.title="hddfancontrol_webui" \
      org.opencontainers.image.description="Fan control from drive temperatures and drive spin-down, with a web UI, for any Linux host (TrueNAS SCALE, Proxmox VE, Unraid, OpenMediaVault…)" \
      org.opencontainers.image.source="https://github.com/anto294/hddfancontrol_webui" \
      org.opencontainers.image.licenses="GPL-3.0-or-later" \
      org.opencontainers.image.version="${APP_VERSION}" \
      net.unraid.docker.webui="https://[IP]:[PORT:28462]/" \
      net.unraid.docker.icon="https://raw.githubusercontent.com/anto294/hddfancontrol_webui/main/img/logo.png"
ENV APP_VERSION=${APP_VERSION} \
    CONFIG_DIR=/config \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app
VOLUME /config
EXPOSE 28462
# Asked at the address of WEBUI_HOST, or at 127.0.0.1 when that stands for all of them; without the quotes around the
# values, as the web UI reads them (042 and 047 to tr: hadolint cannot read a quote after a backslash in the JSON).
HEALTHCHECK --interval=60s --timeout=5s --start-period=60s \
  CMD ["/bin/sh", "-c", "h=$(echo \"$WEBUI_HOST\" | tr -d '\\042\\047 '); p=$(echo \"$WEBUI_PORT\" | tr -d '\\042\\047 '); case \"${h:-::}\" in 0.0.0.0 | ::) h=127.0.0.1 ;; *:*) h=\"[$h]\" ;; esac; wget -q -O /dev/null \"http://$h:${p:-28462}/healthz\" || exit 1"]
# tini reaps the processes that hddfancontrol starts (hdparm, smartctl) and
# passes SIGTERM on, so the fans are given back when the container stops.
ENTRYPOINT ["/sbin/tini", "--"]
CMD ["python3", "-m", "hddfancontrol_webui"]
