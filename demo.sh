#!/bin/bash

# Osprey Demo Script
# This script starts the infra services and worker, and generates test data
#
# Usage:
#   From repo:  ./demo.sh
#   Standalone: curl -sSL https://raw.githubusercontent.com/roostorg/osprey/main/demo.sh | bash

set -e

REPO_URL="https://github.com/roostorg/osprey.git"
DEMO_DIR="osprey-demo"
COMPOSE_FILE="docker-compose.yaml"

# Colors for output
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
NC='\033[0m' # No Color

print_banner() {
    echo -e "${BLUE}========================================${NC}"
    echo -e "${BLUE}       Osprey Demo Setup Script        ${NC}"
    echo -e "${BLUE}========================================${NC}"
    echo ""
}

check_prerequisites() {
    echo -e "${YELLOW}Checking prerequisites...${NC}"

    # Check for Docker
    if ! command -v docker &> /dev/null; then
        echo -e "${RED}✗ Docker is not installed. Please install Docker first.${NC}"
        echo "  Visit: https://docs.docker.com/get-docker/"
        exit 1
    fi
    echo -e "${GREEN}✓ Docker found${NC}"

    # Check for Docker Compose v2
    if ! docker compose version &> /dev/null; then
        echo -e "${RED}✗ Docker Compose v2 is not available.${NC}"
        echo "  Please update Docker Desktop or install docker-compose-plugin"
        exit 1
    fi
    echo -e "${GREEN}✓ Docker Compose found${NC}"

    # Check if Docker daemon is running
    if ! docker info &> /dev/null; then
        echo -e "${RED}✗ Docker daemon is not running. Please start Docker.${NC}"
        exit 1
    fi
    echo -e "${GREEN}✓ Docker daemon is running${NC}"
    echo ""
}

check_port_available() {
    local port=$1
    local service=$2
    if lsof -i :"$port" -sTCP:LISTEN >/dev/null 2>&1; then
        echo -e "${RED}✗ Port $port is already in use (needed for $service)${NC}"
        echo -e "  Run: lsof -i :$port  to see what's using it"
        return 1
    fi
    return 0
}

check_existing_services() {
    echo -e "${YELLOW}Checking for existing Osprey services...${NC}"

    # Check for running containers from this compose project
    local running_containers=$(docker ps --filter "name=osprey\|kafka\|postgres\|minio\|zookeeper\|snowflake" --format "{{.Names}}" 2>/dev/null | head -10)

    if [ -n "$running_containers" ]; then
        echo -e "${YELLOW}Found existing services that may conflict:${NC}"
        echo "$running_containers" | while read -r container; do
            echo -e "  • $container"
        done
        echo ""
        echo -e "${YELLOW}Starting the demo will stop these services and remove their volumes (data will be lost).${NC}"
        echo -n -e "${BLUE}Do you want to continue? [y/N]: ${NC}"
        read -r response
        if [[ ! "$response" =~ ^[Yy]$ ]]; then
            echo -e "${RED}Aborted.${NC}"
            exit 0
        fi
        echo ""
    else
        echo -e "${GREEN}✓ No conflicting services found${NC}"
    fi
    echo ""
}

check_required_ports() {
    echo -e "${YELLOW}Checking required ports...${NC}"

    local failed=0

    # Infrastructure ports
    check_port_available 9092 "Kafka" || failed=1
    check_port_available 9000 "MinIO API" || failed=1
    check_port_available 9001 "MinIO Console" || failed=1
    check_port_available 5432 "PostgreSQL" || failed=1
    check_port_available 8088 "Snowflake ID Worker" || failed=1

    # Osprey service ports
    check_port_available 5001 "Osprey Worker" || failed=1

    if [ $failed -eq 1 ]; then
        echo ""
        echo -e "${RED}✗ Some required ports are in use. Please free them before running the demo.${NC}"
        exit 1
    fi

    echo -e "${GREEN}✓ All required ports are available${NC}"
    echo ""
}

setup_repo() {
    # Check if we're already in the osprey repo
    if [ -f "docker-compose.yaml" ] && grep -q "osprey-worker" "docker-compose.yaml" 2>/dev/null; then
        echo -e "${GREEN}✓ Running from Osprey repository${NC}"
        return 0
    fi

    # Check if we need to clone
    echo -e "${YELLOW}Osprey repository not found. Setting up...${NC}"

    if ! command -v git &> /dev/null; then
        echo -e "${RED}✗ Git is not installed. Please install Git first.${NC}"
        exit 1
    fi

    if [ -d "$DEMO_DIR" ]; then
        echo -e "${YELLOW}Directory '$DEMO_DIR' already exists, using it${NC}"
        cd "$DEMO_DIR"
        echo -e "${YELLOW}Pulling latest changes...${NC}"
        git pull
        echo -e "${GREEN}✓ Repository updated${NC}"
        echo ""
        return 0
    else
        echo -e "${YELLOW}Cloning Osprey repository...${NC}"
        git clone --depth 1 "$REPO_URL" "$DEMO_DIR"
    fi

    cd "$DEMO_DIR"
    echo -e "${GREEN}✓ Repository ready${NC}"
    echo ""
}

