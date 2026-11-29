#!/usr/bin/env bash
# Print the path to a verified Apache binary distribution in the user cache.
set -euo pipefail
cache=${PAPER_CACHE_DIR:-${XDG_CACHE_HOME:-$HOME/.cache}/anm-paper}
case "${1:-}" in
  kafka)
    name=kafka_2.13-3.6.1
    archive=$name.tgz
    url=https://archive.apache.org/dist/kafka/3.6.1/$archive
    digest=1f063cd67463dd3bb5a5e06e7a1c2278db84bfc836a634fac7c9a005de66a42ac00b32f5e9bbdd22086605f73659efd4ce5bd1185196b02a743be0898daac55d
    ;;
  maven)
    name=apache-maven-3.9.9
    archive=$name-bin.tar.gz
    url=https://repo.maven.apache.org/maven2/org/apache/maven/apache-maven/3.9.9/$archive
    digest=a555254d6b53d267965a3404ecb14e53c3827c09c3b94b5678835887ab404556bfaf78dcfe03ba76fa2508649dca8531c74bca4d5846513522404d48e8c4ac8b
    ;;
  *) echo "usage: $0 {kafka|maven}" >&2; exit 2 ;;
esac
mkdir -p "$cache"
cd "$cache"
exec 9> ".$name.lock"
flock 9
if [[ ! -d $name ]]; then
  stage=$(mktemp -d ".$name.XXXXXX")
  trap 'rm -rf -- "$stage"' EXIT
  if [[ ! -f $archive ]]; then
    echo "Downloading $url" >&2
    curl --fail --silent --show-error --location --retry 3 --connect-timeout 10 --output "$stage/$archive" "$url"
    (cd "$stage" && echo "$digest  $archive" | sha512sum -c - >&2)
    mv "$stage/$archive" "$archive"
  else
    echo "$digest  $archive" | sha512sum -c - >&2
  fi
  tar -xzf "$archive" -C "$stage"
  mv "$stage/$name" "$name"
fi
echo "$PWD/$name"
