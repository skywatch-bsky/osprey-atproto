# Example ruleset — app.bsky.feed.post model.

Import(
  rules=['models/base.sml'],
)

PostText: str = JsonData(
  path='$.operation.record.text',
  required=False,
  coerce_type=True,
)

PostTextCleaned: str = CleanString(s=PostText)

PostTextUrls: List[str] = ExtractUrls(s=PostText)

PostTextDomains: List[str] = ExtractListDomains(list=PostTextUrls)
