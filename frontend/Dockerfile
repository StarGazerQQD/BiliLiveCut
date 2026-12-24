FROM node:24-alpine@sha256:deb5d6677935319519001805859a80efb24b45a7e9e291f574809f3b938eba6f AS build
WORKDIR /ui
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci
COPY frontend/ ./
RUN npm run build

FROM nginx/nginx-unprivileged:1.30.9-alpine@sha256:b21a4fb0c5ab736b3f6f6f268d1b99880a1e5b3d45bab58791280ec317aaa25d
# 仅在构建时安装 Alpine 官方安全更新，运行阶段恢复原有非特权用户。
USER root
RUN apk add --no-cache 'brotli-libs>=1.2.1-r0' 'musl>=1.2.6-r3' 'musl-utils>=1.2.6-r3' 'zlib>=1.3.2-r1' \
    'curl>=8.23.0-r0' 'libcurl>=8.23.0-r0'
RUN mkdir /etc/nginx/blc && chown 101 /etc/nginx/blc
USER 101
COPY --chmod=755 frontend/15-trusted-proxy.sh /docker-entrypoint.d/15-trusted-proxy.sh
COPY frontend/nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=build /ui/dist /usr/share/nginx/html
EXPOSE 8080
