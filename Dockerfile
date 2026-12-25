# syntax=docker/dockerfile:1

ARG MISE_VERSION=2026.12.16

FROM --platform=$BUILDPLATFORM golang:1.25-bookworm AS computer-mcp-build

ARG TARGETOS TARGETARCH
WORKDIR /src/computer-mcp
COPY computer-mcp/go.mod computer-mcp/go.sum ./
RUN go mod download
COPY computer-mcp/ ./
RUN CGO_ENABLED=0 go test ./... \
    && CGO_ENABLED=0 GOOS=$TARGETOS GOARCH=$TARGETARCH go build -trimpath -ldflags="-s -w" -o /out/relay-computer-mcp ./cmd/server

FROM node:22-bookworm-slim AS playwright-mcp-build

ARG PLAYWRIGHT_MCP_VERSION=0.0.78
ENV PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD=1
WORKDIR /opt/playwright-mcp
RUN npm init --yes >/dev/null \
    && npm install --omit=dev --ignore-scripts "@playwright/mcp@${PLAYWRIGHT_MCP_VERSION}"

# The Debian package depends on a second Node.js, which the web page does not need.
FROM --platform=$BUILDPLATFORM debian:bookworm-slim AS novnc

WORKDIR /download
RUN apt-get update \
    && apt-get download novnc \
    && dpkg-deb --extract novnc_*.deb /out

FROM jdxcode/mise:${MISE_VERSION} AS mise

FROM debian:bookworm-slim

ENV DEBIAN_FRONTEND=noninteractive \
    DISPLAY=:0 \
    WIDTH=1440 \
    HEIGHT=900 \
    LANG=C.UTF-8 \
    LC_ALL=C.UTF-8 \
    XDG_RUNTIME_DIR=/run/user/1000 \
    DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus \
    NO_AT_BRIDGE=0 \
    QT_ACCESSIBILITY=1 \
    GTK_MODULES=gail:atk-bridge

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        at-spi2-core \
        build-essential \
        ca-certificates \
        chromium \
        chromium-sandbox \
        curl \
        dbus-x11 \
        fonts-dejavu-core \
        fonts-inter \
        git \
        greybird-gtk-theme \
        jq \
        mousepad \
        nginx \
        openssh-client \
        papirus-icon-theme \
        python3 \
        python3-pip \
        python3-pyatspi \
        python3-venv \
        ripgrep \
        scrot \
        ffmpeg \
        tmux \
        supervisor \
        thunar \
        unzip \
        websockify \
        x11-utils \
        x11vnc \
        xclip \
        xdg-utils \
        xdotool \
        xfce4-appfinder \
        xfce4-panel \
        xfce4-session \
        xfce4-settings \
        xfce4-terminal \
        xfdesktop4 \
        xfwm4 \
        xvfb \
    && rm -rf /var/lib/apt/lists/*

# extrepo gets its own layer: it is only needed for `relay-install repo:NAME`
# and must not invalidate the big cached apt layer above.
RUN apt-get update \
    && apt-get install -y --no-install-recommends extrepo \
    && sed -i 's/^# - /- /' /etc/extrepo/config.yaml \
    && grep -qx -- '- non-free' /etc/extrepo/config.yaml \
    && rm -rf /var/lib/apt/lists/*

RUN groupadd --gid 1000 desktop \
    && groupadd --gid 1001 relayapi \
    && groupadd --gid 1002 relayaccess \
    && useradd --uid 1000 --gid desktop --groups relayaccess --create-home --shell /bin/bash desktop \
    && useradd --uid 1001 --gid relayapi --groups relayaccess --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin relayapi \
    && install -d -o desktop -g desktop /home/desktop/Downloads /home/desktop/Desktop /home/desktop/workspace \
    && install -d /etc/relay /etc/mise /opt/relay/control /opt/relay/broker /opt/relay/web

COPY --from=computer-mcp-build /out/relay-computer-mcp /usr/local/bin/relay-computer-mcp
COPY --from=playwright-mcp-build /usr/local/bin/node /usr/local/bin/node
COPY --from=playwright-mcp-build /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/npm
COPY --from=playwright-mcp-build /opt/playwright-mcp /opt/playwright-mcp
COPY --from=novnc /out/usr/share/novnc /usr/share/novnc
COPY --from=novnc /out/usr/share/doc/novnc /usr/share/doc/novnc
COPY --from=mise /usr/local/bin/mise /usr/local/bin/mise
COPY desktop/control/ /opt/relay/control/
COPY desktop/broker/ /opt/relay/broker/
COPY desktop/config/supervisord.conf /etc/supervisor/supervisord.conf
COPY desktop/config/nginx.conf /etc/nginx/nginx.conf
COPY desktop/config/playwright.json /etc/relay/playwright.json
COPY desktop/config/playwright-init.ts /etc/relay/playwright-init.ts
COPY desktop/config/cleanup-npmrc /etc/relay/cleanup-npmrc
COPY desktop/config/chromium-relay /etc/chromium.d/relay
# A default that the user can change: the agent uses the same browser, so it
# should not offer to save the passwords a person types.
COPY desktop/config/chromium-policy.json /etc/chromium/policies/recommended/relay.json
COPY desktop/config/desktop-profile.sh /etc/profile.d/relay-desktop.sh
COPY desktop/config/mise.toml /etc/mise/config.toml
COPY desktop/scripts/ /opt/relay/scripts/
COPY desktop/home/ /opt/relay/home-template/
COPY web/ /opt/relay/web/
COPY plugin/skills/ /opt/relay/home-template/.agents/skills/

RUN chmod 0755 /opt/relay/scripts/*.sh /opt/relay/scripts/relayctl.py \
    /opt/relay/control/*.py /opt/relay/broker/*.py \
    && chown -R desktop:desktop /opt/relay/web \
    && ln -sfn ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -sfn ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
    && ln -sfn /opt/relay/broker/relay_install.py /usr/local/bin/relay-install \
    && ln -sfn /opt/relay/scripts/relayctl.py /usr/local/bin/relayctl \
    && rm -rf /etc/supervisor/conf.d \
    && rm -f /etc/nginx/sites-enabled/default

# Last, so that a new version reuses every layer above. A build from source is "dev".
ARG RELAY_VERSION=dev
ARG RELAY_REVISION=
ENV RELAY_VERSION=$RELAY_VERSION \
    RELAY_REVISION=$RELAY_REVISION
LABEL org.opencontainers.image.title="Relay AI Desktop" \
      org.opencontainers.image.description="A Linux desktop that a person and an AI agent share" \
      org.opencontainers.image.source="https://github.com/jahrulnr/virtual-desktop" \
      org.opencontainers.image.licenses="MIT" \
      org.opencontainers.image.version="$RELAY_VERSION" \
      org.opencontainers.image.revision="$RELAY_REVISION"

EXPOSE 8080
HEALTHCHECK --interval=10s --timeout=3s --start-period=20s --retries=6 \
  CMD /opt/relay/scripts/healthcheck.sh

ENTRYPOINT ["/opt/relay/scripts/entrypoint.sh"]
