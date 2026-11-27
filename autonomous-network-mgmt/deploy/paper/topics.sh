#!/bin/sh
set -eu
cli=${KAFKA_TOPICS:-kafka-topics}
broker=${PAPER_BROKER:-127.0.0.1:19092}
version=v1
if [ "${PAPER_PROFILE:-v1}" = network-v2 ]; then version=v2; fi
for topic in capabilities commands observations events; do
  set -- --bootstrap-server "$broker" --create --if-not-exists --partitions 1 --replication-factor 1 --topic "paper.$topic.$version"
  if [ "$topic" = capabilities ]; then
    set -- "$@" --config cleanup.policy=compact
  fi
  "$cli" "$@"
done
# --if-not-exists also accepts existing topics. Verify their actual policy.
description=$("$cli" --bootstrap-server "$broker" --describe --topic "paper.capabilities.$version")
echo "$description"
echo "$description" | grep -Eq 'cleanup\.policy=compact([,[:space:]]|$)'
