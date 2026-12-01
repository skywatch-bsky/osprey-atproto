# Example ruleset — impersonation-handle rule (identity events).
#
# Demonstrates: a RegexMatch rule over the identity handle, using the
# shared pattern constant from models/example_patterns.sml, with a
# deduplication guard (apply_if=) so the label is applied once.

Import(
  rules=[
    'models/base.sml',
    'models/example_patterns.sml',
    'models/identity.sml',
    'models/label_guards.sml',
  ],
)

ImpersonationHandleRule = Rule(
  when_all=[
    RegexMatch(
      target=IdentityEventHandle,
      pattern=ExampleImpersonationHandlePattern,
      case_insensitive=True,
    ),
  ],
  description=f'Impersonation-style handle registered: {IdentityEventHandle} ({UserId})',
)

WhenRules(
  rules_any=[ImpersonationHandleRule],
  then=[
    AtprotoLabel(
      entity=UserId,
      label='example-impersonation',
      comment=f'Handle {IdentityEventHandle} matches the example impersonation pattern',
      expiration_in_hours=None,
      apply_if=NotHasExampleImpersonationLabelRule,
    ),
  ],
)
