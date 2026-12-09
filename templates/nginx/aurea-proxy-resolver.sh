#!/bin/sh
set -eu

# Optional file arguments allow testing without changing the container's files.
resolv_conf=${1:-/etc/resolv.conf}
resolver_conf=${2:-/tmp/aurea-resolver.conf}

fail() {
    printf 'aurea-proxy-resolver: %s\n' "$1" >&2
    exit 1
}

if [ -n "${AUREA_PROXY_DNS_RESOLVER:-}" ]; then
    resolver=$AUREA_PROXY_DNS_RESOLVER
else
    resolver=
    [ -r "$resolv_conf" ] || fail "Cannot read $resolv_conf"
    while read -r directive address rest || [ -n "$directive" ]; do
        if [ "$directive" = nameserver ]; then
            resolver=$address
            break
        fi
    done < "$resolv_conf"
fi

[ -n "$resolver" ] || fail 'No DNS resolver found; check /etc/resolv.conf or set AUREA_PROXY_DNS_RESOLVER'

# Accept a single numeric IP address, never nginx directives or shell fragments.
# nginx validates the address itself when loading the generated configuration.
case "$resolver" in
    *[!0-9a-fA-F.:]*) fail 'DNS resolver must be a single IPv4 or IPv6 address' ;;
esac
case "$resolver" in
    *:*) resolver="[$resolver]" ;;
    *.*) ;;
    *) fail 'DNS resolver must be a single IPv4 or IPv6 address' ;;
esac

if ! printf 'resolver %s valid=30s ipv6=off;\n' "$resolver" > "$resolver_conf"; then
    fail "Cannot write $resolver_conf"
fi
