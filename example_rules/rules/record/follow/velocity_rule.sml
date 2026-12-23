Import(
  rules=[
    'models/base.sml',
    'models/label_guards.sml',
    'models/record/base.sml',
    'models/record/follow.sml',
  ],
)

ExampleFollowCount5m = IncrementWindow(
  key=f'example-follow-ct-5m-{UserId}',
  window_seconds=5 * Minute,
  when_all=[IsCreate],
)

ExampleBulkFollowRule = Rule(
  when_all=[
    ExampleFollowCount5m == 5,
    not HasExampleBulkFollowingLabel,
  ],
  description=f'Example bulk following: {Handle} followed 5 accounts in 5 minutes',
)

WhenRules(
  rules_any=[ExampleBulkFollowRule],
  then=[
    AtprotoLabel(
      entity=UserId,
      label='example-bulk-following',
      comment=f'Example bulk following: {Handle} followed 5 accounts in 5 minutes',
      expiration_in_hours=24,
      apply_if=NotHasExampleBulkFollowingLabelRule,
    ),
  ],
)

WhenRules(
  rules_any=[ExampleBulkFollowRule],
  then=[
    AtprotoList(
      did=UserId,
      list_uri='at://did:plc:e4elbtctnfqocyfcml6h2lf7/app.bsky.graph.list/example-watchlist',
      apply_if=NotHasExampleBulkFollowingLabelRule,
    ),
  ],
)
