#!/bin/sh
# Entry point of the Phoenix edge container (nginx.conf.template).
#   UPSTREAM_HOST  Phoenix's internal FQDN (ca-<prefix>-phoenix.internal.<env domain>)
#   FRONT_DOOR_ID  the Front Door profile's ID (X-Azure-FDID)
set -eu
: "${UPSTREAM_HOST:?UPSTREAM_HOST not set}"
: "${FRONT_DOOR_ID:?FRONT_DOOR_ID not set}"

sed \
    -e "s|@UPSTREAM_HOST@|${UPSTREAM_HOST}|g" \
    -e "s|@FRONT_DOOR_ID@|${FRONT_DOOR_ID}|g" \
    /app/edge/nginx.conf.template > /tmp/nginx.conf

exec nginx -e stderr -c /tmp/nginx.conf -g "daemon off;"
