Import(
  rules=[
    'models/base.sml',
    'models/record/base.sml',
    'models/record/link.sml',
  ],
)

LinkDomains: List[str] = ExtractDomains(s=LinkUrl, input_is_url=True, normalize_defanged=True)

LinkHostMatch: Optional[str] = ListContainsHost(
  list='example_domains',
  phrases=LinkDomains,
  match_subdomains=True,
)

LinkHostMatchedHost: str = ResolveOptional(
  optional_value=LinkHostMatch,
  default_value='',
)

ActorLinkHostMatchedRule = Rule(
  when_all=[
    IsCreate or IsUpdate,
    LinkUrl != '',
    LinkHostMatchedHost != '',
  ],
  description=f'Actor-link destination host {LinkHostMatchedHost} is on the example host list by {Handle}',
)

WhenRules(
  rules_any=[ActorLinkHostMatchedRule],
  then=[
    AtprotoLabel(
      entity=AtUri,
      cid=Cid,
      label='example-link-domain',
      comment=f"Actor-link destination host {LinkHostMatchedHost} is on the example host list\n\nAtUri: {AtUri}\n\nUrl: {LinkUrl}",
      expiration_in_hours=168,
    ),
  ],
)
