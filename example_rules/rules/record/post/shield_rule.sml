# Example ruleset — remote Shield safety scorer rule (INERT WITHOUT ENDPOINT).
#
# Demonstrates: ShieldEvaluate. Each call sends the post text to an
# OpenAI-compatible chat-completions endpoint (serving a safety model with
# logprobs) with an <Instruct> (evaluation context) and a <Query> (one
# yes/no policy question); the UDF returns the softmax-normalised
# yes-probability. Unset OSPREY_SHIELD_ENDPOINT (the default) makes the
# UDF a no-op that returns None — the rule never fires. Activation: set
# OSPREY_SHIELD_ENDPOINT / OSPREY_SHIELD_MODEL / OSPREY_SHIELD_API_KEY in
# .env (see .env.example).

Import(
  rules=[
    'models/base.sml',
    'models/record/base.sml',
    'models/record/post.sml',
  ],
)

ExampleShieldIntoleranceScore: Optional[float] = ShieldEvaluate(
  instruct='You are a safety moderator reviewing social media posts. Apply a strict tolerance threshold.',
  query='Is this promoting hate or discrimination against a protected group, or using discriminatory language to describe a protected group?',
  document=PostText,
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
  description=f'Post by {Handle} flagged by the example Shield scorer (score={ExampleShieldIntoleranceScoreUnwrapped})',
)

WhenRules(
  rules_any=[ShieldFlaggedPostRule],
  then=[
    AtprotoLabel(
      entity=AtUri,
      cid=Cid,
      label='example-shield-intolerance',
      comment=f'Post by {Handle} flagged by the remote Shield scorer (score={ExampleShieldIntoleranceScoreUnwrapped}; inert until OSPREY_SHIELD_ENDPOINT is set)',
      expiration_in_hours=None,
    ),
  ],
)
