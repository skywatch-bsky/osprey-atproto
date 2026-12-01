# Example ruleset — listitem velocity rule (light exemplar for
# app.bsky.graph.listitem). IncrementWindow over listitem creations — bulk
# additions of users to a list; see the follow velocity rule for the Redis
# failure-mode documentation.

Import(
  rules=[
    'models/base.sml',
    'models/record/base.sml',
    'models/record/listitem.sml',
  ],
)

ExampleListitemCount5m = IncrementWindow(
  key=f'example-listitem-ct-5m-{UserId}',
  window_seconds=5 * Minute,
  when_all=[IsCreate],
)

ExampleListitemFloodRule = Rule(
  when_all=[
    ExampleListitemCount5m == 10,
  ],
  description=f'Listitem flood: {Handle} added 10 list items in 5 minutes',
)

WhenRules(
  rules_any=[ExampleListitemFloodRule],
  then=[
    AtprotoLabel(
      entity=UserId,
      label='example-listitem-flood',
      comment=f'Listitem flood: {Handle} added 10 list items in 5 minutes',
      expiration_in_hours=24,
    ),
  ],
)
