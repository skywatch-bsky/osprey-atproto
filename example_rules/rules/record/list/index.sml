# Example ruleset — list rules.

Import(
  rules=[
    'models/base.sml',
    'models/record/base.sml',
    'models/record/list.sml',
  ],
)

Require(rule='rules/record/list/name_rule.sml')
