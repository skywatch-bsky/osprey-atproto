Import(
  rules=[
    'models/base.sml',
    'models/example_patterns.sml',
    'models/identity.sml',
    'models/label_guards.sml',
  ],
)

Require(rule='rules/identity/impersonation_handle.sml')
