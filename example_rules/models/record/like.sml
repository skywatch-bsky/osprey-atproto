Import(
  rules=['models/record/base.sml'],
)

LikeSubject: Entity[str] = EntityJson(
  type='AtUri',
  path='$.operation.record.subject.uri',
  coerce_type=True,
)
