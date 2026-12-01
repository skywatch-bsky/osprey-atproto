# Example ruleset — profile rules.

Import(
  rules=[
    'models/base.sml',
    'models/label_guards.sml',
    'models/record/base.sml',
    'models/record/profile.sml',
  ],
)

Require(rule='rules/record/profile/display_name_rule.sml')
