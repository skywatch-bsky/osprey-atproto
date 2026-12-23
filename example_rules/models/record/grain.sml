Import(
  rules=['models/base.sml'],
)

GrainProfileDisplayName: str = JsonData(
  path='$.operation.record.displayName',
  required=False,
  coerce_type=True,
)

GrainProfileDescription: str = JsonData(
  path='$.operation.record.description',
  required=False,
  coerce_type=True,
)
