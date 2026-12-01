# Example ruleset — block rules.

Import(
  rules=[
    'models/base.sml',
    'models/record/base.sml',
    'models/record/block.sml',
  ],
)

Require(rule='rules/record/block/mass_block_rule.sml')
