# Example ruleset — starterpack spam-title classifier rule (INERT WITHOUT
# CHECKPOINT).
#
# Demonstrates: ClassifierScore with a local pooled-student checkpoint, the
# title-shaped local scorer. A starterpack name is a short title, so it is
# the natural target — note the argument is `text`, not `document`. The
# checkpoint is an operator-staged artifact: with
# models/example-spam-title/ absent (the default), the classifier's
# presence guard returns skipped_unconfigured — the UDF returns None and
# the rule never fires. Activation: stage the student + encoder under
# models/example-spam-title/{student,encoder} (see models/README.md). The
# paths and digest live in config/classifiers.yaml (entry
# example-spam-title) — staging alone activates the classifier.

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
