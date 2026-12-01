# Example ruleset — app.bsky.graph.follow model.

Import(
  rules=['models/record/base.sml'],
)

FollowSubjectDid: Entity[str] = EntityJson(
  type='UserId',
  path='$.operation.record.subject',
  coerce_type=True,
)
