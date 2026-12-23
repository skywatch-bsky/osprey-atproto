#!/bin/bash
set -e

show_help() {
    echo "Osprey Startup Helper"
    echo ""
    echo "Usage: ./start.sh [OPTIONS] [COMPOSE_ARGS...]"
    echo ""
    echo "Options:"
    echo "  --help, -h            Show this help message"
    echo ""
    echo "Examples:"
    echo "  ./start.sh                                    # Direct Kafka consumption"
    echo "  ./start.sh up -d                              # Detached mode"
    echo "  ./start.sh --profile test_data up             # With test data producer"
    echo ""
}

COMPOSE_FILES="-f docker-compose.yaml"
COMPOSE_ARGS=()

while [[ $# -gt 0 ]]; do
    case $1 in
        --help|-h)
            show_help
            exit 0
            ;;
        *)
            COMPOSE_ARGS+=("$1")
            shift
            ;;
    esac
done

echo "Starting Osprey with direct Kafka consumption..."

if [ ${#COMPOSE_ARGS[@]} -eq 0 ]; then
    COMPOSE_ARGS=("up")
fi

echo "Running: docker compose $COMPOSE_FILES ${COMPOSE_ARGS[@]}"
echo ""

exec docker compose $COMPOSE_FILES "${COMPOSE_ARGS[@]}"
