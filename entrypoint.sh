#!/bin/bash

usage() {
    cat <<EOF
Usage: entrypoint.sh <command>
Osprey docker entrypoint.

Commands:
  osprey-worker
    Runs the worker on the async runtime (osprey-async-cli)
  run-tests
    Runs tests for the various projects supported here
  operator
    Waits.
EOF
    exit 1
}

cli-osprey-worker() {
    exec uv run osprey-async-cli run \
        --rules-path "${OSPREY_RULES_PATH:-./example_rules/}" \
        --with-plugins \
        --input-source kafka \
        --kafka-topic "${OSPREY_KAFKA_INPUT_STREAM_TOPIC:-osprey.actions_input}" \
        --kafka-bootstrap-servers "$(echo "${OSPREY_KAFKA_BOOTSTRAP_SERVERS:-[\"kafka:29092\"]}" | tr -d '[]"')" \
        --kafka-group-id "${OSPREY_KAFKA_GROUP_ID:?OSPREY_KAFKA_GROUP_ID is required for the async worker}" \
        --kafka-offset-reset "${OSPREY_KAFKA_OFFSET_RESET:-latest}" \
        --max-concurrent "${OSPREY_ASYNC_MAX_CONCURRENT:-12}"
}

cli-run-tests() {
  exec uv run pytest "${@}"
}

cli-operator() {
  while true; do
      sleep 600
  done
}

cmd="${1:-}"
case "${cmd}" in
"" | "-h" | "--help")
    usage
    ;;
*)
    if [[ "$(type -t "cli-${cmd}")" = "function" ]]; then
        shift
        "cli-${cmd}" "$@"
    else
        echo "Unknown command: ${cmd}"
        echo ""
        usage
    fi
    ;;
esac
