FROM node:22-alpine@sha256:1314fb30ec37592d5845e5a160d522c0e680972aa534549940b8d73bde88481a AS build
ENV COREPACK_ENABLE_AUTO_PIN=0 \
    COREPACK_DEFAULT_TO_LATEST=0 \
    PNPM_SPEC=pnpm@11.28.1+sha512.e02bdf7ef766bfcfd5ba05cccb7bef99391cc8e0dc666f80292e5e21320332250770c532af6e600675045eaed98a49b03ed4abc13ac6fb14a3d1875cf22fbd60
RUN corepack install --global "$PNPM_SPEC"
WORKDIR /app
COPY src/frontend/package.json src/frontend/pnpm-lock.yaml ./
RUN --mount=type=cache,id=tomori-pnpm,target=/pnpm/store \
    corepack "$PNPM_SPEC" install --frozen-lockfile --store-dir /pnpm/store
COPY src/frontend/ ./
RUN CI=true corepack "$PNPM_SPEC" build

FROM nginx:1.30.8-alpine-slim@sha256:e9eaa7298465eab06d618c51556fdcf3fb5061f9ff40bd28ee898fbd7ee7f900 AS runtime
RUN apk add --no-cache --repositories-file /dev/null \
        --repository https://dl-cdn.alpinelinux.org/alpine/v3.24/main \
        busybox=1.37.0-r32 busybox-binsh=1.37.0-r32 ssl_client=1.37.0-r32 \
        libcrypto3=3.5.10-r0 libssl3=3.5.10-r0 zlib=1.4-r0 \
    && rm -f /etc/nginx/conf.d/default.conf \
    && chown -R 101:101 /usr/share/nginx/html /var/cache/nginx /var/log/nginx /etc/nginx/conf.d
COPY --chmod=0644 src/backend/deploy/nginx.conf /etc/nginx/nginx.conf
COPY --from=build --chown=101:101 /app/dist/ /usr/share/nginx/html/
USER 101:101
EXPOSE 8080
ENTRYPOINT ["nginx", "-g", "daemon off;"]
