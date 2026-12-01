# Example ruleset — follow rules.

Import(
  rules=[
    'models/base.sml',
    'models/label_guards.sml',
    'models/record/base.sml',
    'models/record/follow.sml',
  ],
)

Require(rule='rules/record/follow/velocity_rule.sml')
