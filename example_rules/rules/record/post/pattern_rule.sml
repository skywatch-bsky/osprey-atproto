Import(
  rules=[
    'models/base.sml',
    'models/example_patterns.sml',
    'models/label_guards.sml',
    'models/record/base.sml',
    'models/record/post.sml',
  ],
)

PostSpamPatternMatchedRule = Rule(
  when_all=[
    IsCreate,
    PostText != '',
    RegexMatch(
      target=PostText,
      pattern=ExamplecoinPattern,
      case_insensitive=True,
    ) or ListContains(
      list='example_domains',
      phrases=PostTextDomains,
    ) != None,
    not HasExampleBulkFollowingLabel,
  ],
  description=f'Example spam pattern matched in post by {Handle}: "{PostText}"',
)

WhenRules(
  rules_any=[PostSpamPatternMatchedRule],
  then=[
    AtprotoLabel(
      entity=AtUri,
      cid=Cid,
      label='example-spam',
      comment=f'Example spam pattern matched in post by {Handle}\n\nAtUri: {AtUri}\n\nPost: "{PostText}"',
      expiration_in_hours=168,
    ),
  ],
)
