# syntax=docker/dockerfile:1

FROM node:22-slim AS builder
WORKDIR /build

COPY api/src/schema.d.ts ./api/src/schema.d.ts
COPY frontend/package.json frontend/package-lock.json ./frontend/
RUN npm --prefix frontend ci

COPY frontend/index.html frontend/tsconfig.json frontend/vite.config.ts ./frontend/
COPY frontend/src ./frontend/src
RUN npm --prefix frontend run build


FROM nginxinc/nginx-unprivileged:1.27-alpine AS runtime

COPY frontend/security-headers.conf /etc/nginx/conf.d/security-headers.include
COPY frontend/nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=builder /build/frontend/dist /usr/share/nginx/html

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
    CMD wget -qO- http://127.0.0.1:8080/healthz >/dev/null || exit 1
