# mautrix-telegram with deploy/telegram/animated-stickers.patch applied. Build from the repository root:
#   docker build -f deploy/telegram/Dockerfile -t matrix-relay-hub/telegram-bridge:local .
# The bridge is one static binary; a host without Docker can take it alone:
#   docker build -f deploy/telegram/Dockerfile --target static --output type=local,dest=out .
FROM golang:1-alpine3.24@sha256:73ccbb50bd7aee45389a12248d61e76f144a841429551fd6208201b535b09868 AS builder

ARG MAUTRIX_TELEGRAM_COMMIT=6991248e6a573489d2d38d603b5dbed1627113bc

RUN apk add --no-cache git ca-certificates build-base ffmpeg lottieconverter
WORKDIR /build
RUN git init -q . \
    && git remote add origin https://github.com/mautrix/telegram.git \
    && git fetch -q --depth 1 origin "$MAUTRIX_TELEGRAM_COMMIT" \
    && git checkout -q FETCH_HEAD
COPY deploy/telegram/animated-stickers.patch /tmp/animated-stickers.patch
RUN git apply /tmp/animated-stickers.patch \
    && go test -tags goolm ./pkg/connector/... \
    && ./build.sh -tags goolm -ldflags "-extldflags -static"

FROM scratch AS static
COPY --from=builder /build/mautrix-telegram /mautrix-telegram

FROM dock.mau.dev/mautrix/telegram@sha256:ed3f3b39289fae425a875311d8875729271c24f88ba03209bd1bfbaf31e6c78f
COPY --from=builder /build/mautrix-telegram /usr/bin/mautrix-telegram
