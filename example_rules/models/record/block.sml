# Example ruleset — app.bsky.graph.block model.

Import(
  rules=['models/record/base.sml'],
)

BlockSubjectDid: Entity[str] = EntityJson(
  type='UserId',
  path='$.operation.record.subject',
  coerce_type=True,
)
