Import(
  rules=[
    'models/base.sml',
    'models/record/base.sml',
    'models/record/link.sml',
  ],
)

Require(rule='rules/record/link/host_rule.sml')
