# Example ruleset — starterpack spam-title scorer rule (INERT WITHOUT
# CHECKPOINT).
#
# Demonstrates: SkywatchSpamTitleScore, the title-shaped local scorer. A
# starterpack name is a short title, so it is the natural target. The
# checkpoint is an operator-staged artifact: unset
# OSPREY_SPAM_LOCAL_CHECKPOINT_DIR (the default) makes the UDF a no-op that
# returns None — the rule never fires. Activation: stage the checkpoint
# under models/ (see models/README.md) and set the OSPREY_SPAM_LOCAL_*
# variables in docker-compose.override.yaml (see
# docker-compose.override.yaml.example, which carries the live example).

Import(
  rules=[
    'models/base.sml',
    'models/record/base.sml',
    'models/record/starterpack.sml',
  ],
)

ExampleSpamTitleScore: Optional[float] = SkywatchSpamTitleScore(
  document=StarterpackName,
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
  description=f'Starterpack by {Handle} scored {ExampleSpamTitleScoreUnwrapped} by the example spam-title scorer',
)

WhenRules(
  rules_any=[SpamTitledStarterpackRule],
  then=[
    AtprotoLabel(
      entity=AtUri,
      cid=Cid,
      label='example-spammy-starterpack',
      comment=f'Starterpack by {Handle} scored {ExampleSpamTitleScoreUnwrapped} by the local spam-title scorer (inert until OSPREY_SPAM_LOCAL_CHECKPOINT_DIR is set)',
      expiration_in_hours=None,
    ),
  ],
)
