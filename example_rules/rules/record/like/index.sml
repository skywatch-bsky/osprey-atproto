# Example ruleset — like rules.

Import(
  rules=[
    'models/base.sml',
    'models/record/base.sml',
    'models/record/like.sml',
  ],
)

Require(rule='rules/record/like/burst_rule.sml')
