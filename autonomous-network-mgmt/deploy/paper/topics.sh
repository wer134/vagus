#!/bin/sh
set -eu
cli=${KAFKA_TOPICS:-kafka-topics}
broker=${PAPER_BROKER:-127.0.0.1:19092}
for topic in capabilities commands observations events; do
  set -- --bootstrap-server "$broker" --create --if-not-exists --partitions 1 --replication-factor 1 --topic "paper.$topic.v1"
  if [ "$topic" = capabilities ]; then
    set -- "$@" --config cleanup.policy=compact
  fi
  "$cli" "$@"
done
# --if-not-exists also accepts existing topics. Verify their actual policy.
description=$("$cli" --bootstrap-server "$broker" --describe --topic paper.capabilities.v1)
echo "$description"
echo "$description" | grep -Eq 'cleanup\.policy=compact([,[:space:]]|$)'
