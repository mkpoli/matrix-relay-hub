# mautrix-discord with deploy/discord/file-links.patch applied. Build from the repository root:
#   docker build -f deploy/discord/Dockerfile -t matrix-relay-hub/discord-bridge:local .
# The bridge is one static binary; a host without Docker can take it alone:
#   docker build -f deploy/discord/Dockerfile --target static --output type=local,dest=out .
FROM golang:1-alpine3.24@sha256:73ccbb50bd7aee45389a12248d61e76f144a841429551fd6208201b535b09868 AS builder

ARG MAUTRIX_DISCORD_COMMIT=0dd14c1eec5809db9411ff6758e6cc9e551c6697
ARG OLM_VERSION=3.2.16

RUN apk add --no-cache git build-base cmake
RUN git clone -q --depth 1 --branch "$OLM_VERSION" https://gitlab.matrix.org/matrix-org/olm.git /olm \
    && cmake -S /olm -B /olm/build -DBUILD_SHARED_LIBS=OFF -DOLM_TESTS=OFF -DCMAKE_BUILD_TYPE=Release -DCMAKE_INSTALL_PREFIX=/usr -DCMAKE_POLICY_VERSION_MINIMUM=3.5 \
    && cmake --build /olm/build --target install
WORKDIR /build
RUN git init -q . \
    && git remote add origin https://github.com/mautrix/discord.git \
    && git fetch -q --depth 1 origin "$MAUTRIX_DISCORD_COMMIT" \
    && git checkout -q FETCH_HEAD
COPY deploy/discord/file-links.patch /tmp/file-links.patch
COPY deploy/discord/forward-attachments.patch /tmp/forward-attachments.patch
RUN git apply /tmp/file-links.patch \
    && git apply /tmp/forward-attachments.patch \
    && go test . \
    && CGO_LDFLAGS="-lstdc++" go build \
        -ldflags "-s -w -linkmode external -extldflags -static -X main.Commit=${MAUTRIX_DISCORD_COMMIT} -X main.BuildTime=file-links" \
        -o /out/mautrix-discord

FROM scratch AS static
COPY --from=builder /out/mautrix-discord /mautrix-discord

FROM dock.mau.dev/mautrix/discord@sha256:255a60937dfff0785123aa51f8426302ac6f0e48bb567f75014058de0a621680
COPY --from=builder /out/mautrix-discord /usr/bin/mautrix-discord
