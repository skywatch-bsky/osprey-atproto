# Example ruleset — app.bsky.graph.list model. List records carry a
# human-facing name (title) and description.

Import(
  rules=['models/record/base.sml'],
)

ListName: str = JsonData(
  path='$.operation.record.name',
  required=False,
  coerce_type=True,
)

ListNameCleaned: str = CleanString(s=ListName)

ListDescription: str = JsonData(
  path='$.operation.record.description',
  required=False,
  coerce_type=True,
)
