# Example ruleset — social.grain.actor.profile model. Grain profile records
# carry a displayName and description, like app.bsky.actor.profile.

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
