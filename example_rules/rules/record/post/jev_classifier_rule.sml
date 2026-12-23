Import(
  rules=[
    'models/base.sml',
    'models/record/base.sml',
    'models/record/post.sml',
  ],
)

ExampleJevIntoleranceScore: Optional[float] = ClassifierScore(
  classifier_id='example-jev-intolerance',
  text=PostText,
  when_all=[IsCreate, PostText != ''],
)

ExampleJevIntoleranceScoreUnwrapped: float = ResolveOptional(
  optional_value=ExampleJevIntoleranceScore,
  default_value=0.0,
)

JevFlaggedPostRule = Rule(
  when_all=[
    IsCreate,
    PostText != '',
    ExampleJevIntoleranceScore != None,
    ExampleJevIntoleranceScoreUnwrapped > 0.85,
  ],
  description=f'Post by {Handle} flagged by the example System One classifier (score={ExampleJevIntoleranceScoreUnwrapped})',
)

WhenRules(
  rules_any=[JevFlaggedPostRule],
  then=[
    AtprotoLabel(
      entity=AtUri,
      cid=Cid,
      label='example-jev-intolerance',
      comment=f'Post by {Handle} flagged by the remote System One classifier (score={ExampleJevIntoleranceScoreUnwrapped}; inert until base_url is set in config/classifiers.yaml)',
      expiration_in_hours=None,
    ),
  ],
)
