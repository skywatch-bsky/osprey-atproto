# Example ruleset — app.bsky.actor.profile model.

Import(
  rules=['models/base.sml'],
)

ProfileDisplayName: str = JsonData(
  path='$.operation.record.displayName',
  required=False,
  coerce_type=True,
)

ProfileDisplayNameCleaned: str = CleanString(s=ProfileDisplayName)

ProfileDescription: str = JsonData(
  path='$.operation.record.description',
  required=False,
  coerce_type=True,
)

ProfileDescriptionCleaned: str = CleanString(s=ProfileDescription)
