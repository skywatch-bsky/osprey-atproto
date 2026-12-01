# Example ruleset — mass-block rule (light exemplar for
# app.bsky.graph.block). IncrementWindow over block creations; see the
# follow velocity rule for the Redis failure-mode documentation.

Import(
  rules=[
    'models/base.sml',
    'models/record/base.sml',
    'models/record/block.sml',
  ],
)

ExampleBlockCount5m = IncrementWindow(
  key=f'example-block-ct-5m-{UserId}',
  window_seconds=5 * Minute,
  when_all=[IsCreate],
)

ExampleMassBlockRule = Rule(
  when_all=[
    ExampleBlockCount5m == 10,
  ],
  description=f'Mass blocking: {Handle} blocked 10 accounts in 5 minutes',
)

WhenRules(
  rules_any=[ExampleMassBlockRule],
  then=[
    AtprotoLabel(
      entity=UserId,
      label='example-mass-block',
      comment=f'Mass blocking: {Handle} blocked 10 accounts in 5 minutes',
      expiration_in_hours=24,
    ),
  ],
)
