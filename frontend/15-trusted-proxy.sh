#!/bin/sh
set -efu

# 在镜像内生成两份同源的 Nginx 地址表。空配置不信任任何外层代理。
cd /etc/nginx/blc
: > realip.conf
: > trusted.geo
peers=${FRONTEND_TRUSTED_PROXY_IPS:-}
[ -n "$peers" ] || exit 0

invalid() {
    echo 'FRONTEND_TRUSTED_PROXY_IPS 仅接受逗号分隔的 IP 或非零前缀 CIDR' >&2
    exit 78
}

case "$peers" in
    *,|,*|*[!0-9A-Fa-f:.,/\ ]*) invalid ;;
esac
IFS=,
for peer in $peers; do
    peer=$(printf '%s' "$peer" | sed 's/^ *//;s/ *$//')
    # 禁止主机名、指令分隔符及全网段，地址及前缀再由 Nginx 校验。
    printf '%s\n' "$peer" | grep -Eq '^([0-9]{1,3}(\.[0-9]{1,3}){3}|[0-9a-fA-F:.]*:[0-9a-fA-F:.]+)(/[1-9][0-9]{0,2})?$' || invalid
    printf 'set_real_ip_from %s;\n' "$peer" >> realip.conf
    printf '%s 1;\n' "$peer" >> trusted.geo
done
