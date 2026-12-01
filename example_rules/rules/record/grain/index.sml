# Example ruleset — social.grain.actor.profile rules (light exemplar for a
# third-party app collection). Rules may live directly in the index file
# when a record type has exactly one small rule, as here.

Import(
  rules=[
    'models/base.sml',
    'models/record/base.sml',
    'models/record/grain.sml',
  ],
)

GrainProfilePatternRule = Rule(
  when_all=[
    IsCreate or IsUpdate,
    RegexMatch(
      target=GrainProfileDisplayName,
      pattern=r'examplecoin[-\s]?(airdrop|giveaway)',
      case_insensitive=True,
    ),
  ],
  description=f'Example spam pattern in grain profile display name of {Handle}: "{GrainProfileDisplayName}"',
)

WhenRules(
  rules_any=[GrainProfilePatternRule],
  then=[
    AtprotoLabel(
      entity=UserId,
      label='example-grain-profile-pattern',
      comment=f'Example spam pattern in grain profile display name of {Handle}',
      expiration_in_hours=168,
    ),
  ],
)
