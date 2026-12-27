# Quick Start

After [installing Osprey](installation.md), confirm that the service logs show `Rules path: ./example_rules/`. The public default stack uses the example ruleset. Some example rules can match real events, so keep placeholder moderation credentials while exploring them.

## Send test events

The optional test-data service generates legacy-shaped events. Start it from the project directory:

```sh
docker compose --profile test_data up kafka-test-data-producer -d
```

To exercise the example ruleset with AT Protocol-shaped fixtures instead, install [uv](https://docs.astral.sh/uv/) and generate JSON Lines. The generator writes to standard output; publish those events to Kafka separately:

```sh
uv run example_data/atproto_fixtures.py > fixtures.jsonl
docker compose exec -T kafka kafka-console-producer \
  --bootstrap-server kafka:29092 --topic osprey.actions_input < fixtures.jsonl
```

Run `uv run example_data/atproto_fixtures.py --list` to see the fixture descriptions. The legacy generator does not exercise the example ruleset. See [Data Flow](../integration/data-flow.md) for inputs and outputs.

## Inspect results

With the ClickHouse password from your `.env` file, query the fixture results:

```sh
docker compose exec -T clickhouse clickhouse-client --password '<CLICKHOUSE_PASSWORD>' \
  --query 'SELECT __action_id, PostSpamPatternMatchedRule, __atproto_label FROM default.osprey_execution_results WHERE __action_id = 990101'
```

Replace `<CLICKHOUSE_PASSWORD>` with your configured value. Results may take time to appear. Action `990101` matches the example spam pattern and records a planned `example-spam` label. A planned effect is not proof that a remote label was applied; remote application requires configured credentials.

## Change a rule

In `example_rules/rules/record/post/pattern_rule.sml`, change the `description` for `PostSpamPatternMatchedRule` to text of your choice. Validate the ruleset from the project directory:

```sh
uv run osprey-cli push-rules example_rules --dry-run
```

The public Compose stack reads the rules directory at startup and does not watch it for edits. Restart the worker to load the change:

```sh
docker compose restart osprey-worker
```

Publish the fixtures again and inspect the results. Existing results remain in ClickHouse, so repeated fixture IDs can produce multiple rows. See [Rule Development](../rules/index.md) to change matching conditions and [Ruleset Configuration](../rules/configuration.md) for configuration and update behavior.
