Import(
  rules=[
    'models/base.sml',
    'models/record/base.sml',
    'models/record/like.sml',
  ],
)

ExampleLikeCount5m = IncrementWindow(
  key=f'example-like-ct-5m-{UserId}',
  window_seconds=5 * Minute,
  when_all=[IsCreate],
)

ExampleLikeBurstRule = Rule(
  when_all=[
    ExampleLikeCount5m == 10,
  ],
  description=f'Like burst: {Handle} liked 10 posts in 5 minutes',
)

WhenRules(
  rules_any=[ExampleLikeBurstRule],
  then=[
    AtprotoLabel(
      entity=UserId,
      label='example-like-flood',
      comment=f'Like burst: {Handle} liked 10 posts in 5 minutes',
      expiration_in_hours=24,
    ),
  ],
)