# Cleanup function for signal handling
cleanup() {
    echo ""
    echo -e "${YELLOW}Caught interrupt signal. Cleaning up...${NC}"
    DOCKER_CLI_HINTS=false docker compose -f "$COMPOSE_FILE" --progress=quiet --profile test_data down -v 2>/dev/null || true
    echo -e "${GREEN}✓ Services stopped and volumes removed${NC}"
    exit 1
}

# Run the functions we defined above
print_banner
check_prerequisites
check_existing_services
setup_repo

# Set up signal trap after we're in the repo (services may be started after this point)
trap cleanup INT TERM

# Function to check if a Docker container is healthy
wait_for_container() {
    local container=$1
    local max_attempts=${2:-60}
    local attempt=1

    echo -e "${YELLOW}Waiting for $container...${NC}"
    while [ $attempt -le $max_attempts ]; do
        local status=$(docker inspect --format='{{.State.Health.Status}}' "$container" 2>/dev/null || echo "not_found")
        if [ "$status" = "healthy" ]; then
            echo -e "${GREEN}✓ $container is ready${NC}"
            return 0
        elif [ "$status" = "not_found" ]; then
            # Container doesn't have health check, check if running
            local running=$(docker inspect --format='{{.State.Running}}' "$container" 2>/dev/null || echo "false")
            if [ "$running" = "true" ]; then
                echo -e "${GREEN}✓ $container is running${NC}"
                return 0
            fi
        fi
        sleep 2
        attempt=$((attempt + 1))
    done
    echo -e "${RED}✗ $container failed to start${NC}"
    return 1
}

# Step 1: Stop any existing services and remove volumes for clean state
echo -e "${YELLOW}Step 1: Cleaning up existing services and volumes...${NC}"
DOCKER_CLI_HINTS=false docker compose -f "$COMPOSE_FILE" --progress=quiet --profile test_data down -v 2>/dev/null || true
DOCKER_CLI_HINTS=false docker compose --progress=quiet --profile test_data down -v 2>/dev/null || true  # Also clean up old full compose
echo -e "${GREEN}✓ Cleanup complete (volumes removed for fresh start)${NC}"
echo ""

# Step 1.5: Check ports are available after cleanup
check_required_ports

# Step 2: Pull Docker images
echo -e "${YELLOW}Step 2: Pulling Docker images (this may take a few minutes on first run)...${NC}"
DOCKER_CLI_HINTS=false docker compose -f "$COMPOSE_FILE" --progress=quiet pull --quiet
echo -e "${GREEN}✓ Images pulled${NC}"
echo ""

# Step 3: Start core services (build if needed)
echo -e "${YELLOW}Step 3: Starting core services (building images if needed)...${NC}"
DOCKER_CLI_HINTS=false docker compose -f "$COMPOSE_FILE" --progress=quiet up -d --build --quiet-pull
echo -e "${GREEN}✓ Core services starting${NC}"
echo ""

# Step 4: Wait for critical services
echo -e "${YELLOW}Step 4: Waiting for services to be ready...${NC}"
echo ""

# Wait for infrastructure containers (use Docker health checks)
wait_for_container "osprey-kafka" 90 || exit 1
wait_for_container "postgres" 90 || exit 1
wait_for_container "minio" 90 || exit 1

echo ""
echo -e "${GREEN}✓ All services are ready${NC}"
echo ""

# Step 5: Start test data generator
echo -e "${YELLOW}Step 5: Starting test data generator...${NC}"
DOCKER_CLI_HINTS=false docker compose -f "$COMPOSE_FILE" --progress=quiet --profile test_data up -d osprey-kafka-test-data-producer
echo -e "${GREEN}✓ Test data generator started (1 event/second)${NC}"
echo ""

# Step 6: Wait for some events to be processed
echo -e "${YELLOW}Step 6: Waiting for events to be processed...${NC}"
sleep 15
echo -e "${GREEN}✓ Events should now be processed${NC}"
echo ""

echo -e "${BLUE}========================================${NC}"
echo -e "${GREEN}       Demo Ready!                     ${NC}"
echo -e "${BLUE}========================================${NC}"
echo ""
echo -e "${BLUE}Demo Rules Active:${NC}"
echo -e "  • ContainsHello  - Bans users who say 'hello'"
echo -e "  • LazyPostRule   - Labels posts with 'lazy' as low_effort"
echo -e "  • QuickPostRule  - Labels posts with 'quick' as potential_bot"
echo -e "  • FoxPostRule    - Bans users who say 'fox' (spam pattern)"
echo ""

echo ""
echo -e "${BLUE}To stop the demo:${NC}"
echo -e "  cd $(pwd) && docker compose --profile test_data down -v"
echo ""
echo -e "${GREEN}Demo is running! Press Ctrl+C to exit this script (services will keep running)${NC}"
