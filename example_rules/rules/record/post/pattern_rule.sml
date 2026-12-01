# Example ruleset — the canonical plain pattern rule.
#
# Demonstrates:
#   - RegexMatch inline in when_all with case_insensitive=True (never
#     embed (?i) in the pattern itself)
#   - a shared pattern constant (models/example_patterns.sml) reused by
#     reference, because the same pattern feeds another rule file
#   - a list-backed exact-match condition over lists/example_domains.yaml
#     (ListContains over the domains extracted from the post's URLs)
#   - infix `or` between bool conditions and a `not` label guard
#
# The conditions are deliberately fictional: the pattern matches fake
# "examplecoin" giveaway spam and the domain list holds example.invalid
# hosts, so a deterministic fixture can fire this rule on demand.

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
