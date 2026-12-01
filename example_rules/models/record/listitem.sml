# Example ruleset — app.bsky.graph.listitem model. A listitem adds one
# subject (a DID) to a list (an AtUri).

Import(
  rules=['models/record/base.sml'],
)

ListitemSubjectDid: Entity[str] = EntityJson(
  type='UserId',
  path='$.operation.record.subject',
  coerce_type=True,
)

ListitemList: Entity[str] = EntityJson(
  type='AtUri',
  path='$.operation.record.list',
  coerce_type=True,
)
