Import(
  rules=['models/record/base.sml'],
)

RepostSubject: Entity[str] = EntityJson(
  type='AtUri',
  path='$.operation.record.subject.uri',
  coerce_type=True,
)
