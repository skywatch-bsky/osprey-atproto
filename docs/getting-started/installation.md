# Installation

The public default stack requires at least **64 GB RAM, 16 CPU cores, and an xfs filesystem**. These requirements apply to the supplied Compose configuration with 12 worker replicas and 24 partitions per Kafka topic. Use a machine without another Osprey deployment: the public configuration uses fixed container names and host ports.

Install Git and Docker with the Compose plugin, and ensure the machine has an internet connection. You can use a terminal on Linux, macOS, or Windows with WSL. This initial run does not require Python, a moderation account, or the optional statistical services.

## Start Osprey

1. Clone the repository and enter its directory:

   ```sh
   git clone https://github.com/skywatch-bsky/osprey-atproto
   cd osprey-atproto
   ```

2. Create local Compose and environment files from the supplied templates. Restrict access to the environment file:

   ```sh
   cp docker-compose.yaml.example docker-compose.yaml
   cp .env.example .env
   chmod 600 .env
   ```

   Keep the example settings for this initial run. Do not add moderation credentials. When updating an existing deployment, do not overwrite either local file.

3. Start the services:

   ```sh
   docker compose up
   ```

4. Look for `Rules path: ./example_rules/` in the terminal. This confirms that Osprey selected the public default ruleset. Osprey reads public events and displays service logs in the terminal; this stack does not provide a web interface.

Press Ctrl+C to stop the services. Continue with [Quick Start](quick-start.md) to explore the rules and test data. Before adding real credentials, review the active rules and output sinks: Ozone sinks can apply moderation actions. See [Integrations](../integration/integrations.md) and [Rule Development](../rules/index.md).
