Import(
  rules=[
    'models/base.sml',
    'models/record/base.sml',
    'models/record/post.sml',
  ],
)

ExampleHateScore: Optional[float] = ClassifierScore(
  classifier_id='example-hate',
  text=PostTextCleaned,
  when_all=[IsCreate, PostText != ''],
)

ExampleHateScoreUnwrapped: float = ResolveOptional(
  optional_value=ExampleHateScore,
  default_value=0.0,
)

HateScoredPostRule = Rule(
  when_all=[
    IsCreate,
    PostText != '',
    ExampleHateScore != None,
    ExampleHateScoreUnwrapped > 0.9,
  ],
  description=f'Post by {Handle} scored {ExampleHateScoreUnwrapped} by the example hate-speech classifier',
)

WhenRules(
  rules_any=[HateScoredPostRule],
  then=[
    AtprotoLabel(
      entity=AtUri,
      cid=Cid,
      label='example-hate',
      comment=f'Post by {Handle} scored {ExampleHateScoreUnwrapped} by the local hate-speech classifier (inert until models/example-hate is staged; see config/classifiers.yaml)',
      expiration_in_hours=None,
    ),
  ],
)
