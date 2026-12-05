#!/usr/bin/env bash
# Ensure local benchmark/test traffic bypasses shell HTTP/HTTPS proxies.
_add_no_proxy() {
  local cur="${NO_PROXY:-${no_proxy:-}}"
  local item
  for item in "127.0.0.1" "localhost" "::1"; do
    case ",${cur}," in
      *",${item},"*) ;;
      *) cur="${cur:+${cur},}${item}" ;;
    esac
  done
  export NO_PROXY="${cur}"
  export no_proxy="${cur}"
}
_add_no_proxy
unset -f _add_no_proxy
