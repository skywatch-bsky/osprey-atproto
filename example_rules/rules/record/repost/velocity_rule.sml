# Example ruleset — repost velocity rule (light exemplar for
# app.bsky.feed.repost). Same IncrementWindow idiom as the follow velocity
# rule; see that file for the Redis failure-mode documentation.

Import(
  rules=[
    'models/base.sml',
    'models/record/base.sml',
    'models/record/repost.sml',
  ],
)

ExampleRepostCount5m = IncrementWindow(
  key=f'example-repost-ct-5m-{UserId}',
  window_seconds=5 * Minute,
  when_all=[IsCreate],
)

ExampleRepostFloodRule = Rule(
  when_all=[
    ExampleRepostCount5m == 5,
  ],
  description=f'Repost flood: {Handle} reposted 5 posts in 5 minutes',
)

WhenRules(
  rules_any=[ExampleRepostFloodRule],
  then=[
    AtprotoLabel(
      entity=UserId,
      label='example-repost-flood',
      comment=f'Repost flood: {Handle} reposted 5 posts in 5 minutes',
      expiration_in_hours=24,
    ),
  ],
)
