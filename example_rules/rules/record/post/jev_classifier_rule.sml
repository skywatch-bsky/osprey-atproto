# Example ruleset — System One classifier rule (INERT WITHOUT ENDPOINT).
#
# Demonstrates: ClassifierScore with the systemone backend. One
# POST {base_url}/v1/systemone request carries every configured kind
# (CoPE-B-S1 answers up to 26 typed questions per pass; the Jev cloud runs
# them in parallel); the instructions live in config/classifiers.yaml
# (entry example-jev-intolerance). The empty base_url keeps the UDF a
# no-op that returns None — the rule never fires. Activation: set base_url
# to the Jev cloud (https://api.typesafe.ai) or a self-hosted System
# One-spec server root (e.g. an SGLang container serving
# zentropi-ai/cope-b-s1), and point OSPREY_TYPESAFE_API_KEY at a real key
# via your docker-compose.override.yaml.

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
