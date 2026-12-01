# Example ruleset — repost rules.

Import(
  rules=[
    'models/base.sml',
    'models/record/base.sml',
    'models/record/repost.sml',
  ],
)

Require(rule='rules/record/repost/velocity_rule.sml')
