Import(
  rules=[
    'models/base.sml',
    'models/record/base.sml',
    'models/record/starterpack.sml',
  ],
)

ExampleSpamTitleScore: Optional[float] = ClassifierScore(
  classifier_id='example-spam-title',
  text=StarterpackName,
  when_all=[IsCreate, StarterpackName != ''],
)

ExampleSpamTitleScoreUnwrapped: float = ResolveOptional(
  optional_value=ExampleSpamTitleScore,
  default_value=0.0,
)

SpamTitledStarterpackRule = Rule(
  when_all=[
    IsCreate,
    StarterpackName != '',
    ExampleSpamTitleScore != None,
    ExampleSpamTitleScoreUnwrapped > 0.9,
  ],
  description=f'Starterpack by {Handle} scored {ExampleSpamTitleScoreUnwrapped} by the example spam-title classifier',
)

WhenRules(
  rules_any=[SpamTitledStarterpackRule],
  then=[
    AtprotoLabel(
      entity=AtUri,
      cid=Cid,
      label='example-spammy-starterpack',
      comment=f'Starterpack by {Handle} scored {ExampleSpamTitleScoreUnwrapped} by the local spam-title classifier (inert until models/example-spam-title is staged; see config/classifiers.yaml)',
      expiration_in_hours=None,
    ),
  ],
)
