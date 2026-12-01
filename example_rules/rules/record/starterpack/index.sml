# Example ruleset — starterpack rules.

Import(
  rules=[
    'models/base.sml',
    'models/record/base.sml',
    'models/record/starterpack.sml',
  ],
)

Require(rule='rules/record/starterpack/spam_title_rule.sml')
