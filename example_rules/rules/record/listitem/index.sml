# Example ruleset — listitem rules.

Import(
  rules=[
    'models/base.sml',
    'models/record/base.sml',
    'models/record/listitem.sml',
  ],
)

Require(rule='rules/record/listitem/velocity_rule.sml')
