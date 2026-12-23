Import(
  rules=[
    'models/base.sml',
    'models/label_guards.sml',
    'models/record/base.sml',
    'models/record/post.sml',
  ],
)

ExamplePostCount10m = IncrementWindow(
  key=f'example-post-ct-10m-{UserId}',
  window_seconds=10 * Minute,
  when_all=[IsCreate],
)

ExamplePostFloodRule = Rule(
  when_all=[
    ExamplePostCount10m == 5,
    not HasExampleBulkFollowingLabel,
  ],
  description=f'Post flood: {Handle} created 5 posts in 10 minutes',
)

WhenRules(
  rules_any=[ExamplePostFloodRule],
  then=[
    AtprotoLabel(
      entity=UserId,
      label='example-post-flood',
      comment=f'Post flood: {Handle} created 5 posts in 10 minutes',
      expiration_in_hours=24,
    ),
  ],
)
