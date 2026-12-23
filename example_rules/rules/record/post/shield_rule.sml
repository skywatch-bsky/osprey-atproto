Import(
  rules=[
    'models/base.sml',
    'models/record/base.sml',
    'models/record/post.sml',
  ],
)

ExampleShieldIntoleranceScore: Optional[float] = ClassifierScore(
  classifier_id='example-shield-intolerance',
  text=PostText,
  when_all=[IsCreate, PostText != ''],
)

ExampleShieldIntoleranceScoreUnwrapped: float = ResolveOptional(
  optional_value=ExampleShieldIntoleranceScore,
  default_value=0.0,
)

ShieldFlaggedPostRule = Rule(
  when_all=[
    IsCreate,
    PostText != '',
    ExampleShieldIntoleranceScore != None,
    ExampleShieldIntoleranceScoreUnwrapped > 0.85,
  ],
  description=f'Post by {Handle} flagged by the example safety classifier (score={ExampleShieldIntoleranceScoreUnwrapped})',
)

WhenRules(
  rules_any=[ShieldFlaggedPostRule],
  then=[
    AtprotoLabel(
      entity=AtUri,
      cid=Cid,
      label='example-shield-intolerance',
      comment=f'Post by {Handle} flagged by the remote LLM safety classifier (score={ExampleShieldIntoleranceScoreUnwrapped}; inert until base_url is set in config/classifiers.yaml)',
      expiration_in_hours=None,
    ),
  ],
)
