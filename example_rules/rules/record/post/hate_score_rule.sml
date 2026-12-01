# Example ruleset — local hate-speech scorer rule (INERT WITHOUT CHECKPOINT).
#
# Demonstrates: SkywatchHateScore. The DynaBench-R4 checkpoint is an
# operator-staged artifact: unset OSPREY_HATE_LOCAL_MODEL_DIR (the default)
# makes the UDF a no-op that returns None — the rule never fires. Activation:
# stage the checkpoint under models/ (see models/README.md) and set
# OSPREY_HATE_LOCAL_MODEL_DIR / OSPREY_HATE_LOCAL_SHA256 in
# docker-compose.override.yaml (see docker-compose.override.yaml.example).

Import(
  rules=[
    'models/base.sml',
    'models/record/base.sml',
    'models/record/post.sml',
  ],
)

ExampleHateScore: Optional[float] = SkywatchHateScore(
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
  description=f'Post by {Handle} scored {ExampleHateScoreUnwrapped} by the example hate-speech scorer',
)

WhenRules(
  rules_any=[HateScoredPostRule],
  then=[
    AtprotoLabel(
      entity=AtUri,
      cid=Cid,
      label='example-hate',
      comment=f'Post by {Handle} scored {ExampleHateScoreUnwrapped} by the local hate-speech scorer (inert until OSPREY_HATE_LOCAL_MODEL_DIR is set)',
      expiration_in_hours=None,
    ),
  ],
)
