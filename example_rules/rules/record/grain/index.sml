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
