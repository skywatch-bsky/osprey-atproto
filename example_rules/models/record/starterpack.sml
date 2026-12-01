# Example ruleset — app.bsky.graph.starterpack model. The name is a short
# title — the right shape for the SkywatchSpamTitleScore title model.

Import(
  rules=['models/record/base.sml'],
)

StarterpackName: str = JsonData(
  path='$.operation.record.name',
  required=False,
  coerce_type=True,
)

StarterpackNameCleaned: str = CleanString(s=StarterpackName)
