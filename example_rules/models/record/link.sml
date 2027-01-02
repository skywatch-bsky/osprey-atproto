Import(
  rules=['models/base.sml'],
)

LinkUrl: str = JsonData(
  path='$.operation.record.url',
  required=False,
  coerce_type=True,
)
